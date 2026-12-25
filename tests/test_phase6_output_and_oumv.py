"""Phase 6 tests: OCC line-range edits, AST verify reuse, effort clamp safety, auto model routing & OUMV diagnose."""
import hashlib
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.batch_editor import execute_batch_edits
from tokensafe.oumv_gateway import OUMVGateway
from tokensafe.proxy_pkg import governor
from tokensafe.verify_cache import ast_digest, is_semantically_unchanged


class TestPhase6OutputAndOumv(unittest.TestCase):
    def test_occ_expected_version_line_range_edit_and_conflict(self):
        with tempfile.TemporaryDirectory() as td:
            fpath = os.path.join(td, "big.py")
            lines = [f"x_{i} = {i}" for i in range(120)]
            content = "\n".join(lines) + "\n"
            with open(fpath, "w", encoding="utf-8") as f:
                f.write(content)
            sha12 = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]

            # Wrong expected_version -> fail-closed CONFLICT_DETECTED
            bad = execute_batch_edits(
                [{"path": "big.py", "expected_version": "000000000000", "hunks": [{"start_line": 5, "end_line": 5, "replacement": ["x_4 = 999"]}]}],
                cwd=td,
            )
            self.assertFalse(bad["success"])
            self.assertIn("CONFLICT_DETECTED", str(bad))

            # Matching expected_version -> allows target-less line-range edit
            ok = execute_batch_edits(
                [{"path": "big.py", "expected_version": sha12, "hunks": [{"start_line": 5, "end_line": 5, "replacement": ["x_4 = 999"]}]}],
                cwd=td,
                read_coverage=lambda p, s, e: ([], e - s + 1),
            )
            self.assertTrue(ok["success"], f"Expected OCC line-range edit success, got: {ok}")
            with open(fpath, "r", encoding="utf-8") as f:
                self.assertIn("x_4 = 999", f.read())

    def test_semantic_verify_cache_ast_unchanged(self):
        py_v1 = 'def add(a, b):\n    """Old doc."""\n    return a + b\n'
        py_v2 = 'def add(a, b):\n    """Updated docstrings only."""\n    # extra comment\n    return a + b\n'
        py_v3 = 'def add(a, b):\n    return a - b\n'
        self.assertTrue(is_semantically_unchanged("a.py", py_v1, py_v2))
        self.assertFalse(is_semantically_unchanged("a.py", py_v1, py_v3))
        self.assertEqual(ast_digest("README.md", "hi"), "doc_only")

    def test_effort_clamp_skips_errors_and_supports_gemini_responses(self):
        err_msgs = [
            {"role": "user", "content": "fix"},
            {"role": "tool", "content": "FAILED tests/test_x.py AssertionError: boom"},
        ]
        p_err = {"model": "claude-sonnet-4", "thinking": {"type": "enabled"}}
        self.assertIsNone(governor._apply_effort_clamp(p_err, err_msgs, "anthropic"))

        ok_msgs = [
            {"role": "user", "content": "update"},
            {"role": "tool", "content": "Applied 1 file successfully."},
        ]
        p_gem = {"model": "gemini-2.5-pro", "generationConfig": {"thinkingConfig": {"thinkingBudget": 8192}}}
        self.assertEqual(governor._apply_effort_clamp(p_gem, ok_msgs, "gemini"), "low")
        self.assertEqual(p_gem["generationConfig"]["thinkingConfig"]["thinkingBudget"], 512)

        p_resp = {"model": "gpt-5", "reasoning": {"effort": "high"}}
        self.assertEqual(governor._apply_effort_clamp(p_resp, ok_msgs, "openai"), "low")
        self.assertEqual(p_resp["reasoning"]["effort"], "low")

    def test_auto_model_tier_routing_and_blacklist(self):
        governor.clear_fast_model_blacklist()
        ok_msgs = [
            {"role": "user", "content": "rename helper"},
            {"role": "tool", "content": "Applied 1 file successfully."},
        ]
        err_msgs = [
            {"role": "user", "content": "rename helper"},
            {"role": "tool", "content": "Traceback (most recent call last): ValueError"},
        ]
        with patch.dict(os.environ, {"TOKENSAFE_MODEL_ROUTING": "auto"}):
            # Cold cache + clean tool continuation -> fast sibling
            p = {"model": "claude-sonnet-4-5"}
            fast = governor.select_fast_model(p, ok_msgs, "anthropic", cache_warm=False, key_fp="k1")
            self.assertEqual(fast, "claude-haiku-4-5-20251001")
            # Error in tool message -> never downgrade
            self.assertIsNone(governor.select_fast_model(p, err_msgs, "anthropic", cache_warm=False, key_fp="k1"))
            # Blacklist after 404/400 -> never retry rejected fast model
            governor.blacklist_fast_model("k1", fast)
            self.assertIsNone(governor.select_fast_model(p, ok_msgs, "anthropic", cache_warm=False, key_fp="k1"))
        governor.clear_fast_model_blacklist()

    def test_oumv_diagnose_correlates_traceparent(self):
        fake_obs = {
            "traces": [
                {"url": "/api/auth", "status": 500, "error": "panic", "traceparent": "00-abc-def-01", "source": "backend"},
                {"url": "/api/auth", "status": 500, "traceparent": "00-abc-def-01", "source": "frontend"},
            ]
        }
        with tempfile.TemporaryDirectory() as td, \
             patch.object(OUMVGateway, "observe", return_value=fake_obs), \
             patch.object(OUMVGateway, "understand", return_value={"rootCause": "db_timeout"}):
            pkt = OUMVGateway.diagnose(target="/api/auth", workspace_dir=td)
            self.assertEqual(len(pkt["errors"]), 2)
            self.assertEqual(len(pkt["correlatedTraces"]), 1)
            self.assertEqual(pkt["causality"]["rootCause"], "db_timeout")


if __name__ == "__main__":
    unittest.main()
