"""Scheduled starts: schedules.json store, recurrence / DST engine, dispatcher rules, systemd timer writer."""

from __future__ import annotations

import datetime as dt
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio import notify, schedule_text, schedules  # noqa: E402
from radio.i18n import set_language  # noqa: E402
from radio.schedules import (  # noqa: E402
    ProgrammeRef,
    Recurrence,
    ScheduleDoc,
    ScheduleEntry,
    ScheduleError,
    ScheduleStore,
    TimerSync,
)
from radio.station import RadioStation  # noqa: E402

BERLIN = ZoneInfo("Europe/Berlin")
UTC = dt.timezone.utc


def utc(*args: int) -> int:
    return int(dt.datetime(*args, tzinfo=UTC).timestamp())


def station(uuid: str = "uuid-dlf", name: str = "Deutschlandfunk",
            url: str = "https://st01.sslstream.dlf.de/dlf/01/128/mp3/stream.mp3") -> RadioStation:
    st = RadioStation.from_api_dict({"stationuuid": uuid, "name": name, "url": url, "countrycode": "DE"})
    assert st is not None
    return st


class Clock:
    def __init__(self, now: int) -> None:
        self.now = now

    def __call__(self) -> float:
        return float(self.now)


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.dir = Path(self._td.name)
        os.chmod(self.dir, 0o700)
        self.path = self.dir / "schedules.json"
        self.clock = Clock(utc(2026, 12, 2, 12, 0, 0))
        self.saved: list[ScheduleDoc] = []
        self.store = ScheduleStore(self.path, clock=self.clock, zone=lambda: BERLIN, on_saved=self.saved.append)

    def tearDown(self) -> None:
        self._td.cleanup()

    def raw(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))


class TestTimeHelpers(unittest.TestCase):
    def test_iso_roundtrip_and_strictness(self) -> None:
        epoch = utc(2026, 12, 3, 15, 35, 0)
        self.assertEqual(schedules.format_utc(epoch), "2026-12-03T15:35:00Z")
        self.assertEqual(schedules.parse_utc("2026-12-03T15:35:00Z"), epoch)
        for bad in ("2026-12-03T15:35:00", "2026-12-03 15:35:00Z", "2026-13-03T15:35:00Z", 12, None,
                    "2026-12-03T15:35:00+01:00", "1970-01-01T00:00:00Z", "x" * 2000):
            self.assertEqual(schedules.parse_utc(bad), 0, bad)

    def test_clamp_epoch_rejects_hostile_numbers(self) -> None:
        self.assertEqual(schedules.clamp_epoch(True), 0)
        self.assertEqual(schedules.clamp_epoch(float("nan")), 0)
        self.assertEqual(schedules.clamp_epoch(10 ** 400), 0)
        self.assertEqual(schedules.clamp_epoch(-5), 0)
        self.assertEqual(schedules.clamp_epoch("123"), 0)
        self.assertEqual(schedules.clamp_epoch(1e30), schedules.MAX_EPOCH)
        self.assertEqual(schedules.clamp_epoch(1796312100), 1796312100)

    def test_local_zone_from_tz_env(self) -> None:
        with mock.patch.dict(os.environ, {"TZ": "Europe/Berlin"}):
            self.assertEqual(schedules.local_zone_name(), "Europe/Berlin")
        with mock.patch.dict(os.environ, {"TZ": "../../etc/passwd"}):
            self.assertIsNotNone(schedules.local_zone())


