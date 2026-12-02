"""Regression tests for the 0.5.3 review Lows fixed in 0.5.4."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

import corners
from radio import mpv_player
from radio.station import RadioStation

try:
    from ui import favorites_panel
except (ImportError, ValueError):  # no GTK 4 in this environment
    favorites_panel = None

UUID_A = "11111111-2222-3333-4444-5555555555aa"
UUID_B = "11111111-2222-3333-4444-5555555555bb"


def _station(uuid: str, **extra) -> RadioStation:
    data = {
        "stationuuid": uuid, "name": f"Station {uuid[-2:]}",
        "url_resolved": "https://example.org/stream", "geo_lat": 52.5, "geo_long": 13.4,
    }
    data.update(extra)
    return RadioStation.from_api_dict(data)


class _FakeSock:
    def __init__(self) -> None:
        self.sent: list[list] = []

    def sendall(self, payload: bytes) -> None:
        self.sent.append(json.loads(payload)["command"])

    def close(self) -> None:
        pass


@unittest.skipIf(favorites_panel is None, "GTK 4 not available")
class HeardTimeLabelTests(unittest.TestCase):
    def _in_tz(self, tz: str) -> None:
        old = os.environ.get("TZ")
        os.environ["TZ"] = tz
        time.tzset()

        def restore():
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()
        self.addCleanup(restore)

    def test_year_9999_end_in_utc_plus_14_does_not_raise(self):
        self._in_tz("Etc/GMT-14")       # POSIX sign: this is UTC+14
        # the store clamps to 253402300799 (9999-12-31 23:59:59 UTC) = year 10000 locally
        self.assertRegex(favorites_panel.heard_time_label(253402300799), r"^\d\d:\d\d$")
        self.assertRegex(favorites_panel.heard_time_label(10 ** 30), r"^\d\d:\d\d$")

    def test_zero_and_negative_give_no_label(self):
        self.assertEqual(favorites_panel.heard_time_label(0), "")
        self.assertEqual(favorites_panel.heard_time_label(-5), "")

    def test_conversion_error_gives_no_label(self):
        with mock.patch.object(favorites_panel.datetime, "datetime") as dt:
            dt.fromtimestamp.side_effect = OSError("bad time")
            self.assertEqual(favorites_panel.heard_time_label(1_700_000_000), "")


class StopBeforeHostCheckTests(unittest.TestCase):
    def test_previous_station_is_stopped_before_the_host_check(self):
        player = mpv_player.MpvPlayer()
        sock = _FakeSock()
        with player._lock:              # station A is playing in a running mpv
            player._sock = sock
            player._station = _station(UUID_A)
            player._status = "playing"
            player._file_loaded = True
            player._stream_title = "A - Song"
        seen_at_check: list[list] = []
        release = threading.Event()

        def slow_check(url):
            seen_at_check.extend(sock.sent)
            release.wait(3)
            return False
        with mock.patch.object(mpv_player, "stream_host_check", side_effect=slow_check), \
                mock.patch.object(player, "_spawn_and_connect_mpv",
                                  side_effect=AssertionError("mpv must not load B")):
            player.play(_station(UUID_B, url_resolved="https://b.example/stream"))
            self.assertIn(["stop"], sock.sent)     # sent synchronously, before the check thread
            deadline = time.monotonic() + 3
            while not seen_at_check and time.monotonic() < deadline:
                time.sleep(0.01)
            release.set()
        self.assertIn(["stop"], seen_at_check)
        self.assertEqual(player.snapshot().station.uuid, UUID_B)


class BoundedOutputEofTests(unittest.TestCase):
    def test_output_kept_when_process_exits_shortly_after_closing_stdout(self):
        out = corners.bounded_output(["sh", "-c", "printf ok; exec >&-; sleep 0.2; exit 0"], timeout=2.0)
        self.assertEqual(out, "ok")

    def test_failing_exit_after_eof_still_gives_empty(self):
        out = corners.bounded_output(["sh", "-c", "printf ok; exec >&-; sleep 0.1; exit 3"], timeout=2.0)
        self.assertEqual(out, "")

    def test_hung_process_after_eof_is_killed_within_the_deadline(self):
        start = time.monotonic()
        out = corners.bounded_output(["sh", "-c", "printf ok; exec >&-; sleep 30"], timeout=1.0)
        self.assertEqual(out, "")
        self.assertLess(time.monotonic() - start, 2.5)


class LuaRoundingHugeTests(unittest.TestCase):
    def _lua(self, text: str) -> Path:
        d = tempfile.mkdtemp()
        path = Path(d) / "looknfeel.lua"
        path.write_text(text, encoding="utf-8")
        self.addCleanup(lambda: (path.unlink(), os.rmdir(d)))
        return path

    def test_5000_digit_rounding_is_ignored(self):
        self.assertIsNone(corners.lua_rounding(self._lua("rounding = " + "9" * 5000 + "\n")))

    def test_7_digit_rounding_is_not_truncated(self):
        self.assertIsNone(corners.lua_rounding(self._lua("rounding = 1234567\n")))

    def test_normal_value_after_a_huge_one(self):
        path = self._lua("rounding = " + "9" * 5000 + "\nrounding = 10\n")
        self.assertEqual(corners.lua_rounding(path), 10)


if __name__ == "__main__":
    unittest.main()
