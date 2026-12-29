import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tokensafe import batch_editor, batch_search, budget_warn
from tokensafe.mcp import context_tools, read_tools, search_tools


class TestSessionE3E8A933Fixes(unittest.TestCase):
    def test_batch_search_scope_dot_and_subdir_not_zero_files(self):
        with tempfile.TemporaryDirectory() as td:
            sub = os.path.join(td, "sub")
            os.makedirs(sub)
            with open(os.path.join(td, "top.py"), "w", encoding="utf-8") as fh:
                fh.write("needle_top = 1\n")
            with open(os.path.join(sub, "mod.py"), "w", encoding="utf-8") as fh:
                fh.write("needle_sub = 2\n")

            res = batch_search.execute_batch_search(
                queries=[
                    {"pattern": "needle_top", "scope": "."},
                    {"pattern": "needle_sub", "scope": "sub"},
                ],
                cwd=td,
            )
            r0, r1 = res["results"]
            self.assertGreaterEqual(r0.get("scanned_files") or 0, 1)
            self.assertEqual(r0["count"], 1)
            self.assertGreaterEqual(r1.get("scanned_files") or 0, 1)
            self.assertEqual(r1["count"], 1)

    def test_mcp_scoped_search_batch_resets_scope_when_mapped_to_path(self):
        with tempfile.TemporaryDirectory() as td:
            sub = os.path.join(td, "pkg")
            os.makedirs(sub)
            with open(os.path.join(sub, "alpha.py"), "w", encoding="utf-8") as fh:
                fh.write("ALPHA_MARKER = 42\n")
            tracker = MagicMock()
            import tokensafe.mcp_server as _mcp_srv
            with patch("tokensafe.mcp._shared._workspace_root", return_value=td), \
                 patch("tokensafe.mcp.search_tools._workspace_root", return_value=td), \
                 patch.object(_mcp_srv, "_workspace_root", return_value=td):
                out = search_tools.handle_batch_search(
                    "scoped_search",
                    {"root": td, "queries": [{"query": "ALPHA_MARKER", "scope": "pkg"}]},
                    tracker,
                    {},
                    False,
                )
            txt = out["content"][0]["text"]
            self.assertIn("ALPHA_MARKER", txt)
            self.assertNotIn("scanned 0 files", txt)

    def test_smart_bundle_resolves_relative_root_against_workspace(self):
        with tempfile.TemporaryDirectory() as td:
            sub = os.path.join(td, "tokensafe")
            os.makedirs(sub)
            with open(os.path.join(sub, "a.py"), "w", encoding="utf-8") as fh:
                fh.write("def hello():\n    return 'hi'\n")
            tracker = MagicMock()
            import tokensafe.mcp_server as _mcp_srv
            with patch("tokensafe.mcp._shared._workspace_root", return_value=td), \
                 patch("tokensafe.mcp.read_tools._workspace_root", return_value=td), \
                 patch.object(_mcp_srv, "_workspace_root", return_value=td):
                out = read_tools.handle_smart_bundle(
                    "smart_read_file",
                    {"root": "tokensafe", "targets": [{"path": "a.py"}]},
                    tracker,
                    {},
                    False,
                )
            self.assertFalse(out.get("isError"))
            self.assertIn("hello", out["content"][0]["text"])
            self.assertNotIn("'/tokensafe'", out["content"][0]["text"])

    def test_budget_warn_antigravity_honest_compact_note(self):
        tracker = MagicMock()
        tracker.get_last_event.return_value = {}
        fake_budget = {
            "budget_pct": 180.0,
            "threshold": "critical",
            "measurement": "measured",
            "used_tokens": 360000,
            "effective_limit_tokens": 200000,
            "window_tokens": 1000000,
        }
        with patch("tokensafe.agent.context.estimate_budget", return_value=fake_budget), \
             patch("tokensafe.budget_warn._proxy_active", return_value=False):
            warn = budget_warn.budget_warning(
                tracker, "conv-1", transcript_path="/tmp/t.jsonl", agent="antigravity"
            )
        self.assertIn("/compact", warn["text"])
        self.assertIn("does not evict host history", warn["text"])
        self.assertIn("transcript_path='/tmp/t.jsonl'", warn["text"])

    def test_compact_conversation_auto_resolves_transcript_path(self):
        with tempfile.TemporaryDirectory() as td:
            tp = os.path.join(td, "transcript.jsonl")
            with open(tp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"role": "user", "content": "hi"}) + "\n")
            tracker = MagicMock()
            tracker.get_last_event.return_value = {}
            tok = context_tools._HOST_CONVERSATION.set(("conv-auto", td))
            try:
                with patch("tokensafe.transcript_recall.lookup_session", return_value={"path": tp}), \
                     patch.object(context_tools.HistoryCompactor, "fold_transcript", return_value=("", 0, 0, {})):
                    res = context_tools.handle_compact_conversation(
                        "compact_conversation", {}, tracker, {}, False
                    )
            finally:
                context_tools._HOST_CONVERSATION.reset(tok)
            self.assertFalse(res.get("isError"))
            self.assertIn("too short", res["content"][0]["text"])

    def test_batch_editor_missing_hunks_error_includes_example(self):
        with tempfile.TemporaryDirectory() as td:
            fp = os.path.join(td, "x.py")
            with open(fp, "w", encoding="utf-8") as fh:
                fh.write("x = 1\n")
            res = batch_editor.execute_batch_edits(
                [{"path": fp}],
                cwd=td,
            )
            self.assertFalse(res["success"])
            self.assertIn("replacement_file", res["failed_files"][0]["error"])
            self.assertIn("hunks", res["failed_files"][0]["error"])


if __name__ == "__main__":
    unittest.main()
