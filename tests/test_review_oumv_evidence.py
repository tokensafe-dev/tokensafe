"""Tests for OUMV static-verify evidence in the Review Gatekeeper gate (4.1)."""

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import review_gate, review_policy  # noqa: E402


def _assessment(*paths):
    files = [
        SimpleNamespace(path=p, ignored_asset=False, is_doc=False, hunks=[])
        for p in paths
    ]
    return SimpleNamespace(files=files, contract_changes=[], head_ref="WORKING")


class TestOumvVerifyConfig(unittest.TestCase):
    def test_default_is_off_without_touching_policy_hash(self):
        cfg = review_policy.load_config_from_dict({})
        self.assertNotIn("oumv_verify", cfg)
        self.assertFalse(bool(cfg.get("oumv_verify", False)))

    def test_config_flag_normalized_to_bool(self):
        cfg = review_policy.load_config_from_dict({"oumv_verify": 1})
        self.assertIs(cfg["oumv_verify"], True)
        cfg_off = review_policy.load_config_from_dict({})
        self.assertNotIn("oumv_verify", cfg_off)

    def test_validate_policy_accepts_flag(self):
        res = review_policy.validate_policy_config({"oumv_verify": True})
        self.assertTrue(res["valid"], res)
        self.assertEqual([w for w in res["warnings"] if "oumv_verify" in w], [])
        bad = review_policy.validate_policy_config({"oumv_verify": "yes"})
        self.assertFalse(bad["valid"])


class TestOumvVerifyEvidence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = self.tmp.name
        os.makedirs(os.path.join(self.ws, "src"), exist_ok=True)
        with open(os.path.join(self.ws, "src", "App.tsx"), "w", encoding="utf-8") as fh:
            fh.write("export const App = () => null;\n")

    def _pkg(self, *args, **kwargs):
        return {"provider": "react", "role": "frontend", "path": "."}

    def test_skipped_by_default(self):
        ev, findings = review_gate.run_deterministic_gate(self.ws, _assessment("src/App.tsx"))
        self.assertEqual(ev.oumv_verdict, "skipped")
        self.assertEqual(ev.oumv_details, {})
        self.assertNotIn("oumv_verdict", ev.to_dict())
        self.assertEqual(findings, [])

    def test_passed_records_details(self):
        canned = {
            "status": "STATIC_PASSED",
            "mode": "OFFLINE_STATIC_VERIFY",
            "checks": {
                "syntax": {"status": "passed"},
                "staticSurface": {"endpoints": 0, "clientCalls": 0, "symbols": 3},
            },
        }
        with patch("tokensafe.retrofit.is_path_in_supported_oumv_scope", side_effect=self._pkg), \
             patch("tokensafe.oumv_gateway.OUMVGateway._static_verify", return_value=canned):
            ev, findings = review_gate.run_deterministic_gate(
                self.ws, _assessment("src/App.tsx"), oumv_verify=True
            )
        self.assertEqual(ev.oumv_verdict, "passed")
        self.assertEqual(ev.oumv_stack, "react")
        self.assertEqual(ev.oumv_details["src/App.tsx"]["status"], "STATIC_PASSED")
        self.assertEqual(ev.oumv_details["src/App.tsx"]["staticSurface"]["symbols"], 3)
        self.assertEqual(findings, [])
        payload = ev.to_dict()
        self.assertEqual(payload["oumv_verdict"], "passed")
        self.assertEqual(payload["oumv_stack"], "react")

    def test_failed_is_evidence_only(self):
        canned = {"status": "FAILED", "mode": "OFFLINE_STATIC_VERIFY", "checks": {}}
        with patch("tokensafe.retrofit.is_path_in_supported_oumv_scope", side_effect=self._pkg), \
             patch("tokensafe.oumv_gateway.OUMVGateway._static_verify", return_value=canned):
            ev, findings = review_gate.run_deterministic_gate(
                self.ws, _assessment("src/App.tsx"), oumv_verify=True
            )
        self.assertEqual(ev.oumv_verdict, "failed")
        # Blocking findings stay with the deterministic checks (syntax/guard/tests).
        self.assertEqual(findings, [])

    def test_unknown_target_is_not_failure(self):
        canned = {"status": "UNKNOWN", "mode": "OFFLINE_STATIC_VERIFY", "checks": {}}
        with patch("tokensafe.retrofit.is_path_in_supported_oumv_scope", side_effect=self._pkg), \
             patch("tokensafe.oumv_gateway.OUMVGateway._static_verify", return_value=canned):
            ev, _ = review_gate.run_deterministic_gate(
                self.ws, _assessment("src/App.tsx"), oumv_verify=True
            )
        self.assertEqual(ev.oumv_verdict, "skipped")
        self.assertEqual(ev.oumv_details["src/App.tsx"]["status"], "UNKNOWN")

    def test_non_oumv_workspace_untouched(self):
        with patch("tokensafe.retrofit.is_path_in_supported_oumv_scope", return_value=None):
            ev, _ = review_gate.run_deterministic_gate(
                self.ws, _assessment("src/App.tsx"), oumv_verify=True
            )
        self.assertEqual(ev.oumv_verdict, "skipped")
        self.assertEqual(ev.oumv_stack, "")
        self.assertEqual(ev.oumv_details, {})


if __name__ == "__main__":
    unittest.main()
