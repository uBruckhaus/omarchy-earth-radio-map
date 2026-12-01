"""Tests for the bash singleton toggle script (earth-radio-map-toggle)."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOGGLE_SCRIPT = ROOT / "earth-radio-map-toggle"


class TestToggleScript(unittest.TestCase):
    def test_bash_syntax_check(self) -> None:
        self.assertTrue(TOGGLE_SCRIPT.is_file(), f"Missing {TOGGLE_SCRIPT}")
        res = subprocess.run(["bash", "-n", str(TOGGLE_SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, f"bash -n failed:\n{res.stderr}")

    def test_is_private_dir_helper(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            priv = root / "priv"
            priv.mkdir()
            os.chmod(priv, 0o700)

            pub = root / "pub"
            pub.mkdir()
            os.chmod(pub, 0o755)

            grp = root / "grp"
            grp.mkdir()
            os.chmod(grp, 0o750)

            link = root / "link"
            link.symlink_to(priv)

            reg = root / "file"
            reg.write_text("x", encoding="utf-8")
            os.chmod(reg, 0o600)

            missing = root / "does-not-exist"

            script = f"""
set -euo pipefail
source "{TOGGLE_SCRIPT}"
is_private_dir "{priv}" && echo "priv:OK" || echo "priv:FAIL"
is_private_dir "{pub}" && echo "pub:OK" || echo "pub:FAIL"
is_private_dir "{grp}" && echo "grp:OK" || echo "grp:FAIL"
is_private_dir "{link}" && echo "link:OK" || echo "link:FAIL"
is_private_dir "{reg}" && echo "reg:OK" || echo "reg:FAIL"
is_private_dir "{missing}" && echo "missing:OK" || echo "missing:FAIL"
"""
            res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
            lines = dict(line.split(":", 1) for line in res.stdout.strip().splitlines())
            self.assertEqual(lines["priv"], "OK")
            self.assertEqual(lines["pub"], "FAIL")
            self.assertEqual(lines["grp"], "FAIL")
            self.assertEqual(lines["link"], "FAIL")
            self.assertEqual(lines["reg"], "FAIL")
            self.assertEqual(lines["missing"], "FAIL")

    def test_regex_escape_helper(self) -> None:
        raw = r"/home/user/a.b[1](test)+?*^${}|foo\bar"
        script = f"""
set -euo pipefail
source "{TOGGLE_SCRIPT}"
escaped="$(regex_escape "$1")"
printf '%s\\n' "$escaped"
printf '%s\\n' "$1" | grep -Eq "^${{escaped}}$" && echo "MATCH" || echo "NO_MATCH"
"""
        res = subprocess.run(["bash", "-c", script, "_", raw], capture_output=True, text=True, check=True)
        out_lines = res.stdout.splitlines()
        self.assertEqual(len(out_lines), 2)
        self.assertNotEqual(out_lines[0], raw)
        self.assertEqual(out_lines[1], "MATCH")

    def test_resolve_pid_file_and_atomic_writers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            priv_rt = root / "rt-priv"
            priv_rt.mkdir()
            os.chmod(priv_rt, 0o700)

            pub_rt = root / "rt-pub"
            pub_rt.mkdir()
            os.chmod(pub_rt, 0o755)

            script = f"""
set -euo pipefail
source "{TOGGLE_SCRIPT}"
XDG_RUNTIME_DIR="{priv_rt}"
pf="$(resolve_pid_file)"
echo "PRIV_PF=$pf"
write_pid_file "$pf" 12345 999888
write_request "$pf" --page settings
XDG_RUNTIME_DIR="{pub_rt}"
pf2="$(resolve_pid_file)"
echo "PUB_PF=$pf2"
"""
            res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
            kv = dict(line.split("=", 1) for line in res.stdout.strip().splitlines())
            self.assertEqual(kv["PRIV_PF"], str(priv_rt / "earth-radio-map.pid"))
            self.assertEqual(kv["PUB_PF"], f"/tmp/earth-radio-map-{os.getuid()}/earth-radio-map.pid")

            pf_path = priv_rt / "earth-radio-map.pid"
            req_path = priv_rt / "earth-radio-map-request"
            self.assertEqual(pf_path.read_text(encoding="utf-8"), "12345:999888\n")
            self.assertEqual(req_path.read_bytes(), b"--page\x00settings\x00")
            self.assertEqual(stat.S_IMODE(os.lstat(pf_path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.lstat(req_path).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
