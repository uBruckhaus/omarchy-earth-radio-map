"""Tests for environment.d PATH discovery and local translation model search/install."""

from __future__ import annotations

import http.server
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path

import tests  # noqa: F401

from radio.ask_ai import _is_safe_path_dir, effective_helper_env, helper_states
from radio.translation_models import (
    TRANSLATION_MODEL_CATALOG,
    TranslationModelPullProgress,
    build_translation_advisor_prompt,
    is_valid_translation_model_id,
    parse_translation_advisor_answer,
    pull_ollama_translation_model,
    search_translation_models,
)


def _safe_temp_parent() -> str | None:
    """Return a verified non-world-writable parent dir for tests that exercise strict ancestor PATH checks."""
    uid = os.getuid()
    for cand in (os.environ.get("XDG_RUNTIME_DIR"), os.path.expanduser("~/.cache")):
        if cand and _is_safe_path_dir(cand, uid):
            return cand
    return None


class EnvironmentDHelperDiscoveryTests(unittest.TestCase):
    def test_effective_helper_env_reads_environment_d_and_discovers_pi_and_agy(self) -> None:
        parent = _safe_temp_parent()
        if parent is None:
            self.skipTest("No verified safe parent directory available")
        with tempfile.TemporaryDirectory(dir=parent) as tmp:
            root = Path(tmp)
            ai_bin = root / "ai-bin"
            ai_bin.mkdir()
            for cmd in ("agy", "pi"):
                exe = ai_bin / cmd
                exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                exe.chmod(exe.stat().st_mode | stat.S_IXUSR)

            env_dir = root / ".config" / "environment.d"
            env_dir.mkdir(parents=True)
            (env_dir / "90-shared-ai.conf").write_text(
                f"# shared ai tools\nPATH={ai_bin}:$PATH\n",
                encoding="utf-8",
            )

            pi_agent = root / ".pi" / "agent"
            pi_agent.mkdir(parents=True)
            (pi_agent / "auth.json").write_text("{}", encoding="utf-8")
            (pi_agent / "settings.json").write_text(
                '{"defaultModel":"qwen-local"}',
                encoding="utf-8",
            )

            base_env = {"HOME": str(root), "PATH": "/usr/bin"}
            eff = effective_helper_env(base_env, home=str(root))
            self.assertEqual(eff["PATH"].split(":")[0], "/usr/bin")
            self.assertIn(str(ai_bin), eff["PATH"].split(":"))

            states = helper_states(home=str(root), env=base_env, probe_local=False)
            by_id = {h["id"]: h for h in states}
            self.assertIn("pi", by_id)
            self.assertTrue(by_id["pi"]["ready"])
            self.assertEqual(by_id["pi"]["name"], "pi · qwen-local")
            self.assertIn("agy", by_id)
            self.assertTrue(by_id["agy"]["installed"])

    def test_effective_helper_env_rejects_writable_conf_and_writable_dir(self) -> None:
        parent = _safe_temp_parent()
        if parent is None:
            self.skipTest("No verified safe parent directory available")
        with tempfile.TemporaryDirectory(dir=parent) as tmp:
            root = Path(tmp)
            bad_dir = root / "world-writable"
            bad_dir.mkdir()
            bad_dir.chmod(0o777)

            # Safe-looking 0755 bin under a world-writable parent must also be rejected
            untrusted_parent = root / "untrusted-parent"
            untrusted_parent.mkdir()
            nested_bin = untrusted_parent / "bin"
            nested_bin.mkdir()
            nested_bin.chmod(0o755)
            untrusted_parent.chmod(0o777)

            good_dir = root / "safe-bin"
            good_dir.mkdir()
            good_dir.chmod(0o755)

            # Symlink + parent traversal (..) must be rejected
            sym_dir = root / "sym-link"
            sym_dir.symlink_to(bad_dir)
            traversal_path = f"{sym_dir}/../safe-bin"

            env_dir = root / ".config" / "environment.d"
            env_dir.mkdir(parents=True)
            conf = env_dir / "10-test.conf"
            conf.write_text(f"PATH={bad_dir}:{nested_bin}:{traversal_path}:{good_dir}:$PATH\n", encoding="utf-8")
            conf.chmod(0o644)

            eff = effective_helper_env({"HOME": str(root), "PATH": "/usr/bin"}, home=str(root))
            segs = eff["PATH"].split(":")
            self.assertNotIn(str(bad_dir), segs)
            self.assertNotIn(str(nested_bin), segs)
            self.assertNotIn(traversal_path, segs)
            self.assertIn(str(good_dir), segs)

            # Group/world-writable .conf is ignored completely
            conf.chmod(0o666)
            eff2 = effective_helper_env({"HOME": str(root), "PATH": "/usr/bin"}, home=str(root))
            self.assertEqual(eff2["PATH"], "/usr/bin")


