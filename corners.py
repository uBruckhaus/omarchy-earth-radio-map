"""Window corners helper following Hyprland rounding (from Omarchy plugin kit)."""

from __future__ import annotations

import json
import os
import re
import selectors
import stat
import subprocess
import time
from pathlib import Path

CHOICES = ("windows", "slight", "rounded", "pill", "square")
SLIGHT = 6
ROUNDED = 12
PILL = 22
MAX_RADIUS = 24
MAX_LUA_BYTES = 256 * 1024
THEME_LUA = Path.home() / ".local/state/omarchy/current/theme/hyprland.lua"
USER_LUA = Path.home() / ".config/hypr/looknfeel.lua"
# at most 6 digits and no digit after them: a 5000-digit value must not reach int()
_ROUNDING = re.compile(r"(?<![\w.])rounding\s*=\s*(\d{1,6})(?!\d)")


def choice(value: str | None) -> str:
    return value if value in CHOICES else "windows"


def parse_rounding(text: str) -> int | None:
    try:
        value = json.loads(text).get("int")
    except (ValueError, TypeError, AttributeError):
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return max(0, min(value, MAX_RADIUS))


def query_hyprland_rounding() -> int | None:
    try:
        out = bounded_output(["hyprctl", "getoption", "decoration:rounding", "-j"], timeout=1.5)
        if out:
            return parse_rounding(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    for path in (USER_LUA, THEME_LUA):
        r = lua_rounding(path)
        if r is not None:
            return max(0, min(r, MAX_RADIUS))
    return None


def bounded_output(argv: list[str], *, timeout: float, max_bytes: int = 64 * 1024) -> str:
    """stdout of argv (no shell), at most max_bytes within one deadline; "" on failure."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, close_fds=True)
    data = bytearray()
    sel: selectors.BaseSelector | None = None
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        sel = selectors.DefaultSelector()
        sel.register(fd, selectors.EVENT_READ)
        deadline = time.monotonic() + timeout
        eof = False
        while len(data) <= max_bytes:
            left = deadline - time.monotonic()
            if left <= 0:
                return ""
            # selectors (epoll), not select.select: no FD_SETSIZE limit on the pipe's fd number
            if not sel.select(left):
                return ""
            chunk = os.read(fd, 65536)
            if not chunk:
                eof = True
                break
            data += chunk
        if len(data) > max_bytes:
            return ""
    finally:
        if sel is not None:
            sel.close()
        if eof and proc.poll() is None:
            # stdout closed cleanly: give the process a moment to exit with its status
            # instead of killing it and dropping valid output
            try:
                proc.wait(timeout=max(0.0, min(0.5, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        if proc.stdout is not None:
            proc.stdout.close()
    return data.decode("utf-8", "replace") if proc.returncode == 0 else ""


def lua_rounding(path: Path) -> int | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                return None
            data = handle.read(MAX_LUA_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_LUA_BYTES:
        return None
    found = None
    for line in data.decode("utf-8", "replace").splitlines():
        code = line.split("--", 1)[0]
        for match in _ROUNDING.finditer(code):
            try:
                found = int(match.group(1))
            except ValueError:
                continue
    return found


def radius(setting: str | None, window_rounding: int | None) -> int:
    s = choice(setting)
    if s == "slight":
        return SLIGHT
    if s == "rounded":
        return ROUNDED
    if s == "pill":
        return PILL
    if s == "square":
        return 0
    return window_rounding if window_rounding is not None else 8


def control(r: int) -> int:
    return min(r, 8)


def small(r: int) -> int:
    return min(r, 4)


def pill(r: int) -> int:
    return 999 if r else 0
