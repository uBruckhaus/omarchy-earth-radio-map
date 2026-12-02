"""Security tests for URL validation, tile cache hardening, private file I/O, and BarWidget.qml."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

import pidfile
from radio.mpv_player import MpvPlayer
from radio.paths import (
    atomic_write_bytes,
    atomic_write_json,
    is_private_dir,
    read_json_file,
    read_regular_nofollow,
)
from radio.station import MAX_URL_LENGTH, RadioStation, is_safe_stream_url
from radio.stores import FavoritesStore, LastStationStore, SettingsStore
from radio.tile_cache import TILE_TTL_SECONDS, TileFetcher, is_valid_image_bytes

import struct

# Minimal valid 256x256 PNG header (IHDR) and 256x256 JPEG header (SOF0)
PNG_SAMPLE = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 256, 256) + b"\x08\x02\x00\x00\x00" + b"\x00" * 16
PNG_BOMB = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 10000, 10000) + b"\x08\x02\x00\x00\x00" + b"\x00" * 16
JPEG_SAMPLE = b"\xff\xd8\xff\xc0" + struct.pack(">HBHH", 11, 8, 256, 256) + b"\x00" * 16
JPEG_BOMB = b"\xff\xd8\xff\xc0" + struct.pack(">HBHH", 11, 8, 4096, 4096) + b"\x00" * 16


class TestHostileStreamURLs(unittest.TestCase):
    HOSTILE_URLS = (
        "-https://example.com/stream.mp3",
        "--vf=lavfi=[testsrc]",
        "-",
        "file:///etc/passwd",
        "file://localhost/etc/shadow",
        "javascript:alert(1)",
        "JAVASCRIPT:void(0)",
        "data:audio/mpeg;base64,AAAA",
        "ftp://example.com/stream.mp3",
        "avdevice://lavfi:sine",
        "edl://http://example.com",
        "https://example.com/stream\n--eval=bad",
        "https://example.com/stream\r\nHeader: injected",
        "https://example.com/stream\x00.mp3",
        "https://example.com/stream\x1f.mp3",
        "https://example.com/stream\x7f.mp3",
        "https://example.com/stream\tfoo",
        "https://example.com/stream with spaces",
        "https://example.com/" + ("a" * (MAX_URL_LENGTH + 1)),
        "http:///no-host",
        "https://",
        "",
        "http://localhost/stream.mp3",
        "http://sub.localhost/stream.mp3",
        "http://nas.local/stream.mp3",
        "http://127.0.0.1:8080/stream.mp3",
        "http://192.168.1.5/stream.mp3",
        "http://10.0.0.1/stream.mp3",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]:8000/stream.mp3",
        "http://[::ffff:127.0.0.1]/stream.mp3",
    )

    def test_unicode_superscript_digits_in_station_numbers(self) -> None:
        st = RadioStation.from_api_dict(
            {
                "stationuuid": "u-1",
                "name": "Unicode",
                "url_resolved": "https://stream.example.org/live.mp3",
                "bitrate": "²",
                "votes": "³",
                "clickcount": "¹",
            }
        )
        self.assertIsNotNone(st)
        assert st is not None
        self.assertEqual(st.bitrate, 0)
        self.assertEqual(st.votes, 0)
        self.assertEqual(st.click_count, 0)

    def test_tile_decompression_bombs_rejected(self) -> None:
        self.assertTrue(is_valid_image_bytes(PNG_SAMPLE))
        self.assertTrue(is_valid_image_bytes(JPEG_SAMPLE))
        self.assertFalse(is_valid_image_bytes(PNG_BOMB))
        self.assertFalse(is_valid_image_bytes(JPEG_BOMB))

    def test_is_safe_stream_url_rejects_all_hostile_inputs(self) -> None:
        for url in self.HOSTILE_URLS:
            self.assertFalse(is_safe_stream_url(url), f"Hostile URL accepted: {url!r}")
        self.assertFalse(is_safe_stream_url(None))  # type: ignore[arg-type]
        self.assertFalse(is_safe_stream_url(123))  # type: ignore[arg-type]

    def test_station_from_api_dict_drops_hostile_urls(self) -> None:
        for url in self.HOSTILE_URLS:
            st = RadioStation.from_api_dict(
                {"stationuuid": "hostile-1", "name": "Evil", "url_resolved": url}
            )
            self.assertIsNone(st, f"from_api_dict accepted hostile URL: {url!r}")

    def test_mpv_player_blocks_hostile_url_without_spawning(self) -> None:
        player = MpvPlayer()
        try:
            for url in ("-https://example.com/a", "file:///etc/passwd", "javascript:alert(1)"):
                st = RadioStation.create(uuid="bad", name="Bad", stream_url=url)
                player.play(st)
                snap = player.snapshot()
                self.assertEqual(snap.status, "error")
                self.assertIn("unsafe", snap.error_message.lower())
                self.assertIsNone(player._proc)
        finally:
            player.dispose()

    def test_mpv_player_hardening_flags_present(self) -> None:
        src = (ROOT / "radio" / "mpv_player.py").read_text(encoding="utf-8")
        for flag in (
            "--no-video",
            "--no-config",
            "--ytdl=no",
            "--load-scripts=no",
            "--load-unsafe-playlists=no",
        ):
            self.assertIn(flag, src)


class TestTileCacheSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cache_root = Path(self._tmp.name)
        self.fetcher = TileFetcher(cache_root=self.cache_root)

    def tearDown(self) -> None:
        self.fetcher.shutdown()
        self._tmp.cleanup()

    def test_path_traversal_and_invalid_skin_rejected(self) -> None:
        for bad_skin in ("../etc", "dark/../../etc", "dark/../osm", "", "custom", "dark\x00"):
            with self.assertRaises(ValueError):
                self.fetcher.tile_path(bad_skin, "base", 2, 1, 1)
            self.assertIsNone(self.fetcher.read_cached(bad_skin, "base", 2, 1, 1))
            self.assertIsNone(self.fetcher.request_tile(bad_skin, "base", 2, 1, 1))

        for bad_layer in ("../base", "labels", "", "overlay/.."):
            with self.assertRaises(ValueError):
                self.fetcher.tile_path("dark", bad_layer, 2, 1, 1)

    def test_out_of_range_zoom_and_coords_rejected(self) -> None:
        for z, x, y in (
            (-1, 0, 0),
            (20, 0, 0),
            (2, 0, -1),
            (2, 0, 4),
            (0, 0, 1),
        ):
            with self.assertRaises(ValueError):
                self.fetcher.tile_path("dark", "base", z, x, y)
            self.assertIsNone(self.fetcher.read_cached("dark", "base", z, x, y))

        with self.assertRaises(ValueError):
            self.fetcher.tile_path("dark", "base", "2", 0, 0)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            self.fetcher.tile_path("dark", "base", 2, 1.5, 0)  # type: ignore[arg-type]

        # Valid path stays strictly inside cache_root
        p = self.fetcher.tile_path("dark", "base", 3, -1, 2)
        self.assertTrue(p.resolve().is_relative_to(self.cache_root.resolve()))
        self.assertEqual(p, self.cache_root / "esri_dark" / "3" / "7" / "2.tile")

    def test_cache_folders_per_tile_source(self) -> None:
        # Satellite and Hybrid share the imagery cache; labels get their own folder
        self.assertEqual(self.fetcher.tile_path("hybrid", "base", 3, 1, 2).parts[-4], "satellite")
        self.assertEqual(self.fetcher.tile_path("satellite", "base", 3, 1, 2).parts[-4], "satellite")
        self.assertEqual(self.fetcher.tile_path("hybrid", "overlay", 3, 1, 2).parts[-4], "esri_places")
        self.assertEqual(self.fetcher.tile_path("light", "overlay", 3, 1, 2).parts[-4], "esri_light_labels")

    def test_legacy_carto_cache_is_removed(self) -> None:
        from radio.tile_cache import remove_legacy_cache_dirs
        old = self.cache_root / "voyager" / "2" / "1"
        old.mkdir(parents=True)
        (old / "0.tile").write_bytes(b"x")
        keep = self.cache_root / "osm" / "2" / "1"
        keep.mkdir(parents=True)
        (keep / "0.tile").write_bytes(b"x")
        outside = self.cache_root / "elsewhere"
        outside.mkdir()
        (outside / "1.tile").write_bytes(b"x")
        (self.cache_root / "light").symlink_to(outside)  # never followed
        remove_legacy_cache_dirs(self.cache_root)
        self.assertFalse((self.cache_root / "voyager").exists())
        self.assertTrue((keep / "0.tile").exists())
        self.assertTrue((outside / "1.tile").exists())

    def test_image_magic_bytes_validation(self) -> None:
        self.assertTrue(is_valid_image_bytes(PNG_SAMPLE))
        self.assertTrue(is_valid_image_bytes(JPEG_SAMPLE))
        for bad in (
            b"",
            b"\x89PNG\r\n\x1a\n",  # too short (< 16 bytes)
            b"<html><body>404 Not Found</body></html>",
            b"<svg xmlns='http://www.w3.org/2000/svg'></svg>",
            b'{"error":"rate limited"}',
            b"GIF89a" + b"\x00" * 32,
            b"\x00" * 64,
        ):
            self.assertFalse(is_valid_image_bytes(bad), f"Accepted bad image bytes: {bad!r}")

    def test_read_cached_rejects_bad_magic_symlinks_and_expired(self) -> None:
        tile_path = self.fetcher.tile_path("dark", "base", 2, 1, 1)
        tile_path.parent.mkdir(parents=True, exist_ok=True)

        # Bad magic bytes on disk -> rejected
        tile_path.write_bytes(b"<html>not an image</html>")
        self.assertIsNone(self.fetcher.read_cached("dark", "base", 2, 1, 1))

        # Valid PNG -> accepted
        tile_path.write_bytes(PNG_SAMPLE)
        self.assertEqual(self.fetcher.read_cached("dark", "base", 2, 1, 1), PNG_SAMPLE)

        # Expired TTL -> rejected
        old = time.time() - TILE_TTL_SECONDS - 60
        os.utime(tile_path, (old, old))
        self.assertIsNone(self.fetcher.read_cached("dark", "base", 2, 1, 1))

        # Symlink -> rejected (O_NOFOLLOW)
        target = self.cache_root / "secret.png"
        target.write_bytes(PNG_SAMPLE)
        tile_path.unlink()
        tile_path.symlink_to(target)
        self.assertIsNone(self.fetcher.read_cached("dark", "base", 2, 1, 1))


class TestFilePermissionsAndNoFollow(unittest.TestCase):
    def test_atomic_writes_enforce_0600_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bpath = root / "raw.bin"
            jpath = root / "data.json"
            atomic_write_bytes(bpath, b"hello", mode=0o600)
            atomic_write_json(jpath, {"ok": True}, mode=0o600)

            self.assertEqual(stat.S_IMODE(os.lstat(bpath).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.lstat(jpath).st_mode), 0o600)

            # Stores also write with 0o600
            s_path = root / "settings.json"
            f_path = root / "favorites.json"
            l_path = root / "last.json"
            SettingsStore(path=s_path).save()
            FavoritesStore(path=f_path).save()
            LastStationStore(path=l_path).save(
                RadioStation.create(uuid="x", name="X", stream_url="https://ex.com/s")
            )
            for p in (s_path, f_path, l_path):
                self.assertEqual(stat.S_IMODE(os.lstat(p).st_mode), 0o600, f"Bad perms on {p}")

    def test_read_regular_nofollow_rejects_symlink_dir_and_oversize(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real = root / "real.json"
            real.write_text('{"a": 1}', encoding="utf-8")
            self.assertEqual(read_regular_nofollow(real), b'{"a": 1}')
            self.assertEqual(read_json_file(real), {"a": 1})

            # Symlink must be rejected
            link = root / "link.json"
            link.symlink_to(real)
            self.assertIsNone(read_regular_nofollow(link))
            self.assertIsNone(read_json_file(link))

            # Directory must be rejected
            sub = root / "subdir"
            sub.mkdir()
            self.assertIsNone(read_regular_nofollow(sub))

            # Oversize file must be rejected
            self.assertIsNone(read_regular_nofollow(real, max_bytes=3))

    def test_is_private_dir_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            priv = root / "priv"
            priv.mkdir(mode=0o700)
            os.chmod(priv, 0o700)
            self.assertTrue(is_private_dir(priv))
            self.assertTrue(pidfile.is_private_dir(priv))

            pub = root / "pub"
            pub.mkdir()
            os.chmod(pub, 0o755)
            self.assertFalse(is_private_dir(pub))
            self.assertFalse(pidfile.is_private_dir(pub))

            link = root / "link"
            link.symlink_to(priv)
            self.assertFalse(is_private_dir(link))
            self.assertFalse(pidfile.is_private_dir(link))

            reg = root / "file"
            reg.write_text("hi", encoding="utf-8")
            os.chmod(reg, 0o600)
            self.assertFalse(is_private_dir(reg))
            self.assertFalse(pidfile.is_private_dir(reg))


class TestBarWidgetQmlSanitization(unittest.TestCase):
    def setUp(self) -> None:
        self.qml = (ROOT / "BarWidget.qml").read_text(encoding="utf-8")

    def test_qml_static_security_invariants(self) -> None:
        # cleanText must exist and strip markup/control chars
        self.assertIn("function cleanText(raw, limit)", self.qml)
        self.assertIn(r"/[<>&\u0000-\u001f\u007f-\u009f]/g", self.qml)
        # Strict pid integer and starttime numeric regex validation
        self.assertIn("Number.isInteger(data.pid) && data.pid > 0", self.qml)
        self.assertIn("/^[0-9]{1,20}$/.test(data.starttime)", self.qml)
        # No shell string interpolation in execDetached
        self.assertNotIn("sh -c", self.qml)
        self.assertNotIn("bash -c", self.qml)

    def test_qml_cleanText_and_readStatus_behavior(self) -> None:
        # Extract the exact JS functions from BarWidget.qml
        m_clean = re.search(r"function cleanText\(raw, limit\)\s*\{.*?\n  \}", self.qml, re.S)
        m_status = re.search(r"function readStatus\(text\)\s*\{.*?\n  \}", self.qml, re.S)
        m_proc = re.search(r"function readProc\(text\)\s*\{.*?\n  \}", self.qml, re.S)
        self.assertIsNotNone(m_clean)
        self.assertIsNotNone(m_status)
        self.assertIsNotNone(m_proc)
        assert m_clean and m_status and m_proc

        node = shutil.which("node")
        if not node:
            self.skipTest("node not available to execute extracted BarWidget.qml JS functions")

        harness = f"""
