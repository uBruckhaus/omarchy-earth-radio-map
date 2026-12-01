"""F12 window screenshot helper for Earth Radio Map."""

from __future__ import annotations

import datetime
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

from corners import bounded_output


def pictures_dir() -> Path | None:
    """~/Pictures/Earth Radio Map: made 0700 when missing; refused when it is a link or not ours."""
    p = Path.home() / "Pictures" / "Earth Radio Map"
    try:
        p.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = os.lstat(p)
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        return None
    return p


def capture_active_window() -> Path | None:
    """Capture the focused Hyprland window with grim, only when it is this app's own window."""
    grim = shutil.which("grim")
    hyprctl = shutil.which("hyprctl")
    if not grim or not hyprctl:
        return None
    try:
        win = json.loads(bounded_output([hyprctl, "activewindow", "-j"], timeout=2.0) or "null")
        if not isinstance(win, dict) or win.get("pid") != os.getpid():
            return None
        at = win.get("at")
        size = win.get("size")
        if not (isinstance(at, list) and isinstance(size, list) and len(at) == 2 and len(size) == 2):
            return None
        x, y, w, h = (int(v) for v in (*at, *size))
        if w <= 0 or h <= 0 or w > 16384 or h > 16384:
            return None
        folder = pictures_dir()
        if folder is None:
            return None
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:19]
        out = folder / f"earth-radio-map-{ts}.png"
        g = subprocess.run(
            [grim, "-g", f"{x},{y} {w}x{h}", "--", str(out)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4.0,
            check=False,
        )
        return out if g.returncode == 0 and out.exists() else None
    except Exception:
        return None
