"""Tests for startup small view, hide-map column option, and map/toolbar toggle buttons."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401

from radio.mpv_player import PlaybackSnapshot  # noqa: E402
from radio.station import RadioStation  # noqa: E402
from radio.stores import DEFAULT_SETTINGS, SettingsStore  # noqa: E402

try:
    import gi

    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, Gtk
    from ui import app as appmod

    HAVE_DISPLAY = Gdk.Display.get_default() is not None
except (ImportError, ValueError):  # pragma: no cover
    appmod = None
    HAVE_DISPLAY = False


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

    def set_queue_nav(self, **_kw) -> None:
        pass

    def dispose(self) -> None:
        pass


if appmod is not None:
    class _PlainWindow(Gtk.Window):
        def __init__(self, application=None, **kw) -> None:
            super().__init__(**kw)


def _station(uuid: str, name: str) -> RadioStation:
    st = RadioStation.from_api_dict({
        "stationuuid": uuid,
        "name": name,
        "url": f"https://stream.example.org/{uuid}.mp3",
        "countrycode": "DE",
        "country": "Germany",
        "state": "Berlin",
        "tags": "news,culture",
        "codec": "MP3",
        "bitrate": 128,
        "geo_lat": 52.5,
        "geo_long": 13.4,
    })
    assert st is not None
    return st


class TestViewOptionSettingsAndTranslations(unittest.TestCase):
    def test_defaults_and_persistence(self) -> None:
        self.assertIs(DEFAULT_SETTINGS["start_small_view"], False)
        self.assertIs(DEFAULT_SETTINGS["hide_map"], False)
        with tempfile.TemporaryDirectory(prefix="erm-viewopts-") as tmp:
            path = Path(tmp) / "settings.json"
            store = SettingsStore(path)
            self.assertFalse(store.get("start_small_view"))
            self.assertFalse(store.get("hide_map"))
            store.set("start_small_view", True)
            store.set("hide_map", True)
            reloaded = SettingsStore(path)
            self.assertTrue(reloaded.get("start_small_view"))
            self.assertTrue(reloaded.get("hide_map"))
            # Hostile / wrong-type JSON values fall back to False
            path.write_text('{"start_small_view": "yes", "hide_map": 1}', encoding="utf-8")
            bad = SettingsStore(path)
            self.assertIs(bad.get("start_small_view"), False)
            self.assertIs(bad.get("hide_map"), False)

    def test_all_locales_have_view_option_translations(self) -> None:
        keys = [
            "Start in small view",
            "Open as a compact mini-player without the map, view tabs, or genre bar",
            "Hide map column",
            "Hide the center map and 3D globe column and show Favorites and Stations side by side",
            "Hide map column · Also available in Settings › Window & Interface",
            "Show map column · Also available in Settings › Window & Interface",
            "Small view · Set as startup default in Settings › Window & Interface",
            "Expand to full view",
        ]
        trans_dir = ROOT / "translations"
        for lang in ("en", "de", "es", "fr", "it", "nl", "pl", "pt"):
            data = json.loads((trans_dir / f"{lang}.json").read_text(encoding="utf-8"))
            for key in keys:
                with self.subTest(lang=lang, key=key):
                    self.assertIn(key, data)
                    self.assertTrue(str(data[key]).strip())


@unittest.skipIf(appmod is None or not HAVE_DISPLAY, "GTK 4 with a display not available")
class TestViewOptionsGtk(unittest.TestCase):
    def _build_app(self, *, start_small_view: bool = False, hide_map: bool = False):
        tmp = tempfile.TemporaryDirectory(prefix="erm-viewopts-gtk-")
        env = {
            "XDG_CONFIG_HOME": os.path.join(tmp.name, "config"),
            "XDG_CACHE_HOME": os.path.join(tmp.name, "cache"),
        }
        patches = [
            mock.patch.dict(os.environ, env),
            mock.patch.object(appmod, "MpvPlayer", _FakePlayer),
            mock.patch.object(appmod, "MprisService", _NoMpris),
            mock.patch.object(appmod, "installed_exec_path", lambda: None),
            mock.patch.object(appmod.notify, "send", lambda *a, **k: None),
            mock.patch.object(appmod.EarthRadioApp, "_load_catalog_async", lambda self, **k: None),
            mock.patch.object(appmod.EarthRadioApp, "_refresh_ai_helpers_async", lambda self: None),
            mock.patch.object(appmod.Gtk, "ApplicationWindow", _PlainWindow),
        ]
        for p in patches:
            p.start()

        def cleanup():
            if app._window is not None:
                app._window.destroy()
            for p in reversed(patches):
                p.stop()
            tmp.cleanup()

        from radio.paths import config_dir

        cfg_dir = config_dir()
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "settings.json").write_text(
            json.dumps({
                "language": "en",
                "start_small_view": start_small_view,
                "hide_map": hide_map,
            }),
            encoding="utf-8",
        )
        app = appmod.EarthRadioApp(initial_args=[])
        app.favorites_store.add(_station("fav-1", "Deutschlandfunk"))
        app.theme.apply(force=True)
        app._build_window()
        self.addCleanup(cleanup)
        return app

    def test_start_small_view_and_expand(self) -> None:
        app = self._build_app(start_small_view=True)
        self.assertTrue(app._small_view)
        self.assertFalse(app._nav_rail.get_visible())
        self.assertTrue(app._small_header.get_visible())
        self.assertFalse(app._explore_header.get_visible())
        self.assertTrue(app._center_overlay.get_visible())
        self.assertEqual(app._main_stack.get_visible_child_name(), "library")
        self.assertFalse(app._right_stack.get_visible())
        self.assertTrue(app._now_bar.get_visible())

        # Switch to Stations inside small view
        app._toggle_station_drawer()
        self.assertEqual(app._small_tab, "stations")
        self.assertEqual(app._main_stack.get_visible_child_name(), "list")
        self.assertTrue(app._explore_header.get_visible())
        self.assertTrue(app._search_entry.get_visible())
        self.assertFalse(app._mode_bar.get_visible())

        # Switch to Up Next queue inside small view
        app._open_queue_panel()
        self.assertEqual(app._small_tab, "queue")
        self.assertFalse(app._center_overlay.get_visible())
        self.assertTrue(app._right_stack.get_visible())
        self.assertEqual(app._right_stack.get_visible_child_name(), "queue")

        # Expand to full view
        app._toggle_small_view()
        self.assertFalse(app._small_view)
        self.assertTrue(app._nav_rail.get_visible())
        self.assertFalse(app._small_header.get_visible())
        self.assertTrue(app._center_overlay.get_visible())
        self.assertIn("Settings › Window & Interface", app._small_view_btn.get_tooltip_text() or "")

    def test_explore_mode_list_toggle_and_focus_restore(self) -> None:
        app = self._build_app(start_small_view=False, hide_map=False)
        self.assertTrue(app._center_overlay.get_visible())
        self.assertEqual(app._main_stack.get_visible_child_name(), "geo")

        # Switching to List mode hides the map column and persists hide_map
        app._mode_buttons["list"].emit("clicked")
        self.assertTrue(app.settings_store.get("hide_map"))
        self.assertEqual(app._main_stack.get_visible_child_name(), "list")

        # Switching back to 3D Globe restores the map
        app._mode_buttons["atlas"].emit("clicked")
        self.assertFalse(app.settings_store.get("hide_map"))
        self.assertEqual(app._main_stack.get_visible_child_name(), "geo")

        # Explicit "Show on map" (_focus_station) reveals the map even from small view + hide_map
        app._toggle_hide_map()
        app._toggle_small_view()
        self.assertTrue(app._small_view)
        self.assertTrue(app._is_map_hidden())
        app._focus_station(_station("s1", "Deutschlandfunk"))
        self.assertFalse(app._small_view)
        self.assertFalse(app._is_map_hidden())
        self.assertEqual(app._main_stack.get_visible_child_name(), "geo")


if __name__ == "__main__":
    unittest.main()
