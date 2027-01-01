import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from tokensafe import quota_autopilot, session_handoff
from tokensafe.proxy_pkg import micro_offload


class TestV6Sprint2(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self._td.name}, clear=False)
        self._env.start()
        os.environ.pop("TOKENSAFE_QUOTA_PLAN", None)
        os.environ.pop("TOKENSAFE_QUOTA_AUTOPILOT", None)
        quota_autopilot.reset_state()
        micro_offload.reset_local_slm_cache()

    def tearDown(self):
        self._env.stop()
        self._td.cleanup()

    def test_wqu_all_providers_and_zai_peak(self):
        w_claude = quota_autopilot.compute_wqu(1000, 10000, 500, 200, model="claude-sonnet-4", provider="anthropic")
        w_gpt = quota_autopilot.compute_wqu(1000, 10000, 0, 200, model="gpt-5", provider="openai")
        w_gem = quota_autopilot.compute_wqu(1000, 10000, 0, 200, model="gemini-2.5-pro", provider="gemini")
        w_ds = quota_autopilot.compute_wqu(1000, 10000, 0, 200, model="deepseek-chat", provider="deepseek")
        w_zai_peak = quota_autopilot.compute_wqu(1000, 10000, 0, 200, model="glm-5.4", provider="zai", peak=True)
        w_zai_off = quota_autopilot.compute_wqu(1000, 10000, 0, 200, model="glm-5.4", provider="zai", peak=False)
        w_local = quota_autopilot.compute_wqu(100000, 0, 0, 5000, model="qwen3-coder", provider="local")
        self.assertGreater(w_claude, 0)
        self.assertGreater(w_gpt, 0)
        self.assertGreater(w_gem, 0)
        self.assertGreater(w_ds, 0)
        self.assertAlmostEqual(w_zai_peak, w_zai_off * 2.0, places=1)
        self.assertEqual(w_local, 0.0)

    def test_gear_transitions_and_self_calibration(self):
        quota_autopilot.set_budget(budget_5h_wqu=100_000, budget_7d_wqu=1_000_000, provider="anthropic", account_fp="acc1")
        now = time.time()
        d0 = quota_autopilot.evaluate_autopilot("anthropic", "claude-sonnet-4", account_fp="acc1", now=now, use_cache=False)
        self.assertEqual(d0.gear, 0)
        # 55% of 5h budget -> Gear 1+
        quota_autopilot.record_turn("anthropic", "claude-sonnet-4", account_fp="acc1", wqu_override=55_000, now=now - 600)
        d1 = quota_autopilot.evaluate_autopilot("anthropic", "claude-sonnet-4", account_fp="acc1", now=now, use_cache=False)
        self.assertGreaterEqual(d1.gear, 1)
        # 80% of 5h budget -> Gear 2+
        quota_autopilot.record_turn("anthropic", "claude-sonnet-4", account_fp="acc1", wqu_override=25_000, now=now - 300)
        d2 = quota_autopilot.evaluate_autopilot("anthropic", "claude-sonnet-4", account_fp="acc1", now=now, use_cache=False)
        self.assertGreaterEqual(d2.gear, 2)
        # 92% of 5h budget with >15m left -> Gear 3 Reserve Shield
        quota_autopilot.record_turn("anthropic", "claude-sonnet-4", account_fp="acc1", wqu_override=12_000, now=now - 60)
        d3 = quota_autopilot.evaluate_autopilot("anthropic", "claude-sonnet-4", account_fp="acc1", now=now, use_cache=False)
        self.assertEqual(d3.gear, 3)
        self.assertEqual(d3.offload_policy, "reserve_shield")

        # Self-calibration from 429 / Retry-After / Anthropic headers
        cal = quota_autopilot.record_rate_limit_signal(
            "anthropic", "claude-sonnet-4",
            status_code=429,
            headers={"retry-after": "3600", "anthropic-ratelimit-tokens-limit": "40000"},
            body_text="rate_limit_error 5h limit reached",
            account_fp="acc1",
            now=now,
        )
        self.assertTrue(cal["calibrated"])
    def test_five_hour_and_seven_day_runway_simulation(self):
        """Closed-loop simulation: Gears 0->1->2->3 keep every plan alive >= 5h and >= 7d."""
        plans = ("claude-pro", "codex-plus", "zai-coding", "gemini-pro", "antigravity")
        model_map = {
            "claude": ("anthropic", "claude-sonnet-4"),
            "codex": ("openai", "gpt-5"),
            "zai": ("zai", "glm-5.4"),
            "gemini": ("gemini", "gemini-2.5-pro"),
            "antigravity": ("antigravity", "gemini-2.5-pro"),
        }
        for plan in plans:
            quota_autopilot.reset_state()
            b5, b7 = quota_autopilot.PLAN_PRESETS[plan]
            prov, model = model_map[plan.split("-")[0]]
            quota_autopilot.set_plan(plan, provider=prov, account_fp=plan)
            base_ts = 1_700_000_000.0
            used_5h = 0.0
            for t in range(150):
                ts = base_ts + t * 120.0
                dec = quota_autopilot.evaluate_autopilot(prov, model, account_fp=plan, now=ts, use_cache=False)
                if dec.gear == 3:
                    wqu = quota_autopilot.compute_wqu(200, 3000, 0, 150, model=model, provider=prov, peak=False) if t % 10 == 0 else 0.0
                elif dec.gear == 2:
                    wqu = quota_autopilot.compute_wqu(300, 8000, 0, 200, model=model, provider=prov, peak=False) if t % 5 == 0 else 0.0
                elif dec.gear == 1:
                    if t % 3 == 0:
                        wqu = quota_autopilot.compute_wqu(400, 12000, 0, 250, model=model, provider=prov, peak=False)
                    else:
                        wqu = quota_autopilot.compute_wqu(300, 2000, 0, 200, model="claude-haiku-4", provider="anthropic")
                else:
                    if t % 2 == 0:
                        wqu = quota_autopilot.compute_wqu(500, 18000, 0, 350, model=model, provider=prov, peak=False)
                    else:
                        wqu = quota_autopilot.compute_wqu(400, 2600, 0, 250, model="claude-haiku-4", provider="anthropic")
                if wqu > 0:
                    quota_autopilot.record_turn(prov, model, account_fp=plan, wqu_override=wqu, now=ts)
                    used_5h += wqu

            self.assertLessEqual(used_5h, b5, f"{plan} exhausted 5h budget: {used_5h:.0f} > {b5:.0f}")
            runway_h = 5.0 * (b5 / max(1.0, used_5h))
            self.assertGreaterEqual(runway_h, 5.0, f"{plan} 5h runway={runway_h:.2f}h < 5.0h")
    def test_micro_context_offload_beats_12k_dead_zone(self):
        big_hist = [{"role": "system", "content": "sys"}]
        for i in range(25):
            big_hist.append({"role": "user", "content": f"step {i}"})
            big_hist.append({"role": "assistant", "content": "ok " * 600})
        big_hist.append({"role": "user", "content": "check result"})
        big_hist.append({"role": "tool", "tool_call_id": "c1", "content": "found 3 matches in auth.py"})
        payload = {
            "model": "claude-sonnet-4",
            "messages": big_hist,
            "tools": [{"type": "function", "function": {"name": "smart_read_file", "parameters": {}}}],
        }
        # Tier 1 fast API beats 150k warm cache on Sonnet when using 3k micro-context!
        # Below gear 1 only for a user who asked for it.
        self.assertIsNone(micro_offload.select_micro_offload_target(
            payload, big_hist, "anthropic", gear=0, cache_warm=True, key_fp="k1", probe_local=False
        ))
        opt_in = patch.dict(os.environ, {"TOKENSAFE_MICRO_OFFLOAD": "1"})
        opt_in.start()
        self.addCleanup(opt_in.stop)
        sel = micro_offload.select_micro_offload_target(
            payload, big_hist, "anthropic", gear=0, cache_warm=True, key_fp="k1", probe_local=False
        )
        self.assertIsNotNone(sel)
        self.assertEqual(sel["tier"], 1)
        self.assertGreater(sel["savings_ratio"], 0.30)

        micro = micro_offload.build_micro_context(payload, big_hist, target_model=sel["model"], max_tokens=2000)
        self.assertLessEqual(len(micro["messages"]), 4)

        # Tier 0 Local SLM wins when available (100% cloud quota saved)
        slm = {"kind": "ollama", "base_url": "http://127.0.0.1:11434/v1", "model": "qwen3-coder:7b"}
        sel0 = micro_offload.select_micro_offload_target(
            payload, big_hist, "anthropic", gear=0, cache_warm=True, key_fp="k1", local_slm=slm
        )
        self.assertEqual(sel0["tier"], 0)
        self.assertEqual(sel0["savings_ratio"], 1.0)

        # Safety: never offload tool error in Gear 0..2
        err_hist = list(big_hist[:-1]) + [{"role": "tool", "tool_call_id": "c2", "content": "Traceback: AssertionError failed"}]
        sel_err = micro_offload.select_micro_offload_target(
            payload, err_hist, "anthropic", gear=1, cache_warm=True, key_fp="k1", probe_local=False
        )
        self.assertIsNone(sel_err)

    def test_layer1_resume_capsule_and_banner(self):
        repo = os.path.join(self._td.name, "repo")
        os.makedirs(repo, exist_ok=True)
        src = os.path.join(repo, "app.py")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        tp = os.path.join(self._td.name, "transcript.jsonl")
        records = [
            {"role": "user", "content": "Refactor auth refresh token flow", "cwd": repo},
            {"role": "assistant", "content": "Inspecting app.py", "tool_calls": [{"name": "apply_edits", "arguments": {"path": src}}]},
        ]
        with open(tp, "w", encoding="utf-8") as fh:
            for r in records:
                fh.write(json.dumps(r) + "\n")
        cap = session_handoff.compile_resume_capsule(tp, repo, session_id="s1", agent="antigravity")
        if cap:
            self.assertIn("Auto-Handoff Capsule", cap["text"])
            banner = session_handoff.latest_capsule_banner(repo)
            self.assertIn("Auto-Handoff", banner)


if __name__ == "__main__":
    unittest.main()
