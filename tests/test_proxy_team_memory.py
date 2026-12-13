"""Team Memory reaches a proxied session: the anti-stuck guard is injected.

The guard was the one artifact the SessionStart hooks and MCP `initialize` had
and the proxy did not, so one repository taught an agent two different sets of
lessons depending on how it reached us. Local dead-ends are this machine's own
data and always go in; the team half needs the proxy's switch on top of the
licence and the owner's policy that `TeamCache` already enforces.

Read-only by design: a proxy sees a request stream, not a verdict, so it
consumes mistakes and never records one.
"""

import io
import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import proxy as proxy_mod
from tokensafe.mistakes import MistakesLedger

GUARD_HEADER = "[TokenSafe Anti-Stuck Guard: Prior Dead-Ends to Avoid]:"


def _write_ledger(root, entries):
    os.makedirs(os.path.join(root, ".tokensafe"), exist_ok=True)
    path = os.path.join(root, ".tokensafe", "mistakes.jsonl")
    with open(path, "w", encoding="utf-8") as f:
        for entry in entries:
            f.write(json.dumps(entry) + "\n")
    return path


class TestGuardBudget(unittest.TestCase):
    def test_a_header_alone_is_not_a_guard(self):
        self.assertEqual(proxy_mod._cap_guard(GUARD_HEADER), "")

    def test_trailing_bullets_are_dropped_to_fit_the_budget(self):
        text = "\n".join([GUARD_HEADER] + [f"• bullet {i} " + "word " * 40 for i in range(10)])
        capped = proxy_mod._cap_guard(text, max_tokens=120)
        self.assertTrue(capped.startswith("[TokenSafe Anti-Stuck Guard"))
        self.assertLess(len(capped.splitlines()), 11)
        self.assertGreater(len(capped.splitlines()), 1)

    def test_an_empty_guard_stays_empty(self):
        self.assertEqual(proxy_mod._cap_guard(""), "")


class TestTeamMemoryGate(unittest.TestCase):
    def test_a_suite_run_does_not_ask_the_team(self):
        with patch.dict(os.environ, {"TOKENSAFE_TESTS": "1"}, clear=False):
            os.environ.pop("TOKENSAFE_PROXY_TEAM_MEMORY", None)
            self.assertFalse(proxy_mod._proxy_team_memory_allowed())

    def test_the_proxy_switch_turns_the_team_half_off(self):
        with patch.dict(os.environ, {"TOKENSAFE_PROXY_TEAM_MEMORY": "0"}, clear=False):
            self.assertFalse(proxy_mod._proxy_team_memory_allowed())

    def test_the_gate_answers_a_bool_without_a_licence(self):
        # No licence, a broken policy file or a dead cloud all mean "no team
        # half"; none of them may raise on the request thread.
        with patch.dict(os.environ, {"TOKENSAFE_PROXY_TEAM_MEMORY": "1", "TOKENSAFE_TESTS": "0"}, clear=False):
            self.assertIsInstance(proxy_mod._proxy_team_memory_allowed(), bool)


