"""Tests for environment.d PATH discovery and local translation model search/install."""

from __future__ import annotations

import http.server
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path

from radio.ask_ai import effective_helper_env, helper_states
from radio.translation_models import (
    TRANSLATION_MODEL_CATALOG,
    TranslationModelPullProgress,
    is_valid_translation_model_id,
    pull_ollama_translation_model,
    search_translation_models,
)


class EnvironmentDHelperDiscoveryTests(unittest.TestCase):
    def test_effective_helper_env_reads_environment_d_and_discovers_pi_and_agy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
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
            self.assertTrue(eff["PATH"].startswith(f"{ai_bin}:"))

            states = helper_states(home=str(root), env=base_env, probe_local=False)
            by_id = {h["id"]: h for h in states}
            self.assertIn("pi", by_id)
            self.assertTrue(by_id["pi"]["ready"])
            self.assertEqual(by_id["pi"]["name"], "pi · qwen-local")
            self.assertIn("agy", by_id)
            self.assertTrue(by_id["agy"]["installed"])


class TranslationModelsTests(unittest.TestCase):
    def test_validates_and_searches_models(self) -> None:
        self.assertTrue(is_valid_translation_model_id("translategemma:4b"))
        self.assertTrue(is_valid_translation_model_id("hf.co/bartowski/gemma-3-4b-GGUF"))
        self.assertFalse(is_valid_translation_model_id(""))
        self.assertFalse(is_valid_translation_model_id("../evil"))
        self.assertFalse(is_valid_translation_model_id("bad model name"))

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

            with self.assertRaises(ValueError):
                pull_ollama_translation_model("../bad", ollama_port=port)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
