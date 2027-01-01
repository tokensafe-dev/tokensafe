"""
Cross-agent lifecycle-hook adapters (Claude Code / Cursor) — JSON contract tests.

Contracts verified against official docs (Nov 2026):
- Claude Code UserPromptSubmit: hookSpecificOutput.additionalContext injection
- Claude Code PreToolUse: permissionDecision allow/deny/ask
- Cursor beforeShellExecution/beforeReadFile: permission allow/deny/ask
- Cursor BLOCKS on invalid JSON => every failure path must print valid allow-JSON
"""

import os
import sys
import json
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe.adapter_core import compact_for_injection, guard_command, guard_read

VERBOSE_PROMPT = (
    "Now I want you to carefully review and refactor the entire authentication module "
    "in the src/auth directory to use async handlers instead of blocking calls because "
    "the current implementation blocks the event loop and causes request timeouts"
)


class AdapterBase(unittest.TestCase):
    def setUp(self):
        import importlib
        from tokensafe import metrics as metrics_mod
        self._tmp = tempfile.mkdtemp(prefix="tokensafe_adapters_")
        self.addCleanup(__import__("shutil").rmtree, self._tmp, ignore_errors=True)
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self._tmp, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_TELEMETRY_DISABLED", None)

    def _summary(self):
        from tokensafe.metrics import MetricsTracker
        return MetricsTracker().get_summary()


