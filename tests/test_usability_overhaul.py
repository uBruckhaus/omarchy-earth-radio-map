"""Tests for the Audio Atlas v0.8.0 GUI usability overhaul."""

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
from radio.stores import TopicQueueStore  # noqa: E402
from radio.topic_search import AudioContribution  # noqa: E402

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


def _contrib(cid: str, title: str, broadcaster: str = "DLF") -> AudioContribution:
    return AudioContribution(
        id=cid,
        title=title,
        broadcaster=broadcaster,
        show_title="Demo Show",
        audio_url=f"https://ondemand.example.org/{cid}.mp3",
        web_url=f"https://www.example.org/{cid}",
        duration_sec=300,
    )


class _RecordingPlayer:
    def __init__(self, *, volume: int = 75, on_change=None, on_eof=None) -> None:
        self._volume = volume
        self.played_stations: list[RadioStation] = []
        self.played_contribs: list[AudioContribution] = []

    def snapshot(self) -> PlaybackSnapshot:
        return PlaybackSnapshot(status="stopped", station=None, volume=self._volume)

    def play(self, station: RadioStation) -> None:
        self.played_stations.append(station)

    def play_contribution(self, contrib: AudioContribution) -> None:
        self.played_contribs.append(contrib)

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


class TestTopicQueueStoreOverhaul(unittest.TestCase):
    def test_previous_move_clear_snapshot_and_restore(self) -> None:
        with tempfile.TemporaryDirectory(prefix="erm-queue-") as tmp:
            store = TopicQueueStore(Path(tmp) / "queue.json")
            a, b, c = _contrib("a", "First"), _contrib("b", "Second"), _contrib("c", "Third")
            store.add(a)
            store.add(b)
            store.add(c)

            self.assertIsNone(store.previous_before("a"))
            self.assertEqual(store.previous_before("b").id, "a")
            self.assertEqual(store.previous_before("c").id, "b")

            store.move(2, 0)
            self.assertEqual([x.id for x in store.items], ["c", "a", "b"])

            snap = store.clear_with_snapshot()
            self.assertEqual([x.id for x in snap], ["c", "a", "b"])
            self.assertEqual(store.items, [])

            store.restore_all(snap)
            self.assertEqual([x.id for x in store.items], ["c", "a", "b"])

            # Clear -> Add new item -> Undo preserves both restored snapshot and newly added item
            d = _contrib("d", "Fourth")
            snap2 = store.clear_with_snapshot()
            store.add(d)
            store.restore_all(snap2)
            self.assertEqual([x.id for x in store.items], ["c", "a", "b", "d"])

            # Respects max_items by preserving newly added items over excess snapshot items
            capped = TopicQueueStore(Path(tmp) / "queue_cap.json", max_items=2)
            capped.add(a)
            capped.add(b)
            cap_snap = capped.clear_with_snapshot()
            capped.add(d)
            capped.restore_all(cap_snap)
            self.assertEqual([x.id for x in capped.items], ["a", "d"])