class TestRecurrence(unittest.TestCase):
    def test_once_is_exact_instant(self) -> None:
        start = utc(2026, 12, 3, 15, 35)
        rec = Recurrence.once(start, BERLIN)
        self.assertEqual(rec.local_time, "16:35")
        self.assertEqual(rec.timezone, "Europe/Berlin")
        self.assertEqual(rec.next_after(start + 999, BERLIN), start)
        self.assertEqual(Recurrence.from_dict(rec.to_dict()), rec)

    def test_daily_weekdays_weekends_weekly(self) -> None:
        wed_noon = utc(2026, 12, 2, 11, 0)  # Wed 12:00 Berlin
        daily = Recurrence.repeating("daily", "07:00", tz=BERLIN)
        self.assertEqual(daily.next_after(wed_noon, BERLIN), utc(2026, 12, 3, 6, 0))
        daily_late = Recurrence.repeating("daily", "13:00", tz=BERLIN)
        self.assertEqual(daily_late.next_after(wed_noon, BERLIN), utc(2026, 12, 2, 12, 0))
        fri_noon = utc(2026, 12, 4, 11, 0)
        weekdays = Recurrence.repeating("weekdays", "07:00", tz=BERLIN)
        self.assertEqual(weekdays.next_after(fri_noon, BERLIN), utc(2026, 12, 7, 6, 0))  # Monday
        weekends = Recurrence.repeating("weekends", "09:30", tz=BERLIN)
        self.assertEqual(weekends.next_after(wed_noon, BERLIN), utc(2026, 12, 5, 8, 30))  # Saturday
        weekly = Recurrence.repeating("weekly", "20:00", [3, 1], tz=BERLIN)
        self.assertEqual(weekly.days_of_week, (1, 3))
        self.assertEqual(weekly.next_after(wed_noon, BERLIN), utc(2026, 12, 2, 19, 0))
        self.assertEqual(weekly.next_after(utc(2026, 12, 2, 19, 0), BERLIN), utc(2026, 12, 7, 19, 0))

    def test_spring_forward_gap_moves_to_first_valid_minute(self) -> None:
        # 2026-03-29: Berlin clocks jump 02:00 -> 03:00
        rec = Recurrence.repeating("daily", "02:30", tz=BERLIN)
        got = rec.next_after(utc(2026, 3, 28, 12, 0), BERLIN)
        self.assertEqual(got, utc(2026, 3, 29, 1, 0))  # 03:00 CEST
        after = rec.next_after(got, BERLIN)
        self.assertEqual(after, utc(2026, 3, 30, 0, 30))  # back to 02:30 CEST

    def test_fall_back_fold_fires_first_occurrence_only(self) -> None:
        # 2026-10-25: Berlin clocks go 03:00 CEST -> 02:00 CET, 02:30 happens twice
        rec = Recurrence.repeating("daily", "02:30", tz=BERLIN)
        first = rec.next_after(utc(2026, 10, 24, 12, 0), BERLIN)
        self.assertEqual(first, utc(2026, 10, 25, 0, 30))  # 02:30 CEST
        self.assertEqual(rec.next_after(first, BERLIN), utc(2026, 10, 26, 1, 30))  # next day, not the 2nd 02:30

    def test_validation(self) -> None:
        with self.assertRaises(ScheduleError) as ctx:
            Recurrence("weekly", 0, "07:00", (), "").validate()
        self.assertEqual(ctx.exception.code, "days")
        with self.assertRaises(ScheduleError):
            Recurrence("daily", 0, "25:00", (), "").validate()
        with self.assertRaises(ScheduleError):
            Recurrence("once", 0, "", (), "").validate()

    def test_from_dict_rejects_hostile_shapes(self) -> None:
        for raw in (
            None, [], {"kind": "hourly"}, {"kind": "once", "start_at": "tomorrow"},
            {"kind": "daily", "local_time": "7:00"}, {"kind": "weekly", "local_time": "07:00", "days_of_week": [0, 8, True]},
            {"kind": "weekly", "local_time": "07:00", "days_of_week": "1,2"},
        ):
            self.assertIsNone(Recurrence.from_dict(raw), raw)
        rec = Recurrence.from_dict({"kind": "daily", "local_time": "07:00", "timezone": "$(rm -rf /)"})
        self.assertIsNotNone(rec)
        self.assertEqual(rec.timezone, "")


