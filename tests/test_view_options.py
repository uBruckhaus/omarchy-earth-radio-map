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
    from gi.repository import Gdk, GLib, Gtk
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
            # Hostile / wrong-type JSON values fall back to defaults
            path.write_text('{"start_small_view": "yes", "hide_map": 1, "default_view": "bogus"}', encoding="utf-8")
            bad = SettingsStore(path)
            self.assertIs(bad.get("start_small_view"), False)
            self.assertIs(bad.get("hide_map"), False)
            self.assertEqual(bad.get("default_view"), "full")
            bad.set("default_view", "widget")
            self.assertEqual(SettingsStore(path).get("default_view"), "widget")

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

    def test_widget_view_schedules_podcasts_and_overlay_return(self) -> None:
        from radio.podcasts import PodcastShow
        from radio.schedules import Recurrence
        from radio.topic_search import AudioContribution

        app = self._build_app(start_small_view=False, hide_map=False)
        st = _station("fav-1", "Deutschlandfunk")
        app.schedule_store.create_entry(
            station=st,
            recurrence=Recurrence.repeating("daily", "07:30"),
            label="Morning News",
        )
        pod = PodcastShow(
            id=PodcastShow.id_for_feed("https://example.org/tech.xml"),
            title="Tech Briefing",
            feed_url="https://example.org/tech.xml",
            author="Tech Desk",
        )
        ep = AudioContribution(
            id="ep-1",
            title="Episode 1",
            broadcaster="Tech Desk",
            show_title="Tech Briefing",
            duration_sec=1200,
            audio_url="https://cdn.example.org/ep1.mp3",
            provider_id="podcast_rss",
        )
        app.podcast_store.toggle_favorite(pod)
        app.podcast_store.record_progress(ep, 300.0, duration_sec=1200.0)

        app._handle_args(["--widget"], from_startup=False)
        self.assertTrue(app._widget_view)
        self.assertTrue(app._widget_view_ctrl.get_visible())
        self.assertFalse(app._body_row.get_visible())
        self.assertFalse(app._now_bar.get_visible())

        w = app._widget_view_ctrl
        # Schedule pill & strip reflect the defined schedule
        self.assertTrue(w._sched_box.get_visible())
        self.assertIn("Morning News", w._sched_strip_text.get_text())
        w._toggle_schedules_drawer()
        self.assertTrue(w._sched_revealer.get_reveal_child())
        app._set_schedules_paused(True)
        self.assertEqual(w._sched_strip_text.get_text(), "Schedules paused")

        # Paused on-demand playback keeps Stop enabled and shows seek row
        app._apply_playback_snapshot(
            PlaybackSnapshot(
                status="paused",
                station=None,
                volume=60,
                muted=True,
                is_on_demand=True,
                contribution=ep,
                position_sec=300.0,
                duration_sec=1200.0,
            )
        )
        self.assertTrue(w._stop_btn.get_sensitive())
        self.assertTrue(w._seek_row.get_visible())

        # Open Settings from widget view -> closing returns to widget view
        app._set_settings_open(True)
        self.assertFalse(app._widget_view)
        self.assertEqual(app._page, "settings")
        app._set_page("explore")
        self.assertTrue(app._widget_view)
        self.assertTrue(app._widget_view_ctrl.get_visible())

        # --full exits widget view cleanly
        app._handle_args(["--full"], from_startup=False)
        self.assertFalse(app._widget_view)
        self.assertTrue(app._body_row.get_visible())
        self.assertTrue(app._now_bar.get_visible())

    def test_widget_search_typing_stays_local_until_enter(self) -> None:
        import time
        from radio.podcasts import PodcastShow

        app = self._build_app(start_small_view=False, hide_map=False)
        app._all_stations = [
            _station("local-1", "Deutschlandfunk"),
            _station("local-2", "Radio Paradise"),
        ]
        remote_station = _station("remote-1", "Unmatched Remote Radio")
        remote_pod = PodcastShow(
            id=PodcastShow.id_for_feed("https://example.org/unmatched.xml"),
            title="Unmatched Podcast",
            feed_url="https://example.org/unmatched.xml",
            author="Host",
        )
        remote_calls: list[str] = []
        podcast_calls: list[str] = []

        def fake_remote(q, tag=None, limit=60):
            remote_calls.append(q)
            return [remote_station]

        def fake_podcast_search(q, language="en"):
            podcast_calls.append(q)
            return [remote_pod]

        def pump_until(pred, timeout: float = 2.0) -> None:
            ctx = GLib.MainContext.default()
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                while ctx.pending():
                    ctx.iteration(False)
                if pred():
                    return
                time.sleep(0.01)

        with (
            mock.patch.object(app.catalog_client, "search_remote", side_effect=fake_remote),
            mock.patch.object(app.podcast_client, "search_shows", side_effect=fake_podcast_search),
        ):
            # 3. Switching from Full view into Widget view cancels any pending main debounce timer
            app._search_query = "pending"
            app._remote_searching = True
            app._search_timer_id = GLib.timeout_add(5000, app._trigger_remote_search)
            app._handle_args(["--widget"], from_startup=False)
            self.assertTrue(app._widget_view)
            self.assertEqual(app._search_timer_id, 0)
            self.assertFalse(app._remote_searching)
            app._search_query = ""

            w = app._widget_view_ctrl
            # 1. Typing >= 3 chars stays strictly local and never touches main search entry or network
            w._search_entry.set_text("Deutschlandfunk")
            pump_until(lambda: app._widget_search_query == "Deutschlandfunk")
            self.assertEqual(app._widget_search_query, "Deutschlandfunk")
            self.assertEqual(app._search_entry.get_text(), "")
            self.assertEqual(app._search_timer_id, 0)
            self.assertFalse(app._widget_remote_searching)
            self.assertFalse(app._remote_searching)
            self.assertFalse(app._podcast_searching)
            self.assertEqual(remote_calls, [])
            self.assertEqual(podcast_calls, [])
            self.assertEqual([s.name for s in app._widget_dir_stations()], ["Deutschlandfunk"])

            w._search_entry.set_text("zzzz_unmatched_query")
            pump_until(lambda: app._widget_search_query == "zzzz_unmatched_query")
            self.assertEqual(app._widget_search_query, "zzzz_unmatched_query")
            self.assertEqual(app._search_entry.get_text(), "")
            self.assertEqual(app._search_timer_id, 0)
            self.assertFalse(app._widget_remote_searching)
            self.assertFalse(app._remote_searching)
            self.assertFalse(app._podcast_searching)
            self.assertEqual(remote_calls, [])
            self.assertEqual(podcast_calls, [])
            self.assertEqual(app._widget_dir_stations(), [])

            # 2. Direct call to _trigger_remote_search while in widget view is a no-op
            self.assertFalse(app._trigger_remote_search())
            self.assertEqual(remote_calls, [])

            # 4. Explicit submission via Enter triggers online radio & podcast searches
            w._search_entry.emit("activate")
            pump_until(lambda: not app._widget_remote_searching and not app._podcast_searching)
            self.assertEqual(remote_calls, ["zzzz_unmatched_query"])
            self.assertEqual(podcast_calls, ["zzzz_unmatched_query"])
            self.assertEqual([s.uuid for s in app._widget_remote_hits], ["remote-1"])
            self.assertEqual([p.id for p in app._podcast_results], [remote_pod.id])

            # 5. Subsequent typing clears stale online results and makes no further online calls
            w._search_entry.set_text("changed_local_only")
            pump_until(lambda: app._widget_search_query == "changed_local_only")
            self.assertEqual(app._widget_search_query, "changed_local_only")
            self.assertEqual(app._widget_remote_hits, [])
            self.assertEqual(app._podcast_results, [])
            self.assertEqual(app._search_timer_id, 0)
            self.assertFalse(app._widget_remote_searching)
            self.assertFalse(app._podcast_searching)
            self.assertEqual(remote_calls, ["zzzz_unmatched_query"])
            self.assertEqual(podcast_calls, ["zzzz_unmatched_query"])


if __name__ == "__main__":
    unittest.main()
