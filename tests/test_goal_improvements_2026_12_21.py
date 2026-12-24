"""Regression & feature tests for the 2026-12-21 stability & integration fixes."""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import error_telemetry, verify_ledger
from tokensafe.build_parsers import BuildOutputParser
from tokensafe.graph.indexer import CodeGraph
from tokensafe.graph.parsers import CodeSymbol
from tokensafe.metrics import MetricsTracker
from tokensafe.review_gate import (
    RiskAssessment,
    VerificationEvidence,
    _collect_recorded_oumv_evidence,
    _populate_evidence_unknowns,
)
from tokensafe.scoped_search import ScopedSearch


class TestBuildParserFalsePositives(unittest.TestCase):
    def test_inline_python_with_next_and_build_not_destroyed(self):
        raw = "oumv                   1234 lines\ntokensafe-backend      5678 lines\n"
        cmd = "python3 -c 'dirs = [\".next\", \"build\"]; print(\"ok\")'"
        out, was_build = BuildOutputParser.compact(raw, exit_code=0, cmd=cmd)
        self.assertFalse(was_build)
        self.assertEqual(out, raw)

    def test_inline_python_with_vite_not_destroyed(self):
        raw = "found 3 configs\n"
        cmd = "python3 -c 'print(\"vite\")'"
        out, was_build = BuildOutputParser.compact(raw, exit_code=0, cmd=cmd)
        self.assertFalse(was_build)
        self.assertEqual(out, raw)

    def test_next_build_without_markers_passes_through(self):
        raw = "custom script output with no next markers\n"
        out, was_build = BuildOutputParser.compact(raw, exit_code=0, cmd="next build")
        self.assertFalse(was_build)
        self.assertEqual(out, raw)

    def test_next_build_empty_meta_has_no_dangling_paren(self):
        raw = "▲ Next.js 15.0.0\n ✓ Compiled successfully\n"
        out, was_build = BuildOutputParser.compact(raw, exit_code=0, cmd="next build")
        self.assertTrue(was_build)
        self.assertEqual(out.splitlines()[0], "✓ Next.js build succeeded")


class TestVerifyLedgerAndReviewIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger_dir = os.path.join(self.tmp.name, "ledger")
        self.repo_a = os.path.join(self.tmp.name, "repo_a")
        self.repo_b = os.path.join(self.tmp.name, "repo_b")
        for rel in ("src/a/index.ts", "src/b/index.ts"):
            full = os.path.join(self.repo_a, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(f"// {rel}\nexport const v = 1;\n")
        os.makedirs(os.path.join(self.repo_b, "src/a"), exist_ok=True)
        with open(os.path.join(self.repo_b, "src/a/index.ts"), "w", encoding="utf-8") as fh:
            fh.write("// repo_b\nexport const v = 1;\n")
        self._env = patch.dict(os.environ, {"TOKENSAFE_VERIFY_LEDGER_DIR": self.ledger_dir})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()

    def test_no_basename_collision_and_sha_invalidation(self):
        verify_ledger.record_verification(
            self.repo_a,
            rel_path="src/a/index.ts",
            target="src/a/index.ts",
            passed=True,
            live=True,
            role="frontend",
        )
        # Same basename in another directory must NOT match.
        hits = verify_ledger.lookup_latest(self.repo_a, ["src/a/index.ts", "src/b/index.ts"])
        self.assertIn("src/a/index.ts", hits)
        self.assertNotIn("src/b/index.ts", hits)

        # Editing the file invalidates the verdict immediately via SHA-256.
        with open(os.path.join(self.repo_a, "src/a/index.ts"), "w", encoding="utf-8") as fh:
            fh.write("// changed\nexport const v = 2;\n")
        hits_after = verify_ledger.lookup_latest(self.repo_a, ["src/a/index.ts"])
        self.assertEqual(hits_after, {})

    def test_cross_repo_isolation_and_review_gate_integration(self):
        verify_ledger.record_verification(
            self.repo_a,
            rel_path="src/a/index.ts",
            target="src/a/index.ts",
            passed=False,
            live=True,
            role="frontend",
        )
        self.assertEqual(verify_ledger.lookup_latest(self.repo_b, ["src/a/index.ts"]), {})
        hits_a = _collect_recorded_oumv_evidence(self.repo_a, ["src/a/index.ts", "src/b/index.ts"])
        self.assertIn("src/a/index.ts", hits_a)
        self.assertFalse(hits_a["src/a/index.ts"]["passed"])
        self.assertNotIn("src/b/index.ts", hits_a)

    def test_metrics_fallback_skips_other_repo_and_basename_only(self):
        db_dir = os.path.join(self.tmp.name, "data")
        os.makedirs(db_dir, exist_ok=True)
        with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": db_dir}):
            tracker = MetricsTracker()
            tracker.record_event(
                "s1",
                "OUMV_VERIFIED",
                0,
                0,
                details={
                    "repo_root": self.repo_b,
                    "file": "src/a/index.ts",
                    "target": "src/a/index.ts",
                    "passed": True,
                    "live": True,
                },
            )
            tracker.record_event(
                "s2",
                "OUMV_VERIFIED",
                0,
                0,
                details={
                    "repo_root": self.repo_a,
                    "file": "src/other/index.ts",
                    "target": "src/other/index.ts",
                    "passed": True,
                    "live": True,
                },
            )
            hits = _collect_recorded_oumv_evidence(self.repo_a, ["src/a/index.ts"])
            self.assertEqual(hits, {})

    def test_unknowns_include_suggested_verify_command(self):
        ev = VerificationEvidence(
            oumv_mode="unavailable",
            oumv_stack="frontend",
            oumv_details={"src/App.tsx": {"status": "UNKNOWN"}},
        )
        _populate_evidence_unknowns(ev, critic_status="disabled")
        rt = [u for u in ev.unknowns if u.get("area") == "runtime_evidence"]
        self.assertEqual(len(rt), 1)
        self.assertIn("oumv(action='verify', target='src/App.tsx')", rt[0]["reason"])


class TestErrorTelemetry(unittest.TestCase):
    def setUp(self):
        error_telemetry.reset()

    def tearDown(self):
        error_telemetry.reset()

    def test_records_and_summarizes_counts(self):
        error_telemetry.record_swallowed("dev_supervisor.live_ports", RuntimeError("boom"))
        error_telemetry.record_swallowed("dev_supervisor.live_ports", OSError("gone"))
        error_telemetry.record_swallowed("review_gate", ValueError("bad"))
        summary = error_telemetry.get_summary(include_disk=False)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["counts"]["dev_supervisor.live_ports"], 2)
        self.assertEqual(summary["counts"]["review_gate"], 1)
        self.assertEqual(len(summary["recent"]), 3)