class TestStore(StoreCase):
    def test_create_writes_private_shared_schema(self) -> None:
        start = self.clock.now + 3600
        entry = self.store.create_entry(station=station(), recurrence=Recurrence.once(start, BERLIN),
                                        label="Forschung aktuell", duration_min=30)
        self.assertRegex(entry.id, r"^sched-[0-9a-f]{12}$")
        self.assertEqual(stat.S_IMODE(os.lstat(self.path).st_mode), 0o600)
        data = self.raw()
        self.assertEqual(data["version"], 1)
        self.assertIs(data["paused"], False)
        e = data["entries"][0]
        self.assertEqual(set(e), {"id", "enabled", "source", "station", "label", "schedule", "duration_min",
                                  "programme", "next_fire_epoch", "created_at", "last_fired_at", "last_status"})
        self.assertEqual(e["schedule"]["kind"], "once")
        self.assertEqual(e["schedule"]["start_at"], schedules.format_utc(start))
        self.assertEqual(e["next_fire_epoch"], start)
        self.assertEqual(e["station"]["url"], station().stream_url)
        self.assertIsNone(e["programme"])
        self.assertEqual(len(self.saved), 1)
        self.assertEqual(self.store.next_pending().id, entry.id)

    def test_create_rejects_past_and_missing_station(self) -> None:
        with self.assertRaises(ScheduleError) as ctx:
            self.store.create_entry(station=station(), recurrence=Recurrence.once(self.clock.now - 60, BERLIN))
        self.assertEqual(ctx.exception.code, "past")
        bad = RadioStation.create(uuid="x", name="Local", stream_url="http://192.168.1.5/stream")
        with self.assertRaises(ScheduleError) as ctx:
            self.store.create_entry(station=bad, recurrence=Recurrence.repeating("daily", "07:00", tz=BERLIN))
        self.assertEqual(ctx.exception.code, "station")
        self.assertFalse(self.path.exists())

    def test_hostile_file_entries_are_dropped(self) -> None:
        good = self.store.create_entry(station=station(), recurrence=Recurrence.repeating("daily", "07:00", tz=BERLIN))
        data = self.raw()
        evil = json.loads(json.dumps(data["entries"][0]))
        evil["id"] = "sched-../../etc"
        unsafe = json.loads(json.dumps(data["entries"][0]))
        unsafe["id"] = "sched-aaaaaaaaaaaa"
        unsafe["station"]["url"] = "http://127.0.0.1:631/"
        dup = json.loads(json.dumps(data["entries"][0]))
        weird = json.loads(json.dumps(data["entries"][0]))
        weird["id"] = "sched-bbbbbbbbbbbb"
        weird["label"] = "<b>x</b>\x1b[31m" + "y" * 500
        weird["duration_min"] = 10 ** 9
        weird["next_fire_epoch"] = "soon"
        weird["last_status"] = "rm -rf"
        weird["source"] = "evil"
        data["entries"] += [evil, unsafe, dup, weird, "junk", None]
        self.path.write_text(json.dumps(data), encoding="utf-8")
        ids = [e.id for e in self.store.entries()]
        self.assertEqual(ids, [good.id, "sched-bbbbbbbbbbbb"])
        w = self.store.get("sched-bbbbbbbbbbbb")
        self.assertEqual(len(w.label), schedules.MAX_LABEL)
        self.assertNotIn("\x1b", w.label)
        self.assertEqual(w.duration_min, schedules.MAX_DURATION_MIN)
        self.assertEqual(w.next_fire_epoch, 0)
        self.assertEqual(w.last_status, "")
        self.assertEqual(w.source, "manual")

    def test_symlink_oversize_and_wrong_version_read_as_empty(self) -> None:
        target = self.dir / "elsewhere.json"
        target.write_text(json.dumps({"version": 1, "entries": []}), encoding="utf-8")
        self.path.symlink_to(target)
        self.assertEqual(self.store.entries(), [])
        self.path.unlink()
        self.path.write_bytes(b"{" + b" " * (schedules.MAX_FILE_BYTES + 10) + b"}")
        self.assertEqual(self.store.entries(), [])
        self.path.write_text(json.dumps({"version": 2, "entries": []}), encoding="utf-8")
        self.assertEqual(self.store.load().entries, [])

    def test_entry_cap(self) -> None:
        rec = Recurrence.repeating("daily", "07:00", tz=BERLIN)
        doc = ScheduleDoc(entries=[
            ScheduleEntry(id=f"sched-{i:012x}", station=station(), recurrence=rec, next_fire_epoch=1)
            for i in range(schedules.MAX_ENTRIES)
        ])
        self.path.write_bytes(schedules._encode(doc))
        with self.assertRaises(ScheduleError) as ctx:
            self.store.create_entry(station=station(), recurrence=rec)
        self.assertEqual(ctx.exception.code, "full")
        self.assertEqual(len(self.store.entries()), schedules.MAX_ENTRIES)

    def test_delete_and_undo_restore_position(self) -> None:
        rec = Recurrence.repeating("daily", "07:00", tz=BERLIN)
        a = self.store.create_entry(station=station(), recurrence=rec)
        b = self.store.create_entry(station=station("u2", "WDR 5"), recurrence=rec)
        token = self.store.delete_entry(a.id)
        self.assertIsNotNone(token)
        self.assertEqual([e.id for e in self.store.entries()], [b.id])
        self.assertTrue(self.store.restore(token))
        self.assertEqual([e.id for e in self.store.entries()], [a.id, b.id])
        self.assertFalse(self.store.restore(token))  # already back
        self.assertIsNone(self.store.delete_entry("sched-000000000000"))

    def test_compare_and_write_is_all_or_nothing(self) -> None:
        rec = Recurrence.repeating("daily", "07:00", tz=BERLIN)
        a = self.store.create_entry(station=station(), recurrence=rec)
        b = self.store.create_entry(station=station("u2", "WDR 5"), recurrence=rec)
        c = self.store.create_entry(station=station("u3", "SWR 2"), recurrence=rec)
        shown_a, shown_b = self.store.get(a.id), self.store.get(b.id)
        self.store.update_entry(b.id, label="edited")
        before, saves = self.path.read_bytes(), len(self.saved)
        self.assertIsNone(self.store.delete_if_unchanged([shown_a, shown_b]))       # one stale -> none deleted
        self.assertIsNone(self.store.delete_if_unchanged([]))
        self.assertIsNone(self.store.update_if_unchanged(shown_b, duration_min=5))
        self.assertEqual((self.path.read_bytes(), len(self.saved)), (before, saves))  # nothing written
        tokens = self.store.delete_if_unchanged([shown_a, self.store.get(c.id)])
        self.assertEqual([t.entry.id for t in tokens], [a.id, c.id])
        self.assertEqual(len(self.saved), saves + 1)                                   # one write for the batch
        self.assertEqual([e.id for e in self.store.entries()], [b.id])
        self.assertTrue(self.store.restore_many(list(reversed(tokens))))
        self.assertEqual([e.id for e in self.store.entries()], [a.id, b.id, c.id])
        self.assertEqual(len(self.saved), saves + 2)
        shown_b = self.store.get(b.id)
        changed = self.store.update_if_unchanged(shown_b, duration_min=5)
        self.assertEqual(changed.duration_min, 5)
        self.assertTrue(self.store.revert_if_unchanged(shown_b, changed))
        self.assertEqual(([e.id for e in self.store.entries()], self.store.get(b.id).duration_min),
                         ([a.id, b.id, c.id], 0))

    def test_compare_and_undo_refuses_stale_entries(self) -> None:
        """HANCORE #16741: Undo of add, modify and delete compares under lock and never erases a later edit."""
        rec = Recurrence.repeating("daily", "07:00", tz=BERLIN)
        # Undo of an add: refused if edited afterwards
        added = self.store.create_entry(station=station(), recurrence=rec)
        self.store.update_entry(added.id, label="user edit", duration_min=30)
        before, saves = self.path.read_bytes(), len(self.saved)
        self.assertIsNone(self.store.delete_if_unchanged([added]))
        self.assertEqual((self.path.read_bytes(), len(self.saved)), (before, saves))
        self.assertEqual(self.store.get(added.id).label, "user edit")

        # Undo of a modify: refused if edited or deleted afterwards, or mismatched IDs
        shown = self.store.get(added.id)
        committed = self.store.update_if_unchanged(shown, duration_min=45)
        self.assertIsNotNone(committed)
        self.store.update_entry(added.id, label="later edit")
        before, saves = self.path.read_bytes(), len(self.saved)
        self.assertFalse(self.store.revert_if_unchanged(shown, committed))
        self.assertEqual((self.path.read_bytes(), len(self.saved)), (before, saves))
        self.assertEqual((self.store.get(added.id).label, self.store.get(added.id).duration_min), ("later edit", 45))
        other = self.store.create_entry(station=station("u2", "WDR 5"), recurrence=rec)
        self.assertFalse(self.store.revert_if_unchanged(shown, other))

        # Undo of a delete (single & batch): refused with no partial write if any deleted ID already exists
        tokens = self.store.delete_if_unchanged([self.store.get(added.id), self.store.get(other.id)])
        self.assertEqual(len(tokens), 2)
        # Simulate one of the deleted IDs being re-created/edited meanwhile
        recreated = ScheduleEntry(
            id=added.id, station=station("u3", "SWR 2"), recurrence=rec, label="recreated",
            next_fire_epoch=added.next_fire_epoch,
        )
        doc = self.store.load()
        doc.entries.append(recreated)
        self.path.write_bytes(schedules._encode(doc))
        before, saves = self.path.read_bytes(), len(self.saved)
        self.assertFalse(self.store.restore_many_if_absent(list(reversed(tokens))))
        self.assertEqual((self.path.read_bytes(), len(self.saved)), (before, saves))
        self.assertEqual([e.id for e in self.store.entries()], [added.id])
        self.assertEqual(self.store.get(added.id).label, "recreated")
        # Once absent again, batch restore succeeds cleanly
        self.store.delete_entry(added.id)
        self.assertTrue(self.store.restore_many_if_absent(list(reversed(tokens))))
        self.assertEqual([e.id for e in self.store.entries()], [added.id, other.id])

    def test_restore_of_a_passed_one_shot_keeps_it_off(self) -> None:
        a = self.store.create_entry(station=station(), recurrence=Recurrence.once(self.clock.now + 120, BERLIN))
        token = self.store.delete_entry(a.id)
        self.clock.now += 600
        self.assertTrue(self.store.restore(token))
        back = self.store.get(a.id)
        self.assertFalse(back.enabled)
        self.assertEqual(back.next_fire_epoch, 0)

    def test_update_toggle_pause_and_conflicts(self) -> None:
        rec = Recurrence.repeating("daily", "07:00", tz=BERLIN)
        a = self.store.create_entry(station=station(), recurrence=rec)
        b = self.store.create_entry(station=station("u2", "WDR 5"), recurrence=rec)
        self.assertEqual([e.id for e in self.store.conflicts(a.next_fire_epoch, exclude_id=a.id)], [b.id])
        off = self.store.set_enabled(b.id, False)
        self.assertEqual(off.next_fire_epoch, 0)
        self.assertEqual(self.store.conflicts(a.next_fire_epoch, exclude_id=a.id), [])
        moved = self.store.update_entry(a.id, recurrence=Recurrence.repeating("weekly", "08:15", [6], tz=BERLIN),
                                        label="Weekend", duration_min=45)
        self.assertEqual(moved.next_fire_epoch, utc(2026, 12, 5, 7, 15))
        self.assertEqual(moved.duration_min, 45)
        self.store.set_paused(True)
        self.assertTrue(self.store.is_paused())
        self.assertEqual(self.store.pending(), [])
        self.assertEqual(self.store.earliest_fire(), 0)
        self.store.set_paused(False)
        self.assertEqual(self.store.earliest_fire(), moved.next_fire_epoch)

    def test_resume_after_pause_does_not_fire_late(self) -> None:
        rep = self.store.create_entry(station=station(), recurrence=Recurrence.repeating("daily", "07:00", tz=BERLIN))
        one = self.store.create_entry(station=station("u2", "WDR 5"), recurrence=Recurrence.once(self.clock.now + 600, BERLIN))
        self.store.set_paused(True)
        self.clock.now += 2 * 86400
        self.assertTrue(self.store.claim_due().nothing)
        self.store.set_paused(False)
        back = self.store.get(rep.id)
        self.assertGreater(back.next_fire_epoch, self.clock.now)
        gone = self.store.get(one.id)
        self.assertFalse(gone.enabled)
        self.assertEqual(gone.last_status, "missed")
        self.assertTrue(self.store.claim_due().nothing)

    def test_enabling_a_passed_one_shot_is_refused(self) -> None:
        a = self.store.create_entry(station=station(), recurrence=Recurrence.once(self.clock.now + 120, BERLIN))
        self.store.set_enabled(a.id, False)
        self.clock.now += 600
        with self.assertRaises(ScheduleError):
            self.store.set_enabled(a.id, True)

    def test_programme_lookup(self) -> None:
        start = self.clock.now + 3600
        prog = ProgrammeRef.create(provider="spi", id="crid://x/1", title="Forschung aktuell",
                                   start_at=start, end_at=start + 1500)
        self.assertIsNotNone(prog)
        e = self.store.create_entry(station=station(), recurrence=Recurrence.once(start, BERLIN),
                                    source="programme", programme=prog)
        self.assertEqual(self.store.find_programme_entry("spi", "crid://x/1").id, e.id)
        self.assertEqual(self.raw()["entries"][0]["programme"]["end_at"], schedules.format_utc(start + 1500))
        self.assertIsNone(ProgrammeRef.create(provider="spi", id="x", title="t", start_at=start, end_at=start))

    def test_refresh_repeats_follows_zone_change(self) -> None:
        a = self.store.create_entry(station=station(), recurrence=Recurrence.repeating("daily", "07:00", tz=BERLIN))
        self.assertFalse(self.store.refresh_repeats())
        ny = ScheduleStore(self.path, clock=self.clock, zone=lambda: ZoneInfo("America/New_York"))
        self.assertTrue(ny.refresh_repeats())
        self.assertEqual(ny.get(a.id).next_fire_epoch, utc(2026, 12, 3, 12, 0))


