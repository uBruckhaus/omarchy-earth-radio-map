"""Regression tests for the first marketplace pre-review (agy r1): hostile metadata, playlists, API data."""

from __future__ import annotations

import json
import socket
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio import mpv_player, playlist_io, radio_browser  # noqa: E402
from radio.station import is_safe_stream_url  # noqa: E402


class MpvIpcReaderTests(unittest.TestCase):
    def test_huge_line_and_bad_values_do_not_stop_the_reader(self):
        player = mpv_player.MpvPlayer()
        seen = []
        player._handle_ipc_line_orig = player._handle_ipc_line
        a, b = socket.socketpair()

        def feed():
            b.sendall(b'{"event":"property-change","name":"metadata","data":{"icy-title":"' + b"x" * 600_000 + b'"}}\n')
            b.sendall(b"[" * 50_000 + b"\n")
            b.sendall(b'{"event":"property-change","name":"audio-bitrate","data":1e999}\n')
            b.sendall(b'{"event":"property-change","name":"audio-bitrate","data":true}\n')
            b.sendall(b'{"event":"property-change","name":"audio-codec-name","data":"mp3"}\n')
            b.close()

        orig = player._handle_ipc_line

        def spy(line):
            seen.append(len(line))
            return orig(line)

        player._handle_ipc_line = spy
        t = threading.Thread(target=feed)
        t.start()
        player._ipc_reader(a, 0)
        t.join()
        self.assertTrue(all(n <= mpv_player.MAX_IPC_LINE for n in seen))
        self.assertEqual(player.snapshot().live_codec, "MP3")
        self.assertEqual(player.snapshot().live_bitrate, 0)
        a.close()


class PlaylistTests(unittest.TestCase):
    def test_pls_with_superscript_and_huge_keys(self):
        text = "[playlist]\nFile²=https://example.org/a.mp3\nFile" + "9" * 5000 + "=https://example.org/b.mp3\nFile1=https://example.org/c.mp3\n"
        urls = [s.stream_url for s in playlist_io.parse_pls(text)]
        self.assertEqual(urls[0], "https://example.org/c.mp3")
        self.assertEqual(len(urls), 3)

    def test_deep_json_playlist(self):
        self.assertEqual(playlist_io.parse_playlist_text("[" * 100_000, filename="x.json"), [])


class RadioBrowserCapsTests(unittest.TestCase):
    def _entry(self, i):
        return {"stationuuid": f"00000000-0000-0000-0000-{i:012d}", "name": f"S{i}",
                "url_resolved": f"https://example.org/{i}.mp3", "geo_lat": 10.0, "geo_long": 10.0}

    def test_mirror_ignoring_limit_is_capped(self):
        c = radio_browser.RadioBrowserClient(cache_path=Path("/nonexistent/x.json"))
        flood = [self._entry(i) for i in range(500)]
        with mock.patch.object(c, "_get_json", return_value=flood), mock.patch.object(c, "save_cached_catalog"):
            self.assertLessEqual(len(c.fetch_world_catalog(geo_limit=50, top_limit=20)), 70)
            self.assertLessEqual(len(c.search_remote("jazz", limit=30)), 30 + 10)

    def test_click_report_only_for_real_uuids(self):
        c = radio_browser.RadioBrowserClient(cache_path=Path("/nonexistent/x.json"))
        with mock.patch.object(c, "_get_json") as get:
            for uid in ("..", "custom-abc", "seed-dlf-de", "topic-1", "a/b", "private-id"):
                c.report_click(uid)
            get.assert_not_called()
            c.report_click("96062a7b-0601-11e8-ae97-52543be04c81")
            get.assert_called_once()


class StreamUrlTests(unittest.TestCase):
    def test_stricter_url_rules(self):
        for url in ("http://[64:ff9b::a00:1]/s", "http://[fe80::1%25eth0]/s", "http://nas.lan/s",
                    "http://box.home.arpa/s", "http://user:pw@example.org/s", "http://example.org/\u0085s",
                    "http://100.64.0.1/s", "http://router.internal/s"):
            self.assertFalse(is_safe_stream_url(url), url)
        self.assertTrue(is_safe_stream_url("https://icecast.radiofrance.fr/fip-midfi.mp3"))


if __name__ == "__main__":
    unittest.main()
