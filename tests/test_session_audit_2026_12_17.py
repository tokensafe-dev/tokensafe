"""Regression suite for the bugs and improvements found in session 02b0c9a0 (2026-12-16/17).

Covers: shell-guard workspace scope, wording of read denials and image reads,
TypeScript catalog syntax (`as const` / `satisfies`), per-edit `verify` on
apply_edits, prior-session noise filtering, per-conversation read windows,
multi-repo root hints, `commands.verify` + check-script candidates, the OUMV
read hint, and the PreToolUse turn-step footer/compact reminder.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import i18n_catalog, mcp_server as mcp, project_commands, transcript_recall
from tokensafe import protocol_enforcement as pe
from tokensafe.guard import TokenSafeGuard
from tokensafe.mcp import _shared, read_tools
from tokensafe.metrics import MetricsTracker


class GuardWorkspaceScopeTest(unittest.TestCase):
    def setUp(self):
        self.ws = os.path.realpath(tempfile.mkdtemp(prefix="ts_guard_scope_"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        os.makedirs(os.path.join(self.ws, "src"), exist_ok=True)
        with open(os.path.join(self.ws, "src", "app.py"), "w", encoding="utf-8") as fh:
            fh.write("X = 1\n")

    def test_bounded_sed_range_of_a_workspace_file_is_allowed(self):
        res = TokenSafeGuard.inspect_command("sed -n '1,20p' src/app.py", cwd=self.ws)
        self.assertFalse(res.blocked, res.reason)

    def test_grep_of_a_workspace_directory_is_still_blocked(self):
        res = TokenSafeGuard.inspect_command("grep -rn X src", cwd=self.ws)
        self.assertTrue(res.blocked)
        self.assertEqual(res.check_name, "RAW_CODE_SEARCH")

    def test_grep_of_one_named_existing_file_is_allowed(self):
        res = TokenSafeGuard.inspect_command("grep -n X src/app.py", cwd=self.ws)
        self.assertFalse(res.blocked, res.reason)

    def test_grep_outside_the_workspace_is_allowed(self):
        with tempfile.TemporaryDirectory() as other:
            path = os.path.join(other, "notes.py")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("X = 1\n")
            res = TokenSafeGuard.inspect_command(f"grep -n X {path}", cwd=self.ws)
            self.assertFalse(res.blocked, res.reason)

    def test_piped_read_outside_the_workspace_is_allowed(self):
        with tempfile.TemporaryDirectory() as other:
            path = os.path.join(other, "scratch.py")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("X = 1\n")
            res = TokenSafeGuard.inspect_command(f"cat {path} | grep X", cwd=self.ws)
            self.assertFalse(res.blocked, res.reason)


class ReadDenialWordingTest(unittest.TestCase):
    def _advisory(self, repeat):
        with tempfile.TemporaryDirectory() as ws:
            os.makedirs(os.path.join(ws, "src"))
            path = os.path.join(ws, "src", "app.py")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("X = 1\n")
            facts = {"repeat": repeat, "path": path, "lines": 400, "tokens": 4000,
                     "bounded": False, "large": True}
            with patch.object(pe, "read_facts", return_value=dict(facts)):
                return pe.read_verdict({"file_path": path}, cwd=ws, workspace=ws)

    def test_repeat_and_unbounded_reads_are_worded_differently(self):
        repeat = self._advisory(True)
        unbounded = self._advisory(False)
        self.assertEqual(repeat.get("decision"), "allow")
        repeat_text = str(repeat.get("advisory") or "")
        unbounded_text = str(unbounded.get("advisory") or "")
        self.assertIn("Repeat Read", repeat_text)
        self.assertNotIn("Repeat Read", unbounded_text)
        self.assertIn("Unbounded Read", unbounded_text)


class CatalogTypeScriptSyntaxTest(unittest.TestCase):
    def test_as_const_and_satisfies_entries_parse(self):
        text = (
            "export default {\n"
            "  title: 'Pricing' as const,\n"
            "  nested: { price: 'Price' satisfies string },\n"
            "} as const;\n"
        )
        entries, error = i18n_catalog.try_parse(text)
        self.assertIsNone(error)
        self.assertEqual({e.path for e in entries}, {"title", "nested.price"})

    def test_unparsed_file_is_reported_not_silently_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            messages = os.path.join(tmp, "messages")
            os.makedirs(os.path.join(messages, "en"))
            os.makedirs(os.path.join(messages, "de"))
            with open(os.path.join(messages, "en", "common.ts"), "w", encoding="utf-8") as fh:
                fh.write("export default { hello: 'Hello' };\n")
            with open(os.path.join(messages, "de", "common.ts"), "w", encoding="utf-8") as fh:
                fh.write("export default { hello: 'Hallo' };\n")
            with open(os.path.join(messages, "de", "broken.ts"), "w", encoding="utf-8") as fh:
                fh.write("export default { broken: };\n")
            coverage = i18n_catalog.coverage(messages, "en")
            de_row = next(row for row in coverage["locales"] if row["locale"] == "de")
            self.assertTrue(de_row["unparsed_files"])
            shown = i18n_catalog.show(messages, "de", ["missing.key"])
            self.assertIn("hints", shown)
            self.assertIn("failed to parse", shown["hints"]["missing.key"])


class ApplyEditsArgumentShapeTest(unittest.TestCase):
    def setUp(self):
        self.ws = os.path.realpath(tempfile.mkdtemp(prefix="ts_ae_args_"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        os.makedirs(os.path.join(self.ws, "pkg"), exist_ok=True)
        with open(os.path.join(self.ws, "pkg", "mod.py"), "w", encoding="utf-8") as fh:
            fh.write("X = 1\n")

    def _edit(self, **extra):
        item = {"path": "pkg/mod.py", "hunks": [{"target": "X = 1", "replacement": ["X = 2"]}]}
        item.update(extra)
        return item

    def test_misplaced_top_level_key_is_rejected_with_a_fix(self):
        res = mcp._dispatch_tool_call("apply_edits", {
            "cwd": self.ws,
            "edits": [self._edit(strict_verify=True)],
        })
        text = res["content"][0]["text"]
        self.assertIn("must be a top-level parameter", text)
        self.assertIn("edits[0].strict_verify", text)

    def test_uniform_per_edit_verify_is_promoted(self):
        res = mcp._dispatch_tool_call("apply_edits", {
            "cwd": self.ws,
            "edits": [self._edit(verify="off")],
        })
        text = res["content"][0]["text"]
        self.assertNotIn("must be a top-level parameter", text)
        self.assertIn("Applied", text)
        with open(os.path.join(self.ws, "pkg", "mod.py"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "X = 2\n")

    def test_edits_kept_after_red_verify_is_not_a_tool_error(self):
        with open(os.path.join(self.ws, "test_failing.py"), "w", encoding="utf-8") as fh:
            fh.write("import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        self.fail('boom')\n")
        res = mcp._dispatch_tool_call("apply_edits", {
            "cwd": self.ws,
            "edits": [self._edit()],
            "verify": "python3 -m unittest test_failing",
        })
        self.assertFalse(res.get("isError"))
        self.assertIn("edits kept", res["content"][0]["text"])


class PriorSessionNoiseFilterTest(unittest.TestCase):
    def test_system_message_lines_are_not_turns(self):
        records = [
            {"type": "user", "message": {"role": "user", "content": "SYSTEM_MESSAGE: synthetic line"}},
            {"type": "user", "message": {"role": "user", "content": "Please refactor the parser module today"}},
        ]
        turns = list(transcript_recall.turns_from_records(records, "/tmp/sess_x.jsonl"))
        texts = [t.text for t in turns]
        self.assertFalse(any("SYSTEM_MESSAGE" in t for t in texts), texts)
        self.assertTrue(any("refactor the parser" in t for t in texts), texts)


class ReadWindowPerConversationTest(unittest.TestCase):
    def test_window_key_is_scoped_to_the_delivered_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a.py")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("X = 1\n")
            with patch.object(mcp, "_delivered_session_id", return_value="conv-a"):
                key_a = _shared._window_key(path)
            with patch.object(mcp, "_delivered_session_id", return_value="conv-b"):
                key_b = _shared._window_key(path)
            self.assertNotEqual(key_a, key_b)
            self.assertEqual(_shared._window_realpath(key_a), os.path.realpath(path))


class MultiRepoRootHintTest(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="ts_multi_repo_"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        for repo, rel in (("tokensafe-site", "src/app.ts"), ("tokensafe-frontend", "src/only.ts")):
            base = os.path.join(self.root, repo)
            os.makedirs(os.path.dirname(os.path.join(base, rel)), exist_ok=True)
            with open(os.path.join(base, "package.json"), "w", encoding="utf-8") as fh:
                fh.write("{}")
            with open(os.path.join(base, rel), "w", encoding="utf-8") as fh:
                fh.write("export const x = 1;\n")

    def test_unique_child_is_suggested(self):
        example, note = _shared._multi_repo_child_hint([self.root], "src/app.ts")
        self.assertEqual(example, {"root": os.path.join(self.root, "tokensafe-site"), "path": "src/app.ts"})

    def test_near_miss_repo_name_is_named(self):
        example, note = _shared._multi_repo_child_hint([self.root], "site/src/app.ts")
        self.assertIn("did you mean", note or "")
        self.assertEqual(example["path"], "src/app.ts")

    def test_unknown_path_gives_no_hint(self):
        self.assertEqual(_shared._multi_repo_child_hint([self.root], "nope/x.ts"), (None, None))

    def test_unique_child_directory_is_suggested(self):
        os.makedirs(os.path.join(self.root, "tokensafe-site", "scripts"), exist_ok=True)
        example, _note = _shared._multi_repo_child_hint([self.root], "scripts")
        self.assertEqual(example, {"root": os.path.join(self.root, "tokensafe-site"), "path": "scripts"})

    def test_folder_with_one_repo_binds_to_it(self):
        with tempfile.TemporaryDirectory() as container:
            only = os.path.join(container, "only")
            os.makedirs(only)
            with open(os.path.join(only, "package.json"), "w", encoding="utf-8") as fh:
                fh.write("{}")
            root, err = _shared._resolve_project_root({"project_path": container})
            self.assertIsNone(err)
            self.assertEqual(os.path.realpath(root), os.path.realpath(only))

    def test_missing_project_path_names_close_siblings(self):
        root, err = _shared._resolve_project_root({"project_path": os.path.join(self.root, "tokensafe-site2")})
        self.assertIsNone(root)
        self.assertIn("Did you mean", err or "")


class ProjectCommandsVerifyAliasTest(unittest.TestCase):
    def test_commands_verify_is_the_test_command(self):
        with tempfile.TemporaryDirectory() as ws:
            os.makedirs(os.path.join(ws, ".tokensafe"))
            with open(os.path.join(ws, ".tokensafe", "oumv.json"), "w", encoding="utf-8") as fh:
                json.dump({"commands": {"verify": "node check.js"}}, fh)
            resolved = project_commands.resolve(ws)
            self.assertEqual(resolved.argv, ["node", "check.js"])
            self.assertEqual(resolved.source, "policy")

    def test_no_test_script_lists_check_script_candidates(self):
        with tempfile.TemporaryDirectory() as ws:
            with open(os.path.join(ws, "package.json"), "w", encoding="utf-8") as fh:
                json.dump({"scripts": {"i18n:check": "bun x.ts", "build": "vite build"}}, fh)
            resolved = project_commands.resolve(ws)
            self.assertIsNone(resolved.argv)
            self.assertIn("i18n:check", resolved.note)


class OumvReadHintTest(unittest.TestCase):
    def setUp(self):
        self.ws = os.path.realpath(tempfile.mkdtemp(prefix="ts_oumv_hint_"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        os.makedirs(os.path.join(self.ws, "src"))
        self.file = os.path.join(self.ws, "src", "App.tsx")
        with open(self.file, "w", encoding="utf-8") as fh:
            fh.write("export const App = () => null;\n")
        read_tools._OUMV_READ_HINT_SHOWN.clear()
        self.addCleanup(read_tools._OUMV_READ_HINT_SHOWN.clear)

    def _hint(self, result=None):
        result = result or {"content": [{"type": "text", "text": "export const App = () => null;"}]}
        with patch.object(mcp, "_oumv_workspace_from_args", return_value=self.ws), \
             patch.object(mcp, "_mcp_session_id", return_value="conv-1"), \
             patch.object(mcp, "_workspace_root", return_value=self.ws), \
             patch.object(mcp, "_oumv_used_in_session", return_value=False), \
             patch.object(mcp, "_oumv_supported_path", return_value=True):
            return read_tools._oumv_read_hint({"path": "src/App.tsx", "root": self.ws}, result)

    def test_hint_fires_once_per_session_on_supported_stack(self):
        first = self._hint()
        self.assertIn("OUMV stack", first)
        self.assertIn("src/App.tsx", first)
        self.assertEqual(self._hint(), "")

    def test_no_hint_when_oumv_was_already_used(self):
        with patch.object(mcp, "_oumv_workspace_from_args", return_value=self.ws), \
             patch.object(mcp, "_mcp_session_id", return_value="conv-2"), \
             patch.object(mcp, "_workspace_root", return_value=self.ws), \
             patch.object(mcp, "_oumv_used_in_session", return_value=True), \
             patch.object(mcp, "_oumv_supported_path", return_value=True):
            self.assertEqual(
                read_tools._oumv_read_hint({"path": "src/App.tsx", "root": self.ws},
                                           {"content": [{"type": "text", "text": "x"}]}),
                "",
            )


class TurnStepReminderTest(unittest.TestCase):
    def test_reminder_every_n_steps_and_reset_by_turn_start(self):
        db = os.path.join(tempfile.mkdtemp(prefix="ts_turn_step_"), "m.db")
        self.addCleanup(shutil.rmtree, os.path.dirname(db), ignore_errors=True)
        tr = MetricsTracker(db_path=db)
        notes = [i + 1 for i in range(25) if pe.turn_step_reminder(tr, "sess_step", "Bash", every=10)]
        self.assertEqual(notes, [10, 20])
        tr.record_event(session_id="sess_step", event_type="TURN_START",
                        original_tokens=0, optimized_tokens=0, details={})
        notes = [i + 1 for i in range(25) if pe.turn_step_reminder(tr, "sess_step", "Bash", every=10)]
        self.assertEqual(notes, [10, 20])

    def test_pre_tool_use_attaches_the_step_reminder(self):
        from tokensafe import adapter_core
        db = os.path.join(tempfile.mkdtemp(prefix="ts_turn_hook_"), "m.db")
        self.addCleanup(shutil.rmtree, os.path.dirname(db), ignore_errors=True)
        tr = MetricsTracker(db_path=db)
        payload = {"tool_name": "Read", "tool_input": {"file_path": "/tmp/x.py"},
                   "session_id": "sess_hook"}
        with patch.object(adapter_core, "_get_tracker", return_value=tr), \
             patch.object(adapter_core, "_evaluate_cc_pre_tool_use_impl", return_value={}), \
             patch.object(pe, "TURN_STEP_REMINDER_EVERY", 2), \
             patch.object(pe, "protocol_reminder", return_value=""):
            adapter_core.evaluate_cc_pre_tool_use(payload, "claude_code")
            res = adapter_core.evaluate_cc_pre_tool_use(payload, "claude_code")
        text = str(((res.get("hookSpecificOutput") or {}).get("additionalContext")) or "")
        self.assertIn("session_context(action='turn')", text)
    def test_reminder_carries_checkpoint_tool_mix(self):
        db = os.path.join(tempfile.mkdtemp(prefix="ts_turn_mix_"), "m.db")
        self.addCleanup(shutil.rmtree, os.path.dirname(db), ignore_errors=True)
        tr = MetricsTracker(db_path=db)
        for tool in ("Bash", "Bash", "Bash", "Read", "Read", "Write"):
            pe.turn_step_reminder(tr, "sess_mix", tool, every=99)
        note = pe.turn_step_reminder(tr, "sess_mix", "Bash", every=5)
        self.assertIn("7 tool calls", note)
        self.assertIn("Bash 4", note)
        self.assertIn("Read 2", note)
        self.assertIn("checkpoint since last boundary", note)

    def test_followthrough_stats_counts_followed_and_ignored(self):
        db = os.path.join(tempfile.mkdtemp(prefix="ts_follow_"), "m.db")
        self.addCleanup(shutil.rmtree, os.path.dirname(db), ignore_errors=True)
        tr = MetricsTracker(db_path=db)
        tr.record_event(session_id="s1", event_type="PROTOCOL_REMINDER",
                        original_tokens=0, optimized_tokens=0, details={})
        tr.record_event(session_id="s1", event_type="MCP_TOOL_USED",
                        original_tokens=0, optimized_tokens=0, details={"tool": "scoped_search"})
        tr.record_event(session_id="s1", event_type="GUARD_BLOCK",
                        original_tokens=0, optimized_tokens=0, details={})
        tr.record_event(session_id="s1", event_type="MCP_BYPASS",
                        original_tokens=0, optimized_tokens=0, details={})
        tr.record_event(session_id="s2", event_type="BUDGET_WARNING",
                        original_tokens=0, optimized_tokens=0, details={})
        stats = tr.get_followthrough_stats(days=30)
        self.assertEqual(stats["reminders"], 3)
        self.assertEqual(stats["followed"], 1)
        self.assertEqual(stats["ignored"], 1)
        self.assertEqual(stats["unknown"], 1)
        self.assertEqual(stats["follow_through_share"], 0.5)
        self.assertEqual(stats["by_type"]["GUARD_BLOCK"]["ignored"], 1)


if __name__ == "__main__":
    unittest.main()