class TestDispatcher(StoreCase):
    def _entry(self, start_offset: int, **kw) -> ScheduleEntry:
        start = self.clock.now + start_offset
        rec = kw.pop("recurrence", None) or Recurrence.once(start, BERLIN)
        e = ScheduleEntry(id=schedules.new_entry_id(), station=kw.pop("station", station()), recurrence=rec,
                          next_fire_epoch=start if rec.kind == "once" else rec.next_after(self.clock.now - 1, BERLIN),
                          created_at=kw.pop("created_at", 1), **kw)
        return e

    def _write(self, *entries: ScheduleEntry, paused: bool = False) -> None:
        self.path.write_bytes(schedules._encode(ScheduleDoc(paused=paused, entries=list(entries))))

    def test_on_time_fire_disables_one_shot(self) -> None:
        e = self._entry(0)
        self._write(e)
        res = self.store.claim_due()
        self.assertEqual(res.fire.id, e.id)
        back = self.store.get(e.id)
        self.assertFalse(back.enabled)
        self.assertEqual(back.next_fire_epoch, 0)
        self.assertEqual(back.last_status, "played")
        self.assertEqual(back.last_fired_at, self.clock.now)
        self.assertTrue(self.store.claim_due().nothing)

    def test_lookahead(self) -> None:
        e = self._entry(25)
        self._write(e)
        self.assertTrue(self.store.claim_due(lookahead=0).nothing)
        self.assertEqual(self.store.claim_due().fire.id, e.id)

    def test_grace_window_and_missed(self) -> None:
        late = self._entry(-590)
        self._write(late)
        self.assertEqual(self.store.claim_due().fire.id, late.id)
        too_late = self._entry(-660)
        self._write(too_late)
        res = self.store.claim_due()
        self.assertIsNone(res.fire)
        self.assertEqual([m.id for m in res.missed], [too_late.id])
        self.assertEqual(self.store.get(too_late.id).last_status, "missed")
        self.assertFalse(self.store.get(too_late.id).enabled)

    def test_programme_still_on_air_fires_late(self) -> None:
        start = self.clock.now - 1800
        prog = ProgrammeRef.create(provider="spi", id="p", title="Long show", start_at=start, end_at=start + 3600)
        e = self._entry(-1800, programme=prog, source="programme")
        self._write(e)
        self.assertEqual(self.store.claim_due().fire.id, e.id)
        nearly_over = ProgrammeRef.create(provider="spi", id="q", title="Ending", start_at=start, end_at=self.clock.now + 30)
        e2 = self._entry(-1800, programme=nearly_over, source="programme")
        self._write(e2)
        self.assertEqual([m.id for m in self.store.claim_due().missed], [e2.id])

    def test_one_minute_start_a_few_seconds_late_still_plays(self) -> None:
        e = self._entry(-5, duration_min=1)
        self._write(e)
        self.assertEqual(self.store.claim_due().fire.id, e.id)
        gone = self._entry(-40, duration_min=1)          # less than half of its minute left
        self._write(gone)
        self.assertEqual([m.id for m in self.store.claim_due().missed], [gone.id])

    def test_skipped_repeat_is_not_pulled_back_by_refresh(self) -> None:
        # a one-shot and a daily repeat at the same minute, dispatched 15 s early by the timer
        self.clock.now = utc(2026, 12, 3, 5, 59, 45)            # Berlin 06:59:45
        start = utc(2026, 12, 3, 6, 0, 0)
        once = ScheduleEntry(id=schedules.new_entry_id(), station=station(), recurrence=Recurrence.once(start, BERLIN),
                             next_fire_epoch=start, created_at=1)
        daily_rec = Recurrence.repeating("daily", "07:00", tz=BERLIN)
        daily = ScheduleEntry(id=schedules.new_entry_id(), station=station("wdr", "WDR 5"), recurrence=daily_rec,
                              next_fire_epoch=start, created_at=2)
        self._write(once, daily)
        res = self.store.claim_due()
        self.assertEqual((res.fire.id, [x.id for x in res.skipped]), (once.id, [daily.id]))
        self.clock.now += 10                                      # the in-app check, still before 07:00
        self.store.refresh_repeats()
        self.assertEqual(self.store.get(daily.id).next_fire_epoch, utc(2026, 12, 4, 6, 0, 0))
        self.clock.now = start
        self.assertTrue(self.store.claim_due(lookahead=0).nothing)

    def test_duration_rules(self) -> None:
        e = self._entry(-1800, duration_min=60)
        self._write(e)
        res = self.store.claim_due()
        self.assertEqual(res.fire.id, e.id)
        self.assertEqual(res.stop_at, self.clock.now - 1800 + 3600)
        short = self._entry(-560, duration_min=10)  # stop would be 40 s from now
        self._write(short)
        self.assertEqual([m.id for m in self.store.claim_due().missed], [short.id])

    def test_same_minute_earliest_created_wins_other_skipped(self) -> None:
        a = self._entry(0, created_at=200, station=station("ua", "A"))
        b = self._entry(10, created_at=100, station=station("ub", "B"))
        self._write(a, b)
        res = self.store.claim_due()
        self.assertEqual(res.fire.id, b.id)
        self.assertEqual([s.id for s in res.skipped], [a.id])
        self.assertEqual(self.store.get(a.id).last_status, "skipped")

    def test_most_recent_start_wins_after_resume(self) -> None:
        old = self._entry(-300, created_at=1, station=station("ua", "A"))
        new = self._entry(-60, created_at=2, station=station("ub", "B"))
        self._write(old, new)
        res = self.store.claim_due()
        self.assertEqual(res.fire.id, new.id)
        self.assertEqual([s.id for s in res.skipped], [old.id])

    def test_repeat_advances_and_paused_does_nothing(self) -> None:
        rec = Recurrence.repeating("daily", "13:00", tz=BERLIN)  # 12:00 UTC == now
        e = self._entry(0, recurrence=rec)
        self.assertEqual(e.next_fire_epoch, self.clock.now)
        self._write(e, paused=True)
        self.assertTrue(self.store.claim_due().nothing)
        self._write(e)
        res = self.store.claim_due()
        self.assertEqual(res.fire.id, e.id)
        back = self.store.get(e.id)
        self.assertTrue(back.enabled)
        self.assertEqual(back.next_fire_epoch, self.clock.now + 86400)

    def test_refire_guard(self) -> None:
        e = self._entry(0, last_fired_at=self.clock.now - 30)
        self._write(e)
        res = self.store.claim_due()
        self.assertIsNone(res.fire)
        self.assertFalse(self.store.get(e.id).enabled)

    def test_lock_timeout(self) -> None:
        self._write(self._entry(0))
        with schedules.file_lock(self.path):
            with mock.patch.object(schedules, "LOCK_TIMEOUT_SEC", 0.1):
                other = ScheduleStore(self.path, clock=self.clock, zone=lambda: BERLIN)
                with self.assertRaises(TimeoutError):
                    with schedules.file_lock(other.path, timeout=0.1):
                        pass
        lock = self.path.with_name("schedules.json.lock")
        self.assertEqual(stat.S_IMODE(os.lstat(lock).st_mode), 0o600)


