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
        res_auto = review_policy.validate_policy_config({"oumv_verify": "auto"})
        self.assertTrue(res_auto["valid"], res_auto)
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

    def test_live_verify_passed_records_live_mode(self):
        live_res = {"status": "passed", "passed": True, "statusCode": 200, "rolledBack": True}
        with patch("tokensafe.retrofit.is_path_in_supported_oumv_scope", side_effect=self._pkg), \
             patch("tokensafe.oumv_gateway.OUMVGateway.get_live_ports", return_value=[5173]), \
             patch("tokensafe.oumv_policy.is_read_only", return_value=False), \
             patch("tokensafe.oumv_gateway.OUMVGateway.verify", return_value=live_res):
            ev, findings = review_gate.run_deterministic_gate(
                self.ws, _assessment("src/App.tsx"), oumv_verify="auto"
            )
        self.assertEqual(ev.oumv_mode, "live")
        self.assertEqual(ev.oumv_verdict, "passed")
        self.assertEqual(ev.oumv_details["src/App.tsx"]["statusCode"], 200)
        self.assertTrue(ev.oumv_details["src/App.tsx"]["rolledBack"])
        self.assertEqual(findings, [])

    def test_live_verify_failed_emits_runtime_blocker(self):
        live_res = {"status": "failed", "passed": False, "statusCode": 500}
        with patch("tokensafe.retrofit.is_path_in_supported_oumv_scope", side_effect=self._pkg), \
             patch("tokensafe.oumv_gateway.OUMVGateway.get_live_ports", return_value=[5173]), \
             patch("tokensafe.oumv_policy.is_read_only", return_value=False), \
             patch("tokensafe.oumv_gateway.OUMVGateway.verify", return_value=live_res):
            ev, findings = review_gate.run_deterministic_gate(
                self.ws, _assessment("src/App.tsx"), oumv_verify="auto"
            )
        self.assertEqual(ev.oumv_mode, "live")
        self.assertEqual(ev.oumv_verdict, "failed")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].severity, "blocker")
        self.assertEqual(findings[0].category, "runtime")

    def test_auto_mode_offline_sets_unavailable_and_unknown(self):
        with patch("tokensafe.retrofit.is_path_in_supported_oumv_scope", side_effect=self._pkg), \
             patch("tokensafe.oumv_gateway.OUMVGateway.get_live_ports", return_value=[]), \
             patch("tokensafe.review_gate._collect_recorded_oumv_evidence", return_value={}):
            ev, findings = review_gate.run_deterministic_gate(
                self.ws, _assessment("src/App.tsx"), oumv_verify="auto"
            )
        self.assertEqual(ev.oumv_mode, "unavailable")
        self.assertEqual(ev.oumv_verdict, "skipped")
        self.assertEqual(findings, [])
        review_gate._populate_evidence_unknowns(ev, critic_status="disabled")
        areas = {u.get("area") for u in ev.unknowns}
        self.assertIn("runtime_evidence", areas)

    def test_recorded_verify_failed_emits_runtime_blocker(self):
        rec = {
            "src/App.tsx": {
                "status": "FAILED",
                "mode": "recorded",
                "target": "src/App.tsx",
                "passed": False,
                "timestamp": "2026-12-21T00:00:00Z",
            }
        }
        with patch("tokensafe.retrofit.is_path_in_supported_oumv_scope", side_effect=self._pkg), \
             patch("tokensafe.oumv_gateway.OUMVGateway.get_live_ports", return_value=[]), \
             patch("tokensafe.review_gate._collect_recorded_oumv_evidence", return_value=rec):
            ev, findings = review_gate.run_deterministic_gate(
                self.ws, _assessment("src/App.tsx"), oumv_verify="auto"
            )
        self.assertEqual(ev.oumv_mode, "recorded")
        self.assertEqual(ev.oumv_verdict, "failed")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].category, "runtime")

    def test_css_file_skipped_by_oumv_router(self):
        css_path = os.path.join(self.ws, "src", "App.css")
        with open(css_path, "w", encoding="utf-8") as fh:
            fh.write(".app { color: blue; }\n")
        with patch("tokensafe.oumv_gateway.OUMVGateway.get_live_ports", return_value=[5173]), \
             patch("tokensafe.oumv_gateway.OUMVGateway.verify") as mock_verify:
            ev, findings = review_gate.run_deterministic_gate(
                self.ws, _assessment("src/App.css"), oumv_verify="auto"
            )
        self.assertEqual(ev.oumv_mode, "none")
        self.assertEqual(ev.oumv_verdict, "skipped")
        mock_verify.assert_not_called()
        self.assertEqual(findings, [])

    def test_critic_bundle_includes_runtime_evidence(self):
        ev = review_gate.VerificationEvidence(oumv_mode="live", oumv_verdict="passed", oumv_stack="react", oumv_details={"src/App.tsx": {"passed": True}})
        assess = SimpleNamespace(tier="tier_1", score=30, god_nodes_hit=[], routes_affected=[], blast_radius_files=[], reasons=[], hotspots=[], sliced_diff="", orig_diff_tokens=0)
        bundle = review_gate.build_critic_bundle(self.ws, assess, evidence=ev)
        self.assertIn("OUMV_RUNTIME_EVIDENCE: mode=live verdict=passed stack=react targets=1", bundle["text"])


if __name__ == "__main__":
    unittest.main()
