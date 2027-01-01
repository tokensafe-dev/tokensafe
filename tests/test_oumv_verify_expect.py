"""`oumv verify` must never report a pass for an `expect` nobody evaluated."""

import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import verify_ledger
from tokensafe.oumv_expect import evaluate_expect
from tokensafe.oumv_gateway import OUMVGateway


class TestVerifyExpect(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = os.path.join(tmp.name, "repo")
        os.makedirs(self.repo)
        with open(os.path.join(self.repo, "app.py"), "w", encoding="utf-8") as fh:
            fh.write("def handler(): return 1\n")
        env = patch.dict(os.environ, {"TOKENSAFE_VERIFY_LEDGER_DIR": os.path.join(tmp.name, "ledger")})
        env.start()
        self.addCleanup(env.stop)

    def _verify_live(self, payload, reply):
        with patch.object(OUMVGateway, "_resolve_client_url", return_value="http://127.0.0.1:1/__oumv/rpc"), \
             patch.object(OUMVGateway, "_rpc_call", return_value=reply) as rpc:
            res = OUMVGateway.verify("app.py", payload=payload, workspace_dir=self.repo)
        return res, rpc

    def test_cached_pass_does_not_answer_a_request_with_assertions(self):
        verify_ledger.record_verification(
            self.repo, rel_path="app.py", target="app.py",
            passed=True, live=True, role="backend", status_code=200,
        )
        res, rpc = self._verify_live(
            {"expect": {"statusCode": 201}}, {"status": "passed", "statusCode": 200, "diff": {}},
        )
        rpc.assert_called_once()
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["assertionStatus"], "failed")

    def test_unevaluated_sql_invariants_are_not_a_pass(self):
        res, _ = self._verify_live(
            {"expect": {"statusCode": 200, "sqlInvariants": [{"sql": "SELECT 1", "expectRowCount": 1}]}},
            {"status": "passed", "statusCode": 200, "assertionStatus": "not_checked", "diff": {}},
        )
        self.assertEqual(res["assertionStatus"], "not_checked")
        self.assertTrue(any("sqlInvariants" in item for item in res["scope"]["notExecuted"]))

    def test_sql_invariants_do_not_hide_a_failed_assertion(self):
        status, mismatches = evaluate_expect(
            {"statusCode": 201, "sqlInvariants": [{"sql": "SELECT 1"}]}, status_code=200,
        )
        self.assertEqual(status, "failed")
        self.assertEqual(len(mismatches), 1)

    def test_offline_verify_says_expect_was_not_checked(self):
        with patch.object(OUMVGateway, "_resolve_client_url", side_effect=RuntimeError("offline")), \
             patch("tokensafe.dev_supervisor.ensure_live_runtime", return_value={"state": "offline"}):
            res = OUMVGateway.verify("app.py", payload={"expect": {"statusCode": 201}}, workspace_dir=self.repo)
        self.assertEqual(res["mode"], "OFFLINE_STATIC_VERIFY")
        self.assertEqual(res["assertionStatus"], "not_checked")
        self.assertTrue(any("expect" in item for item in res["scope"]["notExecuted"]))


if __name__ == "__main__":
    unittest.main()
