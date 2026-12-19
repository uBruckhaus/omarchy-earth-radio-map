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


if __name__ == "__main__":
    unittest.main()
