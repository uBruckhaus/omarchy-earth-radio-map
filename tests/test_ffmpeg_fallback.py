"""Tests for the stock-Omarchy ffmpeg + pw-play/aplay playback fallback in radio/mpv_player.py."""

from __future__ import annotations

import array
import http.server
import io
import shutil
import struct
import sys
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

from radio import mpv_player
from radio.mpv_player import MpvPlayer
from radio.station import RadioStation
from radio.topic_search import AudioContribution


def _make_wav_bytes(duration_sec: float = 0.25, rate: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        nframes = int(duration_sec * rate)
        wf.writeframes(struct.pack("<" + "h" * nframes, *([1000] * nframes)))
    return buf.getvalue()


class FfmpegFallbackUnitTests(unittest.TestCase):
    def test_ffmpeg_command_lockdown_and_seek(self) -> None:
        cmd = MpvPlayer.ffmpeg_command(
            "/usr/bin/ffmpeg",
            "http://127.0.0.1:9999/r/1/tok/stream.mp3",
            "http://127.0.0.1:9999",
            start_sec=42.5,
        )
        self.assertEqual(cmd[0], "/usr/bin/ffmpeg")
        self.assertIn("-protocol_whitelist", cmd)
        self.assertEqual(cmd[cmd.index("-protocol_whitelist") + 1], "http,tcp,crypto")
        self.assertIn("-format_whitelist", cmd)
        self.assertNotIn("dash", cmd[cmd.index("-format_whitelist") + 1])
        self.assertIn("-max_redirects", cmd)
        self.assertEqual(cmd[cmd.index("-max_redirects") + 1], "0")
        self.assertIn("-http_proxy", cmd)
        self.assertEqual(cmd[cmd.index("-http_proxy") + 1], "http://127.0.0.1:9999")
        self.assertIn("-ss", cmd)
        self.assertEqual(cmd[cmd.index("-ss") + 1], "42.5")
        self.assertEqual(cmd[-1], "pipe:1")

        cmd_no_seek = MpvPlayer.ffmpeg_command(
            "/usr/bin/ffmpeg",
            "http://127.0.0.1:9999/r/1/tok/stream.mp3",
            "http://127.0.0.1:9999",
            start_sec=0.5,
        )
        self.assertNotIn("-ss", cmd_no_seek)

    def test_audio_sink_preference(self) -> None:
        with mock.patch("radio.mpv_player.shutil.which", side_effect=lambda x: f"/usr/bin/{x}" if x in ("pw-play", "aplay") else None):
            cmd = MpvPlayer.audio_sink_command()
            self.assertIsNotNone(cmd)
            self.assertEqual(cmd[0], "/usr/bin/pw-play")

        with mock.patch("radio.mpv_player.shutil.which", side_effect=lambda x: "/usr/bin/aplay" if x == "aplay" else None):
            cmd = MpvPlayer.audio_sink_command()
            self.assertIsNotNone(cmd)
            self.assertEqual(cmd[0], "/usr/bin/aplay")

        with mock.patch("radio.mpv_player.shutil.which", return_value=None):
            self.assertIsNone(MpvPlayer.audio_sink_command())

    def test_scale_s16le(self) -> None:
        raw = array.array("h", [10000, -10000, 4000, -4000]).tobytes()
        self.assertEqual(MpvPlayer._scale_s16le(raw, 100, False), raw)
        self.assertEqual(MpvPlayer._scale_s16le(raw, 0, False), b"\x00" * len(raw))
        self.assertEqual(MpvPlayer._scale_s16le(raw, 80, True), b"\x00" * len(raw))

        half = MpvPlayer._scale_s16le(raw, 50, False)
        out = array.array("h")
        out.frombytes(half)
        self.assertGreater(out[0], 0)
        self.assertLess(out[0], 10000)
        self.assertLess(out[1], 0)
        self.assertGreater(out[1], -10000)

    def test_using_ffmpeg_backend_selection(self) -> None:
        player = MpvPlayer()
        try:
            with mock.patch("radio.mpv_player.shutil.which", side_effect=lambda x: f"/usr/bin/{x}" if x in ("mpv", "ffmpeg") else None):
                self.assertFalse(player._using_ffmpeg_backend())
            with mock.patch("radio.mpv_player.shutil.which", side_effect=lambda x: "/usr/bin/ffmpeg" if x == "ffmpeg" else None):
                self.assertTrue(player._using_ffmpeg_backend())
            with mock.patch("radio.mpv_player.shutil.which", return_value=None):
                self.assertFalse(player._using_ffmpeg_backend())
        finally:
            player.dispose()

    def test_stderr_metadata_and_sanitization(self) -> None:
        player = MpvPlayer()
        try:
            player._generation = 1
            player._ff_gen = 1
            player._is_on_demand = False
            player._handle_ffmpeg_stderr_line("  Stream #0:0: Audio: mp3 (mp3float), 44100 Hz, stereo, fltp, 128 kb/s", 1, 1)
            player._handle_ffmpeg_stderr_line("    StreamTitle     : <b>Artist</b> - Song\x00\x07", 1, 1)
            snap = player.snapshot()
            self.assertEqual(snap.live_codec, "MP3")
            self.assertEqual(snap.live_bitrate, 128)
            self.assertNotIn("\x00", snap.stream_title)
            self.assertIn("Artist", snap.stream_title)

            player._is_on_demand = True
            player._handle_ffmpeg_stderr_line("  Duration: 00:02:30.50, start: 0.000000, bitrate: 128 kb/s", 1, 1)
            self.assertAlmostEqual(player.snapshot().duration_sec, 150.5, places=1)
        finally:
            player.dispose()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("cat"), "ffmpeg and cat required")
    def test_end_to_end_playback_without_mpv(self) -> None:
        wav_bytes = _make_wav_bytes(duration_sec=0.5, rate=8000)

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav_bytes)))
                self.end_headers()
                self.wfile.write(wav_bytes)

            def log_message(self, *_args) -> None:
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        port = srv.server_address[1]

        playing_ev = threading.Event()
        eof_ev = threading.Event()

        def on_change(snap) -> None:
            if snap.status == "playing":
                playing_ev.set()

        class _FakeRelay:
            def __init__(self, _url: str, on_error=None) -> None:
                self.proxy_url = f"http://127.0.0.1:{port}"
                self.stopped = False

            def start(self) -> str:
                return f"http://127.0.0.1:{port}/ep1.wav"

            def stop(self) -> None:
                self.stopped = True

        player = MpvPlayer(volume=50, on_change=on_change, on_eof=lambda _c: eof_ev.set())
        player._relay_factory = _FakeRelay
        contrib = AudioContribution(
            id="ep-1",
            title="Episode 1",
            broadcaster="Test Broadcaster",
            audio_url="https://stream.example/ep1.wav",
            duration_sec=1,
        )

        real_which = shutil.which
        try:
            with (
                mock.patch("radio.mpv_player.shutil.which", side_effect=lambda n: None if n == "mpv" else real_which(n)),
                mock.patch.object(MpvPlayer, "audio_sink_command", return_value=[real_which("cat")]),
                mock.patch.object(mpv_player, "stream_host_check", return_value=True),
            ):
                player.play_contribution(contrib)
                self.assertTrue(playing_ev.wait(timeout=5.0), f"status={player.snapshot().status} err={player.snapshot().error_message}")
                self.assertTrue(eof_ev.wait(timeout=5.0))
        finally:
            player.dispose()
            srv.shutdown()
            srv.server_close()

    def test_no_sink_sets_error_state(self) -> None:
        player = MpvPlayer()
        try:
            with (
                mock.patch("radio.mpv_player.shutil.which", side_effect=lambda n: "/usr/bin/ffmpeg" if n == "ffmpeg" else None),
                mock.patch.object(MpvPlayer, "audio_sink_command", return_value=None),
                mock.patch.object(mpv_player, "stream_host_check", return_value=True),
            ):
                class _StubRelay:
                    def __init__(self, _url: str, on_error=None) -> None:
                        self.proxy_url = "http://127.0.0.1:9"
                    def start(self) -> str:
                        return "http://127.0.0.1:9/r/1/t/s.mp3"
                    def stop(self) -> None:
                        pass
                player._relay_factory = _StubRelay
                st = RadioStation(uuid="s1", name="Test", stream_url="https://stream.example/a.mp3")
                player.play(st)
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and player.snapshot().status != "error":
                    time.sleep(0.02)
                self.assertEqual(player.snapshot().status, "error")
                self.assertIn("not installed", player.snapshot().error_message)
        finally:
            player.dispose()

    @unittest.skipUnless(shutil.which("python3") and shutil.which("cat"), "python3 and cat required")
    def test_stop_does_not_block_on_stalled_ffmpeg(self) -> None:
        py = shutil.which("python3")
        cat = shutil.which("cat")
        player = MpvPlayer()
        try:
            class _StubRelay:
                def __init__(self, _url: str, on_error=None) -> None:
                    self.proxy_url = "http://127.0.0.1:9"
                def start(self) -> str:
                    return "http://127.0.0.1:9/r/1/t/s.mp3"
                def stop(self) -> None:
                    pass
            player._relay_factory = _StubRelay
            with (
                mock.patch("radio.mpv_player.shutil.which", side_effect=lambda n: py if n == "ffmpeg" else None),
                mock.patch.object(MpvPlayer, "ffmpeg_command", return_value=[py, "-c", "import time; time.sleep(10)"]),
                mock.patch.object(MpvPlayer, "audio_sink_command", return_value=[cat]),
                mock.patch.object(mpv_player, "stream_host_check", return_value=True),
            ):
                st = RadioStation(uuid="s2", name="Stall", stream_url="https://stream.example/stall.mp3")
                player.play(st)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and player._ff_proc is None:
                    time.sleep(0.02)
                self.assertIsNotNone(player._ff_proc)
                t0 = time.monotonic()
                player.stop()
                self.assertLess(time.monotonic() - t0, 1.0)
                self.assertEqual(player.snapshot().status, "stopped")
        finally:
            player.dispose()

    def test_pause_and_seek_on_demand_ffmpeg(self) -> None:
        player = MpvPlayer()
        try:
            contrib = AudioContribution(
                id="ep-2",
                title="Episode 2",
                broadcaster="Test",
                audio_url="https://stream.example/ep2.mp3",
                duration_sec=120,
            )
            with mock.patch("radio.mpv_player.shutil.which", side_effect=lambda n: "/usr/bin/ffmpeg" if n == "ffmpeg" else None):
                player._station = contrib.to_station()
                player._contribution = contrib
                player._is_on_demand = True
                player._duration_sec = 120.0
                player._status = "playing"
                player._want_playing = True
                player.pause()
                self.assertEqual(player.snapshot().status, "paused")
                self.assertTrue(player.seek(45.0))
                self.assertAlmostEqual(player.snapshot().position_sec, 45.0)
                self.assertAlmostEqual(player._resume_start_sec, 45.0)
                with mock.patch.object(player, "play_contribution") as mock_play:
                    player.resume()
                    mock_play.assert_called_once_with(contrib, start_sec=45.0)
        finally:
            player.dispose()

    def test_zero_pcm_seek_at_end_fires_eof_not_error(self) -> None:
        eof_items: list = []
        player = MpvPlayer(on_eof=lambda c: eof_items.append(c))
        try:
            contrib = AudioContribution(
                id="ep-eof",
                title="Episode EOF",
                broadcaster="Test",
                audio_url="https://stream.example/eof.mp3",
                duration_sec=60,
            )

            class _FakePipe:
                def __init__(self, data: bytes = b"") -> None:
                    self._buf = io.BytesIO(data)
                def read(self, n: int = -1) -> bytes:
                    return self._buf.read(n)
                def write(self, _d: bytes) -> int:
                    return len(_d)
                def flush(self) -> None:
                    pass
                def close(self) -> None:
                    pass

            class _FakeProc:
                def __init__(self) -> None:
                    self.stdout = _FakePipe(b"")
                    self.stdin = _FakePipe(b"")
                def poll(self) -> int:
                    return 0
                def wait(self, timeout: float = 1.0) -> int:
                    return 0

            ff = _FakeProc()
            sink = _FakeProc()
            player._station = contrib.to_station()
            player._contribution = contrib
            player._is_on_demand = True
            player._duration_sec = 60.0
            player._position_sec = 60.0
            player._want_playing = True
            player._generation = 1
            player._ff_gen = 1
            player._ff_proc = ff  # type: ignore[assignment]
            player._sink_proc = sink  # type: ignore[assignment]

            player._ffmpeg_pump(ff, sink, 1, 1, 59.95)  # type: ignore[arg-type]
            self.assertEqual(player.snapshot().status, "stopped")
            self.assertEqual(eof_items, [contrib])
        finally:
            player.dispose()


if __name__ == "__main__":
    unittest.main()
