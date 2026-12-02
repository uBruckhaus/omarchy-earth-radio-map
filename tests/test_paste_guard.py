"""Clipboard paste guard: wl-paste output is capped in bytes and time (drip / endless owners)."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests  # noqa: E402,F401  (isolated XDG config/cache for the whole run)

try:
    from ui import input_guard
except (ImportError, ValueError):  # no GTK 4 in this environment
    input_guard = None


@unittest.skipIf(input_guard is None, "GTK 4 not available")
class PasteGuardTests(unittest.TestCase):
    def _fake(self, body: str) -> str:
        d = tempfile.mkdtemp()
        path = os.path.join(d, "wl-paste")
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, stat.S_IRWXU)
        self.addCleanup(lambda: (os.unlink(path), os.rmdir(d)))
        return path

    def _read(self, body: str, **kw) -> tuple[str, float]:
        with mock.patch.object(input_guard.shutil, "which", return_value=self._fake(body)):
            start = time.monotonic()
            text = input_guard.read_bounded_clipboard(**kw)
            return text, time.monotonic() - start

    def test_plain_text_cleaned(self):
        text, _ = self._read("printf 'hello\\r\\nworld\\033'")
        self.assertEqual(text, "hello  world")

    def test_endless_output_capped(self):
        text, took = self._read("exec yes abcdefgh", max_bytes=4096, timeout=2.0)
        self.assertLessEqual(len(text), 4096)
        self.assertLess(took, 2.5)

    def test_drip_owner_cut_at_deadline(self):
        text, took = self._read("while true; do printf a; sleep 0.1; done", timeout=0.6)
        self.assertEqual(text, "")
        self.assertLess(took, 1.5)

    def test_silent_owner_cut_at_deadline(self):
        text, took = self._read("exec sleep 5", timeout=0.5)
        self.assertEqual(text, "")
        self.assertLess(took, 1.5)


if __name__ == "__main__":
    unittest.main()
