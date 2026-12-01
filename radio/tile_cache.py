"""Async rate-limited tile fetcher & disk cache for OpenStreetMap & map skins.

Security & policy invariants:
- Strictly allowlisted tile URLs from radio.map_skins (no user-provided URLs).
- Rejects cross-host or non-HTTPS redirects.
- Cache paths are constructed exclusively from validated skin id + integer z/x/y.
- Validates PNG/JPEG magic bytes AND pixel dimensions (<= 512x512) before saving
  or returning bytes (blocks decompression bombs).
- Limits concurrent connections to at most 2 per host (OSM tile usage policy).
- Uses a generation counter so panned/zoomed off-screen tiles are dropped immediately.
- Honors disk TTL (14 days) and prunes cache when exceeding MAX_CACHED_FILES.
"""

from __future__ import annotations

import collections
import http.client
import os
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from .map_skins import SKIN_BY_ID, format_tile_url
from .paths import atomic_write_bytes, read_regular_nofollow, tiles_cache_dir

USER_AGENT = "EarthRadioMap/0.2.0 (Omarchy Plugin; https://github.com/uBruckhaus/omarchy-earth-radio-map)"
MAX_TILE_BYTES = 1024 * 1024  # 1 MiB
MAX_TILE_DIM = 512
TILE_TTL_SECONDS = 14 * 24 * 3600
MAX_CACHED_FILES = 2500
MAX_CONCURRENT_PER_HOST = 2
WORKER_COUNT = 4


class _NoExternalRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        orig = urllib.parse.urlparse(req.full_url)
        dest = urllib.parse.urlparse(newurl)
        if dest.scheme.lower() != "https" or (dest.hostname or "").lower() != (orig.hostname or "").lower():
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_TILE_OPENER = urllib.request.build_opener(_NoExternalRedirect())


def _parse_jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    """Extract (width, height) from JPEG SOF marker without decoding pixel data."""
    if len(data) < 4 or data[0:2] != b"\xff\xd8":
        return None
    i = 2
    n = len(data)
    while i + 3 < n:
        if data[i] != 0xFF:
            return None
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            return None
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if i + 2 > n:
            return None
        seg_len = struct.unpack(">H", data[i : i + 2])[0]
        if seg_len < 2 or i + seg_len > n:
            return None
        # SOF0..SOF3, SOF5..SOF7, SOF9..SOF11, SOF13..SOF15
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if seg_len < 7:
                return None
            h, w = struct.unpack(">HH", data[i + 3 : i + 7])
            return (w, h)
        i += seg_len
    return None