class TestTimerSync(unittest.TestCase):
    EXEC = "/home/u/.config/omarchy/plugins/ubruckhaus.earth-radio-map/earth-radio-map-toggle"

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.units = Path(self._td.name) / "systemd" / "user"
        self.calls: list[list[str]] = []

    def tearDown(self) -> None:
        self._td.cleanup()

    def runner(self, args: list[str]) -> int:
        self.calls.append(list(args))
        return 0

    def test_arm_unchanged_rearm_remove(self) -> None:
        sync = TimerSync(exec_path=self.EXEC, runner=self.runner, unit_dir=self.units)
        epoch = utc(2026, 12, 3, 6, 0, 0)
        self.assertEqual(sync.sync(epoch), "armed")
        svc = (self.units / schedules.SERVICE_UNIT).read_text()
        tmr = (self.units / schedules.TIMER_UNIT).read_text()
        self.assertIn(f"ExecStart={self.EXEC} --run-scheduled\n", svc)
        self.assertIn(f"ConditionPathExists={self.EXEC}\n", svc)
        self.assertIn("Type=simple\n", svc)
        self.assertIn("Requisite=graphical-session.target\n", svc)
        self.assertIn("After=graphical-session.target\n", svc)
        self.assertIn("OnCalendar=2026-12-03 06:00:00 UTC\n", tmr)
        self.assertIn("AccuracySec=1s\n", tmr)
        self.assertIn("Persistent=true\n", tmr)
        self.assertIn("WantedBy=timers.target\n", tmr)
        self.assertEqual(self.calls, [["daemon-reload"], ["enable", schedules.TIMER_UNIT],
                                      ["restart", schedules.TIMER_UNIT]])
        self.calls.clear()
        self.assertEqual(sync.sync(epoch), "unchanged")
        self.assertEqual(self.calls, [["is-enabled", "--quiet", schedules.TIMER_UNIT],
                                      ["is-active", "--quiet", schedules.TIMER_UNIT]])
        self.assertEqual(sync.sync(epoch + 60), "armed")
        self.assertIn("OnCalendar=2026-12-03 06:01:00 UTC\n", (self.units / schedules.TIMER_UNIT).read_text())
        self.calls.clear()
        self.assertEqual(sync.sync(0), "removed")
        self.assertFalse((self.units / schedules.TIMER_UNIT).exists())
        self.assertFalse((self.units / schedules.SERVICE_UNIT).exists())
        self.assertEqual(self.calls, [["disable", "--now", schedules.TIMER_UNIT], ["daemon-reload"]])
        self.calls.clear()
        self.assertEqual(sync.sync(0), "absent")
        self.assertEqual(self.calls, [])

    def test_units_hold_no_user_data(self) -> None:
        sync = TimerSync(exec_path=self.EXEC, runner=self.runner, unit_dir=self.units)
        sync.sync(utc(2026, 12, 3, 6, 0, 0))
        text = "".join(p.read_text() for p in self.units.iterdir())
        for forbidden in ("Deutschlandfunk", "http", "sched-", "Environment"):
            self.assertNotIn(forbidden, text)

    def test_unsafe_exec_path_disables(self) -> None:
        for bad in ("relative/toggle", "/home/u/my plugins/toggle", "/home/u/$(x)/toggle", "/a/../b",
                    "/home/u/t;rm", "/home/u/t\n[Service]"):
            sync = TimerSync(exec_path=bad, runner=self.runner, unit_dir=self.units)
            self.assertFalse(sync.enabled, bad)
            self.assertEqual(sync.sync(utc(2026, 12, 3, 6, 0, 0)), "disabled")
        self.assertEqual(self.calls, [])
        self.assertFalse(self.units.exists())
        with self.assertRaises(ValueError):
            schedules.service_unit_text("/x y")

    def test_symlinked_unit_is_refused_and_left_untouched(self) -> None:
        self.units.mkdir(parents=True)
        victim = Path(self._td.name) / "victim"
        victim.write_text("keep", encoding="utf-8")
        tmr_path = self.units / schedules.TIMER_UNIT
        tmr_path.symlink_to(victim)
        sync = TimerSync(exec_path=self.EXEC, runner=self.runner, unit_dir=self.units)
        self.assertEqual(sync.sync(utc(2026, 12, 3, 6, 0, 0)), "conflict")
        self.assertEqual(sync.sync(0), "conflict")
        self.assertEqual(victim.read_text(), "keep")
        self.assertTrue(tmr_path.is_symlink())
        self.assertFalse((self.units / schedules.SERVICE_UNIT).exists())
        self.assertEqual(self.calls, [])

    def test_foreign_local_units_never_overwritten_or_removed(self) -> None:
        self.units.mkdir(parents=True)
        sync = TimerSync(exec_path=self.EXEC, runner=self.runner, unit_dir=self.units)
        svc_path = self.units / schedules.SERVICE_UNIT
        tmr_path = self.units / schedules.TIMER_UNIT
        epoch = utc(2026, 12, 3, 6, 0, 0)

        # Foreign service unit without plugin marker
        svc_path.write_text("[Unit]\nDescription=My local unit\n", encoding="utf-8")
        self.assertEqual(sync.sync(epoch), "conflict")
        self.assertEqual(sync.sync(0), "conflict")
        self.assertEqual(svc_path.read_text(), "[Unit]\nDescription=My local unit\n")
        self.assertFalse(tmr_path.exists())
        self.assertEqual(self.calls, [])

        # Marker line alone without expected unit signature is still treated as foreign
        svc_path.write_text(schedules.SERVICE_UNIT_MARKER + "[Unit]\nDescription=Custom\n", encoding="utf-8")
        self.assertEqual(sync.sync(epoch), "conflict")
        self.assertEqual(sync.sync(0), "conflict")
        self.assertEqual(self.calls, [])

        # Owned service + foreign timer: neither is touched
        svc_path.write_text(schedules.service_unit_text(self.EXEC), encoding="utf-8")
        tmr_path.write_text("[Unit]\nDescription=User timer\n", encoding="utf-8")
        self.assertEqual(sync.sync(epoch), "conflict")
        self.assertEqual(sync.sync(0), "conflict")
        self.assertEqual(tmr_path.read_text(), "[Unit]\nDescription=User timer\n")
        self.assertTrue(svc_path.exists())
        self.assertEqual(self.calls, [])

        # Directory at timer path is refused safely
        tmr_path.unlink()
        tmr_path.mkdir()
        self.assertEqual(sync.sync(epoch), "conflict")
        self.assertEqual(sync.sync(0), "conflict")
        self.assertTrue(tmr_path.is_dir())
        self.assertEqual(self.calls, [])
        tmr_path.rmdir()

        # Legacy 0.7.0-0.7.4 timer header + Unit= signature IS recognized as owned
        legacy_tmr = (
            schedules._LEGACY_TIMER_MARKER
            + f"[Unit]\nDescription=Earth Radio Map next scheduled start\n\n[Timer]\n"
            f"OnCalendar=2026-12-03 05:00:00 UTC\nUnit={schedules.SERVICE_UNIT}\n"
        )
        tmr_path.write_text(legacy_tmr, encoding="utf-8")
        self.assertEqual(sync.sync(epoch), "armed")
        self.assertIn(schedules.TIMER_UNIT_MARKER, tmr_path.read_text())
        self.calls.clear()
        self.assertEqual(sync.sync(0), "removed")
        self.assertFalse(tmr_path.exists())
        self.assertFalse(svc_path.exists())

    def test_dev_checkout_gets_no_exec_path(self) -> None:
        with tempfile.TemporaryDirectory() as cfg:
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": cfg}):
                self.assertIsNone(schedules.installed_exec_path())

    def test_installed_plugin_path_is_recognised(self) -> None:
        with tempfile.TemporaryDirectory() as cfg:
            plugin = Path(cfg) / "omarchy" / "plugins" / "ubruckhaus.earth-radio-map"
            (plugin / "radio").mkdir(parents=True)
            toggle = plugin / "earth-radio-map-toggle"
            toggle.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(toggle, 0o755)
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": cfg}), \
                    mock.patch.object(schedules, "plugin_root", return_value=plugin):
                got = schedules.installed_exec_path()
            if schedules.is_safe_exec_path(str(toggle.resolve())):
                self.assertEqual(got, str(toggle.resolve()))


