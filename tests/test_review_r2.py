"""Regression tests for pre-review round 2: MPRIS int64 overflow, URL host/port rules, iTunes durations."""

from __future__ import annotations

import socket
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio import mpris, mpv_player, net, topic_search  # noqa: E402
from radio.station import is_safe_stream_url  # noqa: E402


class MprisClampTests(unittest.TestCase):
    def test_usec_is_clamped_to_int64_safe_range(self):
        for v in (1e14, 1e300, float("inf"), float("nan"), -5, 10**400, "x", None):
            us = mpris._usec(v)
            self.assertTrue(0 <= us <= mpris.MAX_USEC, v)

    def test_metadata_and_position_with_huge_values(self):
        from gi.repository import GLib
        svc = mpris.MprisService.__new__(mpris.MprisService)
        svc._glib = GLib
        from radio.topic_search import AudioContribution
        c = AudioContribution(id="t1", title="T", broadcaster="B", audio_url="https://example.org/a.mp3",
                              duration_sec=10**12)
        svc._snapshot = mpv_player.PlaybackSnapshot(status="playing", station=None, stream_title="",
                                                    live_codec="", live_bitrate=0, volume=50, muted=False,
                                                    error_message="", is_on_demand=True, position_sec=1e300,
                                                    duration_sec=1e14, contribution=c)
        svc._on_seek = svc._on_seek_relative = None
        meta = svc._build_metadata().unpack()
        self.assertLessEqual(meta["mpris:length"], mpris.MAX_USEC)
        pos = svc._on_get_property(None, None, None, mpris.IFACE_PLAYER, "Position")
        self.assertLessEqual(pos.unpack(), mpris.MAX_USEC)


class MpvTimeClampTests(unittest.TestCase):
    def test_ipc_times_and_seek_are_clamped(self):
        p = mpv_player.MpvPlayer()
        p._is_on_demand = True
        a, b = socket.socketpair()

        def feed():
            b.sendall(b'{"event":"property-change","name":"duration","data":1e14}\n')
            b.sendall(b'{"event":"property-change","name":"time-pos","data":' + b"9" * 400 + b"}\n")
            b.close()

        t = threading.Thread(target=feed)
        t.start()
        p._ipc_reader(a, 0)
        t.join()
        a.close()
        snap = p.snapshot()
        self.assertLessEqual(snap.duration_sec, mpv_player.MAX_MEDIA_SECS)
        self.assertLessEqual(snap.position_sec, mpv_player.MAX_MEDIA_SECS)


class UrlRuleTests(unittest.TestCase):
    def test_backslash_and_ports(self):
        for u in ("https://127.0.0.1\\.example.com/x", "http://example.org:0/s", "http://example.org:99999/s"):
            self.assertFalse(is_safe_stream_url(u), u)
        self.assertTrue(is_safe_stream_url("http://example.org:8000/s"))
        self.assertTrue(is_safe_stream_url("https://channel_3.example.fun/stream"))
        self.assertFalse(net.host_is_public("http://example.org:0/s"))
        with self.assertRaises(net.FetchError):
            net._bare_host("127.0.0.1\\.example.com")


class ItunesDurationTests(unittest.TestCase):
    def test_huge_track_time_does_not_abort_parse(self):
        row = {"trackId": 1, "trackName": "Ep", "collectionName": "Show", "episodeUrl": "https://example.org/a.mp3",
               "trackTimeMillis": 10**400, "releaseDate": "2026-11-01T00:00:00Z"}
        out = topic_search.ItunesPodcastProvider().parse_response({"results": [row, dict(row, trackId=2, trackTimeMillis=60000)]})
        self.assertEqual(len(out), 2)


if __name__ == "__main__":
    unittest.main()
