"""Programme dialog decisions (ProgrammeModel, no window) with the shared fixtures and fakes."""

from __future__ import annotations

import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from radio.i18n import set_language  # noqa: E402
from radio.programme import ProgrammeService, load_registry  # noqa: E402
from radio.schedules import ScheduleError, ScheduleStore  # noqa: E402
from radio.station import RadioStation  # noqa: E402
from radio.stores import DEFAULT_SETTINGS, SettingsStore  # noqa: E402

try:
    import gi

    gi.require_version("Gtk", "4.0")
    from ui.programme_dialog import STOP_AT_END_KEY, ProgrammeModel, day_label, source_line
except (ImportError, ValueError):  # pragma: no cover - GTK 4 missing
    ProgrammeModel = None

from tests.test_programme import FakeFetch, epoch, fixture  # noqa: E402

BERLIN = ZoneInfo("Europe/Berlin")


def wdr5() -> RadioStation:
    st = RadioStation.from_api_dict({"stationuuid": "uuid-wdr5", "name": "WDR 5", "countrycode": "DE",
                                     "url": "https://wdr-wdr5-live.icecastssl.wdr.de/wdr/wdr5/live/mp3/128/stream.mp3"})
    assert st is not None
    return st


@unittest.skipIf(ProgrammeModel is None, "GTK 4 not available")
class ProgrammeModelTest(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = [epoch("2026-12-02T14:30:00Z")]                  # 15:30 Berlin, Quarks is on air
        clock = lambda: self.now[0]  # noqa: E731
        fetch = FakeFetch({"20261202_PI.xml": fixture("spi_PI_ard_wdr5_20261202.xml")})
        self.service = ProgrammeService(load_registry(), Path(self.tmp.name) / "c.json", fetch, clock=clock,
                                        zone=lambda: BERLIN)
        self.store = ScheduleStore(Path(self.tmp.name) / "schedules.json", clock=clock, zone=lambda: BERLIN)
        self.model = ProgrammeModel(station=wdr5(), service=self.service, store=self.store, tz=BERLIN, clock=clock)

    def test_days_split_progress(self):
        guide = self.model.load(dt.date(2026, 12, 2))
        self.assertEqual(guide.state, "ok")
        days = self.model.days(guide)
        self.assertEqual((len(days), days[0], days[-1]), (7, dt.date(2026, 12, 2), dt.date(2026, 12, 8)))
        earlier, on_air, upcoming = self.model.split(guide.items)
        self.assertIn("Quarks", on_air.title)
        self.assertEqual(len(earlier), 2)
        self.assertTrue(all(i.start_utc > self.now[0] for i in upcoming))
        self.assertAlmostEqual(self.model.progress(on_air), 25 / 115, places=3)
        self.assertEqual(source_line(guide.source_label), "Programme data: ARD (WDR)")

    def test_toggle_creates_and_removes_a_programme_start(self):
        guide = self.model.load(dt.date(2026, 12, 2))
        _e, on_air, upcoming = self.model.split(guide.items)
        item = upcoming[0]
        self.assertTrue(self.model.can_schedule(item))
        self.assertFalse(self.model.can_schedule(on_air))
        entry = self.model.schedule(item, stop_at_end=False)
        self.assertEqual((entry.source, entry.duration_min, entry.label), ("programme", 0, item.title))
        self.assertEqual(entry.recurrence.start_at, item.start_utc)
        self.assertEqual((entry.programme.provider, entry.programme.id), ("ard_spi", item.id))
        self.assertEqual(self.model.scheduled(item).id, entry.id)             # the toggle shows active
        self.assertTrue(self.model.unschedule(item))
        self.assertIsNone(self.model.scheduled(item))
        entry = self.model.schedule(item, stop_at_end=True)
        self.assertEqual(entry.duration_min, item.duration_min)
        with self.assertRaises(ScheduleError) as ctx:
            self.model.schedule(on_air, stop_at_end=False)
        self.assertEqual(ctx.exception.code, "past")

    def test_no_guide_station(self):
        other = RadioStation.from_api_dict({"stationuuid": "x", "name": "Indie FM", "url": "https://x.example/s.mp3"})
        model = ProgrammeModel(station=other, service=self.service, store=self.store, tz=BERLIN)
        self.assertFalse(model.has_source)

    def test_labels_and_setting(self):
        today = dt.date(2026, 12, 2)
        self.assertEqual(day_label(today, today), "Today")
        self.assertEqual(day_label(dt.date(2026, 12, 3), today), "Tomorrow")
        self.assertEqual(day_label(dt.date(2026, 12, 4), today), "Fri 4 Dec")
        self.assertIs(DEFAULT_SETTINGS[STOP_AT_END_KEY], False)
        store = SettingsStore(Path(self.tmp.name) / "settings.json")
        self.assertIs(store.get(STOP_AT_END_KEY), False)
        store.set(STOP_AT_END_KEY, True)
        self.assertIs(SettingsStore(Path(self.tmp.name) / "settings.json").get(STOP_AT_END_KEY), True)


if __name__ == "__main__":
    unittest.main()
