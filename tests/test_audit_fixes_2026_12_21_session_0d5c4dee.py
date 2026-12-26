"""Regression tests for fixes from the 2026-12-21 session 0d5c4dee audit."""

import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from hooks import post_tool_use
from tokensafe import file_state
from tokensafe import metrics as metrics_mod
from tokensafe.batch_editor import execute_batch_edits
from tokensafe.graph.slicer import _GraphSlicerMixin
from tokensafe.mcp import _output_guard, _shared, edit_tools, protocol, schemas, search_tools
from tokensafe.metrics import MetricsTracker
from tokensafe.mistakes import MistakesLedger
from tokensafe.session_brief import _container_brief
from tokensafe.syntax_guard import check_syntax
from tokensafe.test_parsers import TestOutputParser
from tokensafe.transcript_recall import _strip_tokensafe_noise
from tokensafe.workspace_roots import _nearest_existing_suggestion


class Session0d5c4deeAuditFixesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = tempfile.TemporaryDirectory()
        self.addCleanup(self.data.cleanup)
        self._env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.data.name,
            "TOKENSAFE_DB_PATH": os.path.join(self.data.name, "metrics.db"),
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self._env.start()
        self.addCleanup(self._env.stop)
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        edit_tools._BATCH_EDIT_CREDITED.clear()

    def test_apply_edits_null_entry_reports_parse_drop(self):
        tracker = MetricsTracker()
        res = edit_tools.handle_apply_edits(
            "apply_edits",
            {"root": self.tmp.name, "edits": [None, None], "verify": "off"},
            tracker,
            {"tier": "solo"},
            False,
        )
        self.assertTrue(res.get("isError"))
        txt = res["content"][0]["text"]
        self.assertIn("arrived as null", txt)
        self.assertNotIn("edits[0].path is required", txt)
        rows = [r for r in tracker.get_recent_events(limit=10) if r["event_type"] == "PARSE_DROP"]
        self.assertTrue(rows)

    def test_batch_editor_accepts_verify_off_directly(self):
        f = os.path.join(self.tmp.name, "a.py")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        res = execute_batch_edits(
            edits=[{"path": "a.py", "hunks": [{"target": "x = 1", "replacement": ["x = 2"]}]}],
            cwd=self.tmp.name,
            verify="off",
        )
        self.assertTrue(res["success"], res)

    def test_null_hunk_error_includes_next_guidance(self):
        f = os.path.join(self.tmp.name, "a.py")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        res = execute_batch_edits(
            edits=[{"path": "a.py", "hunks": [None]}],
            cwd=self.tmp.name,
            verify="off",
        )
        self.assertFalse(res["success"])
        err = res["failed_files"][0]["error"]
        self.assertIn("Next:", err)
        self.assertIn("replacement_file", err)

    def test_anti_stuck_does_not_blame_file_on_null_parse_drop(self):
        protocol._FAILED_CALLS.clear()
        self.addCleanup(protocol._FAILED_CALLS.clear)
        err = {"isError": True, "content": [{"type": "text", "text": "Hunk #1 is not a valid dictionary (received null)"}]}
        args = {"path": "protocol_enforcement.py", "hunks": [None]}
        with patch("tokensafe.mistakes.MistakesLedger.record_failure") as rec, \
                patch.object(protocol, "_record_anti_stuck_event"):
            protocol._anti_stuck_mark("edit_file", args, err)
            marked = protocol._anti_stuck_mark("edit_file", args, err)
        rec.assert_called_once()
        self.assertEqual(rec.call_args.kwargs["file_path"], "edit_file")
        self.assertIn("malformed/null", rec.call_args.kwargs["summary"])
        self.assertIn("replacement_file", marked["content"][0]["text"])

    def test_resolve_file_failures_marks_mcp_repeat_resolved(self):
        MistakesLedger.record_failure(
            summary="edit_file failed 3x in a row with the same arguments",
            file_path="protocol_enforcement.py",
            source="mcp_repeat",
            project_root=self.tmp.name,
        )
        self.assertEqual(len(MistakesLedger.list_mistakes(project_root=self.tmp.name, active_only=True)), 1)
        resolved = MistakesLedger.resolve_file_failures("protocol_enforcement.py", project_root=self.tmp.name)
        self.assertEqual(resolved, 1)
        self.assertEqual(MistakesLedger.list_mistakes(project_root=self.tmp.name, active_only=True), [])

    def test_compact_unittest_keeps_all_six_failures_and_drops_empty_braces(self):
        parts = ["{}\n{}\n{}\nF..E..FE..EE"]
        for i in range(6):
            kind = "ERROR" if i < 4 else "FAIL"
            parts.append("=" * 70)
            parts.append(f"{kind}: test_case_{i} (tests.test_mod.Suite.test_case_{i})")
            parts.append("-" * 70)
            parts.append("Traceback (most recent call last):")
            parts.append(f"AssertionError: boom {i}")
        parts.append("-" * 70)
        parts.append("Ran 272 tests in 12.2s")
        parts.append("")
        parts.append("FAILED (failures=2, errors=4)")
        raw = "\n".join(parts)
        out, was_compacted = TestOutputParser._compact_unittest(raw)
        self.assertTrue(was_compacted)
        for i in range(6):
            self.assertIn(f"test_case_{i}", out)
        self.assertNotIn("\n{}\n", out)

    def test_slice_dedup_ignores_global_file_state_from_other_sessions(self):
        f = os.path.join(self.tmp.name, "AGENTS.md")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("\n".join(f"line {i}" for i in range(1, 80)))
        file_state.record_seen(f, ranges=[(1, 80)])
        # Coverage with include_global=True still sees FileState ranges...
        covered, _ = _shared._slice_coverage(f, 1, 50)
        self.assertEqual(covered, [(1, 50)])
        # ...but dedup response for this fresh session must NOT return a pointer.
        self.assertIsNone(_shared._slice_dedup_response(f, 1, 50))

    def test_scoped_search_accepts_bool_regex_alias_and_caps_savings(self):
        f = os.path.join(self.tmp.name, "sample.py")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("def get_foo_skeleton():\n    pass\n")
        tracker = MetricsTracker()
        seen = {}

        def _fake_search(**kwargs):
            seen.update(kwargs)
            return {"success": True, "total_matches": 1, "markdown": "- `sample.py:1`: `def get_foo_skeleton():`\n" * 50}

        with patch.object(search_tools.ScopedSearch, "search", side_effect=_fake_search):
            search_tools.handle_scoped_search(
                "scoped_search",
                {"query": "def get_.*skeleton", "regex": True, "root": self.tmp.name},
                tracker,
                {"tier": "solo"},
                False,
            )
        self.assertIs(seen.get("use_regex"), True)
        rows = [r for r in tracker.get_recent_events(limit=10) if r["event_type"] == "SCOPED_SEARCH"]
        self.assertTrue(rows)
        self.assertLessEqual(rows[0]["original_tokens"] - rows[0]["optimized_tokens"], 2500)

    def test_batch_search_fold_keeps_every_query_heading(self):
        sections = ["## TokenSafe Batch Search Report (8 queries)"]
        for i in range(1, 9):
            sections.append(f"\n### Q{i} [text] `sym_{i}` — 20 match(es)")
            for j in range(20):
                sections.append(f"- `pkg/file_{i}_{j}.py:{j}`: {'x' * 80}")
            sections.append("_coverage: scanned 100 files, complete._")
        text = "\n".join(sections)
        folded = _output_guard._fold_text_for_guard(text, 2500, "scoped_search")
        for i in range(1, 9):
            self.assertIn(f"### Q{i} ", folded)

    def test_batch_edit_per_file_credit_is_capped(self):
        p = os.path.join(self.tmp.name, "big.py")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n" * 200)
        file_t = os.path.getsize(p) // 4
        o1 = edit_tools._cap_batch_edit_orig("sess1", p, file_t, 10)
        o2 = edit_tools._cap_batch_edit_orig("sess1", p, file_t, 10)
        self.assertEqual(o1 - 10, file_t - 10)
        self.assertEqual(o2 - 10, 0)

    def test_syntax_guard_warns_on_missing_optional_import(self):
        res = check_syntax("mod.py", "def f(x: Optional[str]) -> int:\n    return 1\n")
        self.assertEqual(res["status"], "passed")
        self.assertIn("Optional", res.get("warning", ""))
        clean = check_syntax("mod.py", "from __future__ import annotations\ndef f(x: Optional[str]) -> int:\n    return 1\n")
        self.assertEqual(clean["status"], "passed")
        self.assertNotIn("warning", clean)

    def test_edit_file_schema_items_and_flags_synced(self):
        # Default TOOLS consolidates edit_file into apply_edits (edit_file stays in FULL_TOOLS).
        full_tool = next(t for t in schemas.FULL_TOOLS if t["name"] == "edit_file")
        slim_tool = next(t for t in schemas.TOOLS if t["name"] == "apply_edits")
        for label, props in (
            ("FULL", full_tool["inputSchema"]["properties"]["hunks"]["items"]["properties"]),
            ("SLIM", slim_tool["inputSchema"]["properties"]["edits"]["items"]["properties"]["hunks"]["items"]["properties"]),
        ):
            self.assertEqual(props["target"]["items"], {"type": "string"}, label)
            self.assertEqual(props["replacement"]["items"], {"type": "string"}, label)
            self.assertIn("replace_all", props, label)
            self.assertIn("match_whitespace", props, label)

    def test_graph_impact_ignores_test_boilerplate_callers(self):
        class _Dummy(_GraphSlicerMixin):
            pass

        import threading
        g = _Dummy()
        g._pin = threading.local()
        g._state = None
        g.root_dir = self.tmp.name
        g.file_symbols = {"tests/test_x.py": ["tests/test_x.py::TestX.setUp", "tests/test_x.py::TestX.rows"]}
        g.file_endpoints = {}
        g.rev_edges = {
            "call:setUp": {"tests/test_other.py::TestOther.test_a"},
            "call:rows": {"tests/test_other.py::TestOther.test_b"},
        }
        summary = g.get_file_impact_summary("tests/test_x.py")
        self.assertEqual(summary["counts"]["callers"], 0)

    def test_container_brief_prioritizes_recently_active_repo(self):
        children = []
        for idx in range(15):
            name = f"aaa_{idx:02d}" if idx < 14 else "zzz_active"
            d = os.path.join(self.tmp.name, name)
            os.makedirs(os.path.join(d, ".git"))
            idx_file = os.path.join(d, ".git", "index")
            with open(idx_file, "w", encoding="utf-8") as fh:
                fh.write("x")
            ts = 1700000000 + (100000 if name == "zzz_active" else idx)
            os.utime(idx_file, (ts, ts))
            children.append(d)
        brief = _container_brief(self.tmp.name, children, 4000, None, deadline=9999999999.0)
        self.assertIn("zzz_active/", brief)

    def test_post_tool_use_skips_ls_rows_in_failure_summary(self):
        out = "-rw-r--r--@ 1 oleg staff 1900 Nov 26 13:00 foo.txt\n"
        summary = post_tool_use._failure_summary("ls -la foo.txt", 1, out)
        self.assertNotIn("-rw-r--r--@", summary)

    def test_transcript_recall_strips_user_request_xml(self):
        raw = (
            "<USER_REQUEST>\nFix login retry\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\nlocal time: 2026-12-21\n</ADDITIONAL_METADATA>"
        )
        cleaned = _strip_tokensafe_noise(raw)
        self.assertIn("Fix login retry", cleaned)
        self.assertNotIn("<USER_REQUEST>", cleaned)
        self.assertNotIn("local time", cleaned)

    def test_nearest_suggestion_rejects_schemas_to_shared(self):
        d = os.path.join(self.tmp.name, "mcp")
        os.makedirs(d)
        with open(os.path.join(d, "_shared.py"), "w", encoding="utf-8") as fh:
            fh.write("")
        sugg = _nearest_existing_suggestion("mcp/schemas.py", [self.tmp.name], [])
        self.assertEqual(sugg, "")


if __name__ == "__main__":
    unittest.main()
