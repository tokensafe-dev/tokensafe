import json
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from tokensafe import batch_editor, budget_warn, quota_autopilot, rule_marker, session_budgets, shared_workset
from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe.mcp import _output_guard, read_tools
from tokensafe.metrics import MetricsTracker
from tokensafe.protocol_enforcement import (
    _max_bounded_lines,
    protocol_reminder,
    read_facts,
)


class TestV61Layer1AutopilotAndLeaks(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._data_dir = os.path.join(self._td.name, "data")
        os.makedirs(self._data_dir, exist_ok=True)
        self._db_path = os.path.join(self._data_dir, "metrics.db")
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self._data_dir,
                "TOKENSAFE_DB_PATH": self._db_path,
                "TOKENSAFE_HOME": self._td.name,
            },
            clear=False,
        )
        self._env.start()
        with quota_autopilot._MEM_LOCK:
            quota_autopilot._CACHED_DECISION.clear()

    def tearDown(self):
        with quota_autopilot._MEM_LOCK:
            quota_autopilot._CACHED_DECISION.clear()
        self._env.stop()
        self._td.cleanup()

    def test_protocol_reminder_no_ping_pong(self):
        tr = MetricsTracker(db_path=self._db_path)
        sid = "conv-ping-pong"
        tr.record_event(sid, "GUARD_RAW_CODE_SEARCH", 0, 0, details={"cmd": "grep foo"})
        tr.record_event(sid, "MCP_BYPASS", 1000, 0, details={"kind": "edit", "tool": "edit_file"})

        # Simulate PreInvocation section 4 recording guard_id while preserving bypass_id,
        # then section 4b recording bypass_id while preserving guard_id across 3 turns.
        emitted_guard = 0
        emitted_bypass = 0
        for _ in range(3):
            latest = tr.get_last_events(sid, ["GUARD_RAW_CODE_SEARCH", "PROTOCOL_REMINDER"])
            recent_guard = latest.get("GUARD_RAW_CODE_SEARCH") or {}
            last_rem = latest.get("PROTOCOL_REMINDER") or {}
            rem_d = last_rem.get("details") if isinstance(last_rem.get("details"), dict) else {}
            if int(recent_guard.get("id") or 0) > int(rem_d.get("guard_id") or 0):
                emitted_guard += 1
                payload = {"guard_id": int(recent_guard["id"])}
                if rem_d.get("bypass_id"):
                    payload["bypass_id"] = int(rem_d["bypass_id"])
                tr.record_event(sid, "PROTOCOL_REMINDER", 0, 0, details=payload)
            msg = protocol_reminder(tr, sid)
            if msg:
                emitted_bypass += 1

        self.assertEqual(emitted_guard, 1)
        self.assertEqual(emitted_bypass, 1)

    def test_protocol_reminder_edit_bypass_resolved_by_batch_edit_even_after_read(self):
        tr = MetricsTracker(db_path=self._db_path)
        sid = "conv-resolved-edit"
        tr.record_event(sid, "MCP_BYPASS", 500, 0, details={"kind": "edit", "tool": "edit_file"})
        tr.record_event(sid, "BATCH_EDIT", 500, 100, details={"files": 1})
        tr.record_event(sid, "MCP_TOOL_USED", 0, 0, details={"tool": "smart_read_file"})
        self.assertEqual(protocol_reminder(tr, sid), "")

    def test_antigravity_normalize_provider_and_batch_ingest_dedup(self):
        self.assertEqual(quota_autopilot.normalize_provider("antigravity", "gemini-4-neon-xhigh"), "antigravity")
        self.assertEqual(quota_autopilot.normalize_provider("antigravity", "claude-opus-5-5-medium"), "antigravity")

        now = time.time()
        ts1 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
        ts2 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30))
        rows = [
            {"ts": ts1, "model": "gemini-4-neon-xhigh", "fresh": 20000, "cache_read": 100000, "output": 1000},
            {"ts": ts2, "model": "claude-opus-5-5-medium", "fresh": 10000, "cache_read": 50000, "output": 500},
        ]
        n1 = quota_autopilot.record_turns_batch(rows, provider="antigravity", session_id="s1", now=now)
        n2 = quota_autopilot.record_turns_batch(rows, provider="antigravity", session_id="s1", now=now)
        self.assertEqual(n1, 2)
        self.assertEqual(n2, 0)

        d = quota_autopilot.evaluate_autopilot(provider="antigravity", now=now, use_cache=False)
        self.assertGreater(d.used_5h_wqu, 0.0)

    def test_evaluate_autopilot_auto_selects_highest_active_gear_and_output_guard(self):
        now = time.time()
        quota_autopilot.set_budget(budget_5h_wqu=10_000, budget_7d_wqu=100_000, provider="antigravity")
        quota_autopilot.record_turn("antigravity", "gemini-4-neon-xhigh", fresh_input=8_000, output_tokens=200, now=now)
        d = quota_autopilot.evaluate_autopilot(now=now, use_cache=False)
        self.assertEqual(d.provider, "antigravity")
        self.assertGreaterEqual(d.gear, 2)

        with patch("tokensafe.mcp._output_guard.fget", side_effect=lambda name, default=None: default):
            # Calling real _fold_text_for_guard with Gear >= 2 caps output well below 20k bytes
            _output_guard._wire_bytes = lambda s: len(s.encode("utf-8"))
            big = "\n".join([f"line {i}: " + ("x" * 120) for i in range(200)])
            with patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=d):
                folded = _output_guard._fold_text_for_guard(big, 24_000, "smart_read_file")
            self.assertLessEqual(len(folded.encode("utf-8")), 8000)

    def test_budget_warn_gear_tightening_and_cold_cache_guard(self):
        tr = MetricsTracker(db_path=self._db_path)
        sid = "conv-cold"
        now = time.time()
        old_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 600))
        tr.record_usage_turns(
            sid,
            "antigravity",
            [{"turn_index": 5, "ts": old_ts, "model": "gemini-helium-high", "fresh": 20000, "cache_read": 250000, "output": 400}],
        )
        # Idle > TTL triggers Cold-Cache Guard once
        w1 = budget_warn.cold_cache_warning(tr, sid, model="gemini-helium-high", agent="antigravity", now=now)
        self.assertIn("Cold-Cache Guard", w1.get("text", ""))
        self.assertEqual(w1.get("reason"), "idle_ttl")
        w_dup = budget_warn.cold_cache_warning(tr, sid, model="gemini-helium-high", agent="antigravity", now=now)
        self.assertEqual(w_dup, {})

        # Model switch on a fresh turn triggers immediately
        fresh_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 10))
        tr.record_usage_turns(
            sid,
            "antigravity",
            [{"turn_index": 6, "ts": fresh_ts, "model": "gemini-helium-high", "fresh": 5000, "cache_read": 180000, "output": 200}],
        )
        w2 = budget_warn.cold_cache_warning(tr, sid, model="gemini-4-neon-xhigh", agent="antigravity", now=now)
        self.assertEqual(w2.get("reason"), "model_switch")
        self.assertIn("model changed", w2.get("text", ""))

    def test_rule_block_major_current_allows_patch_drift(self):
        fake_rules = os.path.join(self._td.name, "global_rules.md")
        with open(fake_rules, "w", encoding="utf-8") as fh:
            fh.write("<!-- tokensafe:rules v6.0.0 -->\nTOKENSAFE GRAPH-FIRST PROTOCOL\n")
        with patch.object(rule_marker, "rule_files_for", return_value=[fake_rules]):
            self.assertFalse(rule_marker.rule_block_current("gemini", version="6.0.2"))
            self.assertTrue(rule_marker.rule_block_major_current("gemini", version="6.0.2"))
            self.assertFalse(rule_marker.rule_block_major_current("gemini", version="7.0.0"))

    def test_shared_workset_ranged_publish_and_lookup(self):
        repo = os.path.join(self._td.name, "repo")
        os.makedirs(repo, exist_ok=True)
        src = os.path.join(repo, "big.py")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write("\n".join([f"line_{i} = {i}" for i in range(1, 201)]))
        self.assertTrue(
            shared_workset.publish_fact(
                repo, src, session_id="agent-a", digest="def helper(): handles auth", start_line=10, end_line=120
            )
        )
        # Same session does not hit
        self.assertIsNone(shared_workset.lookup_sibling_fact(repo, src, session_id="agent-a", start_line=20, end_line=80))
        # Covering sibling range hits
        hit = shared_workset.lookup_sibling_fact(repo, src, session_id="agent-b", start_line=20, end_line=80)
        self.assertIsNotNone(hit)
        self.assertIn("handles auth", hit["text"])
        # Uncovered range misses
        self.assertIsNone(shared_workset.lookup_sibling_fact(repo, src, session_id="agent-b", start_line=100, end_line=180))

    def test_raw_slice_compaction_collapses_comments_and_blanks(self):
        lines = ["def run():"]
        for i in range(10):
            lines.append("    # comment line " + str(i))
        lines.extend(["", "", "", "    return 1"])
        for i in range(60):
            lines.append(f"x_{i} = {i}")
        text = "\n".join(lines)
        comp, changed = read_tools._compact_raw_slice(text, ".py", 1)
        self.assertTrue(changed)
        self.assertIn("10 comment lines omitted", comp)
        self.assertIn("def run():", comp)
        self.assertIn("return 1", comp)

    def test_protocol_enforcement_large_doc_and_gear_bounded_lines(self):
        doc_big = os.path.join(self._td.name, "big.md")
        doc_small = os.path.join(self._td.name, "small.md")
        with open(doc_big, "w", encoding="utf-8") as fh:
            fh.write("\n".join([f"Paragraph line {i} " + ("word " * 14) for i in range(300)]))
        with open(doc_small, "w", encoding="utf-8") as fh:
            fh.write("# Short README\nhello\n")
        self.assertIsNotNone(read_facts({"Path": doc_big}, cwd=self._td.name))
        self.assertIsNone(read_facts({"Path": doc_small}, cwd=self._td.name))

        fake_g2 = MagicMock(enabled=True, gear=2)
        with patch.dict(os.environ, {"TOKENSAFE_MAX_BOUNDED_READ_LINES": ""}, clear=False), \
             patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=fake_g2):
            self.assertEqual(_max_bounded_lines(), 100)

    def test_auto_wrap_noisy_commands_and_cd_prefix(self):
        with patch.object(CommandSanitizer, "_is_tokensafe_available", return_value=True):
            self.assertIn("tokensafe wrap", CommandSanitizer.auto_wrap_noisy_command("python3 scripts/test_parallel.py --workers 4") or "")
            self.assertIn("tokensafe wrap", CommandSanitizer.auto_wrap_noisy_command("bun run deploy") or "")
            self.assertIn("tokensafe wrap", CommandSanitizer.auto_wrap_noisy_command("docker buildx build --platform linux/amd64 .") or "")
            self.assertIn("tokensafe wrap", CommandSanitizer.auto_wrap_noisy_command("gh run watch 12345") or "")
            wrapped_cd = CommandSanitizer.auto_wrap_noisy_command("cd /tmp/site && bun run deploy")
            self.assertIsNotNone(wrapped_cd)
            self.assertTrue(wrapped_cd.startswith("cd /tmp/site && tokensafe wrap "))
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("bun run deploy | tee out.log"))
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("docker logs -f web"))

    def test_batch_editor_normalizes_aliases(self):
        edits = [
            {"path": "a.py", "replacements": [{"old": "x = 1", "new": ["x = 2"]}]},
            {"path": "b.py", "target": "y = 1", "replacement": ["y = 2"]},
        ]
        err = batch_editor._normalize_hunks(edits, self._td.name)
        self.assertIsNone(err)
        self.assertEqual(edits[0]["hunks"][0]["target"], "x = 1")
        self.assertEqual(edits[0]["hunks"][0]["replacement"], "x = 2")
        self.assertEqual(edits[1]["hunks"][0]["target"], "y = 1")
        self.assertEqual(edits[1]["hunks"][0]["replacement"], "y = 2")

    def test_subagent_gear_advisory(self):
        fake_g0 = MagicMock(enabled=True, gear=0, gear_name="Cruise")
        fake_g2 = MagicMock(enabled=True, gear=2, gear_name="Endurance")
        with patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=fake_g2):
            self.assertIsNone(session_budgets.subagent_gear_advisory("sess_main", context_tokens=200_000, llm_turns=50))
            adv = session_budgets.subagent_gear_advisory("sess_subagent_1", context_tokens=50_000, llm_turns=5)
            self.assertIsNotNone(adv)
            self.assertIn("Gear 2", adv)
        with patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=fake_g0):
            self.assertIsNone(session_budgets.subagent_gear_advisory("sess_subagent_1", context_tokens=150_000, llm_turns=40))


if __name__ == "__main__":
    unittest.main()
