"""Warnings and digests injected into prompts must be true and must not repeat."""
import datetime
import importlib
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import burn_monitor as bm
from tokensafe.budget_warn import budget_warning
from tokensafe.metrics import MetricsTracker


class SessionCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.tmp, "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "m.db"),
            "TOKENSAFE_TELEMETRY_DISABLED": "1"})
        env.start()
        self.addCleanup(env.stop)

    def transcript(self, *records):
        path = os.path.join(self.tmp, "t.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in records)
        return path


def usage(age_s, tokens=150_000, ttl="ephemeral_1h_input_tokens"):
    ts = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=age_s)
    return {"timestamp": ts.isoformat(), "message": {"role": "assistant", "model": "claude-x", "usage": {
        "input_tokens": 5, "cache_read_input_tokens": tokens, "output_tokens": 10, "cache_creation": {ttl: 900}}}}


class TestCacheExpiryClaim(SessionCase):
    def codes(self, *records):
        snap = bm._scan_claude_or_kimi_tail(self.transcript(*records), "claude_code")
        return {w["code"] for w in bm.evaluate_burn_warnings(snap)}

    def test_one_hour_cache_survives_a_ten_minute_pause(self):
        self.assertNotIn("cache_ttl_idle", self.codes(usage(600)))
        self.assertIn("cache_ttl_idle", self.codes(usage(4000)))

    def test_five_minute_cache(self):
        self.assertNotIn("cache_ttl_idle", self.codes(usage(200, ttl="ephemeral_5m_input_tokens")))
        self.assertIn("cache_ttl_idle", self.codes(usage(400, ttl="ephemeral_5m_input_tokens")))

    def test_an_old_gap_is_already_paid_for(self):
        self.assertNotIn("cache_ttl_idle", self.codes(usage(9000), usage(5)))


class TestBurnRepeats(SessionCase):
    def test_slow_growth_is_the_same_warning(self):
        now = [1000.0]
        size = [126_000]
        snap = lambda **_kw: {"last_input_tokens": size[0], "file_path": "t"}  # noqa: E731
        with patch.object(bm, "collect_live_burn_snapshot", side_effect=snap), \
                patch.object(bm.time, "time", side_effect=lambda: now[0]):
            self.assertIsNotNone(bm.get_burn_warnings(session_id="s"))
            now[0], size[0] = 1400.0, 131_500
            self.assertIsNone(bm.get_burn_warnings(session_id="s"))
            now[0], size[0] = 1800.0, 176_000
            self.assertIn("176,000", bm.get_burn_warnings(session_id="s"))


class TestBudgetWindow(SessionCase):
    def test_a_prompt_above_the_assumed_window_disproves_it(self):
        budget = {"measurement": "measured", "threshold": "critical", "budget_pct": 261.0, "used_pct": 183.0,
                  "used_tokens": 365_950, "effective_limit_tokens": 140_000, "window_tokens": 200_000}
        with patch("tokensafe.agent.context.estimate_budget", return_value=budget), \
                patch.dict(os.environ, {"TOKENSAFE_CONTEXT_CEILING": "", "TOKENSAFE_FOLD_BAND": ""}):
            text = budget_warning(MetricsTracker(), "s", model="claude-x")["text"]
        self.assertIn("365,950/200,000 tokens; window 1,000,000 (36.6%)", text)


class TestHistoryDigest(SessionCase):
    def test_digest_is_not_repeated_on_every_prompt(self):
        hook = importlib.import_module("hooks.claude_code_hook")
        path = self.transcript()
        seen = []
        for turn in range(3):
            with open(path, "a", encoding="utf-8") as fh:
                for _ in range(6):
                    fh.write(json.dumps({"content": "alpha beta gamma delta " * 400}) + "\n")
            out = hook.handle("UserPromptSubmit", {
                "session_id": "digest", "prompt": f"turn {turn}", "transcript_path": path, "cwd": self.tmp})
            seen.append("[TOCP State Ledger]" in json.dumps(out))
        self.assertEqual(seen, [True, False, False])


CARD = "[TokenSafe Post-Compaction Restore]"