const root = {{
  playing: false,
  connecting: false,
  station: "",
  title: "",
  statusPid: "",
  statusStart: "",
  processAlive: true,
}};
let reloaded = 0;
const procFile = {{ reload() {{ reloaded++; }} }};

{m_clean.group(0)}
{m_status.group(0)}
{m_proc.group(0)}

const results = {{
  nonString: cleanText(12345, 50),
  xss: cleanText("<b>Rock & Roll</b>\\x00\\x1b\\x7f\\u0085Live", 120),
  truncated: cleanText("a".repeat(200), 12),
}};

readStatus(JSON.stringify({{
  running: true,
  playing: true,
  connecting: false,
  station: "<img src=x>FIP & Co\\n",
  title: "Track\\x07 <script>1</script>",
  pid: 4242,
  starttime: "987654321",
}}));
results.validState = {{ ...root, reloaded }};

// Hostile pid & starttime injection must be neutralized
readStatus(JSON.stringify({{
  running: true,
  playing: true,
  station: "OK",
  title: "OK",
  pid: "../123",
  starttime: "123;rm -rf /",
}}));
results.hostilePid = {{ statusPid: root.statusPid, statusStart: root.statusStart }};

// Malformed JSON must reset safely
readStatus("not valid json {{{{");
results.malformed = {{ playing: root.playing, station: root.station, statusPid: root.statusPid }};

