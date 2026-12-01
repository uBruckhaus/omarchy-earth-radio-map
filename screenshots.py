"""F12 window screenshot helper for Earth Radio Map."""

from __future__ import annotations

import datetime
import shutil
import subprocess
from pathlib import Path


def pictures_dir() -> Path:
    p = Path.home() / "Pictures" / "Earth Radio Map"
    p.mkdir(parents=True, exist_ok=True)
    return p


def capture_active_window() -> Path | None:
    """Capture the focused Hyprland window using grim (non-blocking best effort)."""
    grim = shutil.which("grim")
    hyprctl = shutil.which("hyprctl")
    if not grim or not hyprctl:
        return None
    try:
        res = subprocess.run(
            [hyprctl, "activewindow", "-j"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if res.returncode != 0:
            return None
        import json
        win = json.loads(res.stdout)
        at = win.get("at")
        size = win.get("size")
        if not (isinstance(at, list) and isinstance(size, list) and len(at) == 2 and len(size) == 2):
            return None
        geom = f"{int(at[0])},{int(at[1])} {int(size[0])}x{int(size[1])}"
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:19]
        out = pictures_dir() / f"earth-radio-map-{ts}.png"
        g = subprocess.run([grim, "-g", geom, str(out)], timeout=4.0, check=False)
        return out if g.returncode == 0 and out.exists() else None
    except Exception:
        return None
