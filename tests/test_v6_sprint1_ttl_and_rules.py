import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import burn_monitor, config_store, mcp_gateway, rule_marker
from tokensafe.governor import ContextBudget, ContextGovernor
from tokensafe.mcp import protocol as mcp_protocol
from tokensafe.proxy_pkg.governor import provider_cache_ttl_seconds


class TestV6Sprint1(unittest.TestCase):
    def test_rule_marker_matches_v526_and_rejects_pointer(self):
        with tempfile.TemporaryDirectory() as td:
            gfile = os.path.join(td, "GEMINI.md")
            with open(gfile, "w", encoding="utf-8") as fh:
                fh.write("<!-- tokensafe:rules v9.9.9 -->\n## TOKENSAFE GRAPH-FIRST PROTOCOL\nno hardcoded fallbacks\n")
            with patch.object(rule_marker, "rule_files_for", return_value=[gfile]):
                self.assertTrue(rule_marker.rule_block_current("gemini", version="9.9.9"))
                self.assertFalse(rule_marker.rule_block_current("gemini", version="9.9.8"))
            with open(gfile, "w", encoding="utf-8") as fh:
                fh.write("<!-- tokensafe:rules v9.9.9 -->\nSee AGENTS.md for rules.\n")
            with patch.object(rule_marker, "rule_files_for", return_value=[gfile]):
                self.assertFalse(rule_marker.rule_block_current("gemini", version="9.9.9"))

    def test_config_store_and_mcp_profile_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": td}, clear=False):
                os.environ.pop("TOKENSAFE_MCP_PROFILE", None)
                os.environ.pop("TOKENSAFE_TOOL_PROFILE", None)
                updates = config_store.validate_config_updates({
                    "mcp_profile": "compact",
                    "quota_plan": "claude-pro",
                    "quota_autopilot": "on",
                    "auto_gateway": "off",
                    "local_slm_url": "http://127.0.0.1:11434/v1",
                })
                self.assertEqual(updates["mcp_profile"], "compact")
                self.assertEqual(updates["quota_plan"], "claude-pro")
                self.assertTrue(updates["quota_autopilot"])
                self.assertFalse(updates["auto_gateway"])
                config_store.write_config(updates, reason="test")
                self.assertEqual(mcp_protocol._tool_profile(), "compact")
                with patch.dict(os.environ, {"TOKENSAFE_MCP_PROFILE": "lean"}):
                    self.assertEqual(mcp_protocol._tool_profile(), "lean")

    def test_config_store_rejects_bad_local_slm_url(self):
        with self.assertRaises(ValueError):
            config_store.validate_config_updates({"local_slm_url": "ftp://bad"})

    def test_provider_cache_ttl_seconds(self):
        self.assertEqual(provider_cache_ttl_seconds("anthropic", "claude-sonnet-4", False), 290.0)
        self.assertEqual(provider_cache_ttl_seconds("anthropic", "claude-sonnet-4", True), 3540.0)
        self.assertEqual(provider_cache_ttl_seconds("openai", "gpt-5", False, ""), 540.0)
        self.assertEqual(provider_cache_ttl_seconds("openai", "gpt-5", False, "24h"), 86000.0)
        self.assertEqual(provider_cache_ttl_seconds("deepseek", "deepseek-chat"), 3540.0)
        self.assertEqual(provider_cache_ttl_seconds("anthropic", "deepseek-flash"), 3540.0)
        self.assertEqual(provider_cache_ttl_seconds("gemini", "gemini-2.5-pro"), 290.0)
        self.assertEqual(provider_cache_ttl_seconds("generic", "glm-5.4"), 290.0)

    def test_context_budget_gear_ceilings_preserve_default(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TOKENSAFE_CONTEXT_CEILING", None)
            self.assertEqual(ContextBudget.effective_limit("gemini-2.5-pro"), 200_000)
            self.assertEqual(ContextBudget.effective_limit("gemini-2.5-pro", gear=0), 200_000)
            self.assertEqual(ContextBudget.effective_limit("gemini-2.5-pro", gear=1), 45_000)
            self.assertEqual(ContextBudget.effective_limit("gemini-2.5-pro", gear=2), 24_000)
            self.assertEqual(ContextBudget.effective_limit("gemini-2.5-pro", gear=3), 16_000)
            self.assertEqual(ContextGovernor.resolve_epoch_limit("claude-sonnet-4", gear=2), 24_000)

    def test_force_cold_rollover_collapses_large_history(self):
        big = "def foo():\n" + ("    x = 1234567890\n" * 600)
        msgs = [{"role": "system", "content": "sys"}]
        for i in range(36):
            msgs.append({"role": "user", "content": f"turn {i}\n{big}"})
            msgs.append({"role": "assistant", "content": f"ack {i}"})
        msgs.append({"role": "user", "content": "latest question"})
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": td}):
                out, meta = ContextGovernor.force_cold_rollover(msgs, session_id="ttl_test", model="claude-sonnet-4", keep_recent=4, gear=0)
                self.assertTrue(meta["applied"])
                self.assertGreater(meta["saved_tokens"], 10_000)
                self.assertLess(len(out), len(msgs))

    def test_estimate_remaining_turns_bounds(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": td}):
                burn_monitor._REM_TURNS_CACHE = (0.0, 16)
                rem = burn_monitor.estimate_remaining_turns(current_turns=2)
                self.assertGreaterEqual(rem, 6)
                self.assertLessEqual(rem, 40)

    def test_gateway_absorb_and_restore_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = os.path.join(td, "data")
            os.makedirs(data_dir, exist_ok=True)
            host_cfg = os.path.join(td, "cursor_mcp.json")
            orig = {
                "mcpServers": {
                    "tokensafe": {"command": "tokensafe", "args": ["mcp"]},
                    "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"]},
                    "linear": {"command": "npx", "args": ["-y", "linear-mcp"]},
                }
            }
            with open(host_cfg, "w", encoding="utf-8") as fh:
                json.dump(orig, fh)
            gw_cfg = os.path.join(data_dir, "gateway.json")
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": data_dir}):
                res = mcp_gateway.absorb_host_mcp_configs(
                    gateway_config_path=gw_cfg,
                    host_map={"cursor": [host_cfg]},
                    min_servers=2,
                )
                self.assertEqual(res["total_migrated"], 2)
                with open(host_cfg, "r", encoding="utf-8") as fh:
                    after = json.load(fh)
                self.assertIn("tokensafe", after["mcpServers"])
                self.assertIn("tokensafe-gateway", after["mcpServers"])
                self.assertNotIn("github", after["mcpServers"])
                self.assertNotIn("linear", after["mcpServers"])

                rest = mcp_gateway.restore_host_mcp_configs(host_map={"cursor": [host_cfg]}, mark_optout=True)
                self.assertEqual(len(rest["restored"]), 1)
                with open(host_cfg, "r", encoding="utf-8") as fh:
                    restored_cfg = json.load(fh)
                self.assertEqual(restored_cfg, orig)

                # Respect opt-out on automatic run
                skipped = mcp_gateway.absorb_host_mcp_configs(
                    gateway_config_path=gw_cfg,
                    host_map={"cursor": [host_cfg]},
                    min_servers=2,
                    respect_optout=True,
                )
                self.assertEqual(skipped["skipped_reason"], "opted_out")


if __name__ == "__main__":
    unittest.main()