// readProc matches field[19] after last ')' even when comm contains ')'
root.statusStart = "555123";
const fields = Array(25).fill("0");
fields[0] = "S";
fields[19] = "555123";
readProc("4242 (py)thon) " + fields.join(" "));
results.procMatch = root.processAlive;
fields[19] = "999999";
readProc("4242 (py)thon) " + fields.join(" "));
results.procMismatch = root.processAlive;

console.log(JSON.stringify(results));
"""
        proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=True, timeout=5)
        out = json.loads(proc.stdout)
        self.assertEqual(out["nonString"], "")
        self.assertEqual(out["xss"], "bRock  Roll/bLive")
        self.assertEqual(out["truncated"], "a" * 12)
        self.assertTrue(out["validState"]["playing"])
        self.assertEqual(out["validState"]["station"], "img src=xFIP  Co")
        self.assertEqual(out["validState"]["title"], "Track script1/script")
        self.assertEqual(out["validState"]["statusPid"], "4242")
        self.assertEqual(out["validState"]["statusStart"], "987654321")
        self.assertEqual(out["validState"]["reloaded"], 1)
        self.assertEqual(out["hostilePid"]["statusPid"], "")
        self.assertEqual(out["hostilePid"]["statusStart"], "")
        self.assertFalse(out["malformed"]["playing"])
        self.assertEqual(out["malformed"]["station"], "")
        self.assertEqual(out["malformed"]["statusPid"], "")
        self.assertTrue(out["procMatch"])
        self.assertFalse(out["procMismatch"])


    def test_qml_readSchedules_hostile_input(self) -> None:
        m_clean = re.search(r"function cleanText\(raw, limit\)\s*\{.*?\n  \}", self.qml, re.S)
        m_sched = re.search(r"function readSchedules\(text\)\s*\{.*?\n  \}", self.qml, re.S)
        m_when = re.search(r"function schedWhen\(epoch\)\s*\{.*?\n  \}", self.qml, re.S)
        self.assertIsNotNone(m_clean)
        self.assertIsNotNone(m_sched)
        self.assertIsNotNone(m_when)
        assert m_clean and m_sched and m_when
        self.assertIn('path: root.configDir + "/schedules.json"', self.qml)
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available to execute extracted BarWidget.qml JS functions")
        harness = f"""
