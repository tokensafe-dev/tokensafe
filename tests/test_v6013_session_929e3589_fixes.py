import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import budget_warn, protocol_enforcement as pe
from tokensafe.adapter_core import guard_write
from tokensafe.mistakes import MistakesLedger
from tokensafe.metrics import MetricsTracker
from tokensafe.win_paths import is_plugin_dir


class TestAntigravityScratchWorkspace(unittest.TestCase):
    def test_is_plugin_dir_allows_scratch_projects_only(self):
        self.assertFalse(is_plugin_dir("/Users/dev/.gemini/antigravity/scratch/toy-sim"))
        self.assertFalse(is_plugin_dir("/Users/dev/.gemini/antigravity/scratch/toy-sim/src"))
        self.assertFalse(is_plugin_dir(r"C:\Users\dev\.gemini\antigravity\scratch\toy-sim"))
        # Bare scratch root and all host-state/plugin subtrees remain protected.
        self.assertTrue(is_plugin_dir("/Users/dev/.gemini/antigravity"))
        self.assertTrue(is_plugin_dir("/Users/dev/.gemini/antigravity/scratch"))
        self.assertTrue(is_plugin_dir("/Users/dev/.gemini/antigravity/brain/11112222-3333-4444-5555-666677778888/scratch"))
        self.assertTrue(is_plugin_dir("/Users/dev/.gemini/antigravity/mcp/tokensafe"))
        self.assertTrue(is_plugin_dir("/Users/dev/.gemini/config/plugins/tokensafe"))
        self.assertTrue(is_plugin_dir("/Users/dev/.gemini/antigravity/scratch/toy-sim/.tokensafe/data"))

    def test_scoped_search_accepts_antigravity_scratch_project(self):
        from tokensafe.mcp import protocol
        with tempfile.TemporaryDirectory() as td:
            proj = os.path.join(td, ".gemini", "antigravity", "scratch", "demo-app")
            os.makedirs(proj, exist_ok=True)
            with open(os.path.join(proj, "app.py"), "w", encoding="utf-8") as fh:
                fh.write("MAGIC_TOKEN_VAL = 42\n")
            res = protocol.handle_tool_call("scoped_search", {"query": "MAGIC_TOKEN_VAL", "root": proj})
            self.assertFalse(res.get("isError"), res)
            self.assertIn("MAGIC_TOKEN_VAL", res["content"][0]["text"])


class TestPendingAdvisoriesAndHooks(unittest.TestCase):
    def test_queue_dedup_and_one_shot_drain(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": td}, clear=False):
                pe.queue_pending_advisory("s-adv", "Note A")
                pe.queue_pending_advisory("s-adv", "Note A")
                pe.queue_pending_advisory("s-adv", "Note B")
                first = pe.drain_pending_advisories("s-adv", max_items=3)
                second = pe.drain_pending_advisories("s-adv", max_items=3)
            self.assertEqual(first, ["Note A", "Note B"])
            self.assertEqual(second, [])

    def test_pre_invocation_drains_advisories_and_dedupes_antistuck_subset(self):
        import json
        from hooks import pre_invocation
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "metrics.db")
            tracker = MetricsTracker(db_path=db_path)
            sid = "s-pi-adv"
            guard_ab = (
                "[TokenSafe Anti-Stuck Guard: Prior Dead-Ends to Avoid]:\n"
                "• just now: error A\n"
                "• 2m ago: error B"
            )
            guard_a = (
                "[TokenSafe Anti-Stuck Guard: Prior Dead-Ends to Avoid]:\n"
                "• 26m ago: error A"
            )
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": td, "TOKENSAFE_QUOTA_AUTOPILOT": "0"}, clear=False):
                pe.queue_pending_advisory(sid, "Batch edits to main.ts into apply_edits.")
                with patch.object(pre_invocation, "MetricsTracker", return_value=tracker), \
                     patch.object(pre_invocation, "_proxy_is_active", return_value=True), \
                     patch.object(MistakesLedger, "get_guard_prompt", return_value=guard_ab):
                    out1 = pre_invocation._handle({
                        "conversationId": sid,
                        "cwd": td,
                        "invocationNum": 1,
                        "lastUserMessage": "next step",
                    })
                text1 = json.dumps(out1, ensure_ascii=False)
                self.assertIn("Batch edits to main.ts", text1)
                self.assertIn("error A", text1)

                # Now error B expired leaving only error A (subset) -> must NOT re-inject.
                with patch.object(pre_invocation, "MetricsTracker", return_value=tracker), \
                     patch.object(pre_invocation, "_proxy_is_active", return_value=True), \
                     patch.object(MistakesLedger, "get_guard_prompt", return_value=guard_a):
                    out2 = pre_invocation._handle({
                        "conversationId": sid,
                        "cwd": td,
                        "invocationNum": 1,
                        "lastUserMessage": "another step",
                    })
                text2 = json.dumps(out2, ensure_ascii=False)
                self.assertNotIn("error A", text2)
                self.assertNotIn("Batch edits to main.ts", text2)


