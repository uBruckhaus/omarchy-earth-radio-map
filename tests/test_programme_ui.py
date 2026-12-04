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
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio.i18n import set_language  # noqa: E402
from radio.programme import REGISTRY_PATH, ProgrammeService, load_registry  # noqa: E402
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
        self.service = ProgrammeService(load_registry(REGISTRY_PATH), Path(self.tmp.name) / "c.json", fetch, clock=clock,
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

    def test_toggle_state_ignores_the_same_programme_on_another_station(self):
        """Simulcasts can share (provider, id): only this station's start, an enabled one first, counts."""
        from radio.schedules import ProgrammeRef, Recurrence
        guide = self.model.load(dt.date(2026, 12, 2))
        item = self.model.split(guide.items)[2][0]
        ref = ProgrammeRef.create(provider=item.provider, id=item.id, title=item.title, start_at=item.start_utc,
                                  end_at=item.end_utc)
        other = RadioStation.from_api_dict({"stationuuid": "uuid-sim", "name": "WDR 5 Simulcast", "countrycode": "DE",
                                            "url": "https://sim.example.net/wdr5.mp3"})
        self.store.create_entry(station=other, recurrence=Recurrence.once(item.start_utc, BERLIN), label=item.title,
                                source="programme", programme=ref)
        self.assertIsNone(self.model.scheduled(item))
        off = self.model.schedule(item, stop_at_end=False)
        self.store.set_enabled(off.id, False)
        on = self.store.create_entry(station=wdr5(), recurrence=Recurrence.once(item.start_utc, BERLIN),
                                     label=item.title, source="ai", programme=ref)
        self.assertEqual(self.model.scheduled(item).id, on.id)

    def test_switched_off_start_shows_off_and_is_switched_on_again(self):
        guide = self.model.load(dt.date(2026, 12, 2))
        item = self.model.split(guide.items)[2][0]
        entry = self.model.schedule(item, stop_at_end=False)
        self.store.set_enabled(entry.id, False)
        self.assertIsNone(self.model.scheduled(item))                          # toggle shows off
        again = self.model.schedule(item, stop_at_end=False)
        self.assertEqual((again.id, again.enabled, len(self.store.entries())), (entry.id, True, 1))

    def test_run_guarded_passes_keywords_and_turns_errors_into_toasts(self):
        from ui.programme_dialog import run_guarded
        toasts = []
        toast = lambda msg, *a: toasts.append(msg)  # noqa: E731
        self.assertEqual(run_guarded(toast, lambda a, *, stop_at_end: (a, stop_at_end), 1, stop_at_end=True),
                         (1, True))
        def boom(**_kw):
            raise ScheduleError("past", "start time is in the past")
        self.assertIsNone(run_guarded(toast, boom, stop_at_end=False))
        def full(**_kw):
            raise OSError("disk full")
        self.assertIsNone(run_guarded(toast, full))
        self.assertEqual(len(toasts), 2)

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



class _Widget:
    """Stand-in for a GTK widget (no display needed)."""

    def __init__(self, visible=True, active=False):
        self.visible, self.active, self.text, self.sensitive, self.label = visible, active, "", True, ""

    def set_visible(self, v):
        self.visible = v

    def get_visible(self):
        return self.visible

    def set_text(self, t):
        self.text = t

    def set_sensitive(self, v):
        self.sensitive = v

    def set_label(self, t):
        self.label = t

    def set_active(self, v):
        self.active = v

    def get_active(self):
        return self.active

    def set_visible_child_name(self, name):
        self.child = name


@unittest.skipIf(ProgrammeModel is None, "GTK 4 not available")
class AgyRound1UiTest(unittest.TestCase):
    """agy round 1 Lows: guarded spin fields, unschedule errors, no source line without a guide, Undo/Edit."""

    def test_schedule_editor_spin_fields_are_guarded(self):
        import inspect
        from ui.schedule_editor import ScheduleEditor
        self.assertIn("guard_text_field(spin", inspect.getsource(ScheduleEditor._spin))

    def test_unschedule_error_reverts_the_toggle(self):
        from types import SimpleNamespace
        from ui.programme_dialog import ProgrammeDialog
        msgs, reverted = [], []

        def fail(_it):
            raise TimeoutError("lock")

        fake = SimpleNamespace(_msg=_Widget(), _model=SimpleNamespace(unschedule=fail),
                               _revert=lambda tog, active: reverted.append(active), _show_msg=msgs.append)
        ProgrammeDialog._on_clock_toggled(fake, _Widget(active=False), object())
        self.assertEqual(reverted, [True])
        self.assertEqual(msgs, ["The schedule could not be saved."])

    def test_no_guide_hides_the_source_line(self):
        from types import SimpleNamespace
        from radio.programme import DayGuide
        from ui.programme_dialog import ProgrammeDialog
        today = dt.date(2026, 12, 2)
        fake = SimpleNamespace(_closed=False, _gen=1, _refresh_btn=_Widget(), _guide=None, _day=today,
                               _model=SimpleNamespace(days=lambda g: [], today=lambda: today,
                                                      source=SimpleNamespace(source_label="AzuraCast (x)")),
                               _rebuild_days=lambda: None, _stack=_Widget(), _day_row=_Widget(),
                               _stop_check=_Widget(), _source_lbl=_Widget(visible=True), _render=lambda: None,
                               _ensure_tick=lambda: None)
        ProgrammeDialog._loaded(fake, 1, DayGuide("none", [], "AzuraCast (x)", 1, ""), None)
        self.assertEqual(fake._stack.child, "none")
        self.assertFalse(fake._source_lbl.visible)

    def test_undo_of_a_new_start_disables_edit(self):
        from types import SimpleNamespace
        from ui.programme_answer import _undo_clicked
        undo, edit = _Widget(), _Widget()
        _undo_clicked(undo, object(), SimpleNamespace(undo_answer=lambda a: True), disable=[edit])
        self.assertFalse(undo.sensitive)
        self.assertFalse(edit.sensitive)
        self.assertIn("disable=[edit] if kind == \"scheduled\"",
                      (ROOT / "ui" / "programme_answer.py").read_text(encoding="utf-8"))

    def test_bar_widget_epoch_is_not_a_32_bit_int(self):
        qml = (ROOT / "BarWidget.qml").read_text(encoding="utf-8")
        self.assertIn("property double schedNextEpoch", qml)
        self.assertNotIn("property int schedNextEpoch", qml)


@unittest.skipIf(ProgrammeModel is None, "GTK 4 not available")
class ProposalConfirmUiTest(unittest.TestCase):
    """HANCORE #16741: the card shows what an AI schedule change would do; only Confirm saves it."""

    def setUp(self) -> None:
        set_language("en")

    def test_confirm_saves_and_shows_the_result_cancel_saves_nothing(self):
        from types import SimpleNamespace
        from ui.programme_answer import _cancel_clicked, _confirm_clicked
        saved, shown, cancelled = [], [], []
        buttons = (_Widget(), _Widget())
        result = object()
        actions = SimpleNamespace(confirm=lambda a: saved.append(a) or result)
        _cancel_clicked(buttons, lambda: cancelled.append(True))
        self.assertEqual((saved, cancelled), ([], [True]))
        self.assertFalse(any(b.sensitive for b in buttons))
        proposal = object()
        _confirm_clicked(proposal, actions, buttons, shown.append)
        self.assertEqual((saved, shown), ([proposal], [result]))
        failed = (_Widget(), _Widget())                     # not saved (toast shown): buttons come back
        _confirm_clicked(proposal, SimpleNamespace(confirm=lambda a: None), failed, shown.append)
        self.assertTrue(all(b.sensitive for b in failed))
        self.assertEqual(len(shown), 1)

    def test_proposal_lists_every_affected_start(self):
        from types import SimpleNamespace
        from radio.schedules import Recurrence, ScheduleEntry
        from ui.programme_answer import PROPOSAL_TITLES, proposal_lines
        st = wdr5()
        a = ScheduleEntry(id="a", station=st, recurrence=Recurrence.once(epoch("2026-12-03T06:00:00Z"), BERLIN),
                          duration_min=60, next_fire_epoch=epoch("2026-12-03T06:00:00Z"))
        b = ScheduleEntry(id="b", station=st, recurrence=Recurrence.repeating("weekdays", "06:30", (), BERLIN),
                          next_fire_epoch=epoch("2026-12-03T05:30:00Z"))
        self.assertEqual(set(PROPOSAL_TITLES), {"create", "modify", "delete"})
        create = proposal_lines(SimpleNamespace(action="create", entry=a), BERLIN)
        self.assertEqual(create, ["Thu 3 Dec, 07:00–08:00 · WDR 5 · Once"])
        delete = proposal_lines(SimpleNamespace(action="delete", entries=[a, b]), BERLIN)
        self.assertEqual(len(delete), 2)
        self.assertIn("WDR 5", delete[1])
        modify = proposal_lines(SimpleNamespace(action="modify", before=a, after=b), BERLIN)
        self.assertTrue(modify[0].startswith("Now: ") and modify[1].startswith("New: "))

    def test_app_writes_only_through_the_confirm_click(self):
        src = (ROOT / "ui" / "app.py").read_text(encoding="utf-8")
        self.assertIn("guarded(programme_ai.confirm_answer, store, a)", src)
        pai_src = (ROOT / "radio" / "programme_ai.py").read_text(encoding="utf-8")
        body = pai_src[pai_src.index("def run_programme_ask("):pai_src.index("def proposed_start(")]
        for write in ("create_start(", "delete_entry(", "update_entry(", "create_entry(", "schedule_programme("):
            self.assertNotIn(write, body)


class ClockToggleStyleTest(unittest.TestCase):
    def test_a_switched_on_clock_toggle_is_visibly_on(self):
        css = (ROOT / "ui" / "theme.py").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.erm-icon-btn:checked,\s*\.erm-icon-btn\.active \{\{")


@unittest.skipIf(ProgrammeModel is None, "GTK 4 not available")
class MultilineDescriptionCollapseTest(unittest.TestCase):
    def test_collapse_description_flattens_newlines_for_two_line_preview(self):
        from ui.programme_dialog import collapse_description
        raw = "06:30-06:35 Nachrichten\n07:00-07:05 Nachrichten\n\n07:05-07:14 Presseschau"
        self.assertEqual(
            collapse_description(raw),
            "06:30-06:35 Nachrichten · 07:00-07:05 Nachrichten · 07:05-07:14 Presseschau",
        )
        single = "Themen u.a.: Kinder- und Jugendgipfel"
        self.assertEqual(collapse_description(single), single)

    def test_set_expanded_switches_between_single_paragraph_and_full_multiline(self):
        from gi.repository import Pango
        from ui.programme_dialog import ProgrammeDialog
        from ui.programme_answer import _label

        class FakeLabel:
            def __init__(self):
                self.text = ""
                self.lines = 0
                self.ellipsize = None

            def set_text(self, text):
                self.text = text

            def set_lines(self, lines):
                self.lines = lines

            def set_ellipsize(self, mode):
                self.ellipsize = mode

        raw = "06:30-06:35 Nachrichten\n07:00-07:05 Nachrichten\n07:05-07:14 Presseschau"
        lbl = FakeLabel()
        ProgrammeDialog._set_expanded(lbl, raw, False)
        self.assertNotIn("\n", lbl.text)
        self.assertEqual(lbl.lines, 2)
        self.assertEqual(lbl.ellipsize, Pango.EllipsizeMode.END)

        ProgrammeDialog._set_expanded(lbl, raw, True)
        self.assertEqual(lbl.text, raw)
        self.assertEqual(lbl.lines, -1)
        self.assertEqual(lbl.ellipsize, Pango.EllipsizeMode.NONE)

        # programme_answer._label also flattens newlines when lines > 0
        ans_lbl = _label(raw, "erm-station-meta", lines=2)
        self.assertNotIn("\n", ans_lbl.get_text())
        multi_lbl = _label("Tomorrow\n07:00–08:00", "erm-sched-time", wrap=False)
        self.assertIn("\n", multi_lbl.get_text())


if __name__ == "__main__":
    unittest.main()
