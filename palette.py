"""Omarchy live theme colors reader for Earth Radio Map."""

from __future__ import annotations

import os
import re
import stat
import tomllib
from pathlib import Path

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

DEFAULT_COLORS = {
    "background": "#1e1e2e",
    "foreground": "#cdd6f4",
    "accent": "#89b4fa",
    "selection": "#45475a",
    "muted": "#888894",
    "red": "#f38ba8",
    "yellow": "#f9e2af",
    "orange": "#fab387",
    "green": "#a6e3a1",
}


def _read_small(path: Path, limit: int = 1024 * 1024) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise OSError(f"not a small regular file: {path}")
        data = os.read(fd, limit + 1)
        if len(data) > limit:
            raise OSError(f"file too large: {path}")
        return data.decode("utf-8", "replace")
    finally:
        os.close(fd)


class ThemePalette:
    def __init__(self) -> None:
        self.colors = DEFAULT_COLORS.copy()
        self.reload()

    def reload(self) -> bool:
        try:
            path = Path.home() / ".local/state/omarchy/current/theme/colors.toml"
            theme = tomllib.loads(_read_small(path))
            colors = {}
            for key, fallback in DEFAULT_COLORS.items():
                val = theme.get(key)
                colors[key] = val if (isinstance(val, str) and _HEX_COLOR_RE.match(val)) else fallback
            if "muted" not in theme:
                cand = theme.get("dark_foreground") or theme.get("color8")
                if isinstance(cand, str) and _HEX_COLOR_RE.match(cand):
                    colors["muted"] = cand
        except (OSError, ValueError):
            colors = DEFAULT_COLORS.copy()
        if colors == self.colors:
            return False
        self.colors = colors
        return True