class TestBudgetAntiStuckRecoveryAndImages(unittest.TestCase):
    def test_inline_script_ttl_is_15_minutes(self):
        self.assertEqual(MistakesLedger.INLINE_SCRIPT_TTL_MINUTES, 15.0)

    def test_budget_warning_suppressed_right_after_compaction_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            tr = MetricsTracker(db_path=os.path.join(td, "metrics.db"))
            sid = "s-post-compact"
            tr.record_event(sid, "COMPACTION_RECOVERY", 0, 0, details={"boundary_step": 10})
            from tokensafe.agent import context as kernel
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": td, "TOKENSAFE_QUOTA_AUTOPILOT": "0"}, clear=False), \
                 patch.object(kernel, "estimate_budget", return_value={
                     "measurement": "measured",
                     "budget_pct": 100.3,
                     "used_tokens": 45_150,
                     "effective_limit_tokens": 45_000,
                     "window_tokens": 1_000_000,
                     "used_pct": 4.5,
                     "threshold": "critical",
                     "recommendation": "",
                 }), \
                 patch.object(budget_warn, "_proxy_active", return_value=False):
                self.assertEqual(budget_warn.budget_warning(tr, sid, agent="antigravity"), {})

    def test_image_read_policy_detects_identical_pixel_reread(self):
        from hooks import pre_tool_use
        with tempfile.TemporaryDirectory() as td:
            img = os.path.join(td, "hero.png")
            with open(img, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n" + b"\x11" * 256)
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": td}, clear=False):
                _e1, dup1, rr1 = pre_tool_use._image_read_policy(img, "s-img2", return_reread=True)
                e2, dup2, rr2 = pre_tool_use._image_read_policy(img, "s-img2", return_reread=True)
                # Overwrite with new pixels (re-rendered preview).
                with open(img, "wb") as fh:
                    fh.write(b"\x89PNG\r\n\x1a\n" + b"\x22" * 256)
                e3, dup3, rr3 = pre_tool_use._image_read_policy(img, "s-img2", return_reread=True)
            self.assertIsNone(dup1)
            self.assertFalse(rr1)
            self.assertEqual(dup2, "hero.png")
            self.assertEqual(e2, 384)
            self.assertTrue(rr2)
            self.assertIsNone(dup3)
            self.assertEqual(e3, 512)
            self.assertTrue(rr3)

    def test_guard_write_exposes_overspend_metrics_in_measure_mode(self):
        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "big.py")
            lines = [f"line_{i} = {i}" for i in range(60)]
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            updated = list(lines)
            updated[10] = "line_10 = 999"
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": td, "TOKENSAFE_OUTPUT_GUARD": "measure"}, clear=False):
                verdict = guard_write(target, "\n".join(updated) + "\n", agent="antigravity", session_id="s-gw")
            self.assertEqual(verdict["decision"], "allow")
            self.assertEqual(verdict["saved_tokens"], 0)
            self.assertGreater(verdict["overspend_tokens"], 0)
            self.assertGreater(verdict["content_tokens"], 0)

    def test_compaction_recovery_skips_goal_duplicate_in_dropped_context(self):
        import json
        from tokensafe import compaction_recovery as cr
        with tempfile.TemporaryDirectory() as td:
            tp = os.path.join(td, "transcript.jsonl")
            first_req = "Upgrade passenger coaches to look much more realistic"
            active_goal = "Also fix flickering window frames on the rear coach"
            recs = [
                {"step_index": 0, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{first_req}\n</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "Checking coach geometry and materials."},
                {"step_index": 2, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{active_goal}\n</USER_REQUEST>"},
                {"step_index": 3, "type": "CHECKPOINT", "content": "compacted"},
            ]
            with open(tp, "w", encoding="utf-8") as fh:
                for r in recs:
                    fh.write(json.dumps(r) + "\n")
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": td}, clear=False):
                text = cr.build_digest(tp, agent="antigravity", max_chars=2400, budget="card")
            self.assertIsNotNone(text)
            self.assertIn(f"Goal: {active_goal}", text)
            if "Dropped context" in text:
                dropped = text.split("Dropped context", 1)[1]
                self.assertNotIn(active_goal, dropped)
                self.assertIn(first_req, dropped)


if __name__ == "__main__":
    unittest.main()
