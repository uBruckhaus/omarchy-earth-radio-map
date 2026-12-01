"""Private PID, request, and status files for the singleton Earth Radio Map window."""

from __future__ import annotations

import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

PID_NAME = "earth-radio-map.pid"
REQUEST_NAME = "earth-radio-map-request"
STATUS_NAME = "earth-radio-map-status.json"
MAX_REQUEST = 64 * 1024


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


def private_dir() -> Path | None:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and os.path.isabs(runtime_dir) and is_private_dir(runtime_dir):
        return Path(runtime_dir)
    fallback = Path("/tmp") / f"earth-radio-map-{os.getuid()}"
    try:
        fallback.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError:
        return None
    return fallback if is_private_dir(fallback) else None


def pid_file() -> Path | None:
    d = private_dir()
    return d / PID_NAME if d else None


def process_starttime(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="ascii", errors="replace") as handle:
            content = handle.read()
        return content[content.rfind(")") + 2 :].split()[19]
    except (OSError, IndexError):
        return ""


def _atomic_write(path: Path, data: bytes) -> None:
    for _ in range(8):
        tmp = path.parent / f".erm-{os.getpid()}.{secrets.token_hex(4)}"
        try:
            fd = os.open(
                tmp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp, path)
            return
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    raise FileExistsError(str(path))


def write(pid: int | None = None) -> None:
    path = pid_file()
    if path is None:
        return
    pid = pid or os.getpid()
    data = f"{pid}:{process_starttime(pid)}\n".encode("ascii")
    _atomic_write(path, data)


def read() -> tuple[int, str] | None:
    path = pid_file()
    if path is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 128:
            return None
        parts = handle.read(129)[:128].decode("ascii", "replace").splitlines()[:1] or [""]
        cols = parts[0].strip().split(":")
    if not cols[0].isdigit():
        return None
    return int(cols[0]), cols[1] if len(cols) > 1 else ""


def remove_if_own(pid: int | None = None) -> None:
    pid = pid or os.getpid()
    record = read()
    pf = pid_file()
    if pf and record and record[0] == pid and record[1] in ("", process_starttime(pid)):
        pf.unlink(missing_ok=True)


def take_request() -> list[str]:
    d = private_dir()
    if d is None:
        return []
    path = d / REQUEST_NAME
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return []
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > MAX_REQUEST:
                return []
            data = handle.read(MAX_REQUEST + 1)[:MAX_REQUEST]
    finally:
        try:
            path.unlink()
        except OSError:
            pass
    words = [w.decode("utf-8", "replace") for w in data.split(b"\0") if w]
    return words[:16]


def status_file() -> Path | None:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and os.path.isabs(runtime_dir) and is_private_dir(runtime_dir):
        return Path(runtime_dir) / STATUS_NAME
    return None


def write_status(payload: dict[str, Any]) -> None:
    sf = status_file()
    if sf is None:
        return
    try:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        _atomic_write(sf, data)
    except OSError:
        pass
