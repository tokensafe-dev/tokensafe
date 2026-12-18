"""Session / subagent budgets: account, warn once, stop a runaway fan-out."""

import json
import os
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from tokensafe import config_store, session_budgets


class BudgetTestBase(unittest.TestCase):
    def setUp(self):
        self.data_dir = tempfile.mkdtemp(prefix="ts_budget_")
        self.addCleanup(shutil.rmtree, self.data_dir, ignore_errors=True)
        self._env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data_dir})
        self._env.start()
        self.addCleanup(self._env.stop)
        for name in ("TOKENSAFE_SESSION_TOKEN_BUDGET", "TOKENSAFE_SESSION_CALL_BUDGET",
                     "TOKENSAFE_SUBAGENT_TOKEN_BUDGET"):
            os.environ.pop(name, None)


class LimitsTest(BudgetTestBase):
    def test_default_is_accounting_only(self):
        self.assertEqual(session_budgets.limits(), {
            "session_tokens": 0, "session_calls": 0, "subagent_tokens": 0,
        })

    def test_env_overrides(self):
        with patch.dict(os.environ, {
            "TOKENSAFE_SESSION_TOKEN_BUDGET": "50000",
            "TOKENSAFE_SESSION_CALL_BUDGET": "40",
            "TOKENSAFE_SUBAGENT_TOKEN_BUDGET": "20000",
        }):
            self.assertEqual(session_budgets.limits()["session_tokens"], 50000)
            self.assertEqual(session_budgets.limits()["session_calls"], 40)
            self.assertEqual(session_budgets.limits()["subagent_tokens"], 20000)

    def test_garbage_env_is_ignored(self):
        with patch.dict(os.environ, {"TOKENSAFE_SESSION_TOKEN_BUDGET": "lots"}):
            self.assertEqual(session_budgets.limits()["session_tokens"], 0)

    def test_config_keys_validate(self):
        self.assertEqual(config_store.parse_value("session_token_budget", "50000"), 50000)
        self.assertEqual(config_store.parse_value("subagent_token_budget", "0"), 0)
        with self.assertRaises(ValueError):
            config_store.parse_value("session_call_budget", "-3")


class ClassifyTest(unittest.TestCase):
    def test_subagent_ids(self):
        self.assertEqual(session_budgets.classify_session("sess_subagent_abc"), "subagent")
        self.assertEqual(session_budgets.classify_session("x/subagents/agent-7"), "subagent")
        self.assertEqual(session_budgets.classify_session("sess_main"), "main")


class EvaluateTest(BudgetTestBase):
    def test_no_limits_allows(self):
        res = session_budgets.evaluate("sess_1", tokens_this_request=100)
        self.assertEqual(res["decision"], "allow")
        self.assertEqual(res["state"]["calls"], 1)
        self.assertEqual(res["state"]["est_tokens"], 100)

    def test_warn_once_at_eighty_percent(self):
        with patch.dict(os.environ, {"TOKENSAFE_SESSION_TOKEN_BUDGET": "1000"}):
            first = session_budgets.evaluate("sess_2", tokens_this_request=850)
            self.assertEqual(first["decision"], "warn")
            second = session_budgets.evaluate("sess_2", tokens_this_request=10)
            self.assertEqual(second["decision"], "allow")
            self.assertGreaterEqual(second["state"]["calls"], 2)

    def test_exhausted_above_limit(self):
        with patch.dict(os.environ, {"TOKENSAFE_SESSION_TOKEN_BUDGET": "1000"}):
            res = session_budgets.evaluate("sess_3", tokens_this_request=1200)
            self.assertEqual(res["decision"], "exhausted")
            self.assertIn("token budget exceeded", res["reason"])

    def test_call_budget_exhaustion(self):
        with patch.dict(os.environ, {"TOKENSAFE_SESSION_CALL_BUDGET": "2"}):
            session_budgets.evaluate("sess_4", tokens_this_request=1)
            session_budgets.evaluate("sess_4", tokens_this_request=1)
            res = session_budgets.evaluate("sess_4", tokens_this_request=1)
            self.assertEqual(res["decision"], "exhausted")
            self.assertIn("call budget exceeded", res["reason"])

    def test_subagent_uses_its_own_token_limit(self):
        with patch.dict(os.environ, {
            "TOKENSAFE_SESSION_TOKEN_BUDGET": "100000",
            "TOKENSAFE_SUBAGENT_TOKEN_BUDGET": "500",
        }):
            res = session_budgets.evaluate("sess_subagent_9", tokens_this_request=600)
            self.assertEqual(res["kind"], "subagent")
            self.assertEqual(res["decision"], "exhausted")

    def test_ledger_is_pruned_by_ttl(self):
        path = session_budgets.state_path()
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({
                "old": {"calls": 1, "est_tokens": 1, "kind": "main",
                        "started": time.time() - 90000, "last_seen": time.time() - 90000},
            }, handle)
        session_budgets.record_usage("fresh", tokens=5)
        with open(path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        self.assertIn("fresh", state)
        self.assertNotIn("old", state)

    def test_budget_note_and_stop_message_are_actionable(self):
        note = session_budgets.budget_note("subagent", "token budget at ~900 of 1000", {})
        self.assertIn("subagent", note.lower())
        self.assertIn("budget", note.lower())
        stop = session_budgets.stop_message("subagent", "token budget exceeded")
        self.assertIn("not sent upstream", stop)


if __name__ == "__main__":
    unittest.main()
