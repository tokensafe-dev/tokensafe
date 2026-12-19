"""Regression tests for bugs & improvements found in the 2026-12-19 Windows session log."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tokensafe import guard_telemetry, mcp_duplicates, mcp_status, transcript_recall
from tokensafe.environment_auditor import EnvironmentAuditor
from tokensafe.mistakes import MistakesLedger
from tokensafe.protocol_enforcement import _rotate_log_if_large
from tokensafe.quality_score import ContextQualityScore
from tokensafe.usage_ledger import _parse_antigravity


class SessionLogRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_sessfix_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_protocol_package_root_is_three_levels_up(self):
        from tokensafe.mcp import protocol
        real = os.path.realpath(protocol.__file__)
        root = os.path.dirname(os.path.dirname(os.path.dirname(real)))
        self.assertTrue(os.path.isfile(os.path.join(root, "pyproject.toml")))
        self.assertTrue(os.path.isdir(os.path.join(root, "tokensafe", "mcp")))

    def test_watchdog_tick_emits_structured_json(self):
        from tokensafe.mcp import protocol
        call = protocol._ToolCall("k1", "scoped_search", {"root": "/repo", "scope": "src", "secret": "x"})
        call.started = True
        call.started_at = time.monotonic() - 999.0
        call.thread_id = None
        buf = io.StringIO()
        from tokensafe import mcp_server
        with mock.patch.object(protocol, "_stuck_calls", return_value=[call]), \
             mock.patch.object(protocol, "_hard_kill_seconds", return_value=300.0), \
             mock.patch.object(mcp_server, "_stuck_calls", return_value=[call]), \
             mock.patch.object(mcp_server, "_hard_kill_seconds", return_value=300.0), \
             mock.patch.object(sys, "stderr", buf), \
             mock.patch.object(mcp_server.sys, "stderr", buf), \
             mock.patch.dict(os.environ, {"TOKENSAFE_MCP_SELF_RESTART": "0"}):
            protocol._watchdog_tick()
        line = buf.getvalue().strip()
        self.assertIn("abandoning stuck handler(s)", line)
        json_part = line[line.index("{"):]
        payload = json.loads(json_part)
        self.assertEqual(payload["event"], "stuck_handler_abandoned")
        self.assertEqual(payload["tools"], ["scoped_search"])
        self.assertEqual(payload["handlers"][0]["args"], {"root": "/repo", "scope": "src"})
        self.assertIsInstance(payload["handlers"][0]["elapsed_s"], float)

    def test_antigravity_twin_tokensafe_is_removed_not_disabled(self):
        cfg_a = os.path.join(self.tmp, ".gemini", "config", "mcp_config.json")
        cfg_b = os.path.join(self.tmp, ".gemini", "antigravity", "mcp_config.json")
        os.makedirs(os.path.dirname(cfg_a), exist_ok=True)
        os.makedirs(os.path.dirname(cfg_b), exist_ok=True)
        entry = {"command": "python3", "args": ["/opt/tokensafe/mcp_server.py"]}
        for p in (cfg_a, cfg_b):
            with open(p, "w", encoding="utf-8") as fh:
                json.dump({"mcpServers": {"tokensafe": entry}}, fh)
        dups = mcp_duplicates.find_duplicates([
            {"host": "Antigravity", "name": "tokensafe", "path": cfg_a, "kind": "config", "cfg": entry},
            {"host": "Antigravity", "name": "tokensafe", "path": cfg_b, "kind": "config", "cfg": entry},
        ])
        self.assertEqual(len(dups), 1)
        self.assertEqual(dups[0]["keep"]["path"], cfg_a)
        self.assertEqual(dups[0]["drop"]["path"], cfg_b)
        ok, msg = mcp_duplicates.disable_duplicate(dups[0])
        self.assertTrue(ok, msg)
        with open(cfg_b, "r", encoding="utf-8") as fh:
            after = json.load(fh)
        self.assertNotIn("tokensafe", after.get("mcpServers", {}))
        self.assertNotIn("disabledMcpServers", after)

    def test_mcp_status_rejects_pid_reuse_and_refuses_unsafe_terminate(self):
        rec = {
            "pid": os.getpid(),
            "version": "5.17.11",
            "package_root": "/opt/tokensafe",
            "started_at": time.time() - 1000,
            "process_created_at": time.time() - 5000,
        }
        with mock.patch.object(mcp_status, "_process_created_at", return_value=time.time()), \
             mock.patch.object(mcp_status, "_process_cmdline", return_value="msedge.exe --type=renderer"):
            self.assertFalse(mcp_status._matches_record(rec))
            self.assertFalse(mcp_status.terminate(os.getpid() + 999999, expected_record=rec))
        with mock.patch.object(mcp_status, "_process_cmdline", return_value="msedge.exe --type=renderer"), \
             mock.patch.object(mcp_status, "os") as mock_os:
            mock_os.getpid.return_value = 111
            mock_os.getppid.return_value = 222
            mock_os.name = "posix"
            self.assertFalse(mcp_status.terminate(9999))

    def test_crlf_codex_toml_does_not_false_positive_and_writes_lf(self):
        toml_path = os.path.join(self.tmp, "config.toml")
        content = (
            'model_provider = "tokensafe"\r\n'
            '\r\n'
            '[mcp_servers.tokensafe]\r\n'
            'command = "python3"\r\n'
            'args = ["mcp_server.py"]\r\n'
        )
        with open(toml_path, "wb") as fh:
            fh.write(content.encode("utf-8"))
        with mock.patch.object(EnvironmentAuditor, "get_config_paths", return_value=[toml_path]), \
             mock.patch.object(EnvironmentAuditor, "get_skills_dirs", return_value=[]), \
             mock.patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=os.path.join(self.tmp, "missing")), \
             mock.patch.object(EnvironmentAuditor, "_audit_config_secrets", return_value=[]), \
             mock.patch.object(EnvironmentAuditor, "_audit_antigravity_plugin", return_value=[]), \
             mock.patch.object(EnvironmentAuditor, "_stale_mcp_issues", return_value=[]), \
             mock.patch.object(EnvironmentAuditor, "audit_hook_manifests", return_value=[]), \
             mock.patch.object(EnvironmentAuditor, "audit_stale_rules", return_value=[]):
            res = EnvironmentAuditor.audit(workspace_root=self.tmp)
        self.assertFalse(any(ci["type"] == "CORRUPTED_CODEX_TOML" for ci in res["config_issues"]))

    def test_disabled_tokensafe_mcp_caps_quality_score_to_f(self):
        score = ContextQualityScore.calculate(
            budget={"used_pct": 5.0, "window_tokens": 200000, "used_estimated": 10000},
            audit={
                "total_static_tokens_per_turn": 1000,
                "config_issues": [{"type": "MCP_SERVER_DISABLED", "path": "/cfg.json", "description": "disabled"}],
            },
        )
        self.assertEqual(score["grade"], "F")
        self.assertLess(score["score"], 40)

    def test_config_secret_audit_hides_secret_value(self):
        cfg = os.path.join(self.tmp, "mcp_config.json")
        secret = "sk-testsecretvalue1234567890abcdef"
        with open(cfg, "w", encoding="utf-8") as fh:
            json.dump({"mcpServers": {"svc": {"env": {"API_KEY": secret}}}}, fh)
        with mock.patch.object(EnvironmentAuditor, "get_config_paths", return_value=[cfg]):
            issues = EnvironmentAuditor._audit_config_secrets()
        self.assertTrue(issues)
        self.assertEqual(issues[0]["type"], "CONFIG_SECRET_EXPOSURE")
        self.assertNotIn(secret, json.dumps(issues))

    def test_guard_telemetry_works_without_fcntl(self):
        data_dir = os.path.join(self.tmp, "data")
        os.makedirs(data_dir, exist_ok=True)
        with mock.patch("tokensafe.paths.resolve_data_dir", return_value=data_dir), \
             mock.patch.dict(sys.modules, {"fcntl": None}):
            guard_telemetry.record_scan("antigravity", decision="allow")
            snap = guard_telemetry.snapshot()
        self.assertEqual(snap["agents"]["antigravity"]["scanned"], 1)

    def test_fit_guard_line_preserves_error_reason(self):
        s = (
            "Command failed (exit 1): Set-Location D:\\paidz-backend; "
            "& bun.exe run very-long-script-name.ts --verbose — Cannot find module 'pg'"
        )
        fitted = MistakesLedger._fit_guard_line(s, 96)
        self.assertLessEqual(len(fitted), 96)
        self.assertIn("Cannot find module 'pg'", fitted)

    def test_transcript_recall_ignores_generic_session_logs_query(self):
        self.assertEqual(transcript_recall.tokenize("give me session logs"), [])
        self.assertIsNone(transcript_recall.match_for_prompt("give me session logs", cwd=self.tmp))

    def test_parse_antigravity_counts_visible_chars(self):
        parsed = _parse_antigravity({
            "type": "PLANNER_RESPONSE",
            "input_tokens": 100,
            "cache_read_tokens": 50,
            "output_tokens": 20,
            "thinking": "abc",
            "content": "hello world",
            "model": "gemini-4-neon-high",
        })
        self.assertEqual(parsed["visible_chars"], len("hello world"))
        self.assertEqual(parsed["reasoning_chars"], 3)

    def test_rotate_log_if_large(self):
        log_path = os.path.join(self.tmp, "mcp.log")
        with open(log_path, "wb") as fh:
            fh.write(b"x" * 1024)
        _rotate_log_if_large(log_path, max_bytes=512)
        self.assertFalse(os.path.exists(log_path))
        self.assertTrue(os.path.isfile(log_path + ".old"))

    def test_hooks_json_matcher_has_no_duplicate_edit_file(self):
        hooks_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "hooks.json")
        with open(hooks_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        matcher = data["token-optimizer"]["PreToolUse"][0]["matcher"]
        parts = matcher.split("|")
        self.assertEqual(parts.count("edit_file"), 1)

    def test_doctor_json_outputs_valid_json(self):
        repo_root = os.path.dirname(os.path.dirname(__file__))
        res = subprocess.run(
            [sys.executable, "-m", "tokensafe.cli", "doctor", "--json"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=25,
            env={**os.environ, "TOKENSAFE_NO_SELF_HEAL": "1"},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(res.stdout)
        self.assertIn("audit", payload)
        self.assertIn("quality_score", payload)
        self.assertIn("guard_scans", payload)

    def test_edit_file_schema_has_typed_hunk_properties(self):
        from tokensafe.mcp import protocol
        for tools in (protocol.TOOLS, getattr(protocol, "TOOLS_FULL", [])):
            for t in tools:
                if t.get("name") == "edit_file":
                    items = t["inputSchema"]["properties"]["hunks"]["items"]
                    self.assertIn("properties", items)
                    self.assertIn("target", items["properties"])
                    self.assertIn("replacement", items["properties"])


if __name__ == "__main__":
    unittest.main()
