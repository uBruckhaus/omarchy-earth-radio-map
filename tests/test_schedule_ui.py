"""Unified station menu, schedule editor form logic and the app's --run-scheduled dispatcher (fakes only:
no window, no audio, no real systemctl, no notifications)."""

from __future__ import annotations

import datetime as dt
import os
import sys
import inspect
import tempfile
from types import SimpleNamespace
import time
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio import schedules  # noqa: E402
from radio.i18n import set_language  # noqa: E402
from radio.mpv_player import PlaybackSnapshot  # noqa: E402
from radio.schedules import ProgrammeRef, Recurrence, ScheduleDoc, ScheduleEntry, ScheduleStore, TimerSync  # noqa: E402
from radio.station import RadioStation  # noqa: E402

try:
    import gi

    gi.require_version("Gtk", "4.0")
    from ui import app as appmod
    from ui.schedule_editor import ScheduleDraft
    from ui.schedule_page import group_entries
    from ui.station_menu import StationMenuActions, menu_items
except (ImportError, ValueError):  # pragma: no cover - GTK 4 missing
    appmod = None

BERLIN = ZoneInfo("Europe/Berlin")


def station(uuid: str = "dlf", name: str = "Deutschlandfunk", home: str = "https://www.deutschlandfunk.de/",
            geo: bool = True) -> RadioStation:
    raw = {"stationuuid": uuid, "name": name, "url": f"https://stream.example.org/{uuid}.mp3", "homepage": home}
    if geo:
        raw.update({"geo_lat": 50.9, "geo_long": 6.9})
    st = RadioStation.from_api_dict(raw)
    assert st is not None
    return st


