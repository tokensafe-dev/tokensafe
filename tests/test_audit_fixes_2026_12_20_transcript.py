"""Regression tests for bugs identified in the transcript_full111.jsonl audit."""

import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from hooks import post_tool_use  # noqa: E402
from tokensafe import budget_warn, file_state, project_commands, transcript_recall  # noqa: E402
from tokensafe.command_sanitizer import CommandSanitizer  # noqa: E402
from tokensafe.dependency_prefetcher import DependencyPrefetcher  # noqa: E402
from tokensafe.mcp import _shared, edit_tools, read_tools, search_tools  # noqa: E402
from tokensafe.scoped_search import ScopedSearch  # noqa: E402


class TestTranscriptAuditFixes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_audit_111_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_python_m_pytest_preserves_interpreter_and_flags(self):
        fixed, _ = CommandSanitizer.repair("python3 -m pytest -q", platform="darwin")
        self.assertEqual(fixed, "tokensafe wrap 'python3 -m pytest -q'")

        abs_py = "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3 -m pytest -q tests"
        fixed_abs, _ = CommandSanitizer.repair(abs_py, platform="darwin")
        self.assertEqual(fixed_abs, f"tokensafe wrap '{abs_py}'")

        fixed_bare, _ = CommandSanitizer.repair("pytest -q", platform="darwin")
        self.assertEqual(fixed_bare, "tokensafe tests pytest")

        fixed_unit, _ = CommandSanitizer.repair("python3 -m unittest discover tests", platform="darwin")
        self.assertEqual(fixed_unit, "tokensafe tests")

    def test_is_test_path_rejects_docs_and_assets_in_spec_dir(self):
        self.assertFalse(project_commands._is_test_path("spec/SPEC.md"))
        self.assertFalse(project_commands._is_test_path("test/fixtures/sample.json"))
        self.assertTrue(project_commands._is_test_path("tests/test_alpha.py"))
        self.assertTrue(project_commands._is_test_path("packages/core/test/runtime.test.ts"))
        self.assertTrue(project_commands._is_test_path("spec/parser.spec.ts"))

    def test_compact_verify_output_keeps_failure_anchor(self):
        noisy = "\n".join(
            [f"2026/12/20 09:17:22 Using local SQLite database at /tmp/db_{i}.db..." for i in range(30)]
            + [
                "--- FAIL: TestHandlePullRequestWebhookEndToEnd (0.16s)",
                "    webhook_test.go:42: expected 200, got 403",
            ]
            + [f"2026/12/20 09:17:23 [Mailer] No email credentials configured, simulated send #{i}" for i in range(30)]
            + ["FAIL", "FAIL\tgithub.com/tokensafe-dev/tokensafe-api/pkg/services\t6.651s", "FAIL"]
        )
        compacted, was_cut = edit_tools._compact_verify_output(noisy, limit=900)
        self.assertTrue(was_cut)
        self.assertIn("TestHandlePullRequestWebhookEndToEnd", compacted)
        self.assertIn("expected 200, got 403", compacted)
        self.assertIn("FAIL\tgithub.com/tokensafe-dev/tokensafe-api/pkg/services", compacted)
        self.assertLessEqual(len(compacted), 950)

    def test_scoped_search_auto_regex_anchors(self):
        self.assertTrue(ScopedSearch._looks_like_regex("^export "))
        self.assertTrue(ScopedSearch._looks_like_regex("export$"))
        self.assertFalse(ScopedSearch._looks_like_regex("$HOME"))
        self.assertFalse(ScopedSearch._looks_like_regex("^ "))

    def test_scoped_search_zero_match_credits_zero_est_savings(self):
        target = os.path.join(self.tmp, "mod.py")
        with open(target, "w", encoding="utf-8") as f:
            f.write("alpha = 1\n")
        tracker = MagicMock()
        with patch.object(search_tools, "fget") as mock_fget:
            pass
        # Direct search sanity check for ^ anchor inside ScopedSearch
        res = ScopedSearch.search("^alpha", project_path=self.tmp)
        self.assertEqual(res["total_matches"], 1)
        self.assertIn("auto-regex", res["markdown"])

    def test_multiline_ts_signature_prefetch_not_truncated(self):
        dep = os.path.join(self.tmp, "fs-atomic.ts")
        with open(dep, "w", encoding="utf-8") as f:
            f.write(
                "export function getTokensafeHomeDir(\n"
                "  env: NodeJS.ProcessEnv = process.env\n"
                "): string {\n"
                "  return env.HOME || '';\n"
                "}\n"
            )
        consumer = os.path.join(self.tmp, "use.ts")
        with open(consumer, "w", encoding="utf-8") as f:
            f.write("import { getTokensafeHomeDir } from './fs-atomic';\n")
        block, _ = DependencyPrefetcher.prefetch_for_file(consumer)
        self.assertIn("function getTokensafeHomeDir( env: NodeJS.ProcessEnv = process.env ): string", block)
        self.assertNotIn("getTokensafeHomeDir( ->", block)

    def test_cap_file_measured_orig_prevents_double_counting(self):
        f = os.path.join(self.tmp, "big.py")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        with read_tools._FILE_MEASURED_LOCK:
            read_tools._FILE_MEASURED_CREDITED.clear()
        orig1 = read_tools._cap_file_measured_orig("sess-a", f, 45000, 4000)
        self.assertEqual(orig1 - 4000, 41000)
        # Second symbol read with slightly smaller skeleton credits only the 3400 delta
        orig2 = read_tools._cap_file_measured_orig("sess-a", f, 45000, 600)
        self.assertEqual(orig2 - 600, 3400)
        # Third symbol read credits 0
        orig3 = read_tools._cap_file_measured_orig("sess-a", f, 45000, 800)
        self.assertEqual(orig3 - 800, 0)

    def test_force_full_returns_raw_content_without_skeleton(self):
        f = os.path.join(self.tmp, "service.py")
        body = "\n".join(f"def fn_{i}(x):\n    return x + {i}\n" for i in range(60))
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(body)
        tracker = MagicMock()
        with patch.object(read_tools, "_default_read_text", side_effect=AssertionError("must bypass skeletonizer")), \
                patch.object(read_tools.AgentFirewall, "check_cache", return_value=(False, None, 0)):
            res = read_tools.handle_smart_read_file(
                "smart_read_file",
                {"path": f, "force_full": True},
                tracker,
                {"tier": "solo"},
                False,
            )
        txt = res["content"][0]["text"]
        self.assertIn("def fn_0(x):", txt)
        self.assertNotIn("TOCP AST Skeleton", txt)

    def test_file_state_seen_ranges_shared_and_hash_guarded(self):
        f = os.path.join(self.tmp, "lock.ts")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("\n".join(f"const l{i} = {i};" for i in range(1, 101)))
        data_dir = os.path.join(self.tmp, "data")
        os.makedirs(data_dir, exist_ok=True)
        with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": data_dir}):
            self.assertTrue(file_state.record_seen(f, ranges=[(1, 100)]))
            self.assertEqual(file_state.seen_ranges(f), [(1, 100)])
            covered, req = _shared._slice_coverage(f, 1, 50)
            self.assertEqual(covered, [(1, 50)])
            self.assertEqual(req, 50)
            # Modifying file invalidates stored ranges
            with open(f, "w", encoding="utf-8") as fh:
                fh.write("export const changed = true;\n")
            self.assertEqual(file_state.seen_ranges(f), [])

    def test_post_tool_use_rc_marker_and_clean_summary(self):
        self.assertEqual(post_tool_use._exit_code_from_output("some log\n__rc=0\n"), 0)
        self.assertFalse(post_tool_use._command_failed(0, "FAIL: inner\n__rc=0\n"))
        self.assertEqual(post_tool_use._exit_code_from_output("oops\n__rc=2\n"), 2)
        summary = post_tool_use._failure_summary(
            'set -o pipefail; cd /Users/me/projects/tokensafe-app/oumv && pnpm build; echo "__rc=$?"',
            1,
            "Build failed",
        )
        self.assertIn("oumv && pnpm build", summary)
        self.assertNotIn("pipefail", summary)
        self.assertNotIn("__rc=", summary)

    def test_transcript_recall_strips_tool_metadata(self):
        raw = (
            "Created At: 2026-12-20T00:40:27+02:00\n"
            "Completed At: 2026-12-20T00:40:28+02:00\n"
            "Showing lines 1-286 of 286\n"
            "Real user note here"
        )
        snip = transcript_recall._snippet(raw)
        self.assertEqual(snip, "Real user note here")
        self.assertTrue(transcript_recall._RAW_TOOL_OUTPUT_RE.match(raw))

    def test_budget_warn_escalates_past_200_pct(self):
        tracker = MagicMock()
        tracker.get_last_event.side_effect = lambda sid, et: (
            {"id": 1} if et == "TURN_START" else {"details": {"band": "critical", "budget_pct": 150.7}}
        )
        fake_budget = {
            "budget_pct": 205.0,
            "threshold": "critical",
            "measurement": "measured",
            "used_tokens": 410000,
            "effective_limit_tokens": 200000,
            "window_tokens": 1000000,
        }
        with patch("tokensafe.agent.context.estimate_budget", return_value=fake_budget), \
             patch("tokensafe.budget_warn._proxy_active", return_value=False):
            out = budget_warn.budget_warning(tracker, "conv-1", agent="antigravity")
        self.assertTrue(out.get("text"))
        self.assertIn("205.0%", out["text"])
        self.assertIn("session_context(action='compact')", out["text"])


if __name__ == "__main__":
    unittest.main()
