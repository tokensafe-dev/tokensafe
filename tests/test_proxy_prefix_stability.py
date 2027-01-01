"""What the proxy may change in a request, and what must stay byte-stable between turns."""

import io
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tokensafe import proxy as proxy_mod
from tokensafe.cache_normalizer import PromptCacheNormalizer
from tokensafe.governor import ContextBudget, ContextGovernor
from tokensafe.proxy_pkg import governor as proxy_governor
from tokensafe.proxy_pkg import micro_offload, prompt_replay

ANTHROPIC = "https://api.anthropic.com/v1/messages"
OPENAI = "https://api.openai.com/v1/chat/completions"

LONG_PROMPT = (
    "Hello there, could you please kindly help me refactor the function calculate_total "
    "in src/billing.py? Basically I would like the rate to go from 2.5 to 2.75, pinned to "
    "redis==5.0.1, and please make sure that the value \"3.14, not 3\" stays quoted. Do not "
    "touch /etc/app/v1.2/config.yaml. Please kindly verify everything carefully when you "
    "are done, including logging, pooling and timeout retries. Thank you in advance!"
)


def _clear_state():
    with proxy_governor._CACHE_STATE_LOCK:
        for state in (
            proxy_governor._SESSION_CACHE_WARM,
            proxy_governor._COLD_CACHE_PENDING,
            proxy_governor._FROZEN_FROM,
            proxy_governor._SESSION_LAST_TS,
            proxy_governor._SESSION_TTL_1H,
        ):
            state.clear()
        getattr(proxy_governor, "_SESSION_EFFORT", {}).clear()


def _text(content):
    if isinstance(content, str):
        return content
    out = []
    for block in content or []:
        if isinstance(block, dict):
            inner = block.get("text") if "text" in block else block.get("content")
            out.append(_text(inner) if not isinstance(inner, str) else inner)
    return "\n".join(out)


class _ProxyCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_prefix_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.tmp,
            "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "metrics.db"),
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
            "TOKENSAFE_TESTS": "1",
            "TOKENSAFE_MICRO_OFFLOAD": "0",
        })
        env.start()
        self.addCleanup(env.stop)
        workspace = patch("tokensafe.paths.get_active_workspace", return_value="")
        self.workspace = workspace.start()
        self.addCleanup(workspace.stop)
        prompt_replay.reset_prompt_replay_cache()
        self.addCleanup(prompt_replay.reset_prompt_replay_cache)
        _clear_state()
        self.addCleanup(_clear_state)

    def send(self, messages, session="s1", upstream=ANTHROPIC, usage=None, path="/v1/chat/completions", **extra):
        usage = usage or {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 50}}
        captured = []

        class _Resp:
            status = 200

            def read(self):
                return json.dumps({"id": "r", "choices": [], "usage": usage}).encode("utf-8")

            def getheaders(self):
                return [("Content-Type", "application/json")]

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def _open(req, timeout=30.0):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _Resp()

        body = json.dumps({"model": "claude-sonnet-4-5", "messages": messages, **extra}).encode("utf-8")
        handler = proxy_mod.TokenSafeProxyHandler.__new__(proxy_mod.TokenSafeProxyHandler)
        handler.path = path
        handler.headers = {
            "Host": "127.0.0.1:8765", "Content-Length": str(len(body)),
            "Authorization": "Bearer test-key", "x-session-id": session,
        }
        handler.rfile = io.BytesIO(body)
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        with patch.dict(os.environ, {"TOKENSAFE_UPSTREAM_URL": upstream}), \
             patch("urllib.request.urlopen", side_effect=_open):
            handler.do_POST()
        self.assertEqual(len(captured), 1)
        return captured[0]