@unittest.skipIf(appmod is None, "GTK 4 not available")
class TestStationMenu(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")
        noop = lambda *_a: None  # noqa: E731
        self.favs = {"fav": 0, "fav2": 1}
        self.actions = StationMenuActions(
            play=noop, focus=noop, show_programme=noop, schedule_start=noop, open_website=noop,
            copy_stream_url=noop, toggle_favorite=noop,
            is_favorite=lambda uuid: uuid in self.favs,
            favorite_position=lambda uuid: (self.favs[uuid], len(self.favs)) if uuid in self.favs else None,
            move_favorite=noop, rename_favorite=noop, set_favorite_group=noop, remove_favorite=noop,
        )

    def test_non_favorite_order(self) -> None:
        items = menu_items(station("x"), self.actions)
        self.assertEqual([i.key for i in items],
                         ["play", "programme", "schedule", "sep1", "focus", "website", "copy", "favorite"])
        self.assertEqual(items[1].label, "Programme…")
        self.assertEqual(items[7].label, "Add to favorites")

    def test_favorite_entries_in_any_list(self) -> None:
        items = menu_items(station("fav"), self.actions)
        keys = [i.key for i in items]
        self.assertEqual(keys, ["play", "programme", "schedule", "sep1", "focus", "website", "copy", "sep2",
                                "move_up", "move_down", "rename", "group", "unfavorite"])
        by = {i.key: i for i in items}
        self.assertFalse(by["move_up"].enabled)
        self.assertTrue(by["move_down"].enabled)
        self.assertTrue(by["unfavorite"].destructive)
        self.assertEqual(by["unfavorite"].label, "Remove from favorites")
        last = menu_items(station("fav2"), self.actions)
        by = {i.key: i for i in last}
        self.assertTrue(by["move_up"].enabled)
        self.assertFalse(by["move_down"].enabled)

    def test_unsafe_homepage_and_no_geo(self) -> None:
        items = menu_items(station("x", home="javascript:alert(1)", geo=False), self.actions)
        keys = [i.key for i in items]
        self.assertNotIn("website", keys)
        self.assertFalse(next(i for i in items if i.key == "focus").enabled)


class _Clock:
    def __init__(self, now: int) -> None:
        self.now = now

    def __call__(self) -> float:
        return float(self.now)


@unittest.skipIf(appmod is None, "GTK 4 not available")
class TestScheduleDraft(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")
        self._td = tempfile.TemporaryDirectory()
        self.clock = _Clock(int(dt.datetime(2026, 12, 2, 12, 0, tzinfo=dt.timezone.utc).timestamp()))
        self.store = ScheduleStore(Path(self._td.name) / "schedules.json", clock=self.clock, zone=lambda: BERLIN)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_defaults_and_validation(self) -> None:
        d = ScheduleDraft(store=self.store, tz=BERLIN, station=None)
        self.assertEqual((d.kind, d.hour, d.minute), ("once", 14, 0))   # 13:00 Berlin now -> next full hour
        self.assertEqual(d.validate(), (0, "Choose a station."))
        d.station = station()
        epoch, err = d.validate()
        self.assertEqual(err, "")
        self.assertEqual(d.summary(), "Starts Wed 2 Dec, 14:00 — in 1 h")
        d.hour = 9
        self.assertEqual(d.validate(), (0, "Pick a time in the future."))
        d.kind = "weekly"
        self.assertEqual(d.validate(), (0, "Choose at least one day."))
        d.days = {4}
        self.assertTrue(d.summary().startswith("Starts Thu 3 Dec, 09:00"))

    def test_save_new_and_edit_keeps_programme_only_when_time_unchanged(self) -> None:
        start = self.clock.now + 7200
        prog = ProgrammeRef.create(provider="spi", id="p1", title="Show", start_at=start, end_at=start + 1800)
        entry = self.store.create_entry(station=station(), recurrence=Recurrence.once(start, BERLIN),
                                        source="programme", programme=prog)
        d = ScheduleDraft(store=self.store, tz=BERLIN, station=None, entry=entry)
        d.label = "Renamed"
        saved = d.save()
        self.assertIsNotNone(saved.programme)
        self.assertEqual(saved.label, "Renamed")
        d2 = ScheduleDraft(store=self.store, tz=BERLIN, station=None, entry=saved)
        d2.hour += 1
        moved = d2.save()
        self.assertIsNone(moved.programme)
        self.assertEqual(moved.next_fire_epoch, start + 3600)
        d3 = ScheduleDraft(store=self.store, tz=BERLIN, station=station("wdr", "WDR 5"))
        d3.hour, d3.minute = moved.recurrence.local_time.split(":")[0], 0
        d3.hour = int(d3.hour)
        self.assertEqual([e.id for e in d3.conflicts()], [moved.id])
        created = d3.save()
        self.assertEqual(created.source, "manual")
        self.assertEqual(len(self.store.entries()), 2)

    def test_grouping(self) -> None:
        now = self.clock.now
        rec = Recurrence.repeating("daily", "07:00", tz=BERLIN)
        a = ScheduleEntry(id="sched-000000000001", station=station(), recurrence=rec, next_fire_epoch=now + 3600)
        b = ScheduleEntry(id="sched-000000000002", station=station(), recurrence=rec, next_fire_epoch=now + 86400)
        c = ScheduleEntry(id="sched-000000000003", station=station(), recurrence=rec, next_fire_epoch=now + 9 * 86400)
        off = ScheduleEntry(id="sched-000000000004", station=station(), recurrence=rec, enabled=False)
        g = group_entries([c, off, b, a], now, False, BERLIN)
        self.assertEqual([[e.id for e in g[k]] for k in ("today", "tomorrow", "later", "off")],
                         [[a.id], [b.id], [c.id], [off.id]])


class FakeApp:
    """Just enough of EarthRadioApp for its scheduled-start methods."""

    def __init__(self, store: ScheduleStore, sync: TimerSync) -> None:
        self.schedule_store = store
        self._timer_sync = sync
        self.calls: list[tuple] = []
        self._last_snapshot = PlaybackSnapshot()
        self._sched_watch = None
        self._sched_autostop = False
        self._sched_cold = False
        self._window_ever_shown = False
        self._window_visible = False
        self._sched_quit_id = 0
        self._timer_sync_id = 0
        self._timer_retry_id = 0
        self._timer_last_result = None
        self._timer_sync_busy = False
        self._timer_sync_again = False

    def _set_timer_result(self, result):
        self._timer_last_result = result

    def _play_station(self, st, *, scheduled=False):
        self.calls.append(("play", st.uuid, scheduled))

    def _notify_or_toast(self, msg, *, wait=False):
        self.calls.append(("notify", msg))
        if wait:
            self.calls.append(("notify_wait", msg))

    def _quit_completely(self):
        self.calls.append(("quit",))

    def _show_window(self):
        self.calls.append(("show",))

    def _set_schedule_open(self, opened):
        self.calls.append(("schedule_page", opened))

    def _cancel_sleep_timer(self, *, restore_volume):
        self.calls.append(("cancel_sleep", restore_volume))

    def _on_sleep_tick(self):
        return True

    _now_bar = None


if appmod is not None:
    for _name in ("_run_scheduled", "_fire_scheduled", "_arm_scheduled_stop", "_cancel_scheduled_play",
                  "_watch_scheduled_snapshot", "_retry_scheduled", "_scheduled_failed", "_handle_args",
                  "_sync_timer_now", "_quit_when_idle", "_cancel_quit_when_idle", "_flush_timer_sync"):
        setattr(FakeApp, _name, getattr(appmod.EarthRadioApp, _name))


@unittest.skipIf(appmod is None, "GTK 4 not available")
class TestAppDispatcher(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        self.path = root / "schedules.json"
        self.units = root / "systemd" / "user"
        self.runner_calls: list[list[str]] = []
        self.store = ScheduleStore(self.path, zone=lambda: BERLIN)
        sync = TimerSync(exec_path="/home/u/.config/omarchy/plugins/ubruckhaus.earth-radio-map/earth-radio-map-toggle",
                         runner=lambda a: self.runner_calls.append(a) or 0, unit_dir=self.units)
        self.app = FakeApp(self.store, sync)
        self.timeouts: list[tuple] = []
        patches = [
            mock.patch.object(appmod.GLib, "idle_add", side_effect=lambda fn, *a: fn(*a)),
            mock.patch.object(appmod.GLib, "timeout_add", side_effect=lambda ms, fn, *a: self.timeouts.append((ms, fn, a)) or 7),
            mock.patch.object(appmod.GLib, "timeout_add_seconds",
                              side_effect=lambda s, fn, *a: self.timeouts.append((s, fn, a)) or 9),
            mock.patch.object(appmod.GLib, "source_remove", side_effect=lambda _sid: True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _due(self, offset: int = 0, **kw) -> ScheduleEntry:
        now = int(time.time())
        rec = Recurrence.once(now + offset, BERLIN)
        e = ScheduleEntry(id=schedules.new_entry_id(), station=kw.pop("station", station()), recurrence=rec,
                          next_fire_epoch=now + offset, created_at=1, **kw)
        doc = self.store.load()
        doc.entries.append(e)
        self.path.write_bytes(schedules._encode(doc))
        return e

    def test_run_scheduled_is_silent_and_never_shows_the_window(self) -> None:
        self._due(0)
        self.assertTrue(self.app._handle_args(["--run-scheduled"], from_startup=False))
        self.assertIn(("play", "dlf", True), self.app.calls)
        self.assertNotIn(("show",), self.app.calls)
        self.assertEqual(self.app._sched_watch["station"].uuid, "dlf")

    def test_page_schedule(self) -> None:
        self.assertFalse(self.app._handle_args(["--page", "schedule"], from_startup=False))
        self.assertEqual(self.app.calls, [("show",), ("schedule_page", True)])

    def test_cold_start_nothing_due_quits_at_once_and_removes_units(self) -> None:
        self.units.mkdir(parents=True)
        (self.units / schedules.TIMER_UNIT).write_text(
            schedules.timer_unit_text(int(time.time()) + 600), encoding="utf-8"
        )
        self.app._run_scheduled(cold=True)
        self.assertIn(("quit",), self.app.calls)
        self.assertFalse((self.units / schedules.TIMER_UNIT).exists())
        self.assertIn(["disable", "--now", schedules.TIMER_UNIT], self.runner_calls)

    def test_cold_start_foreign_unit_is_never_removed(self) -> None:
        self.units.mkdir(parents=True)
        (self.units / schedules.TIMER_UNIT).write_text("old user timer", encoding="utf-8")
        self.app._run_scheduled(cold=True)
        self.assertIn(("quit",), self.app.calls)
        self.assertEqual((self.units / schedules.TIMER_UNIT).read_text(encoding="utf-8"), "old user timer")
        self.assertEqual(self.runner_calls, [])

    def test_cold_fire_arms_stop_and_rearms_timer(self) -> None:
        e = self._due(-60, duration_min=30)
        later = self._due(3 * 3600, station=station("wdr", "WDR 5"))
        self.app._run_scheduled(cold=True)
        self.assertIn(("play", "dlf", True), self.app.calls)
        self.assertIn(("notify", "Scheduled start: Deutschlandfunk"), self.app.calls)
        self.assertNotIn(("quit",), self.app.calls)
        self.assertTrue(self.app._sched_autostop)
        secs = [t[0] for t in self.timeouts if t[0] == 1]
        self.assertTrue(secs)
        timer = (self.units / schedules.TIMER_UNIT).read_text(encoding="utf-8")
        self.assertIn(f"OnCalendar={schedules.on_calendar(later.next_fire_epoch)}", timer)
        self.assertFalse(self.store.get(e.id).enabled)

    def test_same_station_already_playing_does_nothing(self) -> None:
        self._due(0)
        self.app._last_snapshot = PlaybackSnapshot(status="playing", station=station())
        self.app._run_scheduled(cold=False, lookahead=0)
        self.assertFalse([c for c in self.app.calls if c[0] == "play"])

    def test_missed_notification_once_per_run(self) -> None:
        a = self._due(-3600)
        self._due(-3000, station=station("wdr", "WDR 5"))
        self.app._run_scheduled(cold=False)
        notes = [c for c in self.app.calls if c[0] == "notify"]
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0][1].startswith("Missed scheduled start: Deutschlandfunk at "))
        self.assertTrue(notes[0][1].endswith("(+1)"))
        self.assertEqual(self.store.get(a.id).last_status, "missed")

    def test_retries_then_error_and_quit_when_cold_and_hidden(self) -> None:
        e = self._due(0)
        self.app._sched_cold = True
        self.app._run_scheduled(cold=False, lookahead=0)
        err = PlaybackSnapshot(status="error", station=station())
        for attempt in range(appmod.SCHEDULED_RETRIES):
            self.timeouts.clear()
            self.app._watch_scheduled_snapshot(err)
            self.assertEqual(self.app._sched_watch["attempts"], attempt + 1)
            seconds, fn, args = self.timeouts[0]
            self.assertEqual(seconds, appmod.SCHEDULED_RETRY_SEC)
            fn(*args)
        plays = [c for c in self.app.calls if c[0] == "play"]
        self.assertEqual(len(plays), 1 + appmod.SCHEDULED_RETRIES)
        self.timeouts.clear()
        self.app._watch_scheduled_snapshot(err)
        self.assertIsNone(self.app._sched_watch)
        self.assertEqual(self.store.get(e.id).last_status, "error")
        self.assertIn(("notify", "Scheduled start failed: Deutschlandfunk"), self.app.calls)
        quit_cb = [t for t in self.timeouts if t[0] == 1500]
        self.assertTrue(quit_cb)

    def test_playing_ends_the_watch_and_user_action_cancels_auto_stop(self) -> None:
        self._due(-60, duration_min=30)
        self.app._run_scheduled(cold=False)
        self.app._watch_scheduled_snapshot(PlaybackSnapshot(status="playing", station=station()))
        self.assertIsNone(self.app._sched_watch)
        self.assertTrue(self.app._sched_autostop)
        self.app._cancel_scheduled_play()
        self.assertFalse(self.app._sched_autostop)
        self.assertIn(("cancel_sleep", True), self.app.calls)


    # agy round 1

    def test_delayed_quit_does_not_kill_a_back_to_back_start(self) -> None:
        self.app._sched_cold = True
        self.app._quit_when_idle(500)
        quit_cb = [t for t in self.timeouts if t[0] == 500][-1]
        self._due(0, station=station("wdr", "WDR 5"))
        self.app._run_scheduled(cold=False, lookahead=0)       # the next start fires within those 500 ms
        self.assertIn(("play", "wdr", True), self.app.calls)
        quit_cb[1](*quit_cb[2])
        self.assertNotIn(("quit",), self.app.calls)
        self.app._sched_watch = None
        self.app._quit_when_idle(500)
        self.app._window_ever_shown = True                      # opened from the bar meanwhile
        cb = [t for t in self.timeouts if t[0] == 500][-1]
        cb[1](*cb[2])
        self.assertNotIn(("quit",), self.app.calls)
        self.app._window_ever_shown = False
        self.app._quit_when_idle(500)
        cb = [t for t in self.timeouts if t[0] == 500][-1]
        cb[1](*cb[2])
        self.assertIn(("quit",), self.app.calls)

    def test_quit_flushes_a_pending_timer_sync(self) -> None:
        self._due(3600)
        self.app._timer_sync_id = 5                              # debounced sync not run yet
        self.app._flush_timer_sync()
        self.assertTrue((self.units / schedules.TIMER_UNIT).exists())
        self.assertEqual(self.app._timer_sync_id, 0)
        src = inspect.getsource(appmod.EarthRadioApp._quit_completely)
        self.assertLess(src.index("_flush_timer_sync()"), src.index("_stop_schedule_watch()"))

    def test_same_station_playing_still_takes_the_new_stop_time(self) -> None:
        self._due(0, duration_min=30)
        self.app._last_snapshot = PlaybackSnapshot(status="playing", station=station())
        self.app._run_scheduled(cold=False, lookahead=0)
        self.assertFalse([c for c in self.app.calls if c[0] == "play"])
        self.assertTrue(self.app._sched_autostop)
        self.assertTrue([t for t in self.timeouts if t[0] == 1])
        self._due(0, station=station())                          # an open-ended start ends the earlier stop
        self.app._run_scheduled(cold=False, lookahead=0)
        self.assertFalse(self.app._sched_autostop)
        self.assertIn(("cancel_sleep", True), self.app.calls)

    def test_cold_missed_only_waits_for_the_notification(self) -> None:
        self._due(-3600)
        self.app._run_scheduled(cold=True)
        self.assertTrue([c for c in self.app.calls if c[0] == "notify_wait"])
        self.assertIn(("quit",), self.app.calls)

    def test_cancel_while_the_programme_worker_runs_stays_cancelling(self) -> None:
        import threading as _th
        states = []
        fake = SimpleNamespace(
            _programme_cancel=_th.Event(), _ask_ai_gen=0, _ask_cancelling=False,
            _ask_runner=SimpleNamespace(busy=False, cancel=lambda: None),
            _ask_worker_thread=SimpleNamespace(is_alive=lambda: True),
            _ask_ai_view=SimpleNamespace(set_running=lambda r, cancelling=False: states.append((r, cancelling))))
        appmod.EarthRadioApp._on_ask_ai_cancel(fake)
        self.assertTrue(fake._programme_cancel.is_set())
        self.assertTrue(fake._ask_cancelling)
        self.assertEqual(states, [(True, True)])
        self.assertIn("_programme_cancel", inspect.getsource(appmod.EarthRadioApp._shutdown_ask_ai))


if __name__ == "__main__":
    unittest.main()
