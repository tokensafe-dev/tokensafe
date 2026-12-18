"""Subagent parity: a delegated agent gets the same orientation a SessionStart gets."""

import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from hooks import claude_code_hook
from tokensafe.session_handoff import extract_and_save
from tokensafe.project_memory import ProjectMemory


def _records(cwd):
    return [
        {
            "type": "user",
            "uuid": "u1",
            "timestamp": "2026-12-03T10:00:00Z",
            "cwd": cwd,
            "message": {"role": "user", "content": [{"type": "text", "text": "Fix JWT refresh race in auth_service.py"}]},
        },
        {
            "type": "assistant",
            "uuid": "a2",
            "timestamp": "2026-12-03T10:02:00Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": os.path.join(cwd, "auth_service.py")}},
                    {"type": "text", "text": "I decided to serialize refresh token rotation with a per-user lock."},
                ],
            },
        },
    ]


class SubagentStartParityTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="ts_subagent_ws_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="ts_subagent_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        env.start()
        self.addCleanup(env.stop)
        with open(os.path.join(self.ws, "auth_service.py"), "w", encoding="utf-8") as fh:
            fh.write("def refresh():\n    return True\n")

    def _handoff(self, sid="sess-prev"):
        tp = os.path.join(self.data, "%s.jsonl" % sid)
        with open(tp, "w", encoding="utf-8") as fh:
            for rec in _records(self.ws):
                fh.write(json.dumps(rec) + "\n")
        extract_and_save(sid, tp, agent="claude_code", cwd=self.ws)

    def _ctx(self, res):
        return (res.get("hookSpecificOutput") or {}).get("additionalContext") or ""

    def test_fresh_project_stays_silent(self):
        res = claude_code_hook.handle(
            "SubagentStart",
            {"session_id": "parent-1", "agent_id": "sub-1", "cwd": self.ws},
        )
        self.assertEqual(res, {})

    def test_subagent_gets_card_without_parent_stealing_it(self):
        self._handoff()
        ProjectMemory(self.ws).remember(
            "decision", "Keep the lock table next to the refresh handler", author="user"
        )
        parent = claude_code_hook.handle(
            "SessionStart",
            {"session_id": "parent-1", "transcript_path": os.path.join(self.data, "parent-1.jsonl"), "cwd": self.ws, "source": "startup"},
        )
        self.assertIn("[TokenSafe Resume Card]", self._ctx(parent))
        # Parent's one-shot marker must not starve the subagent.
        res = claude_code_hook.handle(
            "SubagentStart",
            {"session_id": "parent-1", "agent_id": "sub-1", "cwd": self.ws},
        )
        ctx = self._ctx(res)
        self.assertEqual(res.get("hookSpecificOutput", {}).get("hookEventName"), "SubagentStart")
        self.assertIn("[TokenSafe Resume Card]", ctx)
        self.assertIn("lock table", ctx)
        # A second subagent still gets its own orientation.
        again = claude_code_hook.handle(
            "SubagentStart",
            {"session_id": "parent-1", "agent_id": "sub-2", "cwd": self.ws},
        )
        self.assertIn("[TokenSafe Resume Card]", self._ctx(again))
        # The same subagent is oriented once, not on every event.
        repeat = claude_code_hook.handle(
            "SubagentStart",
            {"session_id": "parent-1", "agent_id": "sub-2", "cwd": self.ws},
        )
        self.assertEqual(self._ctx(repeat), "")

    def test_subagent_context_is_bounded(self):
        self._handoff()
        res = claude_code_hook.handle(
            "SubagentStart",
            {"session_id": "parent-2", "agent_id": "sub-9", "cwd": self.ws},
        )
        ctx = self._ctx(res)
        self.assertTrue(ctx)
        self.assertLess(len(ctx), 1500)
        # No full project banner: the subagent's own budget stays free.
        self.assertNotIn("# TokenSafe Project Brief", ctx)


class SubagentHookRegistrationTest(unittest.TestCase):
    def test_plugin_manifest_declares_subagent_start(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, ".claude-plugin", "hooks.json"), encoding="utf-8") as fh:
            manifest = json.load(fh)
        hooks = manifest.get("hooks", manifest)
        self.assertIn("SubagentStart", hooks)
        cmds = [
            h.get("command", "")
            for entry in hooks["SubagentStart"]
            for h in entry.get("hooks", [])
        ]
        self.assertTrue(any("tokensafe-claude-hook" in c for c in cmds), cmds)

    def test_installer_registers_subagent_start_once(self):
        from tokensafe.install.repair import AgentInstaller

        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".claude"))
            cfg = os.path.join(home, ".claude", "settings.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                json.dump({"hooks": {}, "theme": "dark"}, fh)
            with mock.patch("tokensafe.installer.HOME", home):
                ok, _msg = AgentInstaller.install_hooks_config("claude_code")
            self.assertTrue(ok, _msg)
            with open(cfg, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertIn("SubagentStart", data.get("hooks", {}))
            self.assertEqual(data.get("theme"), "dark")
            with mock.patch("tokensafe.installer.HOME", home):
                ok2, msg2 = AgentInstaller.install_hooks_config("claude_code")
            self.assertTrue(ok2, msg2)
            with open(cfg, encoding="utf-8") as fh:
                data2 = json.load(fh)
            self.assertEqual(
                len(data2["hooks"]["SubagentStart"]), len(data["hooks"]["SubagentStart"])
            )
            self.assertIn("already registered", msg2)


if __name__ == "__main__":
    unittest.main()