class TestWorktreesIgnoredAndAdaptiveApiSurface(unittest.TestCase):
    def test_claude_worktrees_and_dot_worktrees_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            for rel, body in (
                (".claude/CLAUDE.md", "UNIQUE_CLAUDE_RULE_MARKER\n"),
                (".claude/worktrees/w1/dup.py", "UNIQUE_WORKTREE_MARKER\n"),
                (".worktrees/w2/dup.py", "UNIQUE_WORKTREE_MARKER\n"),
                ("src/main.py", "UNIQUE_SRC_MARKER\n"),
            ):
                p = os.path.join(tmp, rel)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(body)
            res = ScopedSearch.search("UNIQUE_WORKTREE_MARKER", project_path=tmp, scope="all")
            self.assertEqual(res.get("matches", []), [])
            res_rule = ScopedSearch.search("UNIQUE_CLAUDE_RULE_MARKER", project_path=tmp, scope="all")
            self.assertEqual(len(res_rule.get("matches", [])), 1)

    def test_api_surface_adaptive_budget(self):
        g = CodeGraph(root_dir=".", use_disk_cache=False)
        for i in range(40):
            path = f"src/m{i}.py"
            g.file_stats[path] = (1.0, 200)  # total = 8,000 bytes -> budget = 4,400 chars
            for j in range(5):
                k = f"{path}::fn_{i}_{j}"
                g.symbols[k] = CodeSymbol(f"fn_{i}_{j}", "function", path, 1, 2, signature=f"def fn_{i}_{j}(a, b, c) -> int:")
                g.file_symbols.setdefault(path, []).append(k)
        out = g.generate_api_surface()
        self.assertIn("more source files omitted (API surface budget)", out)
        self.assertLess(len(out), 8_000)