class TestNotifyAndText(unittest.TestCase):
    def tearDown(self) -> None:
        set_language("en")

    def test_notify_argv_is_plain_and_option_safe(self) -> None:
        got: list[list[str]] = []
        notify.send("--help <b>&", "-x\x1b[31m <i>Station</i>", runner=got.append)
        argv = got[0]
        self.assertEqual(argv[0], "notify-send")
        self.assertIn("--", argv)
        sep = argv.index("--")
        self.assertEqual(argv[sep + 1], "--help &lt;b&gt;&amp;")
        self.assertEqual(argv[sep + 2], "-x [31m &lt;i&gt;Station&lt;/i&gt;")

    def test_relative_and_dates(self) -> None:
        set_language("en")
        self.assertEqual(schedule_text.format_relative(0), "now")
        self.assertEqual(schedule_text.format_relative(30), "in less than a minute")
        self.assertEqual(schedule_text.format_relative(25 * 60), "in 25 min")
        self.assertEqual(schedule_text.format_relative(2 * 3600 + 600), "in 2 h 10 min")
        self.assertEqual(schedule_text.format_relative(3 * 3600), "in 3 h")
        self.assertEqual(schedule_text.format_relative(3 * 86400 + 3600), "in 3 d 1 h")
        epoch = utc(2026, 12, 3, 6, 0)
        self.assertEqual(schedule_text.format_when(epoch, BERLIN), "Thu 3 Dec, 07:00")
        self.assertEqual(schedule_text.format_short_when(epoch, BERLIN), "Thu 07:00")
        set_language("de")
        self.assertEqual(schedule_text.format_when(epoch, BERLIN), "Do 3. Dez, 07:00")
        rec = Recurrence.repeating("weekly", "07:00", [1, 3], tz=BERLIN)
        self.assertEqual(schedule_text.repeat_label(rec), "Mo, Mi")

    def test_day_groups(self) -> None:
        now = utc(2026, 12, 2, 12, 0)
        self.assertEqual(schedule_text.day_group(utc(2026, 12, 2, 20, 0), now, BERLIN), "today")
        self.assertEqual(schedule_text.day_group(utc(2026, 12, 3, 6, 0), now, BERLIN), "tomorrow")
        self.assertEqual(schedule_text.day_group(utc(2026, 12, 9, 6, 0), now, BERLIN), "later")


if __name__ == "__main__":
    unittest.main()
