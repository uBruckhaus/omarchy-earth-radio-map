"""Regression tests for the Lows of the 2026-12-01 review: huge JSON numbers (309+ digits) skip one row
instead of a whole batch, a blocked stream host stops the previous station, and bounded pipe readers
use selectors (no FD_SETSIZE limit)."""

from __future__ import annotations

import json
import os
import resource
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

import corners  # noqa: E402
from radio import mpv_player, playlist_io, stores, topic_search  # noqa: E402
from radio.radio_browser import RadioBrowserClient  # noqa: E402
from radio.station import RadioStation, finite_float  # noqa: E402

try:
    from ui import input_guard
except (ImportError, ValueError):  # no GTK 4 in this environment
    input_guard = None

HUGE = 10 ** 400            # valid JSON integer, float() raises OverflowError


def _station(uuid: str, **extra) -> dict:
    base = {"stationuuid": uuid, "name": f"Station {uuid[-2:]}",
            "url_resolved": f"https://stream.example/{uuid[-2:]}", "geo_lat": 48.1, "geo_long": 11.6}
    base.update(extra)
    return base


UUID_A = "11111111-2222-3333-4444-5555555555aa"
UUID_B = "11111111-2222-3333-4444-5555555555bb"


class FiniteFloatTests(unittest.TestCase):
    def test_hostile_numbers(self):
        for bad in (HUGE, -HUGE, float("inf"), float("nan"), True, None, [], {}, "x", "1" * 400, "nan"):
            self.assertIsNone(finite_float(bad), repr(bad)[:40])
        self.assertEqual(finite_float(12), 12.0)
        self.assertEqual(finite_float("48.5"), 48.5)


