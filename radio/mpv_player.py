"""Hardened mpv UNIX JSON IPC audio player (ported from Maprisma Radio).

Security invariants:
- Stream URLs are strictly validated (http/https, no control chars, no leading '-').
- mpv never gets a remote URL: every play starts a per-play local relay (``radio/relay.py``) on
  127.0.0.1 and mpv only loads that relay's tokenised URL (via JSON IPC ``loadfile``, never argv).
  The relay fetches upstream through ``net.open_stream`` (public addresses only, pinned, every
  redirect / playlist entry / HLS URI checked) and is stopped on stop, next, error and quit.
- mpv runs with `--no-video --no-config --load-scripts=no --ytdl=no --load-unsafe-playlists=no`,
  ``--http-proxy`` = the relay (any other http request mpv/ffmpeg might make lands on the relay,
  which answers 404), its libcurl backend off (mpv 0.42+, ``--curl-enabled=no
  --curl-max-redirects=0``), only FFmpeg demuxers (``--demuxer=lavf``: mpv's own playlist/EDL/cue
  parsers never run) from a ``format_whitelist`` without DASH/concat/SDP, no redirects
  (``max_redirects=0``) and only the ``http,tcp,crypto`` protocols (``protocol_whitelist``) for both
  the stream and the demuxer, and without proxy variables in its environment.
- IPC socket resides inside a private 0700 runtime directory.
- Reconnects automatically with exponential backoff (2s, 4s, 8s) on live stream drops.
"""

from __future__ import annotations

import array
import json
import math
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import net
from . import relay as relay_mod
from .i18n import N_
from .paths import runtime_dir
from .station import RadioStation, finite_float, is_safe_stream_url, sanitize_text
from .topic_search import AudioContribution

USER_AGENT = "EarthRadioMap/0.7.19"


def _finite_secs(value) -> float | None:
    """A media time from mpv as seconds in [0, MAX_MEDIA_SECS]; None when not a finite number."""
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f):
        return None
    return min(max(0.0, f), MAX_MEDIA_SECS)


def stream_host_check(url: str) -> bool:
    """True when the stream host is public (literal IP or every DNS answer); patched in tests."""
    return net.host_is_public(url, timeout=4.0)


# relay refusal code -> message shown in the transport bar (translated in all 8 languages)
RELAY_ERRORS = {
    "blocked": N_("Blocked stream on a private or unresolvable host"),
    "dash": N_("DASH streams are not supported"),
    "unsupported": N_("Unsupported stream playlist or format"),
    "no_entry": N_("No playable stream in the station's playlist"),
}
RELAY_START_ERROR = N_("Could not start the local stream relay")

# mpv/ffmpeg network options: talk to nothing but the relay (argv is checked by the tests)
_LAVF_LOCKDOWN = "max_redirects=0,protocol_whitelist=[http,tcp,crypto]"
# FFmpeg demuxers mpv/ffmpeg may use: audio containers, MPEG-TS/MP4 (HLS segments) and HLS itself (only ever
# fed the relay's rewritten playlists). No dash, concat, sdp, rtsp, image or other URL-following ones.
_FORMAT_WHITELIST_NAMES = "aac,ac3,aiff,asf,caf,eac3,flac,hls,loas,matroska,mov,mp3,mpegts,ogg,wav,wv"
_FORMAT_WHITELIST = f"format_whitelist=[{_FORMAT_WHITELIST_NAMES}]"
_PROXY_ENV = ("http_proxy", "https_proxy", "all_proxy", "no_proxy", "ftp_proxy")
_curl_support: dict[str, bool] = {}

_FF_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_FF_AUDIO_RE = re.compile(r"Audio:\s*([A-Za-z0-9_+-]+).*?(\d+)\s*kb/s")
_FF_STREAM_TITLE_RE = re.compile(r"^\s*StreamTitle\s*:\s*(.+)$")


