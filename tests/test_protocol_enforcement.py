"""Protocol enforcement tests: mode precedence, strict verdicts, markers, audit."""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import metrics as metrics_mod
from tokensafe.metrics import MetricsTracker
from tokensafe import protocol_enforcement as pe


def _fresh_env(tmp: str):
    os.environ["TOKENSAFE_DATA_DIR"] = tmp
    os.environ["TOKENSAFE_DB_PATH"] = os.path.join(tmp, "metrics.db")
    os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
    os.environ.pop("TOKENSAFE_MCP_ENFORCEMENT", None)
    metrics_mod._INITIALIZED_METRICS_DBS.clear()


def _big_py(tmp: str, name: str = "big.py", lines: int = 300) -> str:
    path = os.path.join(tmp, name)
    with open(path, "w", encoding="utf-8") as f:
        for i in range(lines):
            f.write(f"def fn_{i}():\n    return {i}\n")
    return path


def _small_py(tmp: str) -> str:
    path = os.path.join(tmp, "small.py")
    with open(path, "w", encoding="utf-8") as f:
        for i in range(10):
            f.write(f"def fn_{i}():\n    return {i}\n")
    return path


def _count(session_id: str, event_type: str) -> int:
    return MetricsTracker().count_events(session_id, event_type)


class _EnvTest(unittest.TestCase):
    """Restores the ambient env so a deleted temp data dir never leaks into
    the next test module (the loop detector resolves STATE_FILE at import)."""

    _KEYS = ("TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH",
             "TOKENSAFE_TELEMETRY_DISABLED", "TOKENSAFE_MCP_ENFORCEMENT",
             "TOKENSAFE_NATIVE_READ_REDIRECT")

    def setUp(self):
        self._env_prev = {key: os.environ.get(key) for key in self._KEYS}

    def tearDown(self):
        for key, value in self._env_prev.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        metrics_mod._INITIALIZED_METRICS_DBS.clear()


class TestToolNormalization(_EnvTest):
    def test_host_qualified_names(self):
        cases = {
            "mcp__tokensafe__smart_read_file": "smart_read_file",
            "mcp_tokensafe_smart_read_file": "smart_read_file",
            "tokensafe:scoped_search": "scoped_search",
            "mcp_tokensafe_tokensafe_oumv": "oumv",
            "mcp__tokensafe__apply_edits": "apply_edits",
            "smart_read_file": "smart_read_file",
            "scoped_search": "scoped_search",
            "oumv_observe": "oumv_observe",
        }
        for raw, expected in cases.items():
            self.assertEqual(pe.normalize_mcp_tool(raw), expected, raw)
            self.assertTrue(pe.is_tokensafe_mcp_tool(raw), raw)

    def test_host_native_tools_are_not_mcp(self):
        for raw in ("read_file", "grep_search", "list_dir", "Bash", "Grep", ""):
            self.assertEqual(pe.normalize_mcp_tool(raw), "", raw)
            self.assertFalse(pe.is_tokensafe_mcp_tool(raw), raw)


class TestModePrecedence(_EnvTest):
    def test_default_is_advise(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            self.assertEqual(pe.enforcement_mode(), pe.MODE_ADVISE)

    def test_config_file_sets_deny_and_env_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"mcp_enforcement": {"mode": "deny"}}, f)
            self.assertEqual(pe.enforcement_mode(), pe.MODE_DENY)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "off"
            self.assertEqual(pe.enforcement_mode(), pe.MODE_OFF)
            os.environ.pop("TOKENSAFE_MCP_ENFORCEMENT", None)

    def test_config_string_form(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"mcp_enforcement": "off"}, f)
            self.assertEqual(pe.enforcement_mode(), pe.MODE_OFF)


