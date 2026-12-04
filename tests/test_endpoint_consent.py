"""0.7.14 (marketplace review #16741): a model server is reached at one endpoint only (127.0.0.1:<port>,
no [::1] fallback), and the saved-favorites consent is bound to that endpoint, the one the consent
dialog named. Consents of earlier releases (not endpoint-bound) are asked again."""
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

    def test_consent_key_is_endpoint_bound_and_old_keys_never_match(self):
        try:
            from ui.app import EarthRadioApp
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"GTK4 unavailable: {exc}")
        from radio.stores import SettingsStore

        class _Stub:
            _helper_consent_key = EarthRadioApp._helper_consent_key
            _effective_share_favorites = EarthRadioApp._effective_share_favorites

        local = {"id": "llama:qwen2.5", "name": "llama-server · qwen2.5", "kind": "local", "ready": True}
        with tempfile.TemporaryDirectory() as td:
            app = _Stub()
            app.settings_store = SettingsStore(path=Path(td) / "settings.json")
            self.assertEqual(app._helper_consent_key(local), "llama:qwen2.5|127.0.0.1:8080|approved")
            for old in ("llama:qwen2.5|approved", "llama:qwen2.5|local"):
                app.settings_store.update({"ai_share_favorites": True, "ai_share_favorites_helper": old})
                self.assertFalse(app._effective_share_favorites(local), old)
            app.settings_store.update({"ai_share_favorites": True,
                                       "ai_share_favorites_helper": "llama:qwen2.5|127.0.0.1:8080|approved"})
            self.assertTrue(app._effective_share_favorites(local))
            # the longest model name the library allows still round-trips through the settings file
            long = {"id": "lmstudio:" + "m" * 128, "name": "x", "kind": "local", "ready": True}
            key = app._helper_consent_key(long)
            app.settings_store.update({"ai_share_favorites": True, "ai_share_favorites_helper": key})
            reloaded = SettingsStore(path=Path(td) / "settings.json")
            self.assertEqual(reloaded.get("ai_share_favorites_helper"), key)


if __name__ == "__main__":
    unittest.main()