class UserPromptVerbatimTest(_ProxyCase):
    def test_user_prompt_reaches_the_model_unchanged(self):
        sent = self.send([{"role": "user", "content": LONG_PROMPT}])
        self.assertEqual(_text(sent["messages"][0]["content"]), LONG_PROMPT)

    def test_long_user_prompt_is_not_replaced_by_default(self):
        prompt = "\n\n".join(f"Step {i}: set limit_{i} to {i}.5 in src/mod_{i}.py" for i in range(200))
        with patch.dict(os.environ, {"TOKENSAFE_INGRESS_THRESHOLD": "1000"}):
            sent = self.send([{"role": "user", "content": prompt}])
        self.assertEqual(_text(sent["messages"][0]["content"]), prompt)

    def test_opt_in_staging_is_recoverable_and_carries_no_lossy_summary(self):
        prompt = "\n\n".join(f"Step {i}: set limit_{i} to {i}.5 in src/mod_{i}.py" for i in range(200))
        with patch.dict(os.environ, {"TOKENSAFE_INGRESS_THRESHOLD": "1000", "TOKENSAFE_PROXY_PROMPT_STAGING": "1"}):
            first = _text(self.send([{"role": "user", "content": prompt}])["messages"][0]["content"])
            again = _text(self.send([
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": LONG_PROMPT},
            ])["messages"][0]["content"])
        self.assertIn("[Ingress staged #", first)
        self.assertNotIn("TOCP", first)
        self.assertEqual(again, first)
        from tokensafe.stash import retrieve_block
        self.assertEqual(retrieve_block(first.split("#", 1)[1][:8]), prompt)

    def test_governor_does_not_fold_code_the_user_pasted(self):
        code = "def fn():\n" + "".join(f"    v_{i} = {i}\n" for i in range(40))
        msgs = [{"role": "user", "content": f"Fix line 7:\n```python\n{code}\n```"}]
        with patch.object(ContextBudget, "resolve_window", return_value=200):
            governed, _stats = ContextGovernor.govern_messages(msgs, append_only=True)
        self.assertEqual(governed, msgs)

    def test_history_cleanup_leaves_sentences_of_the_user_alone(self):
        for text in (
            "Look up Conversation ID: deadbeef-1234 in the log",
            "why does it print ⚡ **TokenSafe**: +5 saved at the end?",
            "the header says The current local time is: 10:00, fix the 2.5h offset",
        ):
            out, _meta = PromptCacheNormalizer.normalize_messages([
                {"role": "user", "content": text},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "go"},
            ], provider="openai")
            self.assertEqual(out[0]["content"], text)

    def test_micro_offload_declines_a_prompt_it_would_have_to_trim(self):
        msgs = [{"role": "user", "content": "keep 2.5 here " * 400}]
        verdict = micro_offload.classify_offload_eligibility({"model": "claude-sonnet-4"}, msgs, gear=3)
        self.assertFalse(verdict["eligible"])


class SessionCacheStateTest(_ProxyCase):
    COLD = {"prompt_tokens": 60_000, "prompt_tokens_details": {"cached_tokens": 0}}

    def _force_fold_seen(self, session):
        from tokensafe import burn_monitor
        seen = []
        real = burn_monitor.plan_epoch_rollover

        def _spy(messages, **kw):
            seen.append(kw.get("force_fold"))
            return real(messages, **kw)

        with patch("tokensafe.burn_monitor.plan_epoch_rollover", side_effect=_spy):
            self.send([{"role": "user", "content": "hi"}], session=session, upstream=OPENAI)
        return bool(seen[0])

    def test_cold_cache_in_one_session_does_not_fold_another(self):
        # The first miss only says the prefix was just written; a second one inside
        # the cache lifetime shows an upstream that does not cache.
        self.send([{"role": "user", "content": "hi"}], session="a", upstream=OPENAI, usage=self.COLD)
        self.assertFalse(self._force_fold_seen("a"))
        self.send([{"role": "user", "content": "hi"}], session="a", upstream=OPENAI, usage=self.COLD)
        self.assertFalse(self._force_fold_seen("b"))
        self.assertTrue(self._force_fold_seen("a"))

    def test_idle_time_is_measured_per_session(self):
        self.send([{"role": "user", "content": "hi"}], session="a", upstream=OPENAI)
        with proxy_governor._CACHE_STATE_LOCK:
            for key in proxy_governor._SESSION_LAST_TS:
                proxy_governor._SESSION_LAST_TS[key] -= 200_000
        self.assertFalse(self._force_fold_seen("b"))
        self.assertTrue(self._force_fold_seen("a"))

    def test_moving_cache_control_does_not_change_the_derived_session(self):
        def _sid(block):
            return proxy_mod._session_id_for_request(
                {}, {"messages": [{"role": "user", "content": [block]}]}, "fp", "m")
        plain = {"type": "text", "text": "fix the build"}
        self.assertEqual(_sid(plain), _sid({**plain, "cache_control": {"type": "ephemeral"}}))

    def test_long_client_ids_keep_their_session_part(self):
        def _sid(user_id):
            return proxy_mod._session_id_for_request({}, {"metadata": {"user_id": user_id}}, "fp", "m")
        account = "user_" + "a" * 64 + "_account__session_"
        self.assertNotEqual(_sid(account + "one"), _sid(account + "two"))
        self.assertEqual(_sid(account + "one"), _sid(account + "one"))
        self.assertLessEqual(len(_sid(account + "one")), 64)
        self.assertEqual(_sid("user-7"), "user-7")