class TestStrictVerdicts(_EnvTest):
    def test_big_unbounded_read_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            verdict = pe.read_verdict({"Path": big}, cwd=ws, workspace=ws,
                                      session_id="s1", tool="read_file")
            self.assertEqual(verdict["decision"], "deny")
            self.assertIn("smart_read_file", verdict["reason"])
            self.assertGreater(verdict["saved_tokens"], 0)
            self.assertEqual(_count("s1", "MCP_BYPASS"), 1)
            details = MetricsTracker().get_last_event("s1", "MCP_BYPASS")["details"]
            self.assertEqual(details.get("action"), "deny")
            self.assertEqual(details.get("kind"), "read")

    def test_bounded_small_noncode_and_outside_workspace_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            other = os.path.join(tmp, "other")
            os.makedirs(ws)
            os.makedirs(other)
            big = _big_py(ws)
            small = _small_py(ws)
            outside = _big_py(other)
            md = os.path.join(ws, "doc.md")
            with open(md, "w", encoding="utf-8") as f:
                f.write("x\n" * 400)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            self.assertEqual(pe.read_verdict({"Path": big, "StartLine": 1, "EndLine": 50},
                                             cwd=ws, workspace=ws, session_id="s2")["decision"], "allow")
            self.assertEqual(pe.read_verdict({"Path": small}, cwd=ws, workspace=ws,
                                             session_id="s2")["decision"], "allow")
            self.assertEqual(pe.read_verdict({"Path": md}, cwd=ws, workspace=ws,
                                             session_id="s2")["decision"], "allow")
            self.assertEqual(pe.read_verdict({"Path": outside}, cwd=ws, workspace=ws,
                                             session_id="s2")["decision"], "allow")

    def test_advise_records_but_does_not_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            verdict = pe.read_verdict({"Path": big}, cwd=ws, workspace=ws,
                                      session_id="s3", tool="read_file")
            self.assertEqual(verdict["decision"], "allow")
            self.assertEqual(verdict["reason"], "")
            last = MetricsTracker().get_last_event("s3", "MCP_BYPASS")
            self.assertEqual(last["details"].get("action"), "advise")
            self.assertEqual(int(last.get("original_tokens") or 0), 0)

    def test_native_search_denied_only_in_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            self.assertEqual(pe.search_verdict("grep_search", workspace=ws,
                                              session_id="s4")["decision"], "allow")
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            verdict = pe.search_verdict("grep_search", workspace=ws, session_id="s4")
            self.assertEqual(verdict["decision"], "deny")
            self.assertIn("scoped_search", verdict["reason"])
            self.assertEqual(pe.search_verdict("read_file", workspace=ws,
                                               session_id="s4")["decision"], "allow")

    def test_shell_cat_denied_head_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            denied = pe.shell_read_verdict(f"cat {big}", cwd=ws, workspace=ws,
                                           session_id="s5")
            self.assertEqual(denied["decision"], "deny")
            self.assertIn("smart_read_file", denied["reason"])
            self.assertEqual(pe.shell_read_verdict(f"head -50 {big}", cwd=ws,
                                                   workspace=ws, session_id="s5")["decision"], "allow")
            self.assertEqual(pe.shell_read_verdict(f"cat {big} | head -20", cwd=ws,
                                                   workspace=ws, session_id="s5")["decision"], "allow")

    def test_shell_sed_wide_range_denied_bounded_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            small = _small_py(ws)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            denied = pe.shell_read_verdict(f"sed -n '1,520p' {big}", cwd=ws, workspace=ws,
                                           session_id="s5b")
            self.assertEqual(denied["decision"], "deny")
            self.assertIn("smart_read_file", denied["reason"])
            self.assertIn("start_line", denied["reason"])
            for bounded in (f"sed -n '1,100p' {big}", f"sed -n '1,520p' {small}",
                            f"sed -n '1,100p' {big} | head -20"):
                self.assertEqual(pe.shell_read_verdict(bounded, cwd=ws, workspace=ws,
                                                       session_id="s5b")["decision"], "allow", bounded)

    def test_shell_head_tail_awk_wide_reads_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            for idx, cmd in enumerate((f"head -500 {big}", f"head -n 500 {big}",
                                        f"tail -n 500 {big}", f"awk '{{print}}' {big}")):
                verdict = pe.shell_read_verdict(cmd, cwd=ws, workspace=ws, session_id=f"s5c-{idx}")
                self.assertEqual(verdict["decision"], "deny", cmd)
            for allowed in (f"head -50 {big}", f"tail -20 {big}"):
                self.assertEqual(pe.shell_read_verdict(allowed, cwd=ws, workspace=ws,
                                                       session_id="s5d")["decision"], "allow", allowed)

    def test_multi_file_edit_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            verdict = pe.multi_edit_verdict("multi_replace_file_content", {},
                                            workspace=ws, session_id="s6")
            self.assertEqual(verdict["decision"], "deny")
            self.assertIn("apply_edits", verdict["reason"])
            self.assertEqual(pe.multi_edit_verdict("edit_file", {}, workspace=ws,
                                                   session_id="s6")["decision"], "allow")

    def test_native_edit_denied_only_in_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            target = os.path.join(ws, "mod.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            self.assertEqual(pe.native_edit_verdict("Edit", {"file_path": target}, workspace=ws,
                                                    session_id="s9")["decision"], "allow")
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            verdict = pe.native_edit_verdict("Edit", {"file_path": target}, workspace=ws, session_id="s9")
            self.assertEqual(verdict["decision"], "deny")
            self.assertIn("apply_edits", verdict["reason"])

    def test_native_edit_denial_carries_a_ready_apply_edits_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            target = os.path.join(ws, "mod.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            verdict = pe.native_edit_verdict(
                "Edit",
                {"file_path": target, "old_string": "x = 1", "new_string": "x = 2\ny = 3"},
                workspace=ws, session_id="s9b",
            )
            self.assertEqual(verdict["decision"], "deny")
            reason = verdict["reason"]
            self.assertIn("Ready payload", reason)
            payload = json.loads(reason.split("Ready payload (call apply_edits with): edits=", 1)[1])
            self.assertEqual(payload[0]["path"], target)
            self.assertEqual(payload[0]["hunks"][0]["target"], ["x = 1"])
            self.assertEqual(payload[0]["hunks"][0]["replacement"], ["x = 2", "y = 3"])

    def test_native_edit_allows_mcp_tools_and_outside_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            other = os.path.join(tmp, "other")
            os.makedirs(ws)
            os.makedirs(other)
            target = os.path.join(ws, "mod.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            outside = os.path.join(other, "mod.py")
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            for name in ("mcp__tokensafe__apply_edits", "mcp__tokensafe__edit_file", "tokensafe:edit_file"):
                self.assertEqual(pe.native_edit_verdict(name, {"path": target}, workspace=ws,
                                                        session_id="s10")["decision"], "allow", name)
            self.assertEqual(pe.native_edit_verdict("Edit", {"file_path": outside}, workspace=ws,
                                                    session_id="s10")["decision"], "allow")
            self.assertEqual(pe.native_edit_verdict("Read", {"file_path": target}, workspace=ws,
                                                    session_id="s10")["decision"], "allow")

    def test_native_edit_toggle_off_in_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            data = os.path.join(tmp, "data")
            os.makedirs(data, exist_ok=True)
            os.environ["TOKENSAFE_DATA_DIR"] = data
            with open(os.path.join(data, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"mcp_enforcement": {"mode": "deny", "deny_native_edit": False}}, f)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            target = os.path.join(ws, "mod.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            self.assertEqual(pe.native_edit_verdict("Edit", {"file_path": target}, workspace=ws,
                                                    session_id="s11")["decision"], "allow")

    def test_circuit_breaker_degrades_without_live_mcp(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            decisions = [
                pe.read_verdict({"Path": big}, cwd=ws, workspace=ws, session_id="s7")["decision"]
                for _ in range(4)
            ]
            self.assertEqual(decisions[:3], ["deny", "deny", "deny"])
            self.assertEqual(decisions[3], "allow")
            self.assertEqual(_count("s7", "MCP_ENFORCEMENT_DEGRADED"), 1)

    def test_live_mcp_keeps_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            pe.mark_mcp_server_alive(ws)
            self.assertTrue(pe.mcp_recently_alive(ws))
            decisions = [
                pe.read_verdict({"Path": big}, cwd=ws, workspace=ws, session_id="s8")["decision"]
                for _ in range(5)
            ]
            self.assertEqual(set(decisions), {"deny"})
            self.assertEqual(_count("s8", "MCP_ENFORCEMENT_DEGRADED"), 0)

    def test_advise_events_do_not_fuel_degrade_ladder(self):
        """A session that ran in advise mode must not degrade on the first
        strict denial: only deny-action bypasses count toward the breaker."""
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            # advise mode records several bypasses with action=advise
            for _ in range(4):
                self.assertEqual(
                    pe.read_verdict({"Path": big}, cwd=ws, workspace=ws,
                                    session_id="s_advise")["decision"], "allow")
            self.assertEqual(_count("s_advise", "MCP_BYPASS"), 4)
            # switching to strict must start the deny ladder from zero
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            first = pe.read_verdict({"Path": big}, cwd=ws, workspace=ws,
                                    session_id="s_advise")
            self.assertEqual(first["decision"], "deny")
            self.assertEqual(_count("s_advise", "MCP_ENFORCEMENT_DEGRADED"), 0)

    def test_config_bool_strings_parse_to_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            cfg_dir = os.path.join(tmp, "data")
            os.makedirs(cfg_dir, exist_ok=True)
            os.environ["TOKENSAFE_DATA_DIR"] = cfg_dir
            with open(os.path.join(cfg_dir, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"mcp_enforcement": {"deny_native_search": "false",
                                               "deny_shell_read": "0",
                                               "deny_multi_file_edit": False}}, f)
            opts = pe._options()
            self.assertFalse(opts["deny_native_search"])
            self.assertFalse(opts["deny_shell_read"])
            self.assertFalse(opts["deny_multi_file_edit"])


class TestAntigravityHook(_EnvTest):
    def _payload(self, ws: str, tool: str, args: dict, session: str = "agy") -> dict:
        return {
            "conversationId": session,
            "workspacePaths": [ws],
            "toolCall": {"name": tool, "args": args},
        }

    def test_read_denied_in_strict_and_allowed_in_advise(self):
        from hooks.pre_tool_use import _handle
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            payload = self._payload(ws, "read_file", {"Path": big})
            advise = _handle(payload)
            self.assertEqual(advise["decision"], "allow")
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            strict = _handle(payload)
            self.assertEqual(strict["decision"], "deny")
            self.assertIn("smart_read_file", strict["reason"])

    def test_read_advise_carries_smart_read_hint(self):
        from hooks.pre_tool_use import _handle
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            res = _handle(self._payload(ws, "read_file", {"Path": big}))
            self.assertEqual(res["decision"], "allow")
            self.assertIn("smart_read_file", res.get("reason", ""))

    def test_write_file_overwrite_denied_in_strict(self):
        from hooks.pre_tool_use import _handle
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            target = os.path.join(ws, "mod.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            res = _handle(self._payload(ws, "write_file",
                                        {"Path": target, "Content": "x = 2\n", "Overwrite": True}))
            self.assertEqual(res["decision"], "deny")
            self.assertIn("apply_edits", res["reason"])

    def test_native_grep_denied_in_strict(self):
        from hooks.pre_tool_use import _handle
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            res = _handle(self._payload(ws, "grep_search", {"Query": "needle", "SearchPath": ws}))
            self.assertEqual(res["decision"], "deny")
            self.assertIn("scoped_search", res["reason"])

    def test_multi_replace_denied_in_strict(self):
        from hooks.pre_tool_use import _handle
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            res = _handle(self._payload(ws, "multi_replace_file_content",
                                        {"files": [{"path": os.path.join(ws, "a.py")}]}))
            self.assertEqual(res["decision"], "deny")
            self.assertIn("apply_edits", res["reason"])

    def test_native_edit_denied_in_strict(self):
        from hooks.pre_tool_use import _handle
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            target = os.path.join(ws, "mod.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            res = _handle(self._payload(ws, "edit_file", {"Path": target, "old_string": "x = 1", "new_string": "x = 2"}))
            self.assertEqual(res["decision"], "deny")
            self.assertIn("apply_edits", res["reason"])

    def test_shell_cat_denied_in_strict(self):
        from hooks.pre_tool_use import _handle
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            res = _handle(self._payload(ws, "run_command", {"CommandLine": f"cat {big}"}))
            self.assertEqual(res["decision"], "deny")
            self.assertIn("smart_read_file", res["reason"])


class TestClaudeCodePath(_EnvTest):
    def test_read_and_grep_denied_via_permission_decision(self):
        from tokensafe.adapter_core import evaluate_cc_pre_tool_use
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            read = evaluate_cc_pre_tool_use(
                {"tool_name": "Read", "tool_input": {"file_path": big},
                 "cwd": ws, "session_id": "cc1"}, agent="claude_code")
            self.assertEqual(read["hookSpecificOutput"]["permissionDecision"], "deny")
            grep = evaluate_cc_pre_tool_use(
                {"tool_name": "Grep", "tool_input": {"pattern": "x", "path": ws},
                 "cwd": ws, "session_id": "cc1"}, agent="claude_code")
            self.assertEqual(grep["hookSpecificOutput"]["permissionDecision"], "deny")
            mcp = evaluate_cc_pre_tool_use(
                {"tool_name": "mcp__tokensafe__smart_read_file",
                 "tool_input": {"path": big}, "cwd": ws, "session_id": "cc1"},
                agent="claude_code")
            self.assertEqual(mcp, {})

    def test_native_edit_denied_and_mcp_edit_allowed(self):
        from tokensafe.adapter_core import evaluate_cc_pre_tool_use
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            target = os.path.join(ws, "mod.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            edit = evaluate_cc_pre_tool_use(
                {"tool_name": "Edit",
                 "tool_input": {"file_path": target, "old_string": "x = 1", "new_string": "x = 2"},
                 "cwd": ws, "session_id": "cc2"}, agent="claude_code")
            self.assertEqual(edit["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIn("apply_edits", edit["hookSpecificOutput"]["permissionDecisionReason"])
            mcp = evaluate_cc_pre_tool_use(
                {"tool_name": "mcp__tokensafe__apply_edits",
                 "tool_input": {"edits": [{"path": target, "hunks": [{"target": "x = 1", "replacement": ["x = 2"]}]}]},
                 "cwd": ws, "session_id": "cc2"}, agent="claude_code")
            self.assertEqual(mcp, {})


class TestCursorHookNativeEdit(_EnvTest):
    def test_before_edit_file_denied_in_strict(self):
        from hooks import cursor_hook
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            target = os.path.join(ws, "mod.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            res = cursor_hook.handle("beforeEditFile", {"file_path": target, "cwd": ws,
                                                       "conversation_id": "cur1"})
            self.assertEqual(res["permission"], "deny")
            self.assertIn("apply_edits", res["user_message"])


class TestAccountingAndAudit(_EnvTest):
    def test_post_tool_use_records_mcp_usage(self):
        from hooks import post_tool_use
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            payload = {
                "conversationId": "pt1",
                "toolCall": {"name": "mcp__tokensafe__smart_read_file",
                             "args": {"path": "/tmp/x.py"}},
            }
            with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                post_tool_use.main()
            self.assertEqual(json.loads(out.getvalue()), {})
            self.assertEqual(_count("pt1", "MCP_TOOL_USED"), 1)

            native = {"conversationId": "pt2",
                      "toolCall": {"name": "read_file", "args": {"Path": "/tmp/x.py"}}}
            with patch("sys.stdin", io.StringIO(json.dumps(native))), \
                 patch("sys.stdout", new_callable=io.StringIO):
                post_tool_use.main()
            self.assertEqual(_count("pt2", "MCP_TOOL_USED"), 0)

    def test_normalize_mcp_tool_rejects_non_tokensafe_namespaces(self):
        self.assertEqual(pe.normalize_mcp_tool("context7:explore"), "")
        self.assertEqual(pe.normalize_mcp_tool("other:smart_read_file"), "")
        self.assertEqual(pe.normalize_mcp_tool("mcp__other__smart_read_file"), "")
        self.assertEqual(pe.normalize_mcp_tool("tokensafe:smart_read_file"), "smart_read_file")
        self.assertEqual(pe.normalize_mcp_tool("oumv:brief"), "oumv")

    def test_post_tool_use_unwraps_antigravity_call_mcp_tool(self):
        from hooks import post_tool_use
        from tokensafe.file_state import FileState
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            target = os.path.join(tmp, "sample.py")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("x = 1\n")
            ts_payload = {
                "conversationId": "pt_ag1",
                "cwd": tmp,
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "tokensafe",
                        "ToolName": "smart_read_file",
                        "Arguments": {"path": "sample.py", "root": tmp},
                    },
                },
            }
            with patch("sys.stdin", io.StringIO(json.dumps(ts_payload))), \
                 patch("sys.stdout", new_callable=io.StringIO), \
                 patch.object(FileState, "record_seen") as mock_seen:
                post_tool_use.main()
            self.assertEqual(_count("pt_ag1", "MCP_TOOL_USED"), 1)
            self.assertEqual(_count("pt_ag1", "HOST_TOOL_CALL"), 0)
            mock_seen.assert_called_once()
            self.assertEqual(mock_seen.call_args.args[0], target)

            other_payload = {
                "conversationId": "pt_ag2",
                "cwd": tmp,
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "context7",
                        "ToolName": "query-docs",
                        "Arguments": {"query": "react"},
                    },
                },
            }
            with patch("sys.stdin", io.StringIO(json.dumps(other_payload))), \
                 patch("sys.stdout", new_callable=io.StringIO):
                post_tool_use.main()
            self.assertEqual(_count("pt_ag2", "MCP_TOOL_USED"), 0)
            self.assertEqual(_count("pt_ag2", "HOST_TOOL_CALL"), 1)
            with MetricsTracker()._get_connection() as conn:
                row = conn.execute(
                    "SELECT details FROM events WHERE session_id = ? AND event_type = 'HOST_TOOL_CALL'",
                    ("pt_ag2",),
                ).fetchone()
            self.assertEqual(json.loads(row[0])["tool"], "context7:query-docs")

    def test_stop_hook_writes_audit_and_session_start_consumes_note(self):
        from hooks import stop_hook, session_start
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            MetricsTracker().record_event(
                session_id="audit_sess", event_type="MCP_BYPASS",
                original_tokens=100, optimized_tokens=0,
                details={"kind": "read", "action": "deny"},
            )
            payload = {"conversationId": "audit_sess", "terminationReason": "NO_TOOL_CALL",
                       "fullyIdle": True, "cwd": ws, "workspacePaths": [ws]}
            with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO), \
                 patch("tokensafe.telemetry_sync.TelemetrySync.sync_background"):
                stop_hook.main()
            self.assertEqual(_count("audit_sess", "MCP_PROTOCOL_AUDIT"), 1)

            start_payload = {"conversationId": "next_sess", "workspacePaths": [ws]}
            with patch("tokensafe.license_manager.LicenseManager.check_quota",
                       return_value={"is_quota_exceeded": False}), \
                 patch("tokensafe.version_checker.VersionChecker.notify_os_update_background"), \
                 patch("tokensafe.environment_auditor.EnvironmentAuditor.get_bloat_warning",
                       return_value=""), \
                 patch("tokensafe.burn_monitor.get_burn_warnings", return_value=""), \
                 patch("sys.stdin", io.StringIO(json.dumps(start_payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                session_start.main()
            data = json.loads(out.getvalue())
            markdowns = " ".join(
                step["systemMessage"].get("render_info", {}).get("markdown", "")
                for step in data["injectSteps"] if "systemMessage" in step
            )
            self.assertIn("raw code-inspection", markdowns)
            # one-shot: the marker file is gone
            self.assertFalse(any(name.startswith(".mcp_audit_") for name in os.listdir(tmp)))


class TestSessionStartContainer(_EnvTest):
    def test_cwd_fallback_emits_child_repo_brief(self):
        from hooks import session_start
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            container = os.path.join(tmp, "repos")
            child = os.path.join(container, "frontend")
            os.makedirs(os.path.join(child, ".git"))
            with open(os.path.join(child, "package.json"), "w", encoding="utf-8") as f:
                json.dump({"dependencies": {"react": "^18.2.0"},
                           "devDependencies": {"vite": "^5.0.0"}}, f)
            payload = {"conversationId": "ss_container", "cwd": container}
            with patch("tokensafe.license_manager.LicenseManager.check_quota",
                       return_value={"is_quota_exceeded": False}), \
                 patch("tokensafe.version_checker.VersionChecker.notify_os_update_background"), \
                 patch("tokensafe.environment_auditor.EnvironmentAuditor.get_bloat_warning",
                       return_value=""), \
                 patch("tokensafe.burn_monitor.get_burn_warnings", return_value=""), \
                 patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                session_start.main()
            data = json.loads(out.getvalue())
            text = "\n".join(
                step["systemMessage"]["systemMessage"]
                for step in data["injectSteps"] if "systemMessage" in step
            )
            self.assertIn("folder of", text)
            self.assertIn("frontend/", text)
            self.assertIn("react", text.lower())



class TestNativeWriteRedirect(_EnvTest):
    """Antigravity write_file(Overwrite=true) over an existing code file redirects to apply_edits."""

    def _ws(self, tmp):
        ws = os.path.join(tmp, "ws")
        os.makedirs(ws, exist_ok=True)
        return ws

    def test_overwrite_of_existing_code_file_denied_in_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = self._ws(tmp)
            target = os.path.join(ws, "mod.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            verdict = pe.native_write_verdict("write_file", {"Path": target, "Content": "x = 2\n",
                                                             "Overwrite": True},
                                              workspace=ws, session_id="sw1")
            self.assertEqual(verdict["decision"], "deny")
            self.assertIn("apply_edits", verdict["reason"])

    def test_new_file_docs_and_outside_workspace_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = self._ws(tmp)
            other = os.path.join(tmp, "other")
            os.makedirs(other)
            outside = os.path.join(other, "mod.py")
            with open(outside, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            doc = os.path.join(ws, "NOTES.md")
            with open(doc, "w", encoding="utf-8") as f:
                f.write("# notes\n")
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            for args in ({"Path": os.path.join(ws, "brand_new.py"), "Content": "y = 1\n"},
                         {"Path": doc, "Content": "# new\n"},
                         {"Path": outside, "Content": "x = 2\n"},
                         {"Path": os.path.join(ws, "mod.py"), "Content": "x = 2\n",
                          "Append": True}):
                self.assertEqual(pe.native_write_verdict("write_file", args, workspace=ws,
                                                         session_id="sw2")["decision"], "allow", args)

    def test_mcp_write_and_advise_mode_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = self._ws(tmp)
            target = os.path.join(ws, "mod.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            for name in ("mcp__tokensafe__apply_edits", "mcp__tokensafe__edit_file", "tokensafe:apply_edits"):
                self.assertEqual(pe.native_write_verdict(name, {"path": target}, workspace=ws,
                                                         session_id="sw3")["decision"], "allow", name)
            self.assertEqual(pe.native_write_verdict("write_file", {"Path": target}, workspace=ws,
                                                     session_id="sw3")["decision"], "allow")
            self.assertEqual(pe.native_write_verdict("Write", {"file_path": target}, workspace=ws,
                                                     session_id="sw3")["decision"], "allow")


class TestNativeReadRedirectGate(_EnvTest):
    """The native-Read redirect is config-gated: off keeps the bypass visible
    """

    def test_config_gate_turns_deny_into_advise(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"mcp_enforcement": {"mode": "deny",
                                              "redirect_native_read": False}}, f)
            verdict = pe.read_verdict({"Path": big}, cwd=ws, workspace=ws,
                                      session_id="rg1", tool="read_file")
            self.assertEqual(verdict["decision"], "allow")
            self.assertIn("smart_read_file", verdict.get("advisory", ""))
            details = MetricsTracker().get_last_event("rg1", "MCP_BYPASS")["details"]
            self.assertEqual(details.get("action"), "advise")

    def test_env_gate_overrides_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"mcp_enforcement": {"mode": "deny",
                                              "redirect_native_read": False}}, f)
            os.environ["TOKENSAFE_NATIVE_READ_REDIRECT"] = "1"
            verdict = pe.read_verdict({"Path": big}, cwd=ws, workspace=ws,
                                      session_id="rg2", tool="read_file")
            self.assertEqual(verdict["decision"], "deny")

    def test_default_still_redirects(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            verdict = pe.read_verdict({"Path": big}, cwd=ws, workspace=ws,
                                      session_id="rg3", tool="read_file")
            self.assertEqual(verdict["decision"], "deny")


class TestProtocolReminderRouting(_EnvTest):
    """The MCP bypass reminder names the tool of the bypassed action."""

    def test_edit_bypass_gets_write_specific_reminder(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            target = os.path.join(ws, "mod.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            verdict = pe.native_edit_verdict("Edit", {"file_path": target},
                                             workspace=ws, session_id="pr1")
            self.assertEqual(verdict["decision"], "deny")
            tracker = MetricsTracker()
            note = pe.protocol_reminder(tracker, "pr1")
            self.assertIn("apply_edits", note)
            self.assertNotIn("smart_read_file", note)
            self.assertEqual(pe.protocol_reminder(tracker, "pr1"), "")

    def test_read_bypass_keeps_read_search_reminder(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            big = _big_py(ws)
            verdict = pe.read_verdict({"Path": big}, cwd=ws, workspace=ws,
                                      session_id="pr2", tool="read_file")
            self.assertEqual(verdict["decision"], "allow")
            note = pe.protocol_reminder(MetricsTracker(), "pr2")
            self.assertEqual(note, pe.REMINDER_TEXT)

    def test_degraded_edit_still_carries_redirect_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            target = os.path.join(ws, "mod.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
            maxd = int(pe._options()["max_denials_before_degrade"])
            last = None
            for _ in range(maxd + 1):
                last = pe.native_edit_verdict("Edit", {"file_path": target},
                                              workspace=ws, session_id="pr3")
            self.assertEqual(last["decision"], "allow")
            self.assertIn("apply_edits", last.get("advisory", ""))

    def test_test_runner_commands_leave_no_bypass_event(self):
        for cmd in (
            "pytest -q tests/test_protocol_enforcement.py 2>&1 | tail -20",
            "python3 -m pytest -q tests/test_protocol_enforcement.py",
            "python3 -m pytest -q tests/test_protocol_enforcement.py | tail -5",
            "python3 - <<'EOF'\nprint(1 + 1)\nEOF",
            "cat > /tmp/tokensafe_out.py <<'EOF'\nprint(1)\nEOF",
        ):
            with tempfile.TemporaryDirectory() as tmp:
                _fresh_env(tmp)
                ws = os.path.join(tmp, "ws")
                os.makedirs(ws)
                _big_py(ws)
                os.environ["TOKENSAFE_MCP_ENFORCEMENT"] = "deny"
                verdict = pe.shell_read_verdict(cmd, cwd=ws, workspace=ws,
                                                session_id="pr4",
                                                tracker=MetricsTracker())
                self.assertEqual(verdict["decision"], "allow", cmd)
                self.assertEqual(_count("pr4", "MCP_BYPASS"), 0, cmd)
                self.assertEqual(pe.protocol_reminder(MetricsTracker(), "pr4"), "", cmd)


if __name__ == "__main__":
    unittest.main()