class TranslationModelsTests(unittest.TestCase):
    def test_validates_and_searches_models(self) -> None:
        self.assertTrue(is_valid_translation_model_id("translategemma:4b"))
        self.assertTrue(is_valid_translation_model_id("library/gemma3:4b"))
        self.assertTrue(is_valid_translation_model_id("hf.co/bartowski/gemma-3-4b-GGUF"))
        self.assertFalse(is_valid_translation_model_id(""))
        self.assertFalse(is_valid_translation_model_id("../evil"))
        self.assertFalse(is_valid_translation_model_id("bad model name"))
        self.assertFalse(is_valid_translation_model_id("evil.example.com/model:latest"))
        self.assertFalse(is_valid_translation_model_id("localhost:5000/model"))
        self.assertFalse(is_valid_translation_model_id("a/b/c"))

        all_models = search_translation_models("", include_huggingface=False)
        self.assertEqual(len(all_models), len(TRANSLATION_MODEL_CATALOG))

        gemma = search_translation_models("translategemma", include_huggingface=False)
        ids = {m.id for m in gemma}
        self.assertIn("translategemma:4b", ids)
        self.assertIn("translategemma:12b", ids)

        custom = search_translation_models("my-org/custom-translator:q4", include_huggingface=False)
        self.assertEqual(custom[0].id, "my-org/custom-translator:q4")

    def test_pull_ollama_translation_model_streams_ndjson(self) -> None:
        received: list[bytes] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                received.append(self.rfile.read(length))
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                self.wfile.write(b'{"status":"pulling manifest"}\n')
                self.wfile.write(b'{"status":"downloading","completed":50,"total":100}\n')
                self.wfile.write(b'{"status":"success"}\n')

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            updates: list[TranslationModelPullProgress] = []
            pull_ollama_translation_model(
                "translategemma:4b",
                ollama_port=port,
                on_progress=updates.append,
            )
            self.assertTrue(any(u.status == "downloading" and u.fraction == 0.5 for u in updates))
            self.assertEqual(updates[-1].fraction, 1.0)
            self.assertIn(b"translategemma:4b", received[0])

            # Peer check rejection happens before any POST bytes are sent.
            before_count = len(received)

            def _deny_peer(_sock, _port: int) -> None:
                raise RuntimeError("peer refused")

            with self.assertRaisesRegex(RuntimeError, "peer refused"):
                pull_ollama_translation_model(
                    "translategemma:4b",
                    ollama_port=port,
                    check_peer=_deny_peer,
                )
            self.assertEqual(len(received), before_count)

            with self.assertRaises(ValueError):
                pull_ollama_translation_model("../bad", ollama_port=port)
        finally:
            server.shutdown()
            server.server_close()

    def test_pull_ollama_truncated_stream_fails_without_success(self) -> None:
        class TruncatedHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                self.wfile.write(b'{"status":"pulling manifest"}\n')

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), TruncatedHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with self.assertRaisesRegex(RuntimeError, "before completion"):
                pull_ollama_translation_model("translategemma:4b", ollama_port=port)
        finally:
            server.shutdown()
            server.server_close()

    def test_pull_ollama_cancel_interrupts_stalled_close_delimited_response(self) -> None:
        import time

        started = threading.Event()
        release = threading.Event()

        class StalledHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(length)
                self.send_response(200)
                self.send_header("Connection", "close")
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                self.wfile.write(b'{"status":"pulling manifest"}\n')
                self.wfile.flush()
                started.set()
                release.wait(10.0)

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), StalledHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cancel = threading.Event()
        try:
            def _cancel_soon() -> None:
                started.wait(3.0)
                cancel.set()

            threading.Thread(target=_cancel_soon, daemon=True).start()
            t0 = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                pull_ollama_translation_model(
                    "translategemma:4b",
                    ollama_port=port,
                    cancel=cancel,
                    timeout=10.0,
                )
            self.assertLess(time.monotonic() - t0, 3.0)
        finally:
            release.set()
            server.shutdown()
            server.server_close()