def image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Return (width, height) for valid PNG or JPEG header bytes, else None."""
    if len(data) < 24:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return (w, h)
    if data.startswith(b"\xff\xd8\xff"):
        return _parse_jpeg_dimensions(data)
    return None


def is_valid_image_bytes(data: bytes) -> bool:
    """Check PNG/JPEG magic bytes and enforce tile pixel dimensions <= 512x512."""
    if len(data) < 24 or len(data) > MAX_TILE_BYTES:
        return False
    dims = image_dimensions(data)
    if dims is None:
        return False
    w, h = dims
    return 1 <= w <= MAX_TILE_DIM and 1 <= h <= MAX_TILE_DIM


# Folders of tile sources that were dropped; CARTO now only answers with an
# "API key required" placeholder image, so those cached tiles are useless.
LEGACY_CACHE_DIRS = ("dark", "voyager", "light", "hybrid_labels")


def remove_legacy_cache_dirs(cache_root: Path) -> None:
    """Delete cached *.tile files (and then empty folders) of dropped tile sources."""
    for name in LEGACY_CACHE_DIRS:
        top = cache_root / name
        try:
            if not os.path.isdir(top) or os.path.islink(top):
                continue
            for root, dirs, files in os.walk(top, topdown=False, followlinks=False):
                for fname in files:
                    if fname.endswith(".tile"):
                        try:
                            os.unlink(os.path.join(root, fname))
                        except OSError:
                            pass
                for dname in dirs:
                    try:
                        os.rmdir(os.path.join(root, dname))
                    except OSError:
                        pass
            os.rmdir(top)
        except OSError:
            pass


class TileFetcher:
    def __init__(
        self,
        cache_root: Path | None = None,
        on_tile_ready: Callable[[str, str, int, int, int, bytes], None] | None = None,
    ) -> None:
        self._cache_root = cache_root or tiles_cache_dir()
        self._on_tile_ready = on_tile_ready
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._queue: collections.deque[tuple[int, str, str, int, int, int, str]] = collections.deque()
        self._pending: set[tuple[str, str, int, int, int]] = set()
        self._failed_until: dict[tuple[str, str, int, int, int], float] = {}
        self._generation = 0
        self._stopped = False
        self._host_sems: dict[str, threading.Semaphore] = {}
        self._write_count = 0
        self._workers: list[threading.Thread] = []
        threading.Thread(target=remove_legacy_cache_dirs, args=(self._cache_root,),
                         name="tile-cache-cleanup", daemon=True).start()
        for idx in range(WORKER_COUNT):
            t = threading.Thread(target=self._worker_loop, name=f"tile-worker-{idx}", daemon=True)
            t.start()
            self._workers.append(t)

    def _host_semaphore(self, url: str) -> threading.Semaphore:
        host = (urllib.parse.urlparse(url).hostname or "default").lower()
        with self._lock:
            sem = self._host_sems.get(host)
            if sem is None:
                sem = threading.Semaphore(MAX_CONCURRENT_PER_HOST)
                self._host_sems[host] = sem
            return sem

    def tile_path(self, skin_id: str, layer: str, z: int, x: int, y: int) -> Path:
        """Build safe integer-only cache path inside cache_root."""
        if skin_id not in SKIN_BY_ID:
            raise ValueError(f"Unknown skin: {skin_id}")
        if layer not in ("base", "overlay"):
            raise ValueError(f"Unknown layer: {layer}")
        if not (isinstance(z, int) and isinstance(x, int) and isinstance(y, int)):
            raise ValueError("Non-integer tile coordinates")
        if z < 0 or z > 19:
            raise ValueError("Zoom out of range")
        n = 1 << z
        if y < 0 or y >= n:
            raise ValueError("Tile y out of range")
        wx = x % n
        # One folder per tile source (e.g. Satellite and Hybrid share Esri imagery)
        skin = SKIN_BY_ID[skin_id]
        folder = (skin.base_cache or skin_id) if layer == "base" else (skin.overlay_cache or f"{skin_id}_labels")
        return self._cache_root / folder / str(z) / str(wx) / f"{y}.tile"

    def bump_generation(self) -> int:
        with self._lock:
            self._generation += 1
            self._queue.clear()
            self._pending.clear()
            return self._generation

    def read_cached(self, skin_id: str, layer: str, z: int, x: int, y: int) -> bytes | None:
        try:
            path = self.tile_path(skin_id, layer, z, x, y)
        except ValueError:
            return None
        try:
            st = os.lstat(path)
        except OSError:
            return None
        if (time.time() - st.st_mtime) > TILE_TTL_SECONDS:
            return None
        data = read_regular_nofollow(path, max_bytes=MAX_TILE_BYTES)
        if data is not None and is_valid_image_bytes(data):
            return data
        return None

    def request_tile(self, skin_id: str, layer: str, z: int, x: int, y: int) -> bytes | None:
        """Queue async disk-read or download on a worker thread (never blocks UI)."""
        skin = SKIN_BY_ID.get(skin_id)
        if skin is None:
            return None
        template = skin.tile_url if layer == "base" else skin.overlay_url
        if not template:
            return None
        if z < 0 or z > skin.max_zoom:
            return None
        n = 1 << z
        if y < 0 or y >= n:
            return None
        wx = x % n

        key = (skin_id, layer, z, wx, y)
        now = time.monotonic()
        with self._lock:
            if key in self._pending:
                return None
            if self._failed_until.get(key, 0.0) > now:
                return None
            try:
                url = format_tile_url(template, z, wx, y)
            except ValueError:
                return None
            self._pending.add(key)
            self._queue.append((self._generation, skin_id, layer, z, wx, y, url))
            self._cond.notify()
        return None

    def _worker_loop(self) -> None:
        while True:
            with self._lock:
                while not self._queue and not self._stopped:
                    self._cond.wait(timeout=1.0)
                if self._stopped:
                    return
                gen, skin_id, layer, z, wx, y, url = self._queue.popleft()
                current_gen = self._generation
                key = (skin_id, layer, z, wx, y)
                if gen != current_gen:
                    self._pending.discard(key)
                    continue

            try:
                data = self.read_cached(skin_id, layer, z, wx, y)
                from_cache = data is not None
                if data is None:
                    data = self._download_tile(url)
                if data is None:
                    with self._lock:
                        self._failed_until[key] = time.monotonic() + 30.0
                    continue

                with self._lock:
                    self._failed_until.pop(key, None)

                if not from_cache:
                    try:
                        path = self.tile_path(skin_id, layer, z, wx, y)
                        atomic_write_bytes(path, data, mode=0o600)
                        self._maybe_prune()
                    except OSError:
                        pass

                if self._on_tile_ready is not None:
                    try:
                        self._on_tile_ready(skin_id, layer, z, wx, y, data)
                    except Exception:
                        pass
            except Exception:
                with self._lock:
                    self._failed_until[key] = time.monotonic() + 30.0
            finally:
                with self._lock:
                    self._pending.discard(key)

    def _download_tile(self, url: str) -> bytes | None:
        sem = self._host_semaphore(url)
        deadline = time.monotonic() + 12.0
        with sem:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "image/png,image/jpeg,image/*;q=0.8",
                },
            )
            try:
                with _TILE_OPENER.open(req, timeout=10.0) as resp:
                    if resp.status != 200:
                        return None
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        if time.monotonic() > deadline:
                            return None
                        chunk = resp.read(32768)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_TILE_BYTES:
                            return None
                        chunks.append(chunk)
                    data = b"".join(chunks)
                    if not is_valid_image_bytes(data):
                        return None
                    return data
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
                return None

    def _maybe_prune(self) -> None:
        with self._lock:
            self._write_count += 1
            if self._write_count % 200 != 0:
                return
        try:
            files: list[tuple[float, Path]] = []
            for root, _dirs, names in os.walk(self._cache_root):
                for name in names:
                    if not name.endswith(".tile"):
                        continue
                    p = Path(root) / name
                    try:
                        files.append((p.stat().st_mtime, p))
                    except OSError:
                        pass
            if len(files) <= MAX_CACHED_FILES:
                return
            files.sort(key=lambda pair: pair[0])
            remove_count = len(files) - int(MAX_CACHED_FILES * 0.8)
            for _mtime, p in files[:remove_count]:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass

    def shutdown(self) -> None:
        with self._lock:
            self._stopped = True
            self._queue.clear()
            self._cond.notify_all()