class TestClaudeCodeAdapter(AdapterBase):
    def _run_hook(self, payload: dict) -> dict:
        import subprocess
        res = subprocess.run(
            [sys.executable, os.path.join(PROJECT_ROOT, "hooks", "claude_code_hook.py")],
            input=json.dumps(payload), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout or "{}")

    def test_user_prompt_submit_injects_tocp_context(self):
        # Advisory (the default) injects nothing because additionalContext is
        # additive; this test exercises the host that replaces the prompt.
        os.environ["TOKENSAFE_TOCP_MODE"] = "replace"
        self.addCleanup(os.environ.pop, "TOKENSAFE_TOCP_MODE", None)
        out = self._run_hook({
            "hook_event_name": "UserPromptSubmit",
            "prompt": VERBOSE_PROMPT,
            "session_id": "cc_test_session",
        })
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[TOCP Compressed Intent]", ctx)
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        # The hint is additive: the PROMPT event exists for observability but
        # claims zero savings (the original prompt is still in context).
        s = self._summary()
        self.assertEqual(s["breakdown"].get("PROMPT", {}).get("count", 0), 1)
        self.assertEqual(s["total_saved_tokens_estimated"], 0)
        import sqlite3
        conn = sqlite3.connect(os.environ["TOKENSAFE_DB_PATH"])
        try:
            row = conn.execute(
                "SELECT original_tokens, optimized_tokens, details FROM events WHERE event_type='PROMPT'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], row[1])
        self.assertIn('"mode": "hint"', row[2])

    def test_session_start_injects_directives_once(self):
        out = self._run_hook({
            "hook_event_name": "SessionStart",
            "session_id": "cc_test_session",
            "source": "startup",
        })
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("Mandatory Directives", out["hookSpecificOutput"]["additionalContext"])
        # Sentinel for the one-shot DIRECTIVES block: exactly one copy. The
        # bullet count varies with the workspace — OUMV, multi-root and catalog
        # bullets are gated — so only the block itself and the core search
        # guidance are fixed.
        ctx = out["hookSpecificOutput"]["additionalContext"]
        directives_only = ctx.split("[TokenSafe Architecture")[0]
        self.assertEqual(directives_only.count("[TokenSafe Mandatory Directives]"), 1)
        self.assertIn("scoped_search", directives_only)

    def test_session_start_skips_directives_when_global_rule_is_current(self):
        """The installed ~/.claude/CLAUDE.md already carries the protocol: the
        hook must send only the dynamic state, not a second copy of the rules."""
        from unittest.mock import patch
        from tokensafe.version_checker import CURRENT_VERSION
        home = tempfile.mkdtemp(prefix="tokensafe_home_")
        self.addCleanup(__import__("shutil").rmtree, home, ignore_errors=True)
        os.makedirs(os.path.join(home, ".claude"), exist_ok=True)
        with open(os.path.join(home, ".claude", "CLAUDE.md"), "w", encoding="utf-8") as fh:
            fh.write(
                f"<!-- tokensafe -->\n<!-- tokensafe:rules v{CURRENT_VERSION} -->\n"
                "## TOKENSAFE GRAPH-FIRST OPTIMIZATION PROTOCOL\n"
                "7. **Secret Leak Prevention (Zero Hardcoded Fallbacks)**\n"
                "<!-- /tokensafe -->\n"
            )
        with patch.dict(os.environ, {"HOME": home}):
            out = self._run_hook({
                "hook_event_name": "SessionStart",
                "session_id": "cc_test_dedupe",
                "source": "startup",
                "cwd": home,
            })
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("Mandatory Directives", ctx)
        self.assertIn("[TokenSafe SessionStart", ctx)
        self.assertIn(f"workspace: {home}", ctx)
        self.assertIn("Ignore this block if", ctx)

    def test_short_prompt_passes_through_clean(self):
        out = self._run_hook({
            "hook_event_name": "UserPromptSubmit",
            "prompt": "fix bug",
            "session_id": "cc_test_session",
        })
        self.assertEqual(out, {})

    def test_pretooluse_denies_secret_command(self):
        out = self._run_hook({
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE aws s3 ls"},
            "session_id": "cc_test_session",
        })
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_pretooluse_denies_destructive_command(self):
        out = self._run_hook({
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf / --no-preserve-root"},
            "session_id": "cc_test_session",
        })
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_pretooluse_asks_on_tls_bypass(self):
        out = self._run_hook({
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "curl -k https://internal.example.com/health"},
            "session_id": "cc_test_session",
        })
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_pretooluse_allows_normal_command(self):
        out = self._run_hook({
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "pytest tests/ -q"},
            "session_id": "cc_test_session",
        })
        self.assertEqual(out, {})

    def test_pretooluse_denies_write_with_hardcoded_secret(self):
        # Write-path security parity (was Antigravity-only): a live key baked
        # into a normal source file never reaches disk.
        out = self._run_hook({
            "hook_event_name": "PreToolUse",
            "tool_name": "Write",
            "tool_input": {"file_path": "src/billing.py", "content": 'STRIPE_KEY = "sk_live_' + "a" * 24 + '1"'},
            "session_id": "cc_test_session",
        })
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("Guard", out["hookSpecificOutput"]["permissionDecisionReason"])
        # Blocked mass is counterfactual -> estimated, never measured
        s = self._summary()
        self.assertEqual(s["breakdown"].get("GUARD_SECRET_FALLBACK", {}).get("count", 0), 1)
        self.assertGreater(s["breakdown"]["GUARD_SECRET_FALLBACK"]["estimated_saved"], 0)

    def test_pretooluse_denies_edit_with_hardcoded_secret(self):
        out = self._run_hook({
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": "src/auth.py", "old_string": "pass", "new_string": 'TOKEN = "ghp_' + "a" * 36 + '"'},
            "session_id": "cc_test_session",
        })
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_pretooluse_denies_multiedit_with_secret(self):
        out = self._run_hook({
            "hook_event_name": "PreToolUse",
            "tool_name": "MultiEdit",
            "tool_input": {"file_path": "src/keys.py", "edits": [
                {"old_string": "a", "new_string": "b"},
                {"old_string": "c", "new_string": "AKIAIOSFODNN7EXAMPLE"},
            ]},
            "session_id": "cc_test_session",
        })
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_pretooluse_allows_clean_write(self):
        out = self._run_hook({
            "hook_event_name": "PreToolUse",
            "tool_name": "Write",
            "tool_input": {"file_path": "src/definitely_missing_module_cc_test.py", "content": 'KEY = os.environ.get("API_KEY")\n'},
            "session_id": "cc_test_session",
        })
        self.assertEqual(out, {})

    def test_posttooluse_compacts_verbose_success_output(self):
        raw = "\n".join(f"ok line {i}" for i in range(40)) + "\n==== 40 passed in 0.10s ===="
        out = self._run_hook({
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "pytest -q"},
            "tool_response": {"stdout": raw, "exit_code": 0},
            "session_id": "cc_test_session",
        })
        self.assertNotIn("decision", out)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertIn("PASS: 40 passed in 0.10s", ctx)
        self.assertIn("output summarized", ctx)
        s = self._summary()
        self.assertEqual(s["breakdown"].get("TOOL_OUTPUT_COMPACT", {}).get("count", 0), 1)

    def test_posttooluse_failed_or_short_output_untouched(self):
        out = self._run_hook({
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_response": {"stdout": "all good", "exit_code": 0},
            "session_id": "cc_test_session",
        })
        self.assertEqual(out, {})
        out_fail = self._run_hook({
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_response": {"stdout": "Traceback (most recent call last):\n" + "x" * 500, "exit_code": 1},
            "session_id": "cc_test_session",
        })
        self.assertEqual(out_fail, {})

    def test_fail_open_on_garbage(self):
        import subprocess
        res = subprocess.run(
            [sys.executable, os.path.join(PROJECT_ROOT, "hooks", "claude_code_hook.py")],
            input="not-json{{", capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(json.loads(res.stdout or "{}"), {})


class TestMcpClientAttribution(AdapterBase):
    """MCP initialize clientInfo routes session-scoped metrics to the REAL agent."""

    def _run_server(self, messages):
        import subprocess
        proc = subprocess.Popen(
            [sys.executable, os.path.join(PROJECT_ROOT, "tokensafe", "mcp_server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env={**os.environ}
        )
        out, _ = proc.communicate("\n".join(json.dumps(m) for m in messages) + "\n", timeout=30)
        return [json.loads(l) for l in out.strip().split("\n") if l.strip()]

    def test_events_attributed_to_declared_client(self):
        import sqlite3
        demo = os.path.join(self._tmp, "demo.py")
        with open(demo, "w") as f:
            f.write("def handler(x):\n" + "    y = x * 2\n" * 25 + "    return y\n")
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"clientInfo": {"name": "ZCode"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "smart_read_file", "arguments": {"path": demo, "symbol": "handler"}}},
        ]
        self._run_server(msgs)
        conn = sqlite3.connect(os.environ["TOKENSAFE_DB_PATH"])
        rows = conn.execute("SELECT DISTINCT session_id FROM events").fetchall()
        conn.close()
        self.assertTrue(any(r[0] == "mcp:zcode" for r in rows), f"expected mcp:zcode, got {rows}")

    def test_no_initialize_falls_back_to_mcp_session(self):
        import sqlite3
        demo = os.path.join(self._tmp, "demo2.py")
        with open(demo, "w") as f:
            f.write("def beta():\n    return 1\n")
        msgs = [
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "smart_read_file", "arguments": {"path": demo, "symbol": "beta"}}},
        ]
        self._run_server(msgs)
        conn = sqlite3.connect(os.environ["TOKENSAFE_DB_PATH"])
        rows = conn.execute("SELECT DISTINCT session_id FROM events").fetchall()
        conn.close()
        self.assertTrue(any(r[0] == "mcp_session" for r in rows), f"expected mcp_session fallback, got {rows}")


