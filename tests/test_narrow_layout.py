"""Narrow windows: the window content's minimum width must fit a half-screen tiled window.

A tiling compositor gives the window its tile width even when the content asks for more; GTK then
clips the right side (header buttons, station list, player controls). These tests build the real
window content (never presented: no window opens, no audio, no network) and measure its minimum
width in every main view."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio.mpv_player import PlaybackSnapshot  # noqa: E402
from radio.station import RadioStation  # noqa: E402

try:
    import gi

    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, Gtk
    from ui import app as appmod

    HAVE_DISPLAY = Gdk.Display.get_default() is not None
except (ImportError, ValueError):  # pragma: no cover - GTK 4 missing
    appmod = None
    HAVE_DISPLAY = False

NARROW = 800  # half of a 1600 px wide screen; Uwe's tile is 941 (3840 px at scale 2, halved)


class _FakePlayer:
    def __init__(self, *, volume: int = 75, on_change=None, on_eof=None) -> None:
        self._volume = volume

    def snapshot(self) -> PlaybackSnapshot:
        return PlaybackSnapshot(status="stopped", station=None, volume=self._volume)

    def __getattr__(self, _name):
        return lambda *a, **k: None


class _NoMpris:
    def __init__(self, **_kw) -> None:
        pass

    def update(self, *_a) -> None:
        pass

    def dispose(self) -> None:
        pass


if appmod is not None:
    class _PlainWindow(Gtk.Window):
        """Stands in for Gtk.ApplicationWindow: no registered application, so no D-Bus at all."""

        def __init__(self, application=None, **kw) -> None:
            super().__init__(**kw)


def _station(uuid: str, name: str, tags: str) -> RadioStation:
    st = RadioStation.from_api_dict({
        "stationuuid": uuid, "name": name, "url": f"https://stream.example.org/{uuid}.mp3",
        "countrycode": "DE", "country": "Germany", "state": "Berlin", "tags": tags,
        "codec": "MP3", "bitrate": 128, "geo_lat": 52.5, "geo_long": 13.4})
    assert st is not None
    return st


def min_width(widget) -> int:
    return int(widget.measure(Gtk.Orientation.HORIZONTAL, -1)[0])


@unittest.skipIf(appmod is None or not HAVE_DISPLAY, "GTK 4 with a display not available")
class TestNarrowWindowLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="erm-narrow-")
        env = {"XDG_CONFIG_HOME": os.path.join(cls._tmp.name, "config"),
               "XDG_CACHE_HOME": os.path.join(cls._tmp.name, "cache")}
        cls._patches = [
            mock.patch.dict(os.environ, env),
            mock.patch.object(appmod, "MpvPlayer", _FakePlayer),
            mock.patch.object(appmod, "MprisService", _NoMpris),
            mock.patch.object(appmod, "installed_exec_path", lambda: None),
            mock.patch.object(appmod.notify, "send", lambda *a, **k: None),
            mock.patch.object(appmod.EarthRadioApp, "_load_catalog_async", lambda self, **k: None),
            mock.patch.object(appmod.EarthRadioApp, "_refresh_ai_helpers_async", lambda self: None),
            mock.patch.object(appmod.Gtk, "ApplicationWindow", _PlainWindow),
        ]
        for p in cls._patches:
            p.start()
        app = appmod.EarthRadioApp(initial_args=[])  # never registered or activated
        app._ai_enabled_effective = lambda: True  # Ask AI tab and buttons visible (widest case)
        app.theme.apply(force=True)
        app._build_window()  # built, never presented
        cls.app = app
        long_name = "Deutschlandfunk | Nachrichten, Kultur und Information aus Köln"
        cls.stations = [_station(f"s{i}", f"{long_name} {i}", "culture,news,public radio,information")
                        for i in range(6)]

    @classmethod
    def tearDownClass(cls) -> None:
        win = cls.app._window
        if win is not None:
            win.destroy()
        for p in reversed(cls._patches):
            p.stop()
        cls._tmp.cleanup()

    def _set_width(self, width: int) -> None:
        on_width = getattr(self.app, "_on_window_width", None)
        if on_width is not None:
            on_width(width)
        else:  # layouts without a width callback: the narrowest they offer
            self.app._now_bar.set_compact(width < 740)

    def _show(self, state: str) -> None:
        app = self.app
        app._set_settings_open(False)
        app._set_schedule_open(False)
        if state == "settings":
            app._set_settings_open(True)
        elif state == "schedule":
            app._set_schedule_open(True)
        else:
            app._select_view(state, animate=False)
        app._now_bar.update(PlaybackSnapshot(status="playing", station=self.stations[0],
                                             stream_title="A very long song title " * 4), is_favorite=True)
        app._station_drawer.set_stations("Search: dlf", self.stations, favorite_uuids=set(), active_uuid=None,
                                         searching=True)

    def _content_min(self) -> int:
        return min_width(self.app._window.get_child())

    def test_every_view_fits_a_narrow_window(self) -> None:
        for state in ("atlas", "europe", "topics", "ask_ai", "settings", "schedule"):
            with self.subTest(view=state):
                self._show(state)
                self._set_width(NARROW)
                self.assertLessEqual(self._content_min(), NARROW,
                                     f"{state}: content wider than a {NARROW} px window gets clipped")

    def test_wide_layout_only_where_it_fits(self) -> None:
        # Above the compact breakpoint the player bar shows its text buttons again: the content must
        # still fit at the breakpoint itself.
        limit = getattr(appmod, "NOW_BAR_COMPACT_WIDTH", 740)
        for state in ("atlas", "europe", "ask_ai"):
            with self.subTest(view=state):
                self._show(state)
                self._set_width(limit)
                self.assertLessEqual(self._content_min(), limit)
        self._set_width(NARROW)

    def test_compact_player_bar_keeps_every_control(self) -> None:
        bar = self.app._now_bar
        self._set_width(NARROW)
        self.assertTrue(bar.compact)
        self.assertEqual(bar._surprise_btn.get_label(), "🎲")
        self.assertTrue(bar._surprise_btn.get_visible())
        self.assertFalse(bar._scan_btn.get_visible())
        bar.set_scan_state(True, 7)
        self.assertTrue(bar._scan_btn.get_visible())
        self.assertIn("7s", bar._scan_btn.get_label())
        self._set_width(1400)
        self.assertFalse(bar.compact)
        self.assertIn("7s", bar._scan_btn.get_label())
        bar.set_scan_state(False)
        self.assertFalse(bar._scan_btn.get_visible())
        self.assertEqual(bar._scan_btn.get_label(), appmod._("Scan"))

    def test_side_columns_and_stacks_do_not_add_up_hidden_pages(self) -> None:
        self.assertFalse(self.app._main_stack.get_hhomogeneous())
        self.assertFalse(self.app._center_stack.get_hhomogeneous())
        self.assertLessEqual(min_width(self.app._favorites_panel), 2 * appmod.FAVORITES_MIN_WIDTH)
        self._show("europe")
        self.assertLessEqual(min_width(self.app._station_drawer), 260)


@unittest.skipIf(appmod is None or not HAVE_DISPLAY, "GTK 4 with a display not available")
class TestResponsiveWidgets(unittest.TestCase):
    def test_width_watcher_reports_the_allocated_width_once(self) -> None:
        from gi.repository import GLib

        from ui.responsive import WidthWatcher

        seen: list[int] = []
        child = Gtk.Label(label="a rather long label that asks for more room than it gets")
        watcher = WidthWatcher(child, seen.append)
        self.assertEqual(watcher.measure(Gtk.Orientation.HORIZONTAL, -1),
                         child.measure(Gtk.Orientation.HORIZONTAL, -1))
        watcher.allocate(120, 30, -1, None)  # less than the label's natural width, like a tiled window
        watcher.allocate(120, 30, -1, None)
        ctx = GLib.MainContext.default()
        while ctx.pending():
            ctx.iteration(False)
        self.assertEqual(seen, [120])
        self.assertEqual(child.get_width(), 120)

    def test_minimum_zero_natural_all(self) -> None:
        from ui.responsive import TagStrip

        strip = TagStrip(spacing=4)
        labels = [Gtk.Label(label=t) for t in ("culture", "news", "information")]
        for lbl in labels:
            strip.append(lbl)
        mn, nat, _b1, _b2 = strip.measure(Gtk.Orientation.HORIZONTAL, -1)
        self.assertEqual(mn, 0)
        self.assertEqual(nat, sum(l.measure(Gtk.Orientation.HORIZONTAL, -1)[1] for l in labels) + 8)
        first = labels[0].measure(Gtk.Orientation.HORIZONTAL, -1)[1]
        strip.allocate(first + 2, 20, -1, None)  # room for the first tag only
        self.assertEqual([l.get_child_visible() for l in labels], [True, False, False])
        strip.allocate(nat, 20, -1, None)
        self.assertEqual([l.get_child_visible() for l in labels], [True, True, True])


if __name__ == "__main__":
    unittest.main()