class TestProtocolSchemaSlimming(unittest.TestCase):
    def test_default_tools_slimmed_without_losing_contracts(self):
        from tokensafe.mcp import protocol
        total_chars = len(json.dumps(protocol.TOOLS))
        self.assertEqual(len(protocol.TOOLS), 8)
        self.assertLess(total_chars, 7_000)
        apply_edits = next(t for t in protocol.TOOLS if t["name"] == "apply_edits")
        self.assertIn("Dense code", apply_edits["description"])
        self.assertIn("op=delete|move|rename", apply_edits["description"])
        # Legacy tool aliases stay callable via dispatcher.
        for alias in ("edit_file", "delete_range", "move_range", "rename_symbol", "review_gatekeeper"):
            self.assertIn(alias, protocol._TOOL_DISPATCH_TABLE)

    def test_run_helper_help_discloses_full_schemas(self):
        from tokensafe.mcp import protocol
        # Index mode returns compact summary + all FULL_TOOLS names.
        res = protocol.handle_tool_call("run_helper", {"action": "help"})
        self.assertFalse(res.get("isError"), res)
        idx = json.loads(res["content"][0]["text"])
        self.assertIn("apply_edits", idx["all_full_tools"])
        self.assertIn("review_gatekeeper", idx["all_full_tools"])
        # Topic alias 'pdf' resolves to smart_read_file full schema with page/include_image.
        pdf_res = protocol.handle_tool_call("run_helper", {"action": "help", "query": "pdf"})
        pdf_data = json.loads(pdf_res["content"][0]["text"])
        self.assertEqual(pdf_data["name"], "smart_read_file")
        self.assertIn("include_image", pdf_data["extra_params"])
        # Topic 'apply_edits' includes structural_ops & hidden dry_run/overwrite.
        ae_res = protocol.handle_tool_call("run_helper", {"action": "help", "query": "apply_edits"})
        ae_data = json.loads(ae_res["content"][0]["text"])
        self.assertIn("op=rename", ae_data["structural_ops"])
        # smart_read_file advertises PDF/image capability in default TOOLS.
        srf = next(t for t in protocol.TOOLS if t["name"] == "smart_read_file")
        self.assertIn("PDF/image", srf["description"])


class TestPhaseBImprovements(unittest.TestCase):
    def test_oumv_gateway_reuses_fresh_sha_verdict(self):
        from tokensafe.oumv_gateway import OUMVGateway
        with tempfile.TemporaryDirectory() as tmp:
            ledger_dir = os.path.join(tmp, "ledger")
            repo = os.path.join(tmp, "repo")
            os.makedirs(repo, exist_ok=True)
            f = os.path.join(repo, "app.py")
            with open(f, "w", encoding="utf-8") as fh:
                fh.write("def handler(): return 1\n")
            with patch.dict(os.environ, {"TOKENSAFE_VERIFY_LEDGER_DIR": ledger_dir}):
                verify_ledger.record_verification(
                    repo, rel_path="app.py", target="app.py",
                    passed=True, live=True, role="backend", status_code=200,
                )
                with patch.object(OUMVGateway, "_resolve_client_url", side_effect=AssertionError("should reuse")):
                    res = OUMVGateway.verify("app.py", workspace_dir=repo)
                self.assertTrue(res["passed"])
                self.assertTrue(res["reused"])
                self.assertEqual(res["mode"], "CACHED_LIVE_VERIFY")
                # Editing the file invalidates reuse immediately.
                with open(f, "w", encoding="utf-8") as fh:
                    fh.write("def handler(): return 2\n")
                with patch.object(OUMVGateway, "_resolve_client_url", side_effect=RuntimeError("offline")), \
                     patch("tokensafe.dev_supervisor.ensure_live_runtime", return_value={"state": "offline"}):
                    res2 = OUMVGateway.verify("app.py", workspace_dir=repo)
                self.assertNotEqual(res2.get("mode"), "CACHED_LIVE_VERIFY")

    def test_dev_supervisor_boot_cooldown(self):
        import time as _time
        from tokensafe import dev_supervisor
        with tempfile.TemporaryDirectory() as tmp:
            rp = os.path.realpath(tmp)
            dev_supervisor._FAILED_BOOTS[rp] = _time.time()
            try:
                with patch.object(dev_supervisor, "_live_ports", return_value=[]), \
                     patch("tokensafe.oumv_router.auto_live_mode", return_value="auto"):
                    st = dev_supervisor.ensure_live_runtime(tmp)
                self.assertEqual(st["state"], "offline")
                self.assertEqual(st["reason"], "boot_cooldown")
            finally:
                dev_supervisor._FAILED_BOOTS.pop(rp, None)

    def test_history_compactor_folds_failed_tool_chains(self):
        from tokensafe.history_compactor import HistoryCompactor
        msgs = [
            {"role": "user", "content": "fix bug"},
            {"role": "tool", "content": "Command exited with code 1\nTraceback (most recent call last): a"},
            {"role": "tool", "content": "SyntaxError: bad line"},
            {"role": "tool", "content": "ImportError: missing mod"},
            {"role": "assistant", "content": "trying fix"},
            {"role": "tool", "content": "ok 1"},
            {"role": "tool", "content": "ok 2"},
            {"role": "assistant", "content": "done"},
            {"role": "user", "content": "thanks"},
        ]
        folded, count = HistoryCompactor.fold_failed_tool_chains(msgs, keep_tail=4)
        self.assertEqual(count, 3)
        self.assertLess(len(folded), len(msgs))
        self.assertIn("collapsed 3 consecutive failed tool results", folded[1]["content"])


if __name__ == "__main__":
    unittest.main()