class TestRestoreCard(SessionCase):
    """Replays the event order of a real session whose subagents compacted."""

    def setUp(self):
        super().setUp()
        self.hook = importlib.import_module("hooks.claude_code_hook")
        self.main = self.transcript(
            {"type": "user", "message": {"role": "user", "content": "Audit the billing module"}},
            {"type": "user", "message": {"role": "user", "content": "Tool loaded."}})
        os.makedirs(os.path.join(self.tmp, "t", "subagents"))
        with open(os.path.join(self.tmp, "t", "subagents", "agent-a1.jsonl"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "isSidechain": True, "message": {
                "role": "user", "content": "Check the hooks for errors"}}) + "\n")

    def send(self, event, **fields):
        out = self.hook.handle(event, {"session_id": "s", "transcript_path": self.main, "cwd": self.tmp, **fields})
        return (out.get("hookSpecificOutput") or {}).get("additionalContext", "")

    def boundary(self):
        with open(self.main, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "system", "subtype": "compact_boundary", "compactMetadata": {}}) + "\n")

    def test_a_compacting_subagent_keeps_its_card(self):
        self.send("PreCompact", trigger="auto", agent_id="a1")
        self.assertNotIn(CARD, self.send("UserPromptSubmit", prompt="next"))
        card = self.send("SessionStart", source="compact", agent_id="a1")
        self.assertIn(CARD, card)
        self.assertIn("Goal: Check the hooks for errors", card)

    def test_one_compaction_gives_one_card(self):
        self.send("PreCompact", trigger="auto")
        card = self.send("SessionStart", source="compact")
        self.assertIn("Goal: Audit the billing module", card)
        # The host writes the boundary record after SessionStart has run.
        self.boundary()
        self.assertNotIn(CARD, self.send("PostCompact", trigger="auto"))
        self.assertNotIn(CARD, self.send("UserPromptSubmit", prompt="next"))

    def test_a_smaller_prompt_is_not_a_compaction(self):
        from tokensafe.compaction_recovery import mark_pending
        mark_pending("s", self.main, agent="claude_code", reason="context_drop")
        self.assertNotIn(CARD, self.send("UserPromptSubmit", prompt="next"))

    def test_hosts_without_compaction_events_keep_the_fallback(self):
        self.boundary()
        out = self.hook.handle("UserPromptSubmit", {
            "session_id": "z", "transcript_path": self.main, "cwd": self.tmp, "prompt": "next"}, agent="zcode")
        self.assertIn(CARD, json.dumps(out))


class TestSubagentWindow(TestRestoreCard):
    """One parent and one subagent of the same session read the same file."""

    def setUp(self):
        super().setUp()
        self.file = os.path.join(self.tmp, "a.py")
        with open(self.file, "w", encoding="utf-8") as fh:
            fh.write("value = 1\n" * 100)

    def read(self, event="PreToolUse", **fields):
        out = self.hook.handle(event, {
            "session_id": "s", "transcript_path": self.main, "cwd": self.tmp, "tool_name": "Read",
            "tool_input": {"file_path": self.file}, "tool_response": "x", **fields})
        return (out.get("hookSpecificOutput") or {}).get("permissionDecision", "")

    def test_mcp_calls_are_bound_to_the_window_that_made_them(self):
        from tokensafe.host_session import resolve_conversation_details
        from tokensafe.transcript_recall import lookup_session
        bound = []
        for fields in ({}, {"agent_id": "a1"}):
            args = {"path": self.file}
            self.send("PreToolUse", tool_name="mcp__tokensafe__smart_read_file", tool_input=args, **fields)
            bound.append(resolve_conversation_details("smart_read_file", args, consume=True)[:2])
        self.assertEqual(bound, [("s", True), ("s:subagent:a1", True)])
        self.assertTrue(lookup_session("s:subagent:a1")["path"].endswith("subagents/agent-a1.jsonl"))

    def test_a_native_read_by_the_parent_is_not_a_repeat_for_the_subagent(self):
        self.assertNotEqual(self.read(), "deny")
        self.read("PostToolUse")
        self.assertEqual(self.read(), "deny")
        self.assertNotEqual(self.read(agent_id="a1"), "deny")
        self.read("PostToolUse", agent_id="a1")
        self.assertEqual(self.read(agent_id="a1"), "deny")

    def test_a_subagent_has_its_own_turn_boundary(self):
        self.send("SubagentStart", agent_id="a1")
        turn = MetricsTracker().get_turn_summary(conversation_id="s:subagent:a1", bound_exact=True)
        self.assertNotIn("unknown", str(turn.get("binding")))

    def test_the_same_call_from_three_subagents_is_not_a_loop(self):
        def status(**fields):
            return json.dumps(self.hook.handle("PreToolUse", {
                "session_id": "s", "cwd": self.tmp, "tool_name": "Bash", "tool_input": {"command": "git status"}, **fields}))
        for agent_id in ("a1", "a2", "a3", "a4"):
            self.assertNotIn("Loop Guard", status(agent_id=agent_id))
        status(), status()
        self.assertIn("Loop Guard", status())
        self.send("UserPromptSubmit", prompt="again")
        self.assertNotIn("Loop Guard", status())


