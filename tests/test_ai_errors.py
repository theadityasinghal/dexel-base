"""tests/test_ai_errors.py - friendly AI failures: classification, back-off and the message bank."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from utils import ai_error_ui
from utils.agent import runner as runner_mod
from utils.agent.context import ToolContext
from utils.agent.registry import registry
from utils.agent.runner import AgentRunner
from utils.ai_error_ui import ERROR_LINES, AIErrorThrottle, build_error_view, pick_line
from utils.ai_errors import AIErrorKind, AIUnavailableError, classify, exhausted


class ApiError(Exception):
    def __init__(self, code, status="", message=""):
        super().__init__(message or f"{code} {status}")
        self.code = code
        self.status_code = code
        self.status = status
        self.details = {"error": {"code": code, "status": status, "message": message}}


class TestClassify(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(classify(ApiError(429, "RESOURCE_EXHAUSTED")), AIErrorKind.BUSY)
        self.assertEqual(classify(ApiError(503, "UNAVAILABLE")), AIErrorKind.BUSY)
        self.assertEqual(classify(asyncio.TimeoutError()), AIErrorKind.TIMEOUT)
        self.assertEqual(classify(ApiError(401, "UNAUTHENTICATED")), AIErrorKind.AUTH)
        self.assertEqual(classify(RuntimeError("Empty parts (SAFETY)")), AIErrorKind.BLOCKED)
        self.assertEqual(classify(ValueError("boom")), AIErrorKind.UNKNOWN)
        self.assertEqual(classify(None), AIErrorKind.UNKNOWN)

    def test_typed_error_keeps_its_kind(self):
        self.assertEqual(classify(AIUnavailableError("x", kind=AIErrorKind.QUOTA)), AIErrorKind.QUOTA)

    def test_exhausted_without_last_error_is_busy(self):
        err = exhausted("All pooled Gemini cascade workers failed (4 attempted). Last error: None", None)
        self.assertEqual(err.kind, AIErrorKind.BUSY)
        self.assertIn("Last error: None", str(err))  # detail stays for the log


class TestThrottle(unittest.TestCase):
    def test_first_allowed_then_quiet_then_doubles_and_caps(self):
        t = AIErrorThrottle(schedule=(30, 60, 120), quiet_reset=1000)
        k, b = "chan", AIErrorKind.BUSY
        self.assertTrue(t.allow(k, b, now=0))
        self.assertFalse(t.allow(k, b, now=10))
        self.assertTrue(t.allow(k, b, now=31))     # next gap 60
        self.assertFalse(t.allow(k, b, now=90))
        self.assertTrue(t.allow(k, b, now=92))     # next gap 120
        self.assertFalse(t.allow(k, b, now=200))
        self.assertTrue(t.allow(k, b, now=213))    # capped at 120
        self.assertFalse(t.allow(k, b, now=300))
        self.assertTrue(t.allow(k, b, now=334))

    def test_success_resets_and_channels_are_isolated(self):
        t = AIErrorThrottle(schedule=(30, 60), quiet_reset=1000)
        self.assertTrue(t.allow("a", AIErrorKind.BUSY, now=0))
        self.assertFalse(t.allow("a", AIErrorKind.BUSY, now=1))
        self.assertTrue(t.allow("b", AIErrorKind.BUSY, now=1))
        t.success("a")
        self.assertTrue(t.allow("a", AIErrorKind.BUSY, now=2))

    def test_new_kind_and_long_quiet_show_a_card(self):
        t = AIErrorThrottle(schedule=(30, 60), quiet_reset=100)
        self.assertTrue(t.allow("a", AIErrorKind.BUSY, now=0))
        self.assertTrue(t.allow("a", AIErrorKind.AUTH, now=1))
        self.assertTrue(t.allow("a", AIErrorKind.AUTH, now=500))


class TestNotify(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ai_error_ui.throttle._states.clear()

    async def test_second_failure_reacts_instead_of_posting(self):
        channel = SimpleNamespace(id=1, send=mock.AsyncMock())
        msg = SimpleNamespace(to_reference=lambda **_k: None, add_reaction=mock.AsyncMock())
        self.assertTrue(await ai_error_ui.notify(channel, RuntimeError("x"), reply_to=msg))
        self.assertFalse(await ai_error_ui.notify(channel, RuntimeError("x"), reply_to=msg))
        self.assertEqual(channel.send.await_count, 1)
        msg.add_reaction.assert_awaited_once()


class TestMessageBank(unittest.TestCase):
    def test_every_kind_has_clean_lines(self):
        for kind in AIErrorKind:
            self.assertTrue(ERROR_LINES.get(kind), kind)
        for lines in ERROR_LINES.values():
            for line in lines:
                self.assertLess(len(line), 120)
                self.assertNotIn("—", line)
                for bad in ("cascade", "Gemini", "429", "503", "Last error", "Traceback"):
                    self.assertNotIn(bad, line)

    def test_no_immediate_repeat_and_view_builds(self):
        picks = [pick_line(AIErrorKind.BUSY, key="c") for _ in range(30)]
        self.assertTrue(all(a != b for a, b in zip(picks, picks[1:])))
        self.assertTrue(build_error_view(AIErrorKind.UNKNOWN).children)


class TestRunnerRaises(unittest.IsolatedAsyncioTestCase):
    async def test_failed_turn_raises_instead_of_returning_warning_text(self):
        runner = AgentRunner(provider="google")

        async def cascade(self_, **_k):
            raise exhausted("All pooled Gemini cascade workers failed or timed out (4 attempted). Last error: None", None)

        ctx = ToolContext(bot=SimpleNamespace(get_cog=lambda n: None, user=SimpleNamespace(id=9)), guild=None,
                          channel=SimpleNamespace(id=1), author=SimpleNamespace(id=2, display_name="u"))
        with mock.patch.object(AgentRunner, "_call_gemini_cascade", cascade), \
                mock.patch.object(runner_mod.llm_pool, "get_candidate_workers", lambda **_k: []), \
                mock.patch.object(registry, "get_tool_definitions", lambda **_k: None), \
                mock.patch.object(AgentRunner, "_sanitize_contents", lambda self_, c: c):
            with self.assertRaises(AIUnavailableError) as cm:
                await runner.run(ctx=ctx, user_prompt="hi", system_instruction="sys")
        self.assertEqual(cm.exception.kind, AIErrorKind.BUSY)


if __name__ == "__main__":
    unittest.main()