class ThinkingBudgetStableTest(_ProxyCase):
    THINKING = {"thinking": {"type": "enabled", "budget_tokens": 16000}, "max_tokens": 32000,
                "output_config": {"effort": "high"}}
    USER = {"role": "user", "content": "where is login handled?"}
    CALL = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "grep", "arguments": "{}"}}]}

    def _turn(self, messages, session="s1"):
        sent = self.send(messages, session=session, **self.THINKING)
        return sent["thinking"]["budget_tokens"], (sent.get("output_config") or {}).get("effort")

    def test_budget_and_effort_hold_between_user_and_tool_turns(self):
        first = self._turn([self.USER])
        second = self._turn([self.USER, self.CALL, {"role": "tool", "tool_call_id": "c1", "content": "auth.py"}])
        self.assertLess(first[0], 16000)
        self.assertEqual(second, first)

    def test_an_error_lifts_the_clamp_for_the_rest_of_the_session(self):
        tool_error = {"role": "tool", "tool_call_id": "c1", "content": "Traceback: failed"}
        self._turn([self.USER])
        lifted = self._turn([self.USER, self.CALL, tool_error])
        self.assertEqual(lifted, (16000, "high"))
        after = self._turn([self.USER, self.CALL, tool_error, {"role": "assistant", "content": "ok"}, self.USER])
        self.assertEqual(after, lifted)
        self.assertLess(self._turn([self.USER], session="other")[0], 16000)
        with proxy_governor._CACHE_STATE_LOCK:
            for key in proxy_governor._SESSION_LAST_TS:
                proxy_governor._SESSION_LAST_TS[key] -= 200_000
        self.assertLess(self._turn([self.USER])[0], 16000)


