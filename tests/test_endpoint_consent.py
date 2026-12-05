"""0.7.14 (marketplace review #16741): a model server is reached at one endpoint only (127.0.0.1:<port>,
no [::1] fallback). 0.7.15: saved favorites are never approved for a model server at all; consents of
earlier releases (also the endpoint-bound ones of 0.7.14) never match."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401

import plugin_ai  # noqa: E402
from radio.ask_ai import destination, helper_endpoint  # noqa: E402


class EndpointTest(unittest.TestCase):
    def test_endpoint_is_the_address_the_destination_names(self):
        for kind, port in plugin_ai.LOCAL_PORTS.items():
            helper = {"id": f"{kind}:model", "name": "x"}
            self.assertEqual(helper_endpoint(helper), f"127.0.0.1:{port}")
            self.assertIn(helper_endpoint(helper), destination(helper))
        self.assertEqual(helper_endpoint({"id": "claude"}), "agent")
        self.assertEqual(helper_endpoint("agy"), "agent")
        self.assertEqual(helper_endpoint({"id": "  "}), "")
        self.assertEqual(helper_endpoint(None), "")
        self.assertEqual(plugin_ai.LOCAL_HOSTS, ("127.0.0.1",), "no IPv6 fallback")

    def test_consent_key_never_for_a_model_server_and_old_keys_never_match(self):
        """0.7.15: a model server is never approved for saved favorites (what answers at its address
        cannot be identified, so a consent could only follow the address); agents keep their key.
        The two methods are compiled from ui/app.py's source (no GTK import)."""
        import ast
        from typing import Any

        from radio.ask_ai import can_share_favorites
        from radio.stores import SettingsStore

        tree = ast.parse((ROOT / "ui" / "app.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "EarthRadioApp")
        names = ("_helper_consent_key", "_effective_share_favorites")
        space = {"Any": Any, "helper_endpoint": helper_endpoint, "can_share_favorites": can_share_favorites}
        exec(compile(ast.Module(body=[n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names],
                                type_ignores=[]), "app.py", "exec"), space)
        _Stub = type("_Stub", (), {n: space[n] for n in names})

        local = {"id": "llama:qwen2.5", "name": "llama-server · qwen2.5", "kind": "local", "ready": True}
        agent = {"id": "claude", "name": "Claude Code", "kind": "agent", "ready": True}
        with tempfile.TemporaryDirectory() as td:
            app = _Stub()
            app.settings_store = SettingsStore(path=Path(td) / "settings.json")
            for server in (local, {"id": "ollama:q"}, {"id": "lmstudio:" + "m" * 128}):
                self.assertEqual(app._helper_consent_key(server), "")
            for old in ("llama:qwen2.5|approved", "llama:qwen2.5|local", "llama:qwen2.5|127.0.0.1:8080|approved"):
                app.settings_store.update({"ai_share_favorites": True, "ai_share_favorites_helper": old})
                self.assertFalse(app._effective_share_favorites(local), old)
            self.assertEqual(app._helper_consent_key(agent), "claude|agent|approved")
            app.settings_store.update({"ai_share_favorites": True, "ai_share_favorites_helper": "claude|agent|approved"})
            self.assertTrue(app._effective_share_favorites(agent))
            self.assertFalse(app._effective_share_favorites(local))


if __name__ == "__main__":
    unittest.main()