class TestGuardInjection(unittest.TestCase):
    def setUp(self):
        proxy_mod._GUARD_CACHE.clear()

    def tearDown(self):
        proxy_mod._GUARD_CACHE.clear()

    def test_local_dead_ends_reach_the_guard(self):
        with tempfile.TemporaryDirectory() as root:
            _write_ledger(root, [{
                "summary": "python3 - <<PY heredoc hung the waiter",
                # A current timestamp, not epoch+1: the guard drops dead-ends
                # older than its TTL, so a 1970 entry is correctly not injected.
                "timestamp": time.time(),
                "active": True,
            }])
            text = proxy_mod._workspace_guard_cached(root)
        self.assertIn("[TokenSafe Anti-Stuck Guard", text)
        self.assertIn("heredoc hung the waiter", text)

    def test_a_workspace_without_dead_ends_adds_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(proxy_mod._workspace_guard_cached(root), "")

    def test_a_dead_end_older_than_the_ttl_adds_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            _write_ledger(root, [{
                "summary": "an ancient dead end",
                "timestamp": time.time() - 100 * 3600,
                "active": True,
            }])
            self.assertEqual(proxy_mod._workspace_guard_cached(root), "")

    def test_the_guard_is_memoized_per_workspace(self):
        with tempfile.TemporaryDirectory() as root:
            _write_ledger(root, [{"summary": "one dead end", "timestamp": time.time(), "active": True}])
            first = proxy_mod._workspace_guard_cached(root)
            with patch.object(MistakesLedger, "get_guard_prompt",
                              side_effect=AssertionError("rebuilt on the request thread")):
                second = proxy_mod._workspace_guard_cached(root)
        self.assertEqual(first, second)

    def test_a_failing_ledger_never_breaks_a_request(self):
        with patch.object(MistakesLedger, "get_guard_prompt", side_effect=RuntimeError("boom")):
            self.assertEqual(proxy_mod._workspace_guard_cached("/workspace/that/does/not/exist"), "")

    def test_the_team_half_is_requested_only_when_allowed(self):
        seen = []

        def fake(project_root=None, max_items=3, include_team=True):
            seen.append(include_team)
            return GUARD_HEADER + "\n• team: whatever"

        with patch.object(MistakesLedger, "get_guard_prompt", side_effect=fake):
            with patch.object(proxy_mod, "_proxy_team_memory_allowed", return_value=False):
                proxy_mod._GUARD_CACHE.clear()
                proxy_mod._workspace_guard_cached("/workspace/off")
            with patch.object(proxy_mod, "_proxy_team_memory_allowed", return_value=True):
                proxy_mod._GUARD_CACHE.clear()
                proxy_mod._workspace_guard_cached("/workspace/on")
        self.assertEqual(seen, [False, True])


class TestMarkerDedupe(unittest.TestCase):
    """The hooks already inject the same text on hook-capable hosts."""

    def test_a_guard_already_in_the_system_prompt_is_not_added_again(self):
        guard = GUARD_HEADER + "\n• team: one more"
        blocks = proxy_mod._system_context_blocks(guard + "\n", "", "", guard)
        self.assertEqual(blocks, [])

    def test_the_guard_is_added_when_nothing_injected_it(self):
        guard = GUARD_HEADER + "\n• local: one dead end"
        blocks = proxy_mod._system_context_blocks("you are an agent", "", "", guard)
        self.assertEqual(blocks, [guard])

    def test_every_block_keeps_its_own_marker(self):
        banner = "[TokenSafe Architecture ]\ngraph"
        brief = "[TokenSafe OUMV routing brief]\nscope"
        guard = GUARD_HEADER + "\n• local: one dead end"
        # Only the banner is present, so the other two still go in, in order.
        blocks = proxy_mod._system_context_blocks(banner, banner, brief, guard)
        self.assertEqual(blocks, [brief, guard])

    def test_an_empty_request_gets_no_block(self):
        self.assertEqual(proxy_mod._system_context_blocks("", "", "", ""), [])


class TestStatusSurface(unittest.TestCase):
    """`/api/status` has to name the gate that closed, not just fail silently."""

    def test_status_names_the_team_memory_gates(self):
        handler = object.__new__(proxy_mod.TokenSafeProxyHandler)
        handler.server = Mock()
        handler.server.server_address = ("127.0.0.1", 8765)
        handler.send_response = lambda code: None
        handler.send_header = lambda k, v: None
        handler.end_headers = lambda: None
        handler.wfile = io.BytesIO()
        with patch.object(proxy_mod, "_proxy_team_memory_allowed", return_value=False):
            handler._send_status_json()
        payload = json.loads(handler.wfile.getvalue().decode("utf-8"))
        memory = payload["team_cache"]["team_memory"]
        self.assertFalse(memory["enabled"])
        self.assertIn("kill_switch", memory)
        self.assertIn("TEAM_MISTAKE", payload["team_cache"]["shares"][1])


if __name__ == "__main__":
    unittest.main()
