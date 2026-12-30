"""Regression tests for v6.0.6 fixes from session 1015ed9b audit."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import warnings
from unittest.mock import MagicMock, patch

from tokensafe import batch_editor, budget_warn, session_budgets
from tokensafe.mcp import read_tools
from tokensafe.metrics import MetricsTracker
from tokensafe.skeletonizer import Skeletonizer


class TestV606SessionAuditFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ts_v606_")
        self._data_dir = os.path.join(self._tmp.name, "data")
        os.makedirs(self._data_dir, exist_ok=True)
        self._db_path = os.path.join(self._data_dir, "metrics.db")
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self._data_dir,
                "TOKENSAFE_DB_PATH": self._db_path,
                "TOKENSAFE_TELEMETRY_DISABLED": "1",
            },
            clear=False,
        )
        self._env.start()
        session_budgets._SUBAGENT_STATE_CACHE.update({"path": "", "mtime_ns": -1, "data": {}})

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_pre_invocation_guard_without_prior_reminder_records_once(self) -> None:
        from hooks import pre_invocation

        tr = MetricsTracker(self._db_path)
        try:
            conv_id = "conv-v606-guard-once"
            tr.record_event(
                session_id=conv_id,
                event_type="GUARD_RAW_CODE_SEARCH",
                original_tokens=200,
                optimized_tokens=0,
                details={"cmd": "grep -rn foo ."},
            )
            payload = json.dumps({"conversationId": conv_id, "cwd": self._tmp.name, "invocationNum": 3})

            out1 = io.StringIO()
            with patch("sys.stdin", io.StringIO(payload)), \
                 patch("sys.stdout", out1), \
                 patch("tokensafe.budget_warn.budget_warning", return_value={}), \
                 patch("tokensafe.budget_warn.cold_cache_warning", return_value={}):
                pre_invocation.main()
            data1 = json.loads(out1.getvalue() or "{}")
            texts1 = [
                s["systemMessage"]["systemMessage"]
                for s in data1.get("injectSteps", [])
                if "systemMessage" in s
            ]
            self.assertTrue(any("Mandatory Directives" in t for t in texts1))

            rem = tr.get_last_event(conv_id, "PROTOCOL_REMINDER")
            self.assertIsNotNone(rem)
            det = json.loads(rem["details"]) if isinstance(rem["details"], str) else rem["details"]
            self.assertGreater(int(det.get("guard_id") or 0), 0)

            out2 = io.StringIO()
            with patch("sys.stdin", io.StringIO(payload)), \
                 patch("sys.stdout", out2), \
                 patch("tokensafe.budget_warn.budget_warning", return_value={}), \
                 patch("tokensafe.budget_warn.cold_cache_warning", return_value={}):
                pre_invocation.main()
            data2 = json.loads(out2.getvalue() or "{}")
            texts2 = [
                s["systemMessage"]["systemMessage"]
                for s in data2.get("injectSteps", [])
                if "systemMessage" in s
            ]
            self.assertFalse(any("Mandatory Directives" in t for t in texts2))
        finally:
            tr.close()

    def test_budget_warning_l1_gear3_floor_and_growth_throttle(self) -> None:
        tr = MetricsTracker(self._db_path)
        try:
            qa_g3 = type(
                "QA",
                (),
                {"enabled": True, "gear": 3, "gear_name": "Reserve Shield", "epoch_ceiling": 16_000},
            )()
            # Bare L1 turn-1 (26k) under Gear 3 must NOT warn when no L2 proxy is active.
            with patch("tokensafe.agent.context.estimate_budget", return_value={
                "measurement": "measured", "budget_pct": 2.6, "threshold": "ok",
                "used_tokens": 26_000, "effective_limit_tokens": 200_000, "window_tokens": 1_000_000,
            }), patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=qa_g3), \
               patch("tokensafe.budget_warn._proxy_active", return_value=False):
                self.assertEqual(
                    budget_warn.budget_warning(tr, "conv-l1-floor", agent="antigravity"),
                    {},
                )

            # With L2 proxy active, raw 16k Gear 3 ceiling still applies.
            with patch("tokensafe.agent.context.estimate_budget", return_value={
                "measurement": "measured", "budget_pct": 2.6, "threshold": "ok",
                "used_tokens": 26_000, "effective_limit_tokens": 200_000, "window_tokens": 1_000_000,
            }), patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=qa_g3), \
               patch("tokensafe.budget_warn._proxy_active", return_value=True):
                res_p = budget_warn.budget_warning(tr, "conv-l2-raw", agent="antigravity")
                self.assertTrue(res_p)

            # Same-turn growth below 60k is suppressed even when crossing a 50% bucket.
            sid = "conv-growth"
            tr.record_event(sid, "TURN_START", 0, 0, details={})
            with patch("tokensafe.agent.context.estimate_budget", return_value={
                "measurement": "measured", "budget_pct": 35.0, "threshold": "ok",
                "used_tokens": 70_000, "effective_limit_tokens": 200_000, "window_tokens": 1_000_000,
            }), patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=qa_g3), \
               patch("tokensafe.budget_warn._proxy_active", return_value=False):
                first = budget_warn.budget_warning(tr, sid, agent="antigravity")
                self.assertTrue(first)

            # 95k vs 70k = +25k (crosses 200% of 45k ceiling, but < 60k same-turn growth) -> suppressed.
            with patch("tokensafe.agent.context.estimate_budget", return_value={
                "measurement": "measured", "budget_pct": 47.5, "threshold": "ok",
                "used_tokens": 95_000, "effective_limit_tokens": 200_000, "window_tokens": 1_000_000,
            }), patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=qa_g3), \
               patch("tokensafe.budget_warn._proxy_active", return_value=False):
                self.assertEqual(budget_warn.budget_warning(tr, sid, agent="antigravity"), {})

            # 135k vs 70k = +65k (crosses bucket AND >= 60k growth) -> fires.
            with patch("tokensafe.agent.context.estimate_budget", return_value={
                "measurement": "measured", "budget_pct": 67.5, "threshold": "ok",
                "used_tokens": 135_000, "effective_limit_tokens": 200_000, "window_tokens": 1_000_000,
            }), patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=qa_g3), \
               patch("tokensafe.budget_warn._proxy_active", return_value=False):
                third = budget_warn.budget_warning(tr, sid, agent="antigravity")
                self.assertTrue(third)
        finally:
            tr.close()

    def test_antigravity_subagent_detection_post_tool_use_and_compact_session_start(self) -> None:
        from hooks import post_tool_use, session_start

        child_uuid = "11112222-3333-4444-5555-666677778888"
        parent_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self.assertEqual(session_budgets.classify_session(child_uuid), "main")
        # PostToolUse for invoke_subagent tags child UUID persistently (Antigravity toolCall shape).
        ptu_payload = json.dumps({
            "conversationId": parent_uuid,
            "cwd": self._tmp.name,
            "toolCall": {"name": "invoke_subagent", "args": {"Role": "Auditor", "Prompt": "audit"}},
            "toolResponse": {"output": f'Created subagent: {{"conversationId": "{child_uuid}"}}'},
        })
        with patch("sys.stdin", io.StringIO(ptu_payload)), \
             patch("sys.stdout", io.StringIO()):
            post_tool_use.main()
        self.assertEqual(session_budgets.classify_session(child_uuid), "subagent")

        # Transcript fallback distinguishes main vs subagent.
        sub_tr = os.path.join(self._tmp.name, "sub.jsonl")
        main_tr = os.path.join(self._tmp.name, "main.jsonl")
        with open(sub_tr, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": "init"}) + "\n")
            fh.write(json.dumps({"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "[Message] sender=parent brief"}) + "\n")
        with open(main_tr, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "hi"}) + "\n")
            fh.write(json.dumps({"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "[Message] sender=sys"}) + "\n")
        self.assertTrue(session_budgets.is_antigravity_subagent_transcript(sub_tr))
        self.assertFalse(session_budgets.is_antigravity_subagent_transcript(main_tr))

        # subagent_gear_advisory fires for tagged UUID subagent under Gear 3.
        qa_g3 = type("QA", (), {"enabled": True, "gear": 3, "gear_name": "Reserve Shield"})()
        with patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=qa_g3):
            adv = session_budgets.subagent_gear_advisory(child_uuid, context_tokens=30_000, llm_turns=5)
            self.assertIsNotNone(adv)
            assert adv is not None
            self.assertIn("Subagent Budget", adv)

        # SessionStart skips brief, capsule, and cumulative banners for subagents.
        ws = os.path.join(self._tmp.name, "ws")
        os.makedirs(ws, exist_ok=True)
        ss_payload = json.dumps({"conversationId": child_uuid, "workspacePaths": [ws]})
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(ss_payload)), \
             patch("sys.stdout", out), \
             patch("tokensafe.session_brief.build_workspace_brief", side_effect=AssertionError("should skip brief")), \
             patch("tokensafe.session_handoff.latest_capsule_banner", return_value="CAPSULE_BANNER"), \
             patch("tokensafe.adapter_core.format_cumulative_banner", return_value="CUM_BANNER"):
            session_start.main()
        data = json.loads(out.getvalue() or "{}")
        joined = "\n".join(
            s["systemMessage"]["systemMessage"]
            for s in data.get("injectSteps", [])
            if "systemMessage" in s
        )
        self.assertIn("[TokenSafe SessionStart", joined)
        self.assertNotIn("CAPSULE_BANNER", joined)
        self.assertNotIn("CUM_BANNER", joined)

    def test_batch_editor_allows_agent_scratch_replacement_file_and_blocks_env_and_outside(self) -> None:
        fake_home = os.path.join(self._tmp.name, "home")
        scratch_dir = os.path.join(fake_home, ".gemini", "antigravity", "brain", "11112222-3333-4444-5555-666677778888", "scratch")
        os.makedirs(scratch_dir, exist_ok=True)
        snip = os.path.join(scratch_dir, "snip.txt")
        with open(snip, "w", encoding="utf-8") as fh:
            fh.write("x = 42\n")
        env_snip = os.path.join(scratch_dir, ".env")
        with open(env_snip, "w", encoding="utf-8") as fh:
            fh.write("SECRET=1\n")
        outside = os.path.join(self._tmp.name, "outside.txt")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("x = 99\n")

        ws = os.path.join(self._tmp.name, "ws_be")
        os.makedirs(ws, exist_ok=True)
        target = os.path.join(ws, "a.py")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")

        with patch("os.path.expanduser", side_effect=lambda p: fake_home + p[1:] if p.startswith("~") else p):
            ok_res = batch_editor.execute_batch_edits(
                edits=[{"path": "a.py", "hunks": [{"start_line": 1, "end_line": 1, "replacement_file": snip}]}],
                cwd=ws,
                verify="off",
            )
            self.assertTrue(ok_res["success"], ok_res)
            with open(target, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "x = 42\n")

            env_res = batch_editor.execute_batch_edits(
                edits=[{"path": "a.py", "hunks": [{"start_line": 1, "end_line": 1, "replacement_file": env_snip}]}],
                cwd=ws,
                verify="off",
            )
            self.assertFalse(env_res["success"])

            out_res = batch_editor.execute_batch_edits(
                edits=[{"path": "a.py", "hunks": [{"start_line": 1, "end_line": 1, "replacement_file": outside}]}],
                cwd=ws,
                verify="off",
            )
            self.assertFalse(out_res["success"])
            self.assertIn("scratch/", out_res["error"])

    def test_compact_raw_slice_gear2_compacts_3_line_comments_on_30_lines(self) -> None:
        lines = [
            "def f():",
            "    # comment line one that is reasonably verbose",
            "    # comment line two that is reasonably verbose",
            "    # comment line three that is reasonably verbose",
            "    s = '''keep trailing   ",
            "    inside literal'''",
            "    val = 1   ",
        ]
        lines.extend(f"x_{i} = {i}" for i in range(25))
        self.assertGreaterEqual(len(lines), 30)
        self.assertLess(len(lines), 40)
        src = "\n".join(lines)

        _, chg_g1 = read_tools._compact_raw_slice(src, ".py", 1, gear=1)
        comp_g2, chg_g2 = read_tools._compact_raw_slice(src, ".py", 1, gear=2)
        self.assertFalse(chg_g1)
        self.assertTrue(chg_g2)
        self.assertIn("3 comment lines omitted", comp_g2)
        self.assertIn("keep trailing   ", comp_g2)
        self.assertIn("val = 1\n", comp_g2)

    def test_skeletonizer_silences_syntax_warning_on_backslash_literal(self) -> None:
        src = 'def f():\n    s = r"ok"\n    bad = "\\`"\n    return s + bad\n'
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", SyntaxWarning)
            out = Skeletonizer.skeletonize_code(src, ".py")
        self.assertIn("def f", out)
        self.assertEqual([w for w in caught if issubclass(w.category, SyntaxWarning)], [])


if __name__ == "__main__":
    unittest.main()
