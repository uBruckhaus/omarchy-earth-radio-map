"""0.7.15 (marketplace review #16741, round 3):
1. A model server's owner is checked on the connection itself (plugin_ai.check_peer, API 5); saved
   favorites never go to a model server (what answers at its address cannot be identified), so no
   consent follows an address.
2. A failed timer activation is "failed" (shown, retried), never "armed"; matching unit files never
   suppress the retry (only an activation this TimerSync completed counts), and a quit right after a
   failed sync retries once more and notifies.
3. Every prompt carries web data (stations, guides): agents that keep tools (Copilot, Codex, agy …)
   are never ready and are refused before anything is sent; all sends are external=True."""
from __future__ import annotations

import ast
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
    NOT_APPROVED_ERROR,
    TOOLS_ERROR,
    can_share_favorites,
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


class FavoritesNeverToServersTest(unittest.TestCase):
    def test_runner_refuses_favorites_for_a_model_server_even_when_approved(self):
        calls = []
        runner = AskRunner(ask=lambda hid, prompt, **kw: calls.append(hid) or "ok")
        for hid in ("llama:m", "lmstudio:m", "ollama:m"):
            self.assertFalse(can_share_favorites(hid))
            self.assertFalse(can_share_favorites({"id": hid}))
            with self.assertRaises(AskError) as caught:
                runner.run(hid, "favorites: My Nick Radio", None, task="t", approved=(hid,))
            self.assertEqual(str(caught.exception), NOT_APPROVED_ERROR)
        self.assertEqual(calls, [])
        self.assertTrue(can_share_favorites("claude"))
        self.assertEqual(runner.run("claude", "favorites", None, task="t", approved=("claude",)), "ok")
        self.assertEqual(runner.run("llama:m", "a question", None, task="t"), "ok")       # no favorites: fine
        self.assertEqual(calls, ["claude", "llama:m"])

    def test_library_refuses_too(self):
        with mock.patch.object(plugin_ai, "record", lambda *a, **k: None), \
                mock.patch.object(plugin_ai, "local_http", side_effect=AssertionError("must not connect")):
            with self.assertRaises(plugin_ai.AskError):
                plugin_ai.ask("llama:m", "favorites", plugin="t", task="t", approved=("llama:m",))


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

    def test_new_time_after_a_failed_activation_is_never_unchanged(self):
        """agy r1: T1 armed; T2 written but daemon-reload fails while the old T1 timer stays enabled and
        active; the retry sees matching files and an active timer, and must still load T2."""
        sync = TimerSync(exec_path=self.EXEC, runner=self.runner, unit_dir=self.units)
        self.assertEqual(sync.sync(1_900_000_000), "armed")
        self.failing = {"daemon-reload"}
        self.assertEqual(sync.sync(1_900_000_060), "failed")
        self.failing = set()                              # is-enabled / is-active: the old timer, still 0
        self.calls.clear()
        self.assertEqual(sync.sync(1_900_000_060), "armed")
        self.assertEqual(self.calls[:3], [["daemon-reload"], ["enable", schedules.TIMER_UNIT],
                                          ["restart", schedules.TIMER_UNIT]])
        self.assertEqual(sync.sync(1_900_000_060), "unchanged")

    def test_a_new_process_does_not_trust_matching_files(self):
        TimerSync(exec_path=self.EXEC, runner=self.runner, unit_dir=self.units).sync(1_900_000_000)
        self.calls.clear()
        again = TimerSync(exec_path=self.EXEC, runner=self.runner, unit_dir=self.units)
        self.assertEqual(again.sync(1_900_000_000), "armed")
        self.assertIn(["daemon-reload"], self.calls)

    def test_results(self):
        for result in ("failed", "conflict"):
            self.assertTrue(timer_not_armed(result))
        for result in ("armed", "unchanged", "removed", "absent", "disabled", "", None):
            self.assertFalse(timer_not_armed(result))


def _app_methods(*names):
    """Methods of ui/app.py's EarthRadioApp, compiled without importing GTK (their source only)."""
    tree = ast.parse((ROOT / "ui" / "app.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "EarthRadioApp")
    funcs = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
    return ast.Module(body=funcs, type_ignores=[])


class QuitAfterFailedSyncTest(unittest.TestCase):
    """agy r1: a quit right after a failed sync (nothing queued any more, only the 60 s retry pending)
    still syncs once more and, when that fails too, sends the quit notification."""

    def make(self, result):
        sent, removed = [], []
        glib = mock.Mock()
        glib.source_remove = removed.append
        space = {"GLib": glib, "notify": mock.Mock(send=lambda msg, background=True: sent.append(msg)),
                 "_": lambda s: s, "timer_not_armed": timer_not_armed,
                 "TIMER_FAILED_QUIT_TEXT": schedules.TIMER_FAILED_QUIT_TEXT,
                 "TIMER_RETRY_SEC": schedules.TIMER_RETRY_SEC}
        exec(compile(_app_methods("_flush_timer_sync", "_sync_timer_now", "_set_timer_result"),
                     "app.py", "exec"), space)
        app = type("App", (), {k: space[k] for k in ("_flush_timer_sync", "_sync_timer_now", "_set_timer_result")})()
        app._timer_sync = mock.Mock(enabled=True, sync=mock.Mock(return_value=result))
        app.schedule_store = mock.Mock(earliest_fire=lambda: 1_900_000_000)
        app._timer_sync_id, app._timer_sync_busy, app._timer_sync_again = 0, False, False
        app._timer_failed, app._timer_retry_id, app._schedule_page = True, 77, None
        return app, sent, removed

    def test_quit_retries_and_notifies(self):
        app, sent, removed = self.make("failed")
        app._flush_timer_sync()
        app._timer_sync.sync.assert_called_once()
        self.assertEqual(sent, [schedules.TIMER_FAILED_QUIT_TEXT])
        self.assertEqual(removed, [77])
        self.assertEqual(app._timer_retry_id, 0)

    def test_quit_after_a_successful_retry_is_quiet(self):
        app, sent, _removed = self.make("armed")
        app._flush_timer_sync()
        app._timer_sync.sync.assert_called_once()
        self.assertEqual(sent, [])

    def test_a_non_quit_sync_shows_the_result_and_never_notifies(self):
        app, sent, _removed = self.make("failed")
        app._timer_retry_id = 0
        app._sync_timer_now()
        self.assertEqual(sent, [])
        self.assertTrue(app._timer_failed)


if __name__ == "__main__":
    unittest.main()
