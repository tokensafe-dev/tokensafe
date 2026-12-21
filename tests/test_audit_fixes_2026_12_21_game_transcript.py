"""Regression tests for all fixes from the 2026-12-21 game_transcript_full.jsonl audit."""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe import metrics as metrics_mod
from tokensafe import protocol_enforcement as pe
from tokensafe.batch_editor import execute_batch_edits, validate_verify_command
from tokensafe.budget_warn import budget_warning
from tokensafe.mcp import edit_tools, protocol, read_tools
from tokensafe.metrics import MetricsTracker
from tokensafe.mistakes import MistakesLedger
from tokensafe.project_commands import resolve, resolve_for_files
from tokensafe.skeletonizer import Skeletonizer
from tokensafe.snapshot import build_workspace_snapshot
from tokensafe.workspace_roots import rebase_edits, reset_roots


class GameTranscriptAuditFixesTest(unittest.TestCase):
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
        reset_roots([])

    def test_rebase_edits_ignores_system_root_cwd_and_finds_godot_project(self):
        proj = os.path.join(self.tmp.name, "random-game")
        os.makedirs(os.path.join(proj, "blender", "lib"))
        with open(os.path.join(proj, "project.godot"), "w", encoding="utf-8") as fh:
            fh.write("[application]\n")
        target = os.path.join(proj, "blender", "lib", "pbr_export.py")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        with patch("os.getcwd", return_value="/"):
            edits, base, err = rebase_edits([{"path": target, "hunks": []}])
        self.assertIsNone(err)
        self.assertEqual(os.path.realpath(base), os.path.realpath(proj))
        self.assertEqual(edits[0]["path"], "blender/lib/pbr_export.py")

    def test_suggested_root_prefers_absolute_path_repo_over_foreign_ws(self):
        proj = os.path.join(self.tmp.name, "random-game")
        os.makedirs(os.path.join(proj, "blender"))
        with open(os.path.join(proj, "project.godot"), "w", encoding="utf-8") as fh:
            fh.write("[application]\n")
        target = os.path.join(proj, "blender", "pbr_export.py")
        suggested = edit_tools._suggested_root_for({"path": target}, "/other/tokensafe-app")
        self.assertEqual(os.path.realpath(suggested), os.path.realpath(proj))

    def test_skill_md_is_never_folded_by_default_even_if_cached(self):
        sk_dir = os.path.join(self.tmp.name, "skills", "blender-modeling")
        os.makedirs(sk_dir)
        skill_path = os.path.join(sk_dir, "SKILL.md")
        body = "# Skill\n\n" + "\n".join(f"## Section {i}\nDetail line {i} text.\n" for i in range(180))
        with open(skill_path, "w", encoding="utf-8") as fh:
            fh.write(body)
        skel_path, orig_t, skel_t = Skeletonizer.get_skeleton_file(skill_path)
        self.assertIsNone(skel_path)
        self.assertEqual(orig_t, 0)
        self.assertEqual(skel_t, 0)

    def test_regular_md_skeleton_uses_markdown_comment(self):
        md_path = os.path.join(self.tmp.name, "guide.md")
        body = "# Guide\n\n" + "\n".join(
            f"## Heading {i}\n" + "\n".join(f"Paragraph detail sentence {i}.{j}." for j in range(10))
            for i in range(30)
        )
        with open(md_path, "w", encoding="utf-8") as fh:
            fh.write(body)
        skel_path, _, _ = Skeletonizer.get_skeleton_file(md_path)
        if skel_path:
            text = open(skel_path, encoding="utf-8").read()
            self.assertIn("<!-- [TOCP Outline:", text)
            self.assertNotIn("// [TOCP AST Skeleton:", text)

    def test_write_file_overwrite_blocked_for_gd_and_gdshader(self):
        ws = os.path.join(self.tmp.name, "game")
        os.makedirs(ws)
        for name in ("chunk_manager.gd", "water.gdshader"):
            p = os.path.join(ws, name)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("extends Node\n")
            with patch.dict(os.environ, {"TOKENSAFE_MCP_ENFORCEMENT": "deny"}):
                verdict = pe.native_write_verdict(
                    "write_file",
                    {"Path": p, "Content": "extends Node3D\n", "Overwrite": True},
                    workspace=ws,
                    session_id="gd_test",
                )
            self.assertEqual(verdict["decision"], "deny", name)

    def test_protocol_reminder_suppressed_after_matching_mcp_edit(self):
        tracker = MetricsTracker()
        sid = "rem_clear"
        ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(ws)
        target = os.path.join(ws, "a.py")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        with patch.dict(os.environ, {"TOKENSAFE_MCP_ENFORCEMENT": "deny"}):
            v = pe.native_edit_verdict("edit_file", {"Path": target}, workspace=ws, session_id=sid, tracker=tracker)
        self.assertEqual(v["decision"], "deny")
        pe.note_mcp_tool_used("mcp__tokensafe__edit_file", session_id=sid, tracker=tracker)
        self.assertEqual(pe.protocol_reminder(tracker, sid), "")

    def test_blocked_write_reminder_wording_is_accurate(self):
        tracker = MetricsTracker()
        sid = "rem_blocked"
        ws = os.path.join(self.tmp.name, "ws2")
        os.makedirs(ws)
        target = os.path.join(ws, "b.py")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        with patch.dict(os.environ, {"TOKENSAFE_MCP_ENFORCEMENT": "deny"}):
            pe.native_edit_verdict("edit_file", {"Path": target}, workspace=ws, session_id=sid, tracker=tracker)
        note = pe.protocol_reminder(tracker, sid)
        self.assertIn("was blocked", note)
        self.assertIn("apply_edits", note)
        self.assertNotIn("smart_read_file", note)

    def test_edit_file_schema_allows_string_and_array_for_full_and_slim(self):
        # Default TOOLS consolidates edit_file into apply_edits (edit_file stays in FULL_TOOLS).
        full_tool = next(t for t in protocol.FULL_TOOLS if t["name"] == "edit_file")
        slim_tool = next(t for t in protocol.TOOLS if t["name"] == "apply_edits")
        for label, props in (
            ("FULL", full_tool["inputSchema"]["properties"]["hunks"]["items"]["properties"]),
            ("SLIM", slim_tool["inputSchema"]["properties"]["edits"]["items"]["properties"]["hunks"]["items"]["properties"]),
        ):
            self.assertEqual(props["target"]["type"], ["string", "array"], label)
            self.assertEqual(props["replacement"]["type"], ["string", "array"], label)

    def test_null_hunk_error_explains_json_parse_drop(self):
        f = os.path.join(self.tmp.name, "mod.py")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        res = execute_batch_edits(
            edits=[{"path": "mod.py", "hunks": [None]}],
            cwd=self.tmp.name,
            verify=None,
        )
        self.assertFalse(res["success"])
        err = res["failed_files"][0]["error"]
        self.assertIn("is not a valid dictionary", err)
        self.assertIn("received null", err)

    def test_smart_read_file_rejects_edit_only_params(self):
        res = read_tools.handle_smart_read_file(
            "smart_read_file",
            {"path": "game/world/chunk_manager.gd", "hunks": None},
            MagicMock(),
            {"tier": "solo"},
            False,
        )
        self.assertTrue(res.get("isError"))
        txt = res["content"][0]["text"]
        self.assertIn("hunks", txt)
        self.assertIn("edit_file", txt)

    def test_batch_edit_single_file_est_bounded_by_actual_file_size(self):
        target = os.path.join(self.tmp.name, "small.py")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("x = 1\ny = 2\nz = 3\n")
        file_tokens = os.path.getsize(target) // 4
        edit_tools.handle_apply_edits(
            "apply_edits",
            {
                "root": self.tmp.name,
                "verify": "off",
                "edits": [{
                    "path": "small.py",
                    "hunks": [{"target": "x = 1", "replacement": ["x = 100  # updated value with a longer comment"]}],
                }],
            },
            MetricsTracker(),
            {"tier": "solo"},
            False,
        )
        rows = [r for r in MetricsTracker().get_recent_events(limit=20) if r["event_type"] == "BATCH_EDIT"]
        self.assertTrue(rows)
        row = rows[0]
        post_file_tokens = os.path.getsize(target) // 4
        self.assertEqual(row["original_tokens"], max(row["optimized_tokens"], post_file_tokens))

    def test_empty_snapshot_returns_none(self):
        empty = os.path.join(self.tmp.name, "empty_proj")
        os.makedirs(empty)
        self.assertIsNone(build_workspace_snapshot(empty))

    def test_mistake_guard_keeps_readable_command_prefix(self):
        head = "Command failed (exit 1): random-game && godot --headless --path game --quit-after 60"
        line = MistakesLedger._fit_guard_line(f"{head} — ERROR: 1 resources still in use at exit", 95)
        self.assertIn("random-game", line)
        self.assertNotIn("random…", line)

    def test_budget_warning_escalates_at_150_pct(self):
        tracker = MetricsTracker()
        fake_budget = {
            "measurement": "measured",
            "budget_pct": 152.3,
            "used_pct": 30.5,
            "used_tokens": 304550,
            "effective_limit_tokens": 200000,
            "window_tokens": 1000000,
            "threshold": "critical",
            "recommendation": "compact now",
        }
        with patch("tokensafe.agent.context.estimate_budget", return_value=fake_budget):
            res = budget_warning(tracker, "b150", agent="antigravity")
        self.assertIn("URGENT", res["text"])
        self.assertIn("150%", res["text"])

    def test_godot_project_verify_resolution_and_allowlist(self):
        game_dir = os.path.join(self.tmp.name, "game")
        os.makedirs(game_dir)
        with open(os.path.join(game_dir, "project.godot"), "w", encoding="utf-8") as fh:
            fh.write("[application]\n")
        with patch("tokensafe.project_commands.shutil.which", side_effect=lambda x: "/usr/local/bin/godot" if x == "godot" else None):
            resolved = resolve(game_dir, "test")
            self.assertEqual(resolved.argv, ["godot", "--headless", "--path", ".", "--quit"])
            argv, err, _ = validate_verify_command("godot --headless --path . --quit", game_dir)
            self.assertIsNone(err)
            self.assertEqual(argv, ["godot", "--headless", "--path", ".", "--quit"])
            blocked, b_err, _ = validate_verify_command("godot --headless --script evil.gd --quit", game_dir)
            self.assertIsNone(blocked)
            self.assertIsNotNone(b_err)
            # Sub-project scoping
            _, scope_dir, _ = resolve_for_files(self.tmp.name, "test", files=["game/main.gd"])
            self.assertEqual(os.path.realpath(scope_dir), os.path.realpath(game_dir))


if __name__ == "__main__":
    unittest.main()