class SettingsLayoutTests(unittest.TestCase):
    def test_settings_page_sidebar_and_compact_switch(self) -> None:
        try:
            import gi

            gi.require_version("Gtk", "4.0")
            from gi.repository import Gtk
        except Exception as exc:  # pragma: no cover
            self.skipTest(f"GTK4 unavailable: {exc}")
        if not Gtk.init_check():
            self.skipTest("No display available for GTK4")

        from ui.settings_page import SettingsPage

        sp = SettingsPage(
            settings={},
            on_back=lambda: None,
            on_change=lambda _k, _v: None,
            on_refresh_catalog=lambda: None,
        )
        # Wide / max view: left sidebar visible, compact top bar hidden
        self.assertTrue(sp._sidebar.get_visible())
        self.assertFalse(sp._compact_nav_scroll.get_visible())

        # Small / compact view: left sidebar hidden, compact top bar visible
        sp.set_compact(True)
        self.assertFalse(sp._sidebar.get_visible())
        self.assertTrue(sp._compact_nav_scroll.get_visible())

        # Back to wide / max view
        sp.set_compact(False)
        self.assertTrue(sp._sidebar.get_visible())
        self.assertFalse(sp._compact_nav_scroll.get_visible())

        # Category switching updates stack
        sp.select_category("ai")
        self.assertEqual(sp._stack.get_visible_child_name(), "ai")
        sp.select_category("map")
        self.assertEqual(sp._stack.get_visible_child_name(), "map")

        # Cancelled pull must NOT mark model as installed
        sp._finish_trans_install("translategemma:4b", None, cancelled=True)
        self.assertNotIn("translategemma:4b", sp._session_installed_models)
        sp._finish_trans_install("translategemma:4b", None, cancelled=False)
        self.assertIn("translategemma:4b", sp._session_installed_models)

    def test_translation_advisor_validates_actions_and_derives_labels(self) -> None:
        prompt = build_translation_advisor_prompt(
            "Best Japanese to German model\x00",
            language_code="de",
        )
        self.assertNotIn("\x00", prompt)
        self.assertIn("translategemma:4b", prompt)
        self.assertNotIn("ready_helpers", prompt)

        raw = """Use TranslateGemma 4B for fast local captions.
```json
{
  "actions": [
    {"type": "install_translation_model", "value": "translategemma:4b", "label": "<b>Spoofed</b>"},
    {"type": "install_translation_model", "value": "gpt-oss:120b-cloud"},
    {"type": "select_helper", "value": "ollama:qwen2.5:7b"},
    {"type": "install_translation_model", "value": "../evil"},
    {"type": "install_translation_model", "value": "https://evil.example/m"},
    {"type": "run_shell", "value": "rm -rf /"}
  ]
}
```"""
        ans = parse_translation_advisor_answer(raw, helper_name="Pi")
        self.assertEqual(ans.text, "Use TranslateGemma 4B for fast local captions.")
        self.assertEqual(len(ans.actions), 1)
        self.assertEqual(ans.actions[0].action_type, "install_translation_model")
        self.assertEqual(ans.actions[0].value, "translategemma:4b")
        self.assertEqual(ans.actions[0].label, "Install translategemma:4b")

    def test_advisor_respects_ai_off_and_passes_task_keyword(self) -> None:
        try:
            import gi

            gi.require_version("Gtk", "4.0")
            from gi.repository import Gtk

            if not Gtk.init_check():
                self.skipTest("No display available for GTK4 test")
        except Exception as exc:
            self.skipTest(f"GTK4 unavailable: {exc}")

        from ui.settings_page import SettingsPage

        sp = SettingsPage(
            settings={"ai_enabled": False},
            on_back=lambda: None,
            on_change=lambda _k, _v: None,
            on_refresh_catalog=lambda: None,
        )
        ready_helper = {"id": "ollama:qwen2.5:7b", "name": "Ollama · qwen2.5:7b", "installed": True, "signed_in": True}
        offline_helper = {"id": "claude", "name": "Claude", "installed": True, "signed_in": False}
        sp.set_ai_state(
            helpers=[ready_helper, offline_helper],
            loading=False,
            ai_enabled=False,
            current_helper="",
            token_hint=True,
            active_helper=ready_helper,
        )
        # Only truly ready helpers kept, and Ask AI Off hides advisor button
        self.assertEqual([h["id"] for h in sp._ai_ready_helpers], ["ollama:qwen2.5:7b"])
        self.assertFalse(sp._trans_ask_btn.get_visible())

        # Enable Ask AI -> button visible; verify submit calls runner.run with task keyword
        sp.set_ai_state(
            helpers=[ready_helper, offline_helper],
            loading=False,
            ai_enabled=True,
            current_helper="",
            token_hint=True,
            active_helper=ready_helper,
        )
        self.assertTrue(sp._trans_ask_btn.get_visible())
        calls: list[tuple[str, str, str]] = []
        done = threading.Event()

        def fake_run(helper_id: str, prompt: str, *, task: str, **_kw) -> str:
            calls.append((helper_id, prompt, task))
            done.set()
            return "Use translategemma:4b."

        sp._trans_ask_runner.run = fake_run  # type: ignore[method-assign]
        sp._on_submit_trans_ask()
        self.assertTrue(done.wait(timeout=3.0))
        sp.shutdown()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "ollama:qwen2.5:7b")
        self.assertEqual(calls[0][2], "ask-translation-advisor")


if __name__ == "__main__":
    unittest.main()
