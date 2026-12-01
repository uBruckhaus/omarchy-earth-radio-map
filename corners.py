"""Window corners helper following Hyprland rounding (from Omarchy plugin kit)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

CHOICES = ("windows", "slight", "rounded", "square")
SLIGHT = 6
ROUNDED = 12
MAX_RADIUS = 24
MAX_LUA_BYTES = 256 * 1024
THEME_LUA = Path.home() / ".local/state/omarchy/current/theme/hyprland.lua"
USER_LUA = Path.home() / ".config/hypr/looknfeel.lua"
_ROUNDING = re.compile(r"(?<![\w.])rounding\s*=\s*(\d+)")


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
        proc = subprocess.run(
            ["hyprctl", "getoption", "decoration:rounding", "-j"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return parse_rounding(proc.stdout)
    except (OSError, subprocess.SubprocessError):
        pass
    for path in (USER_LUA, THEME_LUA):
        r = lua_rounding(path)
        if r is not None:
            return max(0, min(r, MAX_RADIUS))
    return None


def lua_rounding(path: Path) -> int | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(MAX_LUA_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_LUA_BYTES:
        return None
    found = None
    for line in data.decode("utf-8", "replace").splitlines():
        code = line.split("--", 1)[0]
        for match in _ROUNDING.finditer(code):
            found = int(match.group(1))
    return found


def radius(setting: str | None, window_rounding: int | None) -> int:
    s = choice(setting)
    if s == "slight":
        return SLIGHT
    if s == "rounded":
        return ROUNDED
    if s == "square":
        return 0
    return window_rounding if window_rounding is not None else 8


def control(r: int) -> int:
    return min(r, 8)


def small(r: int) -> int:
    return min(r, 4)


def pill(r: int) -> int:
    return 999 if r else 0
