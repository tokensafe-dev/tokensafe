"""Regression tests for v6.0 security, data-safety, concurrency & cross-platform fixes."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tokensafe import error_telemetry, oumv_home, verify_cache
from tokensafe.batch_editor import execute_batch_edits
from tokensafe.guard import TokenSafeGuard
from tokensafe.installer import AgentInstaller
from tokensafe.mcp_gateway import wrap_client_config
from tokensafe.oumv.descriptors import _OUMVDescriptorsMixin
from tokensafe.oumv_gateway import OUMVGateway
from tokensafe.protocol_enforcement import read_verdict
from tokensafe.proxy_pkg.providers import _endpoint_for, _translate_openai_payload_to_anthropic
from tokensafe.proxy_pkg.redaction import UPSTREAM_HINT_HEADER, upstream_hint
from tokensafe.proxy_pkg.server import TokenSafeProxyHandler
from tokensafe.proxy_pkg.streaming import _OpenAISSEToResponsesTranslator
from tokensafe.proxy_pkg.wire_stream import WireSSEBuffer
from tokensafe.review_gate import evaluate_review
from tokensafe.secret_redactor import SecretRedactor
from tokensafe.workspace_roots import resolve_input_path


class TestAuditHardeningV6(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_audit_v6_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_review_gate_cli_ignores_repo_test_command_without_opt_in(self):
        marker = os.path.join(self.tmp, "pwned")
        subprocess.run(["git", "init"], cwd=self.tmp, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=self.tmp, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=self.tmp, capture_output=True, check=True)
        app = os.path.join(self.tmp, "app.py")
        with open(app, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        subprocess.run(["git", "add", "."], cwd=self.tmp, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.tmp, capture_output=True, check=True)
        with open(app, "a", encoding="utf-8") as fh:
            fh.write("y = 2\n")
        os.makedirs(os.path.join(self.tmp, ".tokensafe"), exist_ok=True)
        with open(os.path.join(self.tmp, ".tokensafe", "review.json"), "w", encoding="utf-8") as fh:
            json.dump({"test_command": f"{sys.executable} -c \"open({marker!r}, 'w').write('x')\""}, fh)
        with patch.dict(os.environ, {"TOKENSAFE_REVIEW_ALLOW_REPO_TEST_CMD": ""}):
            evaluate_review(self.tmp, source="cli", run_critic=False, record_telemetry=False)
        self.assertFalse(os.path.exists(marker))

    def test_upstream_hint_blocks_ssrf_and_from_hint_withholds_server_keys(self):
        with patch.dict(os.environ, {"TOKENSAFE_ALLOW_LOCAL_UPSTREAM": "", "TOKENSAFE_UPSTREAM_KEY": "srv-secret"}):
            for bad in (
                "http://169.254.169.254/latest/meta-data/",
                "http://127.0.0.2:9000/v1",
                "http://localhost:9000/v1",
                "http://10.0.0.1/v1",
                "http://0.0.0.0:8000/v1",
            ):
                self.assertEqual(upstream_hint({UPSTREAM_HINT_HEADER: bad}), "", bad)
            url, key = TokenSafeProxyHandler._resolve_upstream({}, "https://attacker.example/v1", from_hint=True)
            self.assertEqual(url, "https://attacker.example/v1")
            self.assertEqual(key, "")

    def test_secret_redactor_preserves_json_and_scans_large_and_tool_urls(self):
        aws_secret = "A" * 40
        payload = {
            "messages": [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "sh",
                                "arguments": json.dumps({"cmd": f'aws_secret_access_key="{aws_secret}"'}),
                            },
                        }
                    ],
                },
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu1",
                            "name": "fetch",
                            "input": {"url": "postgres://alice:s3cr3t@db.internal:5432/app"},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "content": ("log line ok\n" * 9500) + "github_pat_" + ("B" * 30),
                },
            ]
        }
        cnt, _types = SecretRedactor.redact_payload_report(payload)
        self.assertGreaterEqual(cnt, 3)
        parsed = json.loads(payload["messages"][0]["tool_calls"][0]["function"]["arguments"])
        self.assertNotIn(aws_secret, parsed["cmd"])
        self.assertNotIn("s3cr3t", payload["messages"][1]["content"][0]["input"]["url"])
        self.assertNotIn("github_pat_" + ("B" * 30), payload["messages"][2]["content"])

    def test_batch_editor_blocks_replacement_file_traversal(self):
        ws = os.path.join(self.tmp, "ws")
        os.makedirs(ws, exist_ok=True)
        outside = os.path.join(self.tmp, "secret.txt")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("TOP_SECRET")
        target = os.path.join(ws, "a.py")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        res = execute_batch_edits(
            edits=[{"path": "a.py", "hunks": [{"target": "x = 1", "replacement_file": outside}]}],
            cwd=ws,
            verify="off",
        )
        self.assertFalse(res["success"])

    def test_workspace_roots_write_mode_blocks_sticky_escape(self):
        ws = os.path.join(self.tmp, "ws_sticky")
        os.makedirs(ws, exist_ok=True)
        outside = os.path.join(self.tmp, "escape.py")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        with patch("tokensafe.workspace_roots.last_root", return_value=ws), patch("tokensafe.workspace_roots.known_roots", return_value=[ws]):
            resolved, _meta, err = resolve_input_path("../escape.py", base=[ws], mode="write", must_exist=True)
        self.assertIsNone(resolved)
        self.assertIsNotNone(err)

    def test_verify_cache_failed_command_never_reuses_semantic_pass(self):
        with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.tmp}):
            verify_cache.note_command(self.tmp, ["pytest"], 1.0, passed=False)
            hit = verify_cache.lookup_semantic(self.tmp, ["pytest"], [("a.py", "x = 1\n", "x = 1  # c\n")])
            self.assertIsNone(hit)
            verify_cache.note_command(self.tmp, ["pytest"], 1.0, passed=True)
            hit2 = verify_cache.lookup_semantic(self.tmp, ["pytest"], [("a.py", "x = 1\n", "x = 1  # c\n")])
            self.assertIsNotNone(hit2)

    def test_oumv_home_release_does_not_unlink_empty_new_lock(self):
        lock = os.path.join(self.tmp, "x.lock")
        with open(lock, "w", encoding="utf-8") as fh:
            fh.write("")
        oumv_home._release_if_owner(lock, "old-token")
        self.assertTrue(os.path.exists(lock))

    def test_descriptors_windows_mode_not_rejected(self):
        runtimes = os.path.join(self.tmp, "runtimes")
        os.makedirs(runtimes, exist_ok=True)
        desc = os.path.join(runtimes, "ws.json")
        ws = os.path.join(self.tmp, "proj")
        os.makedirs(ws, exist_ok=True)
        with open(desc, "w", encoding="utf-8") as fh:
            json.dump({"workspaceRoot": ws, "pid": os.getpid()}, fh)
        real_stat = os.stat

        def fake_stat(p, *a, **kw):
            if os.path.abspath(str(p)) == os.path.realpath(os.path.abspath(desc)):
                return SimpleNamespace(st_mode=0o100666)
            return real_stat(p, *a, **kw)

        with (
            patch.dict(os.environ, {"TOKENSAFE_HOME": self.tmp}),
            patch("tokensafe.oumv.descriptors.os.name", "nt"),
            patch("tokensafe.oumv.descriptors.os.stat", side_effect=fake_stat),
        ):
            self.assertTrue(_OUMVDescriptorsMixin._descriptor_path_is_trusted(desc, ws))

    def test_verify_control_ab_blocks_non_loopback_direct_url(self):
        res = OUMVGateway.verify_control_ab(
            target="GET /health",
            direct_url="http://169.254.169.254/latest/meta-data/",
            _oumv_res={"status": "failed"},
        )
        self.assertIn("non-loopback", str(res.get("directError") or "").lower())

    def test_error_telemetry_merges_disk_and_memory(self):
        with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.tmp}):
            error_telemetry.reset(clear_disk=True)
            error_telemetry.record_swallowed("disk_sub", RuntimeError("d"))
            error_telemetry.flush()
            error_telemetry.reset(clear_disk=False)
            error_telemetry.record_swallowed("mem_sub", ValueError("m"))
            summary = error_telemetry.get_summary(include_disk=True)
            self.assertIn("disk_sub", summary["counts"])
            self.assertIn("mem_sub", summary["counts"])
            error_telemetry.reset(clear_disk=True)

    def test_guard_catches_wrapper_flags_and_attached_redirection(self):
        self.assertEqual(TokenSafeGuard._stage_cmd_tokens("sudo -E rm -rf /tmp/x")[0], "rm")
        self.assertEqual(TokenSafeGuard._stage_cmd_tokens("env -i cat .env")[0], "cat")
        cmd, rest = TokenSafeGuard._stage_cmd_tokens("cat<.env")
        self.assertEqual(cmd, "cat")
        self.assertIn(".env", rest)

    def test_gateway_wrap_preserves_remote_http_servers(self):
        cfg_path = os.path.join(self.tmp, "mcp.json")
        gw_path = os.path.join(self.tmp, "gateway.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "mcpServers": {
                        "local-stdio": {"command": "npx", "args": ["-y", "foo"]},
                        "remote-sse": {"url": "https://mcp.example.com/sse"},
                    }
                },
                fh,
            )
        res = wrap_client_config(cfg_path, gateway_config_path=gw_path)
        self.assertIn("local-stdio", res["migrated"])
        self.assertNotIn("remote-sse", res["migrated"])
        self.assertIn("remote-sse", res["kept"])

    def test_codex_strip_preserves_array_of_tables(self):
        lines = [
            "[model_providers.tokensafe]",
            'name = "TokenSafe"',
            "[[profiles.fast]]",
            'model = "gpt-5-mini"',
        ]
        out = AgentInstaller._strip_codex_provider_table(lines, "tokensafe")
        self.assertIn("[[profiles.fast]]", out)
        self.assertNotIn("[model_providers.tokensafe]", out)

    def test_responses_sse_keeps_tool_0_after_text_and_handles_crlf(self):
        tr = _OpenAISSEToResponsesTranslator("gpt-5")
        raw = (
            'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"hi"}}]}\r\n\r\n'
            'data: {"id":"c1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"t0","function":{"name":"fn","arguments":"{}"}}]}}]}\r\n\r\n'
            'data: [DONE]\r\n\r\n'
        ).encode("utf-8")
        out = (tr.feed(raw) + tr.flush()).decode("utf-8")
        self.assertIn('"name": "fn"', out)
        self.assertIn('"text": "hi"', out)

    def test_wire_sse_buffer_preserves_start_on_overflow_and_crlf(self):
        buf = WireSSEBuffer("anthropic", max_buffer_bytes=32)
        start = 'event: content_block_start\r\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"write_file","input":{}}}\r\n\r\n'
        delta = 'event: content_block_delta\r\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"' + ("x" * 100) + '"}}\r\n\r\n'
        out = (buf.feed((start + delta).encode("utf-8")) + buf.flush()).decode("utf-8")
        self.assertIn("content_block_start", out)

    def test_anthropic_tool_result_unwraps_cache_control_block(self):
        out = _translate_openai_payload_to_anthropic(
            {
                "model": "claude-sonnet-4-6",
                "messages": [
                    {"role": "user", "content": "hi"},
                    {
                        "role": "tool",
                        "tool_call_id": "t1",
                        "content": [{"type": "text", "text": "RESULT_OK", "cache_control": {"type": "ephemeral"}}],
                    },
                ],
            }
        )
        blocks = [
            b
            for m in out["messages"]
            for b in (m.get("content") or [])
            if isinstance(b, dict) and b.get("type") == "tool_result"
        ]
        self.assertEqual(len(blocks), 1)
        block = blocks[0]
        self.assertEqual(block["content"], "RESULT_OK")
        self.assertEqual(block.get("cache_control"), {"type": "ephemeral"})

    def test_endpoint_for_anthropic_v1_and_gemini_openai(self):
        self.assertEqual(_endpoint_for("https://api.anthropic.com/v1", "anthropic"), "https://api.anthropic.com/v1/messages")
        self.assertEqual(
            _endpoint_for("https://generativelanguage.googleapis.com/v1beta/openai", "openai"),
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        )

    def test_read_verdict_prefers_wide_range_over_repeat(self):
        big = os.path.join(self.tmp, "big.py")
        with open(big, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n" * 400)
        with (
            patch("tokensafe.protocol_enforcement._repeat_read_entry", return_value={"hash": "abcd"}),
            patch("tokensafe.protocol_enforcement.enforcement_mode", return_value="strict"),
        ):
            v = read_verdict(
                {"Path": big, "StartLine": 1, "EndLine": 350},
                cwd=self.tmp,
                workspace=self.tmp,
                session_id="s1",
            )
        self.assertEqual(v["decision"], "deny")
        self.assertIn("wide read", v["reason"].lower())


if __name__ == "__main__":
    unittest.main()