def _bounded_stdout(argv: list[str], *, timeout: float, max_bytes: int) -> str:
    """stdout of argv (no shell): at most ``max_bytes`` within ``timeout``, then the process is killed."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            close_fds=True, start_new_session=True)
    box = bytearray()

    def pump() -> None:
        try:
            while len(box) <= max_bytes:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    return
                box.extend(chunk)
        except (OSError, ValueError):
            pass
    t = threading.Thread(target=pump, name="erm-mpv-options", daemon=True)
    t.start()
    t.join(timeout)
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=1.0)
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
    return bytes(box[:max_bytes]).decode("utf-8", "replace")


def mpv_has_curl_options(mpv_bin: str) -> bool:
    """True when this mpv (0.42+) has its own libcurl HTTP backend options. Asked once per binary
    (``mpv --list-options``, 5 s, 1 MiB cap); when the answer cannot be read, assume yes, so the
    backend is switched off rather than left on."""
    cached = _curl_support.get(mpv_bin)
    if cached is not None:
        return cached
    try:
        out = _bounded_stdout([mpv_bin, "--no-config", "--list-options"], timeout=5.0, max_bytes=1 << 20)
        names = {ln.split()[0] for ln in out.splitlines() if ln.startswith(" --")}
        has = "--curl-enabled" in names if names else True
    except (OSError, subprocess.SubprocessError, ValueError):
        has = True
    _curl_support[mpv_bin] = has
    return has

CONNECT_TIMEOUT_SECS = 16.0
MAX_MEDIA_SECS = 7 * 86400.0  # positions/durations beyond a week are not real episodes
MAX_IPC_LINE = 256 * 1024
MAX_RECONNECTS = 3

_STREAM_FILENAME_RE = re.compile(
    r"^(https?://|stream(\.[a-z0-9]+)?$|listen(\.[a-z0-9]+)?$|live(\.[a-z0-9]+)?$|.*?\.(mp3|aac|ogg|opus|m3u8?|pls)$)",
    re.IGNORECASE,
)


def looks_like_stream_filename(text: str) -> bool:
    t = text.strip()
    if not t:
        return True
    return bool(_STREAM_FILENAME_RE.match(t))


@dataclass(frozen=True)
class PlaybackSnapshot:
    status: str = "stopped"  # stopped | connecting | buffering | playing | paused | error
    station: RadioStation | None = None
    stream_title: str = ""
    live_codec: str = ""
    live_bitrate: int = 0
    volume: int = 75
    muted: bool = False
    error_message: str = ""
    is_on_demand: bool = False
    position_sec: float = 0.0
    duration_sec: float = 0.0
    contribution: AudioContribution | None = None

    @property
    def is_active(self) -> bool:
        return self.status in ("connecting", "buffering", "playing")


class MpvPlayer:
    def __init__(
        self,
        *,
        volume: int = 75,
        on_change: Callable[[PlaybackSnapshot], None] | None = None,
        on_eof: Callable[[AudioContribution | None], None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._on_change = on_change
        self._on_eof = on_eof
        self._status = "stopped"
        self._station: RadioStation | None = None
        self._stream_title = ""
        self._live_codec = ""
        self._live_bitrate = 0
        self._volume = max(0, min(100, int(volume)))
        self._muted = False
        self._error_message = ""
        self._is_on_demand = False
        self._position_sec = 0.0
        self._duration_sec = 0.0
        self._contribution: AudioContribution | None = None
        self._file_loaded = False
        self._resume_start_sec = 0.0
        self._last_pos_emit_ts = 0.0
        self._want_playing = False
        self._generation = 0
        self._reconnect_attempts = 0
        self._has_icy_metadata = False
        self._disposed = False

        self._proc: subprocess.Popen | None = None
        self._sock: socket.socket | None = None
        self._reader_thread: threading.Thread | None = None
        self._ff_proc: subprocess.Popen | None = None
        self._sink_proc: subprocess.Popen | None = None
        self._ff_pump_thread: threading.Thread | None = None
        self._ff_err_thread: threading.Thread | None = None
        self._ff_gen = 0
        self._connect_timer: threading.Timer | None = None
        self._reconnect_timer: threading.Timer | None = None
        self._req_id = 1
        self._relay: relay_mod.StreamRelay | None = None
        self._relay_factory = relay_mod.StreamRelay
        self._sock_dir: Path = runtime_dir()
        self._sock_path: Path = self._sock_dir / f"mpv-{os.getpid()}.sock"
        # one mpv start at a time; each start gets its own socket path (rapid clicks, scan mode)
        self._spawn_lock = threading.Lock()
        self._spawn_seq = 0

        self._cleanup_orphan_sockets()

    def snapshot(self) -> PlaybackSnapshot:
        with self._lock:
            return PlaybackSnapshot(
                status=self._status,
                station=self._station,
                stream_title=self._stream_title,
                live_codec=self._live_codec,
                live_bitrate=self._live_bitrate,
                volume=self._volume,
                muted=self._muted,
                error_message=self._error_message,
                is_on_demand=self._is_on_demand,
                position_sec=self._position_sec,
                duration_sec=self._duration_sec,
                contribution=self._contribution,
            )

    def _emit(self) -> None:
        cb = self._on_change
        if cb is not None:
            snap = self.snapshot()
            try:
                cb(snap)
            except Exception:
                pass

    def _cleanup_orphan_sockets(self) -> None:
        try:
            rdir = self._sock_path.parent
            for entry in rdir.iterdir():
                if not entry.name.startswith("mpv-") or not entry.name.endswith(".sock"):
                    continue
                pid_str = entry.name[4:-5].split("-", 1)[0]
                if not (pid_str.isascii() and pid_str.isdigit() and len(pid_str) <= 9):
                    continue
                pid = int(pid_str)
                if pid == os.getpid():
                    continue
                if not Path(f"/proc/{pid}").exists():
                    try:
                        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        s.settimeout(0.3)
                        s.connect(str(entry))
                        s.sendall(b'{"command":["quit"]}\n')
                        s.close()
                    except OSError:
                        pass
                    try:
                        entry.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            pass

    def _cancel_timers_locked(self) -> None:
        if self._connect_timer is not None:
            self._connect_timer.cancel()
            self._connect_timer = None
        if self._reconnect_timer is not None:
            self._reconnect_timer.cancel()
            self._reconnect_timer = None

    def _drop_relay_locked(self) -> None:
        """Stops this play's relay (listener and every open connection, both sides)."""
        relay, self._relay = self._relay, None
        if relay is not None:
            relay.stop()

    @staticmethod
    def mpv_command(mpv_bin: str, volume: int, muted: bool, sock_path: Path, proxy_url: str,
                    curl: bool = True) -> list[str]:
        """mpv's argv: no remote URL, only options that keep it on the local relay.

        mpv 0.42 added a libcurl HTTP backend that follows redirects by itself and ignores the lavf
        options: it is switched off (and its redirects set to 0 as a second guard) whenever this mpv
        has it, so every HTTP request goes through FFmpeg with the lavf restrictions below."""
        curl_opts = ["--curl-enabled=no", "--curl-max-redirects=0"] if curl else []
        return [
            mpv_bin,
            "--idle=yes",
            "--no-video",
            "--sid=no",
            "--no-config",
            "--no-terminal",
            "--ytdl=no",
            "--load-scripts=no",
            "--load-unsafe-playlists=no",
            "--audio-display=no",
            "--force-window=no",
            "--cache=yes",
            "--demuxer-max-bytes=4MiB",
            "--demuxer-readahead-secs=5",
            *curl_opts,
            "--stream-lavf-o=reconnect=1,reconnect_streamed=1,reconnect_delay_max=5,"
            "reconnect_on_network_error=1," + _LAVF_LOCKDOWN,
            "--demuxer=lavf",
            "--demuxer-lavf-o=" + _LAVF_LOCKDOWN + "," + _FORMAT_WHITELIST,
            f"--http-proxy={proxy_url}",
            f"--user-agent={USER_AGENT}",
            f"--volume={volume}",
            f"--mute={'yes' if muted else 'no'}",
            f"--input-ipc-server={sock_path}",
        ]

    @staticmethod
    def mpv_env() -> dict[str, str]:
        return {k: v for k, v in os.environ.items() if k.lower() not in _PROXY_ENV}

    @staticmethod
    def ffmpeg_command(ffmpeg_bin: str, relay_url: str, proxy_url: str,
                       start_sec: float = 0.0) -> list[str]:
        """ffmpeg's argv: no remote URL, same lavf lockdown as mpv, outputs raw 48kHz s16le PCM."""
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-nostdin",
            "-loglevel", "info",
            "-vn",
            "-sn",
            "-dn",
            "-protocol_whitelist", "http,tcp,crypto",
            "-format_whitelist", _FORMAT_WHITELIST_NAMES,
            "-max_redirects", "0",
            "-http_proxy", proxy_url,
            "-user_agent", USER_AGENT,
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
            "-reconnect_on_network_error", "1",
        ]
        if start_sec > 1.0:
            cmd.extend(["-ss", f"{start_sec:.1f}"])
        cmd.extend(["-i", relay_url, "-f", "s16le", "-ac", "2", "-ar", "48000", "pipe:1"])
        return cmd

    @staticmethod
    def audio_sink_command() -> list[str] | None:
        """Stock Omarchy audio sink: PipeWire (pw-play) or ALSA (aplay)."""
        pw = shutil.which("pw-play")
        if pw:
            return [pw, "--raw", "--rate=48000", "--channels=2", "--format=s16", "-"]
        aplay = shutil.which("aplay")
        if aplay:
            return [aplay, "-q", "-f", "S16_LE", "-r", "48000", "-c", "2", "-t", "raw", "-"]
        return None

    @staticmethod
    def _scale_s16le(chunk: bytes, volume: int, muted: bool) -> bytes:
        if muted or volume <= 0:
            return b"\x00" * len(chunk)
        if volume >= 100:
            return chunk
        even_len = len(chunk) - (len(chunk) % 2)
        if even_len <= 0:
            return chunk
        samples = array.array("h")
        samples.frombytes(chunk[:even_len])
        gain = (volume / 100.0) ** 1.5
        scaled = array.array("h", (int(s * gain) for s in samples))
        out = scaled.tobytes()
        return out if even_len == len(chunk) else out + chunk[even_len:]

    def _using_ffmpeg_backend(self) -> bool:
        if shutil.which("mpv") is not None:
            return False
        if shutil.which("ffmpeg") is None:
            return False
        return getattr(self._spawn_and_connect_mpv, "__func__", None) is MpvPlayer._spawn_and_connect_mpv

    def _stop_backend_locked(self) -> None:
        self._send_cmd_locked(["stop"])
        self._teardown_ffmpeg_locked()

    def _teardown_ffmpeg_locked(self) -> None:
        self._ff_gen += 1
        ff_proc, self._ff_proc = self._ff_proc, None
        sink_proc, self._sink_proc = self._sink_proc, None
        for proc in (ff_proc, sink_proc):
            if proc is None:
                continue
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
                threading.Thread(target=self._kill_proc, args=(proc,), daemon=True).start()

    def _spawn_and_connect_mpv(
        self, volume: int, muted: bool, sock_path: Path, proxy_url: str = "http://127.0.0.1:9/"
    ) -> tuple[subprocess.Popen | None, socket.socket | None, str]:
        """Spawn mpv and connect its UNIX IPC socket WITHOUT holding self._lock."""
        mpv_bin = shutil.which("mpv")
        if not mpv_bin:
            return (None, None, "mpv is not installed")

        try:
            sock_path.unlink(missing_ok=True)
        except OSError:
            pass

        cmd = self.mpv_command(mpv_bin, volume, muted, sock_path, proxy_url, curl=mpv_has_curl_options(mpv_bin))
        try:
            proc = subprocess.Popen(
                cmd,
                env=self.mpv_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except OSError:
            return (None, None, "Failed to start mpv")

        deadline = time.monotonic() + 3.0
        connected: socket.socket | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            if sock_path.exists():
                try:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.settimeout(1.0)
                    s.connect(str(sock_path))
                    s.settimeout(None)
                    connected = s
                    break
                except OSError:
                    try:
                        s.close()
                    except OSError:
                        pass
            time.sleep(0.04)

        if connected is None:
            self._kill_proc(proc, sock_path)
            return (None, None, "Could not connect to mpv")
        return (proc, connected, "")

    @staticmethod
    def _kill_proc(proc: subprocess.Popen | None, sock_path: Path | None = None) -> None:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=0.6)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass
        if sock_path is not None:
            try:
                sock_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _send_cmd_locked(self, command: list) -> bool:
        if self._sock is None:
            return False
        self._req_id += 1
        payload = json.dumps({"command": command, "request_id": self._req_id}).encode("utf-8") + b"\n"
        try:
            self._sock.sendall(payload)
            return True
        except OSError:
            return False

    def play(self, station: RadioStation) -> None:
        self._play_internal(
            station,
            is_on_demand=bool(station.is_on_demand),
            contribution=None,
            initial_duration=0.0,
            initial_title="",
        )

    def play_contribution(self, contribution: AudioContribution, *, start_sec: float = 0.0) -> None:
        station = contribution.to_station()
        self._play_internal(
            station,
            is_on_demand=True,
            contribution=contribution,
            initial_duration=float(max(0, contribution.duration_sec)),
            initial_title=contribution.title,
            start_sec=_finite_secs(start_sec) or 0.0,
        )

    def _play_internal(
        self,
        station: RadioStation,
        *,
        is_on_demand: bool,
        contribution: AudioContribution | None,
        initial_duration: float,
        initial_title: str,
        start_sec: float = 0.0,
    ) -> None:
        if not is_safe_stream_url(station.stream_url):
            with self._lock:
                self._cancel_timers_locked()
                self._generation += 1
                self._want_playing = False
                self._file_loaded = False
                self._resume_start_sec = 0.0
                self._stop_backend_locked()
                self._drop_relay_locked()
                self._station = station
                self._is_on_demand = is_on_demand
                self._contribution = contribution
                self._position_sec = 0.0
                self._duration_sec = initial_duration
                self._stream_title = initial_title
                self._live_codec = ""
                self._live_bitrate = 0
                self._has_icy_metadata = False
                self._status = "error"
                self._error_message = N_("Blocked unsafe stream URL")
            self._emit()
            return

        with self._lock:
            self._cancel_timers_locked()
            self._generation += 1
            gen = self._generation
            self._station = station
            self._is_on_demand = is_on_demand
            self._contribution = contribution
            self._file_loaded = False
            self._resume_start_sec = start_sec if is_on_demand else 0.0
            self._position_sec = start_sec if is_on_demand else 0.0
            self._duration_sec = initial_duration
            self._last_pos_emit_ts = 0.0
            self._stream_title = initial_title
            self._live_codec = ""
            self._live_bitrate = 0
            self._has_icy_metadata = False
            self._error_message = ""
            self._want_playing = True
            self._reconnect_attempts = 0
            self._status = "connecting"
            # stop the previous station now, before the background host check: otherwise its
            # IPC events (ICY title, codec, bitrate) would keep arriving and be credited to B
            self._stop_backend_locked()
            self._drop_relay_locked()

        self._emit()
        threading.Thread(
            target=self._start_stream_bg, args=(station, gen), name="mpv-play", daemon=True
        ).start()

    def _start_stream_bg(self, station: RadioStation, gen: int) -> None:
        # Station URLs come from a public directory anyone can edit. This quick pre-check only gives
        # an early, clear error; the policy itself is enforced by the relay on every connection
        # (mpv never connects anywhere but the relay).
        if not stream_host_check(station.stream_url):
            with self._lock:
                if self._disposed or gen != self._generation or not self._want_playing:
                    return
                self._cancel_timers_locked()
                self._want_playing = False
                # the previous station must not keep playing under station B's error
                self._file_loaded = False
                self._resume_start_sec = 0.0
                self._position_sec = 0.0
                self._stop_backend_locked()
                self._drop_relay_locked()
                self._status = "error"
                self._error_message = RELAY_ERRORS["blocked"]
            self._emit()
            return
        holder: list = []
        relay = self._relay_factory(
            station.stream_url, on_error=lambda code: self._on_relay_error(gen, holder[0] if holder else None, code))
        holder.append(relay)
        try:
            relay_url = relay.start()
        except Exception as err:  # noqa: BLE001 - OSError (bind) or RelayRefusal (unsafe URL)
            relay.stop()
            code = getattr(err, "code", "")
            self._fail_play(gen, RELAY_ERRORS.get(code, RELAY_START_ERROR))
            return
        with self._lock:
            if self._disposed or gen != self._generation or not self._want_playing:
                relay.stop()
                return
            self._drop_relay_locked()
            self._relay = relay
        with self._spawn_lock:
            self._start_stream_locked_spawn(station, gen, relay_url, relay.proxy_url)

    def _fail_play(self, gen: int, message: str, relay=None) -> None:
        """Ends play ``gen`` with ``message`` (no reconnect): mpv stopped, relay stopped. With ``relay``,
        only while that relay is still this play's (a replaced relay's late report changes nothing)."""
        with self._lock:
            if self._disposed or gen != self._generation:
                return
            if relay is not None and self._relay is not relay:
                return
            self._cancel_timers_locked()
            self._want_playing = False
            self._generation += 1
            self._file_loaded = False
            self._resume_start_sec = 0.0
            self._stop_backend_locked()
            self._drop_relay_locked()
            self._status = "error"
            self._error_message = message
        self._emit()

    def _on_relay_error(self, gen: int, relay, code: str) -> None:
        """Called on a relay thread when the stream breaks the policy (never raises)."""
        if relay is None:
            return
        try:
            self._fail_play(gen, RELAY_ERRORS.get(code, RELAY_ERRORS["unsupported"]), relay)
        except Exception:  # noqa: BLE001
            pass

    def _start_stream_locked_spawn(self, station: RadioStation, gen: int, relay_url: str = "",
                                   proxy_url: str = "http://127.0.0.1:9/") -> None:
        if self._using_ffmpeg_backend():
            self._start_ffmpeg_locked_spawn(station, gen, relay_url, proxy_url)
            return
        need_spawn = False
        old_proc: subprocess.Popen | None = None
        old_sock: socket.socket | None = None
        with self._lock:
            if self._disposed or gen != self._generation or not self._want_playing:
                return
            if self._proc is None or self._proc.poll() is not None or self._sock is None:
                need_spawn = True
                old_proc, old_sock = self._proc, self._sock
                self._proc = None
                self._sock = None
                vol = self._volume
                muted = self._muted
                old_path = self._sock_path
                self._spawn_seq += 1
                sock_path = self._sock_dir / f"mpv-{os.getpid()}-{self._spawn_seq}.sock"
                self._sock_path = sock_path

        if need_spawn:
            if old_sock is not None:
                try:
                    old_sock.close()
                except OSError:
                    pass
            if old_proc is not None:
                self._kill_proc(old_proc, old_path)
            new_proc, new_sock, err = self._spawn_and_connect_mpv(vol, muted, sock_path, proxy_url)
            failed = False
            with self._lock:
                if self._disposed or gen != self._generation or not self._want_playing:
                    if new_sock is not None:
                        try:
                            new_sock.sendall(b'{"command":["quit"]}\n')
                            new_sock.close()
                        except OSError:
                            pass
                    if new_proc is not None:
                        threading.Thread(target=self._kill_proc, args=(new_proc, sock_path), daemon=True).start()
                    return
                if new_proc is None or new_sock is None:
                    self._status = "error"
                    self._error_message = err or "Could not connect to mpv"
                    self._want_playing = False
                    self._drop_relay_locked()
                    failed = True
                else:
                    self._proc = new_proc
                    self._sock = new_sock
                    for idx, prop in enumerate(
                        (
                            "metadata",
                            "media-title",
                            "paused-for-cache",
                            "core-idle",
                            "audio-codec-name",
                            "audio-bitrate",
                            "time-pos",
                            "duration",
                        ),
                        start=1,
                    ):
                        self._send_cmd_locked(["observe_property", idx, prop])
                    self._reader_thread = threading.Thread(
                        target=self._ipc_reader, args=(new_sock, gen), name="mpv-ipc-reader", daemon=True
                    )
                    self._reader_thread.start()
            if failed:
                self._emit()   # outside the lock, like every other emit
                return

        with self._lock:
            if self._disposed or gen != self._generation or not self._want_playing:
                return
            self._send_cmd_locked(["set_property", "volume", self._volume])
            self._send_cmd_locked(["set_property", "mute", self._muted])
            self._send_cmd_locked(["set_property", "pause", False])
            if self._is_on_demand and self._resume_start_sec > 1.0:
                self._send_cmd_locked(["set_property", "start", f"{self._resume_start_sec:.1f}"])
            else:
                self._send_cmd_locked(["set_property", "start", "none"])
            if not relay_url or self._relay is None:
                return
            # any http request mpv/ffmpeg makes goes to this play's relay (which only serves its routes)
            self._send_cmd_locked(["set_property", "options/http-proxy", proxy_url])
            ok = self._send_cmd_locked(["loadfile", relay_url, "replace"])
            if ok:
                self._connect_timer = threading.Timer(
                    CONNECT_TIMEOUT_SECS, self._on_connect_timeout, args=(gen,)
                )
                self._connect_timer.daemon = True
                self._connect_timer.start()
            else:
                self._schedule_reconnect_locked(gen)
        if not ok:
            self._emit()   # outside the lock

    def _on_connect_timeout(self, gen: int) -> None:
        with self._lock:
            if self._disposed or gen != self._generation or not self._want_playing:
                return
            if self._status in ("connecting", "buffering"):
                self._stop_backend_locked()
                self._drop_relay_locked()
                self._schedule_reconnect_locked(gen, reason="Connection timed out")
        self._emit()

    def _start_ffmpeg_locked_spawn(self, station: RadioStation, gen: int, relay_url: str,
                                   proxy_url: str) -> None:
        ffmpeg_bin = shutil.which("ffmpeg")
        sink_cmd = self.audio_sink_command()
        if not ffmpeg_bin or not sink_cmd:
            with self._lock:
                if self._disposed or gen != self._generation or not self._want_playing:
                    return
                self._status = "error"
                self._error_message = "Audio player (mpv or ffmpeg) is not installed"
                self._want_playing = False
                self._drop_relay_locked()
            self._emit()
            return

        with self._lock:
            if self._disposed or gen != self._generation or not self._want_playing:
                return
            if not relay_url or self._relay is None:
                return
            self._teardown_ffmpeg_locked()
            ff_gen = self._ff_gen
            start_sec = self._resume_start_sec if (self._is_on_demand and self._resume_start_sec > 1.0) else 0.0

        ff_cmd = self.ffmpeg_command(ffmpeg_bin, relay_url, proxy_url, start_sec=start_sec)
        env = self.mpv_env()
        sink_proc: subprocess.Popen | None = None
        try:
            sink_proc = subprocess.Popen(
                sink_cmd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
            ff_proc = subprocess.Popen(
                ff_cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=True,
                start_new_session=True,
            )
        except OSError:
            if sink_proc is not None:
                self._kill_proc(sink_proc)
            with self._lock:
                if self._disposed or gen != self._generation or not self._want_playing:
                    return
                self._status = "error"
                self._error_message = "Failed to start ffmpeg"
                self._want_playing = False
                self._drop_relay_locked()
            self._emit()
            return

        with self._lock:
            if self._disposed or gen != self._generation or not self._want_playing or ff_gen != self._ff_gen:
                self._kill_proc(ff_proc)
                self._kill_proc(sink_proc)
                return
            self._ff_proc = ff_proc
            self._sink_proc = sink_proc
            self._connect_timer = threading.Timer(
                CONNECT_TIMEOUT_SECS, self._on_connect_timeout, args=(gen,)
            )
            self._connect_timer.daemon = True
            self._connect_timer.start()
            self._ff_pump_thread = threading.Thread(
                target=self._ffmpeg_pump,
                args=(ff_proc, sink_proc, gen, ff_gen, start_sec),
                name="ffmpeg-pcm-pump",
                daemon=True,
            )
            self._ff_err_thread = threading.Thread(
                target=self._ffmpeg_stderr_reader,
                args=(ff_proc, gen, ff_gen),
                name="ffmpeg-stderr-reader",
                daemon=True,
            )
            self._ff_pump_thread.start()
            self._ff_err_thread.start()

    def _ffmpeg_pump(self, ff_proc: subprocess.Popen, sink_proc: subprocess.Popen,
                     gen: int, ff_gen: int, start_sec: float) -> None:
        stdout = ff_proc.stdout
        sink_in = sink_proc.stdin
        bytes_written = 0
        was_loaded = False
        pending = b""
        try:
            while stdout is not None and sink_in is not None:
                chunk = stdout.read(16384)
                if not chunk:
                    break
                data = pending + chunk
                frame_rem = len(data) % 4
                if frame_rem:
                    pending = data[-frame_rem:]
                    data = data[:-frame_rem]
                else:
                    pending = b""
                if not data:
                    continue
                emit_now = False
                with self._lock:
                    if self._disposed or gen != self._generation or ff_gen != self._ff_gen or not self._want_playing:
                        break
                    vol = self._volume
                    muted = self._muted
                    if not was_loaded:
                        was_loaded = True
                        self._file_loaded = True
                        self._status = "playing"
                        self._reconnect_attempts = 0
                        if self._connect_timer is not None:
                            self._connect_timer.cancel()
                            self._connect_timer = None
                        emit_now = True
                scaled = self._scale_s16le(data, vol, muted)
                try:
                    sink_in.write(scaled)
                    sink_in.flush()
                except OSError:
                    break
                bytes_written += len(data)
                if self._is_on_demand:
                    pos = min(start_sec + bytes_written / (48000.0 * 4.0), MAX_MEDIA_SECS)
                    with self._lock:
                        if self._disposed or gen != self._generation or ff_gen != self._ff_gen:
                            break
                        prev_sec = int(self._position_sec)
                        self._position_sec = pos
                        now_mono = time.monotonic()
                        if int(pos) != prev_sec or (now_mono - self._last_pos_emit_ts) >= 0.5:
                            self._last_pos_emit_ts = now_mono
                            emit_now = True
                if emit_now:
                    self._emit()
        except (OSError, ValueError):
            pass

        if sink_in is not None:
            try:
                sink_in.close()
            except OSError:
                pass
        if stdout is not None:
            try:
                stdout.close()
            except OSError:
                pass
        try:
            ff_proc.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            pass
        if ff_proc.poll() is None:
            self._kill_proc(ff_proc)
        try:
            sink_proc.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            pass
        if sink_proc.poll() is None:
            self._kill_proc(sink_proc)

        changed = False
        eof_fired = False
        eof_contribution: AudioContribution | None = None
        with self._lock:
            if self._ff_proc is ff_proc:
                self._ff_proc = None
            if self._sink_proc is sink_proc:
                self._sink_proc = None
            if not self._disposed and gen == self._generation and ff_gen == self._ff_gen:
                self._file_loaded = False
                rc = ff_proc.poll()
                at_end = self._duration_sec > 0.0 and self._position_sec >= self._duration_sec - 1.0
                if rc == 0 and self._is_on_demand and self._want_playing and (was_loaded or at_end or start_sec > 0.0):
                    premature_drop = (
                        was_loaded
                        and self._duration_sec > 30.0
                        and self._position_sec > 0.0
                        and (self._duration_sec - self._position_sec) > 15.0
                    )
                    if premature_drop:
                        self._resume_start_sec = self._position_sec
                        self._schedule_reconnect_locked(gen)
                        changed = True
                    else:
                        self._cancel_timers_locked()
                        self._want_playing = False
                        self._resume_start_sec = 0.0
                        self._drop_relay_locked()
                        self._status = "stopped"
                        if self._duration_sec > 0.0:
                            self._position_sec = self._duration_sec
                        eof_fired = True
                        eof_contribution = self._contribution
                        changed = True
                elif self._want_playing and self._relay is not None:
                    if self._is_on_demand and self._position_sec > 1.0:
                        self._resume_start_sec = self._position_sec
                    self._schedule_reconnect_locked(gen)
                    changed = True
                elif not self._want_playing:
                    self._drop_relay_locked()
        if changed:
            self._emit()
        if eof_fired and self._on_eof is not None:
            try:
                self._on_eof(eof_contribution)
            except Exception:
                pass

    def _ffmpeg_stderr_reader(self, ff_proc: subprocess.Popen, gen: int, ff_gen: int) -> None:
        stderr = ff_proc.stderr
        if stderr is None:
            return
        buf = bytearray()
        skipping = False
        try:
            while True:
                chunk = stderr.read1(4096) if hasattr(stderr, "read1") else stderr.read(4096)
                if not chunk:
                    break
                buf += chunk
                while True:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        if len(buf) > MAX_IPC_LINE:
                            buf.clear()
                            skipping = True
                        break
                    line = bytes(buf[:nl])
                    del buf[: nl + 1]
                    if skipping:
                        skipping = False
                        continue
                    if len(line) > MAX_IPC_LINE:
                        continue
                    self._handle_ffmpeg_stderr_line(line.decode("utf-8", "replace"), gen, ff_gen)
        except (OSError, ValueError):
            pass
        finally:
            try:
                stderr.close()
            except OSError:
                pass

    def _handle_ffmpeg_stderr_line(self, line: str, gen: int, ff_gen: int) -> None:
        changed = False
        with self._lock:
            if self._disposed or gen != self._generation or ff_gen != self._ff_gen:
                return
            dur_m = _FF_DURATION_RE.search(line)
            if dur_m and self._is_on_demand:
                try:
                    dur = int(dur_m.group(1)) * 3600 + int(dur_m.group(2)) * 60 + float(dur_m.group(3))
                except ValueError:
                    dur = 0.0
                dur_clean = _finite_secs(dur)
                if dur_clean and dur_clean > 0.0 and abs(dur_clean - self._duration_sec) >= 0.5:
                    self._duration_sec = dur_clean
                    changed = True
            aud_m = _FF_AUDIO_RE.search(line)
            if aud_m:
                codec = sanitize_text(aud_m.group(1), 16).upper()
                if codec and codec != self._live_codec:
                    self._live_codec = codec
                    changed = True
                try:
                    kbps = max(0, min(100_000, int(aud_m.group(2))))
                except ValueError:
                    kbps = 0
                if kbps != self._live_bitrate:
                    self._live_bitrate = kbps
                    changed = True
            st_m = _FF_STREAM_TITLE_RE.match(line)
            if st_m and not self._is_on_demand:
                title = sanitize_text(st_m.group(1), 180)
                if title:
                    self._has_icy_metadata = True
                    if title != self._stream_title:
                        self._stream_title = title
                        changed = True
        if changed:
            self._emit()

    def pause(self) -> None:
        with self._lock:
            self._cancel_timers_locked()
            self._want_playing = False
            if (
                self._is_on_demand
                and self._file_loaded
                and self._sock is not None
                and self._status in ("playing", "buffering")
            ):
                self._send_cmd_locked(["set_property", "pause", True])
                self._status = "paused"
            else:
                self._generation += 1
                self._file_loaded = False
                self._stop_backend_locked()
                self._drop_relay_locked()
                if self._station is not None:
                    self._status = "paused"
                else:
                    self._status = "stopped"
        self._emit()

    def resume(self) -> None:
        with self._lock:
            if self._status in ("connecting", "buffering", "playing"):
                return
            if (
                self._is_on_demand
                and self._status == "paused"
                and self._file_loaded
                and self._sock is not None
                and self._proc is not None
                and self._proc.poll() is None
            ):
                self._want_playing = True
                if self._send_cmd_locked(["set_property", "pause", False]):
                    self._status = "playing"
                    resumed_in_place = True
                else:
                    resumed_in_place = False
            else:
                resumed_in_place = False
            contrib = self._contribution
            st = self._station
            resume_pos = self._position_sec if self._status == "paused" else 0.0
        if resumed_in_place:
            self._emit()
            return
        if contrib is not None:
            self.play_contribution(contrib, start_sec=resume_pos)
        elif st is not None:
            self.play(st)

    def toggle_play_pause(self) -> None:
        with self._lock:
            active = self._status in ("connecting", "buffering", "playing")
            has_media = self._station is not None or self._contribution is not None
        if active:
            self.pause()
        elif has_media:
            self.resume()

    def seek(self, seconds: float) -> bool:
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or not math.isfinite(seconds):
            return False
        restart_contrib: AudioContribution | None = None
        target = 0.0
        with self._lock:
            if not self._is_on_demand or self._status not in ("playing", "paused", "buffering"):
                return False
            target = min(max(0.0, float(seconds)), MAX_MEDIA_SECS)
            if self._duration_sec > 0.0:
                target = min(target, max(0.0, self._duration_sec - 0.05))
            if self._ff_proc is not None or (self._sock is None and self._using_ffmpeg_backend() and self._contribution is not None):
                if self._status != "paused" and self._contribution is None:
                    return False
                self._position_sec = target
                self._resume_start_sec = target
                self._last_pos_emit_ts = time.monotonic()
                if self._status == "paused":
                    ok = True
                else:
                    restart_contrib = self._contribution
                    ok = True
            else:
                if not self._file_loaded or self._sock is None:
                    return False
                ok = self._send_cmd_locked(["seek", target, "absolute"])
                if ok:
                    self._position_sec = target
                    self._last_pos_emit_ts = time.monotonic()
        if restart_contrib is not None:
            self.play_contribution(restart_contrib, start_sec=target)
            return True
        if ok:
            self._emit()
        return ok

    def seek_relative(self, delta: float) -> bool:
        if not isinstance(delta, (int, float)) or isinstance(delta, bool) or not math.isfinite(delta):
            return False
        restart_contrib: AudioContribution | None = None
        target = 0.0
        with self._lock:
            if not self._is_on_demand or self._status not in ("playing", "paused", "buffering"):
                return False
            target = min(max(0.0, self._position_sec + float(delta)), MAX_MEDIA_SECS)
            if self._duration_sec > 0.0:
                target = min(target, max(0.0, self._duration_sec - 0.05))
            if self._ff_proc is not None or (self._sock is None and self._using_ffmpeg_backend() and self._contribution is not None):
                if self._status != "paused" and self._contribution is None:
                    return False
                self._position_sec = target
                self._resume_start_sec = target
                self._last_pos_emit_ts = time.monotonic()
                if self._status == "paused":
                    ok = True
                else:
                    restart_contrib = self._contribution
                    ok = True
            else:
                if not self._file_loaded or self._sock is None:
                    return False
                ok = self._send_cmd_locked(["seek", float(delta), "relative"])
                if ok:
                    self._position_sec = target
                    self._last_pos_emit_ts = time.monotonic()
        if restart_contrib is not None:
            self.play_contribution(restart_contrib, start_sec=target)
            return True
        if ok:
            self._emit()
        return ok

    def stop(self) -> None:
        with self._lock:
            self._cancel_timers_locked()
            self._want_playing = False
            self._file_loaded = False
            self._resume_start_sec = 0.0
            self._generation += 1
            self._stop_backend_locked()
            self._send_cmd_locked(["set_property", "pause", False])
            self._drop_relay_locked()
            self._status = "stopped"
            self._position_sec = 0.0
            self._stream_title = ""
            self._live_codec = ""
            self._live_bitrate = 0
            self._has_icy_metadata = False
            self._error_message = ""
        self._emit()

    def update_station_label(self, uuid: str, nickname: str) -> bool:
        """Update the custom display name of the active station in place (e.g. after favorite rename)."""
        changed = False
        with self._lock:
            if self._station is not None and self._station.uuid == uuid:
                self._station = self._station.with_custom_name(nickname)
                changed = True
        if changed:
            self._emit()
        return changed

    def set_volume(self, volume: int) -> None:
        vol = max(0, min(100, int(volume)))
        with self._lock:
            self._volume = vol
            self._send_cmd_locked(["set_property", "volume", vol])
        self._emit()

    def set_muted(self, muted: bool) -> None:
        with self._lock:
            self._muted = bool(muted)
            self._send_cmd_locked(["set_property", "mute", self._muted])
        self._emit()

    def _schedule_reconnect_locked(self, gen: int, *, reason: str = "Stream unavailable") -> None:
        if self._disposed or not self._want_playing or self._station is None:
            return
        self._cancel_timers_locked()
        if self._reconnect_attempts >= MAX_RECONNECTS:
            self._want_playing = False
            self._generation += 1
            self._stop_backend_locked()
            self._drop_relay_locked()
            self._status = "error"
            self._error_message = reason
            return
        self._reconnect_attempts += 1
        self._drop_relay_locked()   # the reconnect starts a fresh relay
        delay = float(1 << self._reconnect_attempts)  # 2s, 4s, 8s
        self._status = "buffering"
        st = self._station
        self._reconnect_timer = threading.Timer(delay, self._do_reconnect, args=(st, gen))
        self._reconnect_timer.daemon = True
        self._reconnect_timer.start()

    def _do_reconnect(self, station: RadioStation, gen: int) -> None:
        with self._lock:
            if self._disposed or gen != self._generation or not self._want_playing:
                return
            self._status = "connecting"
        self._emit()
        self._start_stream_bg(station, gen)

    def _ipc_reader(self, sock: socket.socket, _gen: int) -> None:
        # mpv relays stream metadata (ICY/Vorbis tags) as JSON lines: cap each line, never let a
        # malformed one end this thread.
        buf = bytearray()
        skipping = False
        try:
            while True:
                chunk = sock.recv(16384)
                if not chunk:
                    break
                buf += chunk
                while True:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        if len(buf) > MAX_IPC_LINE:
                            buf.clear()
                            skipping = True
                        break
                    line = bytes(buf[:nl])
                    del buf[: nl + 1]
                    if skipping:
                        skipping = False
                        continue
                    if len(line) > MAX_IPC_LINE:
                        continue
                    try:
                        self._handle_ipc_line(line)
                    except Exception:  # noqa: BLE001 - one bad line must not stop playback updates
                        pass
        except OSError:
            pass
        with self._lock:
            if self._sock is sock:
                self._sock = None
                if self._want_playing and not self._disposed:
                    self._schedule_reconnect_locked(self._generation)
                    changed = True
                else:
                    self._drop_relay_locked()   # mpv gone while paused: nothing left to relay
                    changed = False
            else:
                changed = False
        if changed:
            self._emit()

    def _handle_ipc_line(self, raw_line: bytes) -> None:
        try:
            msg = json.loads(raw_line.decode("utf-8", "replace"))
        except (ValueError, RecursionError):
            return
        if not isinstance(msg, dict):
            return
        event = msg.get("event")
        changed = False
        eof_fired = False
        eof_contribution: AudioContribution | None = None
        with self._lock:
            if event == "property-change":
                name = msg.get("name")
                data = msg.get("data")
                if name == "metadata" and isinstance(data, dict):
                    if not self._is_on_demand:
                        title = ""
                        saw_icy_key = False
                        for key in ("icy-title", "ICY-TITLE", "StreamTitle", "streamtitle"):
                            if key in data:
                                saw_icy_key = True
                                if isinstance(data.get(key), str) and data[key].strip():
                                    title = sanitize_text(data[key], 180)
                                    break
                        if not title:
                            artist = sanitize_text(data.get("artist") or "", 90)
                            song = sanitize_text(data.get("title") or "", 90)
                            if artist and song:
                                title = f"{artist} – {song}"
                            elif song:
                                title = song
                        if title:
                            self._has_icy_metadata = True
                            if title != self._stream_title:
                                self._stream_title = title
                                changed = True
                        elif saw_icy_key and self._stream_title:
                            self._stream_title = ""
                            changed = True
                elif name == "media-title" and isinstance(data, str):
                    if not self._is_on_demand:
                        cleaned = sanitize_text(data, 180)
                        if (
                            not self._has_icy_metadata
                            and cleaned
                            and not looks_like_stream_filename(cleaned)
                            and cleaned != self._stream_title
                        ):
                            self._stream_title = cleaned
                            changed = True
                elif name == "audio-codec-name" and isinstance(data, str):
                    codec = sanitize_text(data, 16).upper()
                    if codec != self._live_codec:
                        self._live_codec = codec
                        changed = True
                elif (
                    name == "audio-bitrate"
                    and not isinstance(data, str)
                    and finite_float(data) is not None    # a 309-digit int: no OverflowError
                ):
                    kbps = max(0, min(100_000, int(round(finite_float(data) / 1000.0))))
                    if kbps != self._live_bitrate:
                        self._live_bitrate = kbps
                        changed = True
                elif name == "time-pos" and isinstance(data, (int, float)) and not isinstance(data, bool):
                    if self._is_on_demand and _finite_secs(data) is not None:
                        pos = _finite_secs(data)
                        prev_sec = int(self._position_sec)
                        self._position_sec = pos
                        now_mono = time.monotonic()
                        if int(pos) != prev_sec or (now_mono - self._last_pos_emit_ts) >= 0.5:
                            self._last_pos_emit_ts = now_mono
                            changed = True
                elif name == "duration" and isinstance(data, (int, float)) and not isinstance(data, bool):
                    if self._is_on_demand and (_finite_secs(data) or 0.0) > 0.0:
                        dur = _finite_secs(data)
                        if abs(dur - self._duration_sec) >= 0.5:
                            self._duration_sec = dur
                            changed = True
                elif name == "paused-for-cache" and isinstance(data, bool):
                    if self._want_playing:
                        new_st = "buffering" if data else "playing"
                        if new_st != self._status:
                            self._status = new_st
                            if new_st == "playing":
                                self._reconnect_attempts = 0
                                if self._connect_timer:
                                    self._connect_timer.cancel()
                                    self._connect_timer = None
                            changed = True
                elif name == "core-idle" and data is False and self._want_playing:
                    self._file_loaded = True
                    if self._status in ("connecting", "buffering"):
                        self._status = "playing"
                        self._reconnect_attempts = 0
                        if self._connect_timer:
                            self._connect_timer.cancel()
                            self._connect_timer = None
                        changed = True
            elif event == "file-loaded" and self._want_playing:
                self._file_loaded = True
            elif event == "playback-restart" and self._want_playing:
                self._file_loaded = True
                self._status = "playing"
                self._reconnect_attempts = 0
                if self._connect_timer:
                    self._connect_timer.cancel()
                    self._connect_timer = None
                changed = True
            elif event == "end-file":
                reason = msg.get("reason")
                was_loaded = self._file_loaded
                self._file_loaded = False
                if reason == "eof" and self._is_on_demand and self._want_playing and was_loaded:
                    premature_drop = (
                        self._duration_sec > 30.0
                        and self._position_sec > 0.0
                        and (self._duration_sec - self._position_sec) > 15.0
                    )
                    if premature_drop:
                        self._resume_start_sec = self._position_sec
                        self._schedule_reconnect_locked(self._generation)
                        changed = True
                    else:
                        self._cancel_timers_locked()
                        self._want_playing = False
                        self._resume_start_sec = 0.0
                        self._drop_relay_locked()   # episode finished: nothing left to relay
                        self._status = "stopped"
                        if self._duration_sec > 0.0:
                            self._position_sec = self._duration_sec
                        eof_fired = True
                        eof_contribution = self._contribution
                        changed = True
                elif reason in ("error", "eof") and not self._want_playing:
                    self._drop_relay_locked()   # paused episode ended (seek to the end, error)
                elif reason in ("error", "eof") and self._want_playing and self._relay is not None:
                    # (no relay: the next play is still in its host check; this is the old file's end)
                    if self._is_on_demand and self._position_sec > 1.0:
                        self._resume_start_sec = self._position_sec
                    self._schedule_reconnect_locked(self._generation)
                    changed = True
        if changed:
            self._emit()
        if eof_fired and self._on_eof is not None:
            try:
                self._on_eof(eof_contribution)
            except Exception:
                pass

    def _teardown_process_locked(self) -> None:
        self._teardown_ffmpeg_locked()
        if self._sock is not None:
            try:
                self._sock.sendall(b'{"command":["quit"]}\n')
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.6)
                except Exception:
                    try:
                        proc.kill()
                    except OSError:
                        pass
        try:
            self._sock_path.unlink(missing_ok=True)
        except OSError:
            pass

    def dispose(self) -> None:
        with self._lock:
            self._disposed = True
            self._want_playing = False
            self._cancel_timers_locked()
            self._drop_relay_locked()
            self._teardown_process_locked()
            self._status = "stopped"