class NotesKeepPrefixTest(_ProxyCase):
    SYS = {"role": "system", "content": "Base system."}
    ASK = {"role": "user", "content": "Why is SaveButton disabled?"}

    def _with_workspace(self, guard="", prebrief=None):
        self.workspace.return_value = self.tmp
        return (
            patch("tokensafe.proxy._workspace_banner", return_value=""),
            patch("tokensafe.proxy._workspace_brief_cached", return_value="[TokenSafe OUMV routing brief]\n- repo"),
            patch("tokensafe.proxy._workspace_guard_cached", return_value=guard),
            patch("tokensafe.oumv_intent.build_oumv_prebrief", return_value=prebrief),
        )

    def _send_ws(self, messages, guard="", prebrief=None, **kw):
        patches = self._with_workspace(guard, prebrief)
        for p in patches:
            p.start()
        try:
            return self.send(messages, **kw)
        finally:
            for p in patches:
                p.stop()

    def test_first_turn_prebrief_stays_in_the_same_message(self):
        note = "[TokenSafe OUMV Pre-Brief] intent=debug"
        first = self._send_ws([self.SYS, self.ASK], prebrief=note, upstream=OPENAI)
        second = self._send_ws(
            [self.SYS, self.ASK, {"role": "assistant", "content": "a"}, {"role": "user", "content": "go on"}],
            upstream=OPENAI)
        self.assertIn(note, first["messages"][1]["content"])
        self.assertTrue(first["messages"][1]["content"].startswith(self.ASK["content"]))
        self.assertEqual(second["messages"][:2], first["messages"])

    def test_new_dead_end_does_not_rewrite_the_system_prompt(self):
        guard = "[TokenSafe Anti-Stuck Guard: Prior Dead-Ends to Avoid]:\n- "
        first = self._send_ws([self.SYS, self.ASK], guard=guard + "one", upstream=OPENAI)
        second = self._send_ws(
            [self.SYS, self.ASK, {"role": "assistant", "content": "a"},
             {"role": "user", "content": "[TokenSafe OUMV routing brief] what is it?"}],
            guard=guard + "two", upstream=OPENAI)
        self.assertIn("one", first["messages"][0]["content"])
        self.assertEqual(second["messages"][0], first["messages"][0])

    def test_budget_warning_goes_to_the_tail_and_stays_there(self):
        history = [self.SYS, self.ASK]
        warn = {"decision": "warn", "kind": "session", "reason": "near", "limits": {}, "state": {}}
        allow = dict(warn, decision="allow")
        with patch("tokensafe.session_budgets.evaluate", return_value=warn):
            first = self.send(history)
        with patch("tokensafe.session_budgets.evaluate", return_value=allow):
            second = self.send(history + [{"role": "assistant", "content": "a"}, {"role": "user", "content": "go"}])
        self.assertNotIn("[TokenSafe Budget]", _text(first["system"]))
        self.assertEqual(_text(second["system"]), _text(first["system"]))
        self.assertIn("[TokenSafe Budget]", _text(first["messages"][-1]["content"]))
        self.assertEqual(_text(second["messages"][0]["content"]), _text(first["messages"][0]["content"]))

    def test_tool_result_note_is_resent_on_the_next_turn(self):
        def _call(cid):
            return {"role": "assistant", "content": None, "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": "Read", "arguments": '{"file_path": "a.py"}'}}]}
        history = [self.ASK, _call("c1"), {"role": "tool", "tool_call_id": "c1", "content": "x = 1"},
                   _call("c2"), {"role": "tool", "tool_call_id": "c2", "content": "x = 1"}]
        first = self.send(history, upstream=OPENAI)
        second = self.send(history + [{"role": "assistant", "content": "a"}, {"role": "user", "content": "go"}],
                           upstream=OPENAI)
        self.assertIn("Loop Breaker", first["messages"][-1]["content"])
        self.assertEqual(second["messages"][:len(history)], first["messages"])

    def test_anthropic_client_gets_the_same_history_back(self):
        def _plain(message):
            content = message["content"]
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
            return message["role"], [{k: v for k, v in b.items() if k != "cache_control"} for b in blocks]

        note = "[TokenSafe OUMV Pre-Brief] intent=debug"
        ask = {"role": "user", "content": [
            {"type": "text", "text": "<system-reminder>ctx</system-reminder>"},
            {"type": "text", "text": "Why is SaveButton disabled?", "cache_control": {"type": "ephemeral"}}]}
        later = {"role": "user", "content": [ask["content"][0], {"type": "text", "text": ask["content"][1]["text"]}]}
        read = {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a.py"}}]}
        reread = {"role": "assistant", "content": [dict(read["content"][0], id="t2")]}

        def _result(call_id):
            return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id, "content": "x = 1"}]}

        common = {"path": "/v1/messages", "system": "Base system.", "max_tokens": 1000,
                  "usage": {"input_tokens": 10, "cache_read_input_tokens": 50, "output_tokens": 1}}
        first = self._send_ws([ask], prebrief=note, **common)
        loop = [later, read, _result("t1"), reread, _result("t2")]
        second = self._send_ws(loop, **common)
        third = self._send_ws([*loop, {"role": "assistant", "content": "a"}, {"role": "user", "content": "go"}], **common)
        self.assertIn(note, json.dumps(first["messages"]))
        self.assertIn("Loop Breaker", json.dumps(second["messages"][-1]))
        self.assertEqual([_plain(m) for m in second["messages"][:1]], [_plain(m) for m in first["messages"]])
        self.assertEqual([_plain(m) for m in third["messages"][:5]], [_plain(m) for m in second["messages"]])


if __name__ == "__main__":
    unittest.main()