class TestCursorAdapter(AdapterBase):
    def _run_hook(self, payload: dict) -> dict:
        import subprocess
        res = subprocess.run(
            [sys.executable, os.path.join(PROJECT_ROOT, "hooks", "cursor_hook.py")],
            input=json.dumps(payload), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout or "null")
        self.assertIsInstance(out, dict)  # Cursor blocks on invalid JSON
        return out

    def test_shell_guard_denies_secret(self):
        out = self._run_hook({
            "hook_event_name": "beforeShellExecution",
            "command": "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE aws s3 ls",
            "conversation_id": "cur_test",
        })
        self.assertEqual(out["permission"], "deny")
        self.assertIn("secret", out["user_message"].lower())

    def test_shell_guard_allows_normal(self):
        out = self._run_hook({
            "hook_event_name": "beforeShellExecution",
            "command": "npm test",
            "conversation_id": "cur_test",
        })
        self.assertEqual(out, {"permission": "allow"})

    def test_read_guard_denies_lockfile(self):
        out = self._run_hook({
            "hook_event_name": "beforeReadFile",
            "file_path": "/repo/frontend/bun.lock",
            "conversation_id": "cur_test",
        })
        self.assertEqual(out["permission"], "deny")
        self.assertIn("scoped_search", out["user_message"])

    def test_read_guard_allows_source(self):
        out = self._run_hook({
            "hook_event_name": "beforeReadFile",
            "file_path": "/repo/src/main.ts",
            "conversation_id": "cur_test",
        })
        self.assertEqual(out, {"permission": "allow"})

    def test_before_edit_file_denies_secret(self):
        # Opportunistic edit-payload security gate (parity with the
        # Antigravity path; inert where Cursor never fires this event).
        out = self._run_hook({
            "hook_event_name": "beforeEditFile",
            "file_path": "/repo/src/billing.py",
            "new_string": 'STRIPE_KEY = "sk_live_' + "a" * 24 + '1"',
            "conversation_id": "cur_test",
        })
        self.assertEqual(out["permission"], "deny")
        self.assertIn("guard", out["user_message"].lower())

    def test_before_edit_file_allows_clean_edit(self):
        out = self._run_hook({
            "hook_event_name": "beforeEditFile",
            "file_path": "/repo/src/main.ts",
            "new_string": "const x = 1;",
            "conversation_id": "cur_test",
        })
        self.assertEqual(out, {"permission": "allow"})

    def test_prompt_hook_is_honest_noop(self):
        # Cursor cannot inject: adapter must allow and record nothing.
        out = self._run_hook({
            "hook_event_name": "beforeSubmitPrompt",
            "prompt": VERBOSE_PROMPT,
            "conversation_id": "cur_test",
            "cwd": "/repo/cursor",
        })
        self.assertEqual(out, {"continue": True})
        self.assertEqual(self._summary()["breakdown"].get("PROMPT", {}).get("count", 0), 0)
        from tokensafe.metrics import MetricsTracker
        tr = MetricsTracker()
        tr.record_event("mcp:cursor", "TOOL_CALL", 0, 0, {"tool": "scoped_search"})
        turn = tr.get_turn_summary(root="/repo/cursor", session_id="mcp:cursor")
        self.assertNotEqual(turn["basis"], "unknown")
        self.assertEqual(turn["steps"], 1)

    def test_kimi_prompt_hook_records_turn_start(self):
        from hooks import kimi_hook
        out = kimi_hook.handle("UserPromptSubmit", {
            "prompt": "hello",
            "session_id": "kimi_turn_test",
            "cwd": "/repo/kimi",
        })
        self.assertIsInstance(out, dict)
        from tokensafe.metrics import MetricsTracker
        tr = MetricsTracker()
        tr.record_event("mcp:kimi", "TOOL_CALL", 0, 0, {"tool": "scoped_search"})
        turn = tr.get_turn_summary(root="/repo/kimi", session_id="mcp:kimi")
        self.assertNotEqual(turn["basis"], "unknown")
        self.assertEqual(turn["steps"], 1)

    def test_fail_open_emits_valid_allow_json(self):
        import subprocess
        res = subprocess.run(
            [sys.executable, os.path.join(PROJECT_ROOT, "hooks", "cursor_hook.py")],
            input="garbage{{{", capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res.returncode, 0)
        self.assertIsInstance(json.loads(res.stdout), dict)  # never blocks the agent