const NOW = 1796212800;
Date.now = () => NOW * 1000;
const root = {{ schedPending: 0, schedNextEpoch: 0, schedNextName: "",
  t(key) {{ return key === "days" ? "Mon,Tue,Wed,Thu,Fri,Sat,Sun" : key; }} }};
{m_clean.group(0)}
{m_sched.group(0)}
{m_when.group(0)}
const st = (name, extra) => Object.assign({{ name: name, url: "https://x.example/s" }}, extra || {{}});
const out = {{}};
const snap = () => ({{ n: root.schedPending, at: root.schedNextEpoch, name: root.schedNextName }});

readSchedules(JSON.stringify({{ version: 1, paused: false, entries: [
  {{ enabled: true, next_fire_epoch: NOW + 7200, station: st("<b>Later</b>") }},
  {{ enabled: true, next_fire_epoch: NOW + 600, station: st("Dlf\\u0000<script>&", {{ custom_name: "" }}) }},
  {{ enabled: false, next_fire_epoch: NOW + 60, station: st("Off") }},
  {{ enabled: true, next_fire_epoch: NOW - 5, station: st("Past") }},
  {{ enabled: "true", next_fire_epoch: NOW + 30, station: st("StringBool") }},
  {{ enabled: true, next_fire_epoch: "123", station: st("StringEpoch") }},
  {{ enabled: true, next_fire_epoch: 1e300, station: st("Huge") }},
  {{ enabled: true, next_fire_epoch: NOW + 99.5, station: st("Float") }},
  {{ enabled: true, next_fire_epoch: NOW + 900, station: "evil" }},
  null, 7, "x"
] }}));
out.valid = snap();
readSchedules(JSON.stringify({{ paused: true, entries: [{{ enabled: true, next_fire_epoch: NOW + 60, station: st("A") }}] }}));
out.paused = snap();
readSchedules("{{ not json");
out.malformed = snap();
readSchedules(JSON.stringify({{ entries: {{ length: 5 }} }}));
out.notArray = snap();
const many = [];
for (let i = 0; i < 500; i++) many.push({{ enabled: true, next_fire_epoch: NOW + 100 + i, station: st("S" + i) }});
readSchedules(JSON.stringify({{ entries: many }}));
out.capped = snap();
readSchedules(JSON.stringify({{ entries: [{{ enabled: true, next_fire_epoch: NOW + 60, station: {{ name: {{}}, custom_name: ["x"] }} }}] }}));
out.weirdName = snap();
out.when = schedWhen(NOW + 600);
out.whenBad = schedWhen("1");
console.log(JSON.stringify(out));
"""
        env = dict(os.environ, TZ="UTC")
        proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=True, timeout=5, env=env)
        out = json.loads(proc.stdout)
        self.assertEqual(out["valid"], {"n": 3, "at": 1796212800 + 600, "name": "Dlfscript"})
        self.assertEqual(out["paused"], {"n": 0, "at": 0, "name": ""})
        self.assertEqual(out["malformed"], {"n": 0, "at": 0, "name": ""})
        self.assertEqual(out["notArray"], {"n": 0, "at": 0, "name": ""})
        self.assertEqual(out["capped"]["n"], 100)
        self.assertEqual(out["capped"]["name"], "S0")
        self.assertEqual(out["weirdName"], {"n": 1, "at": 1796212800 + 60, "name": ""})
        self.assertRegex(out["when"], r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d\d:\d\d$")
        self.assertEqual(out["whenBad"], "")


if __name__ == "__main__":
    unittest.main()
