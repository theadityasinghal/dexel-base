"""
tests/test_llm_pool_cooldown.py - how the Gemini pool rides out Google's 503 "high demand" spikes.

Production (2026-11-24): every model returned one 503 within ~18 s, each was benched on all keys for 60 s,
and members got "All Google Gemini workers are currently on cooldown" while Google had already recovered.
A model-wide 503 bench is now short, an empty pool retries the soonest-recovering workers, and the
cascade reports the real last error instead of "None".
"""

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from utils.llm_pool import (
    DAILY_QUOTA_COOLDOWN_SECONDS,
    OVERLOAD_COOLDOWN_SECONDS,
    LLMPoolManager,
    PoolWorker,
)


class FakeError(Exception):
    def __init__(self, code, message):
        super().__init__(f"{code} {message}")
        self.code = code


OVERLOADED = FakeError(503, "UNAVAILABLE. This model is currently experiencing high demand.")
DAILY = FakeError(429, "RESOURCE_EXHAUSTED. Quota exceeded for metric: generate_content_free_tier_requests, quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier")


def make_pool(models=("m-a", "m-b"), keys=("k1", "k2")):
    pool = LLMPoolManager()
    pool.workers = [
        PoolWorker(provider="google", model=m, api_key=k, priority=i + 1)
        for i, m in enumerate(models)
        for k in keys
    ]
    pool._initialized = True
    return pool


class TestCooldowns(unittest.TestCase):
    def test_503_benches_whole_model_briefly(self):
        pool = make_pool()
        start = time.time()
        pool.mark_cooldown(pool.workers[0], OVERLOADED)
        benched = [w for w in pool.workers if w.model == "m-a"]
        self.assertTrue(all(not w.is_healthy() for w in benched))
        for w in benched:
            self.assertLessEqual(w.cooldown_until - start, OVERLOAD_COOLDOWN_SECONDS + 1)
        self.assertTrue(all(w.is_healthy() for w in pool.workers if w.model == "m-b"))

    def test_daily_quota_keeps_long_cooldown(self):
        pool = make_pool()
        start = time.time()
        pool.mark_cooldown(pool.workers[0], DAILY)
        self.assertGreaterEqual(pool.workers[0].cooldown_until - start, DAILY_QUOTA_COOLDOWN_SECONDS - 1)
        self.assertTrue(pool.workers[1].is_healthy())

    def test_soonest_recovering_skips_long_benches_and_dead_workers(self):
        pool = make_pool(models=("m-a", "m-b", "m-c"), keys=("k1",))
        now = time.time()
        a, b, c = pool.workers
        a.cooldown_until = now + 10
        b.cooldown_until = now + 5
        c.cooldown_until = now + DAILY_QUOTA_COOLDOWN_SECONDS
        self.assertEqual(pool.soonest_recovering(providers=["google"]), [b, a])
        b.is_active = False
        self.assertEqual(pool.soonest_recovering(providers=["google"]), [a])

    def test_soonest_recovering_tries_each_model_once(self):
        pool = make_pool(models=("m-a", "m-b"), keys=("k1", "k2"))
        pool.mark_cooldown(pool.workers[0], OVERLOADED)
        pool.mark_cooldown(pool.workers[2], OVERLOADED)
        picked = pool.soonest_recovering(providers=["google"])
        self.assertEqual([w.model for w in picked], ["m-a", "m-b"])

    def test_permanent_check_ignores_stray_digits(self):
        from utils.llm_pool import is_permanent_model_error
        self.assertFalse(is_permanent_model_error(FakeError(400, "prompt has 4104 tokens, function calling is not supported here")))
        self.assertTrue(is_permanent_model_error(FakeError(410, "Gone: reached its end of life")))
        self.assertTrue(is_permanent_model_error(RuntimeError("Error code: 410 - model is no longer available")))

def good_response():
    part = SimpleNamespace(text="hi there", thought=False, function_call=None)
    cand = SimpleNamespace(content=SimpleNamespace(parts=[part]), finish_reason="STOP")
    return SimpleNamespace(candidates=[cand])


if __name__ == "__main__":
    unittest.main()
