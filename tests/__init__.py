"""Test isolation: every test module imports this package first, so no test ever reads or writes the
real user config or cache. XDG_CONFIG_HOME / XDG_CACHE_HOME point into one private temp dir for the
whole run (removed at exit); tests that need their own dirs still patch them per test."""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile

if not os.environ.get("ERM_TEST_XDG_ROOT"):
    _ROOT = tempfile.mkdtemp(prefix="erm-tests-")
    os.environ["ERM_TEST_XDG_ROOT"] = _ROOT
    os.environ["XDG_CONFIG_HOME"] = os.path.join(_ROOT, "config")
    os.environ["XDG_CACHE_HOME"] = os.path.join(_ROOT, "cache")
    atexit.register(shutil.rmtree, _ROOT, True)
