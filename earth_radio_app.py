#!/usr/bin/env python3
"""Entrypoint for the Earth Radio Map Omarchy plugin window."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Ensure plugin root is importable regardless of cwd
_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ui.app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
