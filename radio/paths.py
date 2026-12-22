"""XDG paths and hardened atomic private file I/O for Earth Radio Map."""

from __future__ import annotations

import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

APP_SLUG = "omarchy-earth-radio-map"
MAX_JSON_BYTES = 16 * 1024 * 1024  # 16 MiB cap for stations cache
MAX_SMALL_JSON_BYTES = 2 * 1024 * 1024


def plugin_root() -> Path:
    return Path(__file__).resolve().parent.parent


def assets_dir() -> Path:
    return plugin_root() / "assets"


def translations_dir() -> Path:
    return plugin_root() / "translations"


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base and os.path.isabs(base) else Path.home() / ".config"
    path = root / "omarchy" / "earth-radio-map"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def podcasts_file() -> Path:
    return config_dir() / "podcasts.json"


def playlists_file() -> Path:
    return config_dir() / "playlists.json"


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base) if base and os.path.isabs(base) else Path.home() / ".cache"
    path = root / APP_SLUG
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def tiles_cache_dir() -> Path:
    path = cache_dir() / "tiles"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def is_private_dir(path: str | Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and (stat.S_IMODE(info.st_mode) & 0o077) == 0
    )


def runtime_dir() -> Path:
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg and os.path.isabs(xdg) and is_private_dir(xdg):
        sub = Path(xdg) / APP_SLUG
        sub.mkdir(exist_ok=True, mode=0o700)
        if is_private_dir(sub):
            return sub
    fallback = Path("/tmp") / f"{APP_SLUG}-{os.getuid()}"
    fallback.mkdir(exist_ok=True, mode=0o700)
    if not is_private_dir(fallback):
        raise PermissionError(f"Runtime directory is not private: {fallback}")
    return fallback


def read_regular_nofollow(path: Path, max_bytes: int = MAX_SMALL_JSON_BYTES) -> bytes | None:
    """Read a regular file owned by current user without following symlinks."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                return None
            if info.st_size > max_bytes:
                return None
            data = handle.read(max_bytes + 1)
            if len(data) > max_bytes:
                return None
            return data
    except OSError:
        return None


def read_json_file(path: Path, max_bytes: int = MAX_SMALL_JSON_BYTES) -> Any:
    raw = read_regular_nofollow(path, max_bytes=max_bytes)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Atomically write bytes via O_CREAT|O_EXCL|O_NOFOLLOW temp file + fsync + replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(12):
        tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}"
        try:
            fd = os.open(
                tmp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                mode,
            )
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
            return
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    raise FileExistsError(f"Could not allocate temp file for {path}")


def atomic_write_json(path: Path, payload: Any, mode: int = 0o600) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    atomic_write_bytes(path, encoded, mode=mode)
