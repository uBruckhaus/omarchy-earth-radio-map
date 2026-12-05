"""0.7.15 (marketplace review #16741, round 3):
1. A model server's owner is checked on the connection itself (plugin_ai.check_peer, API 5); a send with
   saved favorites goes only to a listener of the user's own account, not to whoever holds the address.
2. A failed timer activation is "failed" (shown, retried), never "armed"; matching unit files do not
   suppress the retry.
3. Every prompt carries web data (stations, guides): agents that keep tools (Copilot, Codex, agy …)
   are never ready and are refused before anything is sent; all sends are external=True."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tests  # noqa: E402,F401

import plugin_ai  # noqa: E402
from radio import schedules  # noqa: E402
from radio.ask_ai import (  # noqa: E402
    TOOLS_ERROR,
    AskError,
    AskRunner,
    choose_helper,
    has_tools,
    helper_states,
    helper_tag,
    offline_choice_text,
)
from radio.schedules import TimerSync, timer_not_armed  # noqa: E402


class ToolAgentsTest(unittest.TestCase):
    def test_vendored_api(self):
        self.assertGreaterEqual(plugin_ai.API, 5)
        self.assertTrue(callable(plugin_ai.check_peer))

    def test_agents_with_tools_are_refused_before_sending(self):
        calls = []

        def fake_ask(helper_id, prompt, **kw):
            calls.append((helper_id, kw.get("external"), kw.get("web")))
            return "ok"
        runner = AskRunner(ask=fake_ask)
        for hid in ("copilot", "codex", "agy", "cursor-agent", "grok", "openclaw"):
            with self.assertRaises(AskError) as caught:
                runner.run(hid, "guide: <programme description>", None, task="ask-programme-rank")
            self.assertEqual(str(caught.exception), TOOLS_ERROR)
        self.assertEqual(calls, [])
        for hid in ("claude", "pi", "hermes", "omp", "llama:m", "ollama:m"):
            self.assertEqual(runner.run(hid, "q", None, task="t", web=True), "ok")
        self.assertEqual(calls, [(h, True, False) for h in ("claude", "pi", "hermes", "omp", "llama:m", "ollama:m")])

    def test_plugin_ai_itself_refuses_external_text_for_copilot(self):
        with mock.patch.object(plugin_ai, "record", lambda *a, **k: None), \
                mock.patch.object(plugin_ai, "_ask_agent", side_effect=AssertionError("must not run")):
            with self.assertRaises(plugin_ai.AskError):
                plugin_ai.ask("copilot", "guide text", plugin="t", task="t", external=True)

    def test_tool_agents_are_never_ready_or_chosen(self):
        found = [plugin_ai.Helper("copilot", "GitHub Copilot", "agent", "plan", True, "", sealed=False),
                 plugin_ai.Helper("codex", "Codex", "agent", "plan", True, "", sealed=False),
                 plugin_ai.Helper("pi", "pi", "agent", "plan", True, "", sealed=True)]
        with mock.patch.object(plugin_ai, "helpers", lambda **kw: found):
            states = helper_states(probe_local=False)
        by_id = {s["id"]: s for s in states}
        self.assertFalse(by_id["copilot"]["ready"])
        self.assertTrue(by_id["copilot"]["signed_in"])
        self.assertTrue(by_id["pi"]["ready"])
        self.assertIsNone(choose_helper("copilot", states))          # a chosen helper that is not ready: none
        self.assertEqual(choose_helper("", states), "pi")            # Automatic never picks one with tools
        self.assertEqual(helper_tag(by_id["copilot"]), "Not usable here")
        self.assertTrue(offline_choice_text("copilot", states).startswith("GitHub Copilot keeps tools"))
        self.assertTrue(has_tools("codex"))
        self.assertFalse(has_tools("llama:m"))
        self.assertFalse(has_tools("claude"))


class TimerFailureTest(unittest.TestCase):
    EXEC = "/home/u/.config/omarchy/plugins/ubruckhaus.earth-radio-map/earth-radio-map-toggle"

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.units = Path(self._td.name) / "systemd" / "user"
        self.calls: list[list[str]] = []
        self.failing: set[str] = set()

    def runner(self, args):
        self.calls.append(list(args))
        return 1 if args[0] in self.failing else 0

    def test_failed_activation_is_reported_and_retried(self):
        sync = TimerSync(exec_path=self.EXEC, runner=self.runner, unit_dir=self.units)
        epoch = 1_900_000_000
        for step in ("daemon-reload", "enable", "restart"):
            self.failing = {step, "is-enabled", "is-active"}        # the timer is not running (yet)
            self.calls.clear()
            self.assertEqual(sync.sync(epoch), "failed", step)
            self.assertTrue(timer_not_armed("failed"))
            # the unit files are in place now; the next sync still sees the timer not running and retries
            self.failing = {step, "is-enabled", "is-active"}
            self.calls.clear()
            self.assertEqual(sync.sync(epoch), "failed", step)
            self.assertIn([step] if step == "daemon-reload" else [step, schedules.TIMER_UNIT], self.calls)
        self.failing = {"is-active"}                                     # files match, timer not active
        self.calls.clear()
        self.assertEqual(sync.sync(epoch), "armed")
        self.assertIn(["restart", schedules.TIMER_UNIT], self.calls)
        self.failing = set()
        self.calls.clear()
        self.assertEqual(sync.sync(epoch), "unchanged")
        self.assertNotIn(["restart", schedules.TIMER_UNIT], self.calls)

    def test_results(self):
        for result in ("failed", "conflict"):
            self.assertTrue(timer_not_armed(result))
        for result in ("armed", "unchanged", "removed", "absent", "disabled", "", None):
            self.assertFalse(timer_not_armed(result))


if __name__ == "__main__":
    unittest.main()