class HugeGeoTests(unittest.TestCase):
    def test_309_digit_lat_or_lon_skips_only_the_coordinates(self):
        for key in ("geo_lat", "geo_long"):
            st = RadioStation.from_api_dict(_station(UUID_A, **{key: HUGE}))
            self.assertIsNotNone(st, key)       # the row itself survives, without bad coordinates
            self.assertNotEqual((st.lat, st.lon), (HUGE, HUGE))

    def test_json_favorites_batch_survives_one_huge_row(self):
        text = json.dumps([_station(UUID_A, geo_lat=HUGE), _station(UUID_B)])
        uuids = {st.uuid for st in playlist_io.parse_json_favorites(text)}
        self.assertIn(UUID_B, uuids)

    def test_catalog_cache_with_huge_saved_at_and_geo(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "catalog.json"
            path.write_text(json.dumps({"saved_at": HUGE,
                                        "stations": [_station(UUID_A, geo_long=-HUGE), _station(UUID_B)]}))
            os.chmod(path, 0o600)
            client = RadioBrowserClient(cache_path=path)
            stations, fresh = client.load_cached_catalog(allow_stale=True)
        self.assertFalse(fresh)
        self.assertIn(UUID_B, {s.uuid for s in stations})


class HugeStoredNumberTests(unittest.TestCase):
    def _write(self, d: str, name: str, data) -> Path:
        path = Path(d) / name
        path.write_text(json.dumps(data))
        os.chmod(path, 0o600)
        return path

    def test_settings_volume_infinity_and_huge(self):
        with tempfile.TemporaryDirectory() as d:
            for bad in (float("inf"), float("nan"), HUGE):
                path = Path(d) / "settings.json"
                path.write_text(json.dumps({"volume": bad}))      # json writes Infinity / NaN literally
                os.chmod(path, 0o600)
                self.assertEqual(stores.SettingsStore(path).load()["volume"],
                                 stores.DEFAULT_SETTINGS["volume"])

    def test_history_and_song_log_huge_timestamps(self):
        with tempfile.TemporaryDirectory() as d:
            hist = stores.HistoryStore(self._write(d, "history.json", [
                {"station": _station(UUID_A), "played_at": HUGE},
                {"station": _station(UUID_B), "played_at": 1700000000}]))
            items = hist.load()
            self.assertEqual([e.played_at for e in items], [0, 1700000000])
            songs = stores.SongLogStore(self._write(d, "songs.json", [
                {"title": "A", "heard_at": HUGE}, {"title": "B", "heard_at": 1700000000}]))
            self.assertEqual([e.heard_at for e in songs.load()], [0, 1700000000])

    def test_topic_caches_with_huge_saved_at(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "topic_cache.json", {
                "queries": {"q": {"saved_at": HUGE, "items": [], "errors": []}},
                "rss_feeds": {"https://feed.example/rss": {"saved_at": -HUGE, "items": []}},
            })
            rss = topic_search.PublicRadioRssProvider()
            agg = topic_search.TopicSearchAggregator(providers=[rss], cache_path=path)
            self.assertEqual(agg._query_cache, {})


class MpvHugeBitrateTests(unittest.TestCase):
    def test_huge_audio_bitrate_is_ignored(self):
        player = mpv_player.MpvPlayer()
        line = b'{"event":"property-change","name":"audio-bitrate","data":' + str(HUGE).encode() + b"}"
        player._handle_ipc_line(line)
        self.assertEqual(player.snapshot().live_bitrate, 0)
        player._handle_ipc_line(b'{"event":"property-change","name":"audio-bitrate","data":128000}')
        self.assertEqual(player.snapshot().live_bitrate, 128)


class _FakeSock:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    def sendall(self, payload: bytes) -> None:
        self.sent.append(json.loads(payload))

    def close(self) -> None:
        pass


class BlockedHostStopsPreviousTests(unittest.TestCase):
    def test_blocked_host_stops_the_station_that_was_playing(self):
        player = mpv_player.MpvPlayer()
        sock = _FakeSock()
        old = RadioStation.from_api_dict(_station(UUID_A))
        new = RadioStation.from_api_dict(_station(UUID_B, url_resolved="http://rebind.example/stream"))
        with player._lock:              # station A is playing in a running mpv
            player._sock = sock
            player._station = old
            player._status = "playing"
            player._file_loaded = True
        done = threading.Event()
        player._on_change = lambda snap: done.set() if snap.status == "error" else None
        with mock.patch.object(mpv_player, "stream_host_check", return_value=False), \
                mock.patch.object(player, "_spawn_and_connect_mpv",
                                  side_effect=AssertionError("mpv must not load B")):
            player.play(new)
            self.assertTrue(done.wait(3))
        self.assertIn(["stop"], [m["command"] for m in sock.sent])
        snap = player.snapshot()
        self.assertEqual(snap.status, "error")
        self.assertEqual(snap.error_message, "Blocked stream on a private or unresolvable host")
        for code in ("en", "de"):
            catalog = json.loads((Path(__file__).resolve().parents[1] / "translations" / f"{code}.json")
                                 .read_text(encoding="utf-8"))
            self.assertIn(snap.error_message, catalog)


class HighFdSelectorTests(unittest.TestCase):
    """select.select() raises ValueError for fd >= 1024; the readers must still work there."""

    def setUp(self):
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = 1200
        if hard != resource.RLIM_INFINITY and hard < want:
            self.skipTest("RLIMIT_NOFILE hard limit too low")
        if soft != resource.RLIM_INFINITY and soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
            self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        fds: list[int] = []
        self.addCleanup(lambda: [os.close(fd) for fd in fds])
        while not fds or fds[-1] < 1040:   # occupy the low fds so the next pipe lands above 1024
            fds.append(os.open(os.devnull, os.O_RDONLY | os.O_CLOEXEC))

    def test_corners_bounded_output_above_fd_setsize(self):
        self.assertEqual(corners.bounded_output(["printf", "rounding"], timeout=2.0), "rounding")

    @unittest.skipIf(input_guard is None, "GTK 4 not available")
    def test_clipboard_reader_above_fd_setsize(self):
        d = tempfile.mkdtemp()
        fake = os.path.join(d, "wl-paste")
        with open(fake, "w") as fh:
            fh.write("#!/bin/sh\nprintf 'pasted'\n")
        os.chmod(fake, 0o700)
        self.addCleanup(lambda: (os.unlink(fake), os.rmdir(d)))
        with mock.patch.object(input_guard.shutil, "which", return_value=fake):
            start = time.monotonic()
            self.assertEqual(input_guard.read_bounded_clipboard(), "pasted")
            self.assertLess(time.monotonic() - start, 2.5)


if __name__ == "__main__":
    unittest.main()