@unittest.skipIf(appmod is None or not HAVE_DISPLAY, "GTK 4 with a display not available")
class TestUsabilityOverhaulGtk(unittest.TestCase):
    def _build_app(self):
        tmp = tempfile.TemporaryDirectory(prefix="erm-overhaul-gtk-")
        env = {
            "XDG_CONFIG_HOME": os.path.join(tmp.name, "config"),
            "XDG_CACHE_HOME": os.path.join(tmp.name, "cache"),
        }
        patches = [
            mock.patch.dict(os.environ, env),
            mock.patch.object(appmod, "MpvPlayer", _RecordingPlayer),
            mock.patch.object(appmod, "MprisService", _NoMpris),
            mock.patch.object(appmod, "installed_exec_path", lambda: None),
            mock.patch.object(appmod.notify, "send", lambda *a, **k: None),
            mock.patch.object(appmod.EarthRadioApp, "_load_catalog_async", lambda self, **k: None),
            mock.patch.object(appmod.EarthRadioApp, "_refresh_ai_helpers_async", lambda self: None),
            mock.patch.object(appmod.Gtk, "ApplicationWindow", _PlainWindow),
        ]
        for p in patches:
            p.start()

        from radio.paths import config_dir

        cfg_dir = config_dir()
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "settings.json").write_text(json.dumps({"language": "en"}), encoding="utf-8")

        app = appmod.EarthRadioApp(initial_args=[])
        app.theme.apply(force=True)
        app._build_window()

        def cleanup():
            if app._queue_undo_timer_id:
                appmod.GLib.source_remove(app._queue_undo_timer_id)
                app._queue_undo_timer_id = 0
            if app._window is not None:
                app._window.destroy()
            for p in reversed(patches):
                p.stop()
            tmp.cleanup()

        self.addCleanup(cleanup)
        return app

    def test_persistent_now_playing_bar_on_settings_and_schedule(self) -> None:
        app = self._build_app()
        self.assertTrue(app._now_bar.get_visible())

        app._set_settings_open(True)
        self.assertEqual(app._main_stack.get_visible_child_name(), "settings")
        self.assertFalse(app._explore_header.get_visible())
        self.assertTrue(app._now_bar.get_visible())

        app._set_schedule_open(True)
        self.assertEqual(app._main_stack.get_visible_child_name(), "schedule")
        self.assertFalse(app._explore_header.get_visible())
        self.assertTrue(app._now_bar.get_visible())

    def test_beacon_preview_card_does_not_interrupt_playback(self) -> None:
        app = self._build_app()
        st = _station("beacon-1", "Radio Swiss Jazz")
        app._on_map_station_clicked(st)
        self.assertTrue(app._preview_card.get_visible())
        self.assertEqual(app._preview_name_lbl.get_text(), "Radio Swiss Jazz")
        self.assertEqual(app.player.played_stations, [])

        # Second click on the same already-previewed beacon starts playback
        app._on_map_station_clicked(st)
        self.assertEqual([s.uuid for s in app.player.played_stations], ["beacon-1"])

    def test_reset_filters_clears_search_entry(self) -> None:
        app = self._build_app()
        app._search_entry.set_text("jazz")
        app._active_category = "jazz"
        app._hd_only = True
        app._reset_filters()
        self.assertEqual(app._search_entry.get_text(), "")
        self.assertEqual(app._search_query, "")
        self.assertEqual(app._active_category, "all")
        self.assertFalse(app._hd_only)

    def test_media_aware_step_on_demand_never_jumps_to_live_radio(self) -> None:
        app = self._build_app()
        c1, c2 = _contrib("ep-1", "Episode One"), _contrib("ep-2", "Episode Two")
        app.topic_queue_store.add(c1)
        app.topic_queue_store.add(c2)
        app._last_snapshot = PlaybackSnapshot(
            status="playing",
            station=None,
            contribution=c1,
            is_on_demand=True,
            volume=75,
        )
        # Forward steps to c2
        app._step_station(1)
        self.assertEqual([c.id for c in app.player.played_contribs], ["ep-2"])
        self.assertEqual(app.player.played_stations, [])

        # Backward at start of queue does NOT fall through to live radio
        app.player.played_contribs.clear()
        app._step_station(-1)
        self.assertEqual(app.player.played_contribs, [])
        self.assertEqual(app.player.played_stations, [])

    def test_clear_queue_and_undo(self) -> None:
        app = self._build_app()
        app.topic_queue_store.add(_contrib("q1", "First item"))
        app.topic_queue_store.add(_contrib("q2", "Second item"))
        app._refresh_queue_ui()
        self.assertEqual(len(app.topic_queue_store.items), 2)

        app._clear_queue()
        self.assertEqual(app.topic_queue_store.items, [])
        self.assertTrue(app._queue_undo_bar.get_visible())

        app._undo_clear_queue()
        self.assertEqual([c.id for c in app.topic_queue_store.items], ["q1", "q2"])
        self.assertFalse(app._queue_undo_bar.get_visible())

    def test_hostile_markup_rendered_as_plain_text(self) -> None:
        app = self._build_app()
        hostile = '<img src="x" onerror="alert(1)"><b>Bad</b>'
        st = _station("xss-1", hostile)
        app._on_map_station_clicked(st)
        self.assertFalse(app._preview_name_lbl.get_use_markup())
        self.assertEqual(app._preview_name_lbl.get_text(), hostile)

    def test_singleton_beacon_click_handlers_keep_preview_open(self) -> None:
        from radio.globe_math import StationCluster

        app = self._build_app()
        st = _station("single-1", "FIP")
        cluster = StationCluster(lat=48.85, lon=2.35, stations=(st,))

        for widget in (app._globe, app._osm_map):
            with self.subTest(widget=type(widget).__name__):
                app._dismiss_preview_card()
                app.player.played_stations.clear()
                with (
                    mock.patch.object(widget, "_hit_cluster", return_value=cluster),
                    mock.patch.object(widget, "fly_to", lambda *a, **k: None),
                ):
                    widget._drag_moved = False
                    # First click opens preview card without interrupting playback
                    widget._on_click_released(None, 1, 100.0, 100.0)
                    self.assertTrue(app._preview_card.get_visible())
                    self.assertEqual(app._preview_name_lbl.get_text(), "FIP")
                    self.assertEqual(app.player.played_stations, [])

                    # Second click on the same beacon (single OR rapid double-click n_press=2) starts playback
                    widget._on_click_released(None, 2, 100.0, 100.0)
                    self.assertEqual([s.uuid for s in app.player.played_stations], ["single-1"])

    def test_search_in_mini_player_stays_in_mini_player_from_library(self) -> None:
        app = self._build_app()
        app._select_view("library")
        app._small_view = True
        app._set_small_tab("stations")
        app._search_entry.set_text("dlf")
        self.assertTrue(app._small_view)
        self.assertEqual(app._small_tab, "stations")

    def test_focus_station_from_schedule_restores_map(self) -> None:
        app = self._build_app()
        app._set_schedule_open(True)
        self.assertEqual(app._main_stack.get_visible_child_name(), "schedule")
        app._focus_station(_station("geo-1", "Deutschlandfunk"))
        self.assertEqual(app._page, "explore")
        self.assertFalse(app._settings_open)
        self.assertEqual(app._main_stack.get_visible_child_name(), "geo")

    def test_close_queue_in_mini_player_switches_to_favorites(self) -> None:
        app = self._build_app()
        app.settings_store.set("drawer_open", True)
        app._small_view = True
        app._set_small_tab("queue")
        app._close_queue_panel()
        self.assertTrue(app._small_view)
        self.assertEqual(app._small_tab, "favorites")
        self.assertTrue(app.settings_store.get("drawer_open"))

    def test_mpris_queue_nav_availability(self) -> None:
        from radio.mpris import MprisService

        svc = MprisService.__new__(MprisService)
        svc._snapshot = PlaybackSnapshot(status="playing", is_on_demand=True)
        svc._can_prev_episode = True
        svc._can_next_episode = False
        svc._emitted_can_prev = True
        svc._emitted_can_next = True
        self.assertTrue(svc._effective_can_prev())
        self.assertFalse(svc._effective_can_next())
        # Live radio always allows Prev/Next
        live = PlaybackSnapshot(status="playing", is_on_demand=False)
        self.assertTrue(svc._effective_can_prev(live))
        self.assertTrue(svc._effective_can_next(live))

    def test_double_click_beacon_survives_camera_shift(self) -> None:
        from radio.globe_math import StationCluster

        app = self._build_app()
        st = _station("shift-1", "Radio Swiss Classic")
        cluster = StationCluster(lat=47.37, lon=8.54, stations=(st,))

        for widget in (app._globe, app._osm_map):
            with self.subTest(widget=type(widget).__name__):
                app._dismiss_preview_card()
                app.player.played_stations.clear()
                widget._last_singleton_hit = None
                widget._drag_moved = False
                # First release hits beacon -> opens preview card
                with mock.patch.object(widget, "_hit_cluster", return_value=cluster):
                    widget._on_click_released(None, 1, 120.0, 120.0)
                self.assertTrue(app._preview_card.get_visible())
                self.assertEqual(app.player.played_stations, [])

                # Second release misses beacon (simulated camera shift) -> still plays instead of zooming
                played_at_fly: list[int] = []
                with (
                    mock.patch.object(widget, "_hit_cluster", return_value=None),
                    mock.patch.object(
                        widget, "fly_to", lambda *a, **k: played_at_fly.append(len(app.player.played_stations))
                    ),
                ):
                    widget._on_click_released(None, 2, 120.0, 120.0)
                self.assertEqual([s.uuid for s in app.player.played_stations], ["shift-1"])
                self.assertTrue(all(n == 1 for n in played_at_fly))

                # Unrelated double-click on empty space after previewing A clears A and zooms instead of playing A
                app._dismiss_preview_card()
                app.player.played_stations.clear()
                widget._last_singleton_hit = None
                with mock.patch.object(widget, "_hit_cluster", return_value=cluster):
                    widget._on_click_released(None, 1, 120.0, 120.0)
                with mock.patch.object(widget, "_hit_cluster", return_value=None):
                    widget._on_click_released(None, 1, 200.0, 200.0)
                empty_zoom: list[bool] = []
                with (
                    mock.patch.object(widget, "_hit_cluster", return_value=None),
                    mock.patch.object(widget, "fly_to", lambda *a, **k: empty_zoom.append(True)),
                ):
                    widget._on_click_released(None, 2, 200.0, 200.0)
                self.assertEqual(app.player.played_stations, [])

                # Genuine double-click on A where 2nd release lands on another beacon B still plays A
                other = StationCluster(lat=52.5, lon=13.4, stations=(_station("shift-2", "Other"),))
                app._dismiss_preview_card()
                app.player.played_stations.clear()
                widget._last_singleton_hit = None
                with mock.patch.object(widget, "_hit_cluster", return_value=cluster):
                    widget._on_click_released(None, 1, 120.0, 120.0)
                with mock.patch.object(widget, "_hit_cluster", return_value=other):
                    widget._on_click_released(None, 2, 120.0, 120.0)
                self.assertEqual([s.uuid for s in app.player.played_stations], ["shift-1"])

    def test_escape_in_library_preserves_hidden_stations_drawer(self) -> None:
        app = self._build_app()
        app._set_right_panel("stations")
        app._select_view("library")
        self.assertFalse(app._right_stack.get_visible())
        app._on_key_pressed(None, Gdk.KEY_Escape, 0, Gdk.ModifierType(0))
        self.assertEqual(app._right_panel_mode, "stations")
        self.assertTrue(app.settings_store.get("drawer_open"))

    def test_queue_target_handles_on_demand_without_contribution(self) -> None:
        app = self._build_app()
        ep1, ep2 = _contrib("od-1", "One"), _contrib("od-2", "Two")
        app.topic_queue_store.add(ep1)
        app.topic_queue_store.add(ep2)
        app._last_snapshot = PlaybackSnapshot(
            status="playing",
            station=None,
            contribution=None,
            is_on_demand=True,
            volume=75,
        )
        self.assertEqual(app._queue_target(1).id, "od-1")
        self.assertEqual(app._queue_target(-1).id, "od-2")

    def test_handle_args_page_exits_mini_player(self) -> None:
        app = self._build_app()
        app.settings_store.set("start_small_view", True)
        app._small_view = True
        app._handle_args(["--page", "settings"], from_startup=True)
        self.assertFalse(app._small_view)
        self.assertEqual(app._main_stack.get_visible_child_name(), "settings")
        self.assertTrue(app.settings_store.get("start_small_view"))

        app._small_view = True
        app._handle_args(["--page", "schedule"], from_startup=True)
        self.assertFalse(app._small_view)
        self.assertEqual(app._main_stack.get_visible_child_name(), "schedule")
        self.assertTrue(app.settings_store.get("start_small_view"))

    def test_up_next_panel_skips_rebuild_on_seek_only_updates(self) -> None:
        app = self._build_app()
        ep = _contrib("focus-1", "Stable Episode")
        panel = app._up_next_panel
        panel.set_items([ep], active_id=ep.id, is_playing=True)
        first_row = panel._list_box.get_first_child()
        self.assertIsNotNone(first_row)

        # Calling set_items with identical items/active_id/is_playing preserves row identity
        panel.set_items([ep], active_id=ep.id, is_playing=True)
        self.assertIs(panel._list_box.get_first_child(), first_row)

    def test_scan_mode_steps_live_radio_during_podcast(self) -> None:
        app = self._build_app()
        live_st = _station("live-1", "Deutschlandfunk")
        app._filtered_stations = [live_st]
        c1, c2 = _contrib("pod-1", "Pod One"), _contrib("pod-2", "Pod Two")
        app.topic_queue_store.add(c1)
        app.topic_queue_store.add(c2)
        app._last_snapshot = PlaybackSnapshot(
            status="playing",
            station=None,
            contribution=c1,
            is_on_demand=True,
            volume=75,
        )
        app._toggle_scan_mode()
        self.addCleanup(app._stop_scan_mode)
        self.assertEqual(app.player.played_contribs, [])
        self.assertEqual([s.uuid for s in app.player.played_stations], ["live-1"])

    def test_drawer_and_list_quality_filters_stay_in_sync(self) -> None:
        app = self._build_app()
        app._on_hd_toggled(True)
        app._on_exact_geo_toggled(True)
        app._on_sort_changed("bitrate")
        for drawer in (app._station_drawer, app._list_station_drawer):
            self.assertTrue(drawer._hd_btn.has_css_class("active"))
            self.assertTrue(drawer._gps_btn.has_css_class("active"))


if __name__ == "__main__":
    unittest.main()