class TestAdapterCoreGuards(unittest.TestCase):
    def test_guard_command_saved_tokens_estimated(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_core_guards_")
        self.addCleanup(__import__("shutil").rmtree, tmp, ignore_errors=True)
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(tmp, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_TELEMETRY_DISABLED", None)
        from tokensafe import metrics as metrics_mod
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        v = guard_command("curl -k https://x.example.com", "claude_code", "s1")
        self.assertEqual(v["decision"], "ask")
        s = self._summary_local(tmp)
        self.assertEqual(s["breakdown"].get("GUARD_TLS_VERIFY_BYPASS", {}).get("count", 0), 1)
        # Blocked-command mass is a heuristic guess (len/4), never metered I/O:
        # honest label is estimated, and measured must stay untouched.
        self.assertEqual(s["total_saved_tokens_measured"], 0)
        self.assertGreater(s["total_saved_tokens_estimated"], 0)

    @staticmethod
    def _summary_local(db_dir):
        from tokensafe.metrics import MetricsTracker
        return MetricsTracker(os.path.join(db_dir, "metrics.db")).get_summary()

    def test_junk_read_patterns(self):
        for path, denied in [
            ("/r/bun.lock", True),
            ("/r/pkg/package-lock.json", True),
            ("/r/dist/app.min.js", True),
            ("/r/node_modules/x/index.js", True),
            ("/r/src/main.ts", False),
            ("/r/README.md", False),
        ]:
            self.assertEqual(guard_read(path, "cursor")["decision"],
                             "deny" if denied else "allow", path)

    def test_injection_labels_estimated(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_core_inj_")
        self.addCleanup(__import__("shutil").rmtree, tmp, ignore_errors=True)
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(tmp, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_TELEMETRY_DISABLED", None)
        from tokensafe import metrics as metrics_mod
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        os.environ["TOKENSAFE_TOCP_MODE"] = "replace"
        self.addCleanup(os.environ.pop, "TOKENSAFE_TOCP_MODE", None)
        ctx, meta = compact_for_injection(VERBOSE_PROMPT, "claude_code", "s2")
        self.assertTrue(meta["compacted"])
        self.assertIn("[TOCP Compressed Intent]", ctx)
        from tokensafe.metrics import MetricsTracker
        s = MetricsTracker().get_summary()
        self.assertEqual(s["breakdown"]["PROMPT"]["count"], 1)
        self.assertEqual(s["breakdown"]["PROMPT"]["estimated_saved"], s["breakdown"]["PROMPT"]["saved"])


if __name__ == "__main__":
    unittest.main()