class TestCursorHook(SessionCase):
    def test_events_without_cwd_use_the_workspace_root(self):
        from hooks import cursor_hook
        from tokensafe.transcript_recall import lookup_session
        path = self.transcript({"role": "user"})
        cursor_hook.handle("beforeSubmitPrompt", {
            "conversation_id": "c", "transcript_path": path, "workspace_roots": [self.tmp]})
        self.assertEqual(lookup_session("c")["cwd"], self.tmp)

    def test_an_edit_between_test_runs_is_not_a_loop(self):
        from hooks import cursor_hook
        run = lambda: cursor_hook.handle("beforeShellExecution", {  # noqa: E731
            "conversation_id": "c", "command": "ls", "cwd": self.tmp})["permission"]
        for _ in range(4):
            self.assertEqual(run(), "allow")
            cursor_hook.handle("afterFileEdit", {"conversation_id": "c", "workspace_roots": [self.tmp]})


class TestVerifyLedgerPaths(SessionCase):
    def test_a_dot_directory_keeps_its_name(self):
        from tokensafe import verify_ledger as ledger
        path = os.path.join(self.tmp, ".storybook", "main.ts")
        os.makedirs(os.path.dirname(path))
        for name in (path, "./.storybook/main.ts", ".storybook/main.ts"):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("one")
            ledger.record_verification(self.tmp, rel_path=name, passed=True, live=True)
            hit = ledger.lookup_cached_verdict(self.tmp, ".storybook/main.ts")
            self.assertTrue(hit and hit["passed"] and hit["content_sha256"], name)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("two")
            self.assertIsNone(ledger.lookup_cached_verdict(self.tmp, ".storybook/main.ts"), name)


class TestSecretRedaction(unittest.TestCase):
    def test_unclosed_headers_and_urls_cost_linear_time(self):
        import time
        from tokensafe.secret_redactor import SecretRedactor
        head = "-----BEGIN PRI" + "VATE KEY-----\n"
        for unit in (head, "postgres://", "postgres://a:"):
            started = time.time()
            SecretRedactor.redact_text(unit * (1_000_000 // len(unit)))
            self.assertLess(time.time() - started, 3, unit)

    def test_unclosed_blocks_cost_linear_time_elsewhere(self):
        import time
        from tokensafe.content_screen import screen
        from tokensafe.guard import TokenSafeGuard
        from tokensafe.injection_frame import split_synthetic_frames
        for run, unit in ((screen, "<!--"), (split_synthetic_frames, "<system-reminder>"),
                          (split_synthetic_frames, "<system-reminder "), (TokenSafeGuard.inspect_command, "echo ((")):
            started = time.time()
            run(unit * (200_000 // len(unit)))
            # A quadratic scan takes minutes here; coverage tracing alone takes seconds.
            self.assertLess(time.time() - started, 15, unit)

    def test_a_key_cut_off_before_its_end_line_is_redacted(self):
        from tokensafe.secret_redactor import SecretRedactor
        head, body = "-----BEGIN PRI" + "VATE KEY-----", "QUJD" * 16
        for text in (f"{head}\n{body}\n{body}\n", f"{head}\\n{body}\\n{body}", f"{head}\n{body}\n{head}\n{body}\n"):
            out, count, _ = SecretRedactor.redact_text(text)
            self.assertNotIn(body, out)
            self.assertGreater(count, 0)
            self.assertEqual(SecretRedactor.redact_text(out)[1], 0)
        self.assertEqual(SecretRedactor.redact_text(f"grep '{head}' file")[1], 0)

    def test_a_database_password_may_contain_a_scheme(self):
        from tokensafe.secret_redactor import SecretRedactor
        out = SecretRedactor.redact_text("postgres://u:p://q:/z@h:5432/db")[0]
        self.assertEqual(out, "postgres://u:[REDACTED_DB_PWD]@h:5432/db")

    def test_redis_url_without_a_user_and_openrouter_key(self):
        from tokensafe.secret_redactor import SecretRedactor
        out, count, _ = SecretRedactor.redact_text("redis://:" + "pw12345" + "@h:6379 " + "sk-or-v1-" + "0a1b" * 16)
        self.assertEqual((out, count), ("redis://:[REDACTED_DB_PWD]@h:6379 sk-or-v1-MOCK", 2))
        self.assertEqual(SecretRedactor.redact_text(out)[1], 0)
        plain = "redis://localhost:6379 redis://h:6379/0 sk-or-v1-short"
        self.assertEqual(SecretRedactor.redact_text(plain)[0], plain)


if __name__ == "__main__":
    unittest.main()
