#!/usr/bin/env python3
"""Entrypoint for the Earth Radio Map Omarchy plugin window."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Gtk4LayerShell must be preloaded before libwayland-client so widget / mini-player
# views can run as Wayland layer-shell overlays (instead of normal tiled windows).
_LAYER_SHELL_LIB = "libgtk4-layer-shell.so.0"
if (
    os.environ.get("WAYLAND_DISPLAY")
    and _LAYER_SHELL_LIB not in os.environ.get("LD_PRELOAD", "").split(":")
    and any(Path(p, _LAYER_SHELL_LIB).exists() for p in ("/usr/lib", "/usr/lib64", "/usr/local/lib"))
):
    _prev = os.environ.get("LD_PRELOAD", "")
    os.environ["LD_PRELOAD"] = f"{_LAYER_SHELL_LIB}:{_prev}" if _prev else _LAYER_SHELL_LIB
    os.execv(sys.executable, [sys.executable, *sys.argv])

# Ensure plugin root is importable regardless of cwd
_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    import gi

    gi.require_version("Gtk4LayerShell", "1.0")
    from gi.repository import Gtk4LayerShell as _Gtk4LayerShell  # noqa: F401
except Exception:
    pass

# Strip libgtk4-layer-shell from LD_PRELOAD once loaded so child processes
# (mpv, xdg-open, curl, AI helpers) never inherit it.
_remaining_preloads = [p for p in os.environ.get("LD_PRELOAD", "").split(":") if p and p != _LAYER_SHELL_LIB]
if _remaining_preloads:
    os.environ["LD_PRELOAD"] = ":".join(_remaining_preloads)
else:
    os.environ.pop("LD_PRELOAD", None)

from ui.app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
