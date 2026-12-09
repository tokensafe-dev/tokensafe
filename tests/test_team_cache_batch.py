"""B8: the shared-cache hot path fetches its entries in parallel under one budget.

Two lookups used to run one after the other, so a slow cloud cost 2 x the
timeout before a prompt could proceed. The batch now gives every request only
the time left in a single deadline.
"""

import os
import time
import unittest
from unittest import mock

from tokensafe.team_cache import TeamCache
from tokensafe.team_cloud import TeamCloudPolicy


class TeamCacheBatchTest(unittest.TestCase):
    def setUp(self):
        # The class-level `get` cooldown survives across test modules: an
        # earlier test that trips it would otherwise make the cloud-answers
        # test skip the batch path, so this suite is order-dependent.
        self._orig_consent = os.environ.get("TOKENSAFE_TEAM_CACHE")
        os.environ["TOKENSAFE_TEAM_CACHE"] = "1"
        # Class-level cooldowns/misses survive across modules in one worker: an
        # earlier failure would make the cloud-answers test skip the batch path
        # (calls == 0) in the parallel and shuffled runs.
        TeamCache._cooldown_until = 0.0
        TeamCache._cooldowns.clear()
        TeamCache._miss_cache.clear()
        self.addCleanup(TeamCache._cooldowns.clear)
        self.addCleanup(TeamCache._miss_cache.clear)
        # Serial discovery shares one process; a leaked owner policy from
        # another module must not turn this legacy-consent suite off.
        self._policy_patch = mock.patch.object(
            TeamCloudPolicy, "get", return_value={"supported": False}
        )
        self._policy_patch.start()
        self.addCleanup(self._policy_patch.stop)
        self.addCleanup(self._restore_consent)

    def _restore_consent(self):
        if self._orig_consent is None:
            os.environ.pop("TOKENSAFE_TEAM_CACHE", None)
        else:
            os.environ["TOKENSAFE_TEAM_CACHE"] = self._orig_consent

    def test_lookups_run_in_parallel_under_one_budget(self):
        seen_timeouts = []

        def fake_get(cache_type, key_text, timeout=None, lic_key=None):
            seen_timeouts.append(timeout)
            time.sleep(0.3)
            return f"{cache_type}:{key_text}"

        with mock.patch.object(
            TeamCache, "_is_team_tier", new=classmethod(lambda cls: (True, "TS2.test"))
        ), mock.patch.object(
            TeamCache, "_prefetch_impl", new=classmethod(lambda cls, *a, **k: None)
        ), mock.patch.object(TeamCache, "get", new=staticmethod(fake_get)):
            started = time.monotonic()
            result = TeamCache.get_many(
                [("PROMPT", "a"), ("PROMPT_TMPL", "b")], timeout=1.0
            )
            elapsed = time.monotonic() - started

        self.assertEqual(
            result,
            {("PROMPT", "a"): "PROMPT:a", ("PROMPT_TMPL", "b"): "PROMPT_TMPL:b"},
        )
        # Sequential would be 0.6 s; the parallel batch stays near one sleep.
        self.assertLess(elapsed, 0.55)
        self.assertTrue(all(timeout <= 1.0 for timeout in seen_timeouts))
        # The shared budget shrinks: one request saw less than the full deadline.
        self.assertLess(min(seen_timeouts), 1.0)

    def test_a_non_team_license_never_touches_the_network(self):
        def explode(*_args, **_kwargs):
            raise AssertionError("TeamCache.get must not run without a team license")

        with mock.patch.object(
            TeamCache, "_is_team_tier", new=classmethod(lambda cls: (False, ""))
        ), mock.patch.object(TeamCache, "get", new=staticmethod(explode)):
            result = TeamCache.get_many([("PROMPT", "a")])

        self.assertEqual(result, {("PROMPT", "a"): None})

    def test_a_stalled_request_does_not_stack_the_deadline(self):
        def slow_get(cache_type, key_text, timeout=None, lic_key=None):
            time.sleep(0.35)
            return "late"

        with mock.patch.object(
            TeamCache, "_is_team_tier", new=classmethod(lambda cls: (True, "TS2.test"))
        ), mock.patch.object(
            TeamCache, "_prefetch_impl", new=classmethod(lambda cls, *a, **k: None)
        ), mock.patch.object(TeamCache, "get", new=staticmethod(slow_get)):
            started = time.monotonic()
            result = TeamCache.get_many(
                [("PROMPT", "a"), ("PROMPT_TMPL", "b")], timeout=0.1
            )
            elapsed = time.monotonic() - started

        # The deadline fired before either answered: both are misses, and the
        # wait is one response window, not two stacked budgets.
        self.assertEqual(result, {("PROMPT", "a"): None, ("PROMPT_TMPL", "b"): None})
        self.assertLess(elapsed, 0.6)


    def test_two_lookups_use_one_batch_request_when_the_cloud_answers(self):
        calls = []

        def fake_prefetch(cls, lookups, timeout=None, lic_key=None):
            calls.append(list(lookups))
            return {item: ("batched" if item[0] == "PROMPT" else None) for item in lookups}

        def explode(*_args, **_kwargs):
            raise AssertionError("per-key get must not run when the batch answered")

        with mock.patch.object(
            TeamCache, "_is_team_tier", new=classmethod(lambda cls: (True, "TS2.test"))
        ), mock.patch.object(
            TeamCache, "_prefetch_impl", new=classmethod(fake_prefetch)
        ), mock.patch.object(TeamCache, "get", new=staticmethod(explode)):
            result = TeamCache.get_many(
                [("PROMPT", "a"), ("PROMPT_TMPL", "b")], timeout=1.0
            )

        self.assertEqual(len(calls), 1)
        self.assertEqual(result, {("PROMPT", "a"): "batched", ("PROMPT_TMPL", "b"): None})


if __name__ == "__main__":
    unittest.main()
