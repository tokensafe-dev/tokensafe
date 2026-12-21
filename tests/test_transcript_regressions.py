"""End-to-end regressions for the 2026-12-04 Antigravity transcripts (v5.8.0).

Those sessions ran in a folder of repositories that is not a repository itself,
with the MCP server cwd elsewhere. The cases below replay that layout through
the real stdio loop (`run_mcp_server` + the real dispatcher).
"""
import io
import json
import os
import shutil
import subprocess
import time
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp
from hooks.pre_tool_use import main as hook_main
from tests.test_i18n_catalog import BASE_TS
from tests.test_mcp_concurrency import _ServerCase, _call
from tokensafe.adapter_core import guard_write
from tokensafe.guard import TokenSafeGuard
from tokensafe.stash import stash_block


def _git(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)


class TranscriptRegressionsTest(_ServerCase):
    def setUp(self):
        super().setUp()
        if shutil.which("git") is None:
            self.skipTest("git not available")
        self.workspace = os.path.join(self.tmp, "workspace")  # not a repository
        self.site = os.path.join(self.workspace, "site")
        self.engine = os.path.join(self.workspace, "engine")
        for repo in (self.site, self.engine):
            os.makedirs(repo)
            _git(repo, "init", "-q")
            with open(os.path.join(repo, ".env"), "w") as handle:
                handle.write("K=V\n")
            with open(os.path.join(repo, ".gitignore"), "w") as handle:
                handle.write(".env\n")
        with open(os.path.join(self.site, "big.py"), "w") as handle:
            handle.write("\n".join(f"def handler_{i:03d}():  # {'x' * 60}" for i in range(600)) + "\n")
        patcher = patch.object(mcp, "_workspace_root", return_value=self.workspace)
        patcher.start()
        self.addCleanup(patcher.stop)
        mcp._FAILED_CALLS.clear()
        self.addCleanup(mcp._FAILED_CALLS.clear)

    def _ask(self, stdin, out, message):
        stdin.send(message)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            for reply in out.messages():
                if reply.get("id") == message["id"]:
                    return reply
            out.wait_count(len(out.writes) + 1, 1.0)
        self.fail(f"no answer to {message.get('method')} #{message['id']}")

    def test_ranged_read_and_expand_are_paged_over_the_wire(self):
        stdin, out, _thread = self.serve()
        reply = self._ask(stdin, out, _call(1, "smart_read_file", {
            "path": os.path.join(self.site, "big.py"), "start_line": 1, "end_line": 600,
        }))
        text = reply["result"]["content"][0]["text"]
        self.assertLessEqual(mcp._wire_bytes(text), mcp._RESPONSE_BUDGET_BYTES)
        self.assertGreater(len(text.splitlines()), 90)
        self.assertRegex(text, r"re-read with start_line=\d+, end_line=600")

        block = "".join(f"line {i:05d} " + "y" * 70 + "\n" for i in range(700))
        hash8, _marker = stash_block(block, source="test")
        reply = self._ask(stdin, out, _call(2, "expand_ref", {"hash": hash8}))
        text = reply["result"]["content"][0]["text"]
        self.assertLessEqual(mcp._wire_bytes(text), mcp._RESPONSE_BUDGET_BYTES)
        self.assertRegex(text, r"\(hash [0-9a-f]+\) — next page: run_helper\(action=\"expand\", hash=\"[0-9a-f]+\", offset=\d+\)\]$")

    def test_a_missed_target_is_finished_in_one_retry_and_a_repeat_is_flagged(self):
        path = os.path.join(self.site, "index.css")
        rules = [f".rule-{i} {{ color: red; }}" for i in range(49)]
        with open(path, "w") as handle:
            handle.write("\n".join(rules[:20] + [""] + rules[20:]) + "\n")
        stdin, out, _thread = self.serve()
        call = _call(1, "apply_edits", {
            "root": self.site, "verify": "off",
            "edits": [{"path": "index.css", "hunks": [{"target": "\n".join(rules), "replacement": ["REPL"]}]}],
        })
        first = self._ask(stdin, out, call)["result"]["content"][0]["text"]
        self.assertIn("whitespace_only", first)
        self.assertIn("without 'target', start_line=1, end_line=50", first)
        self.assertNotIn("Anti-Stuck", first)

        # The same call again: it cannot succeed, and the result now says so first.
        call["id"] = 2
        second = self._ask(stdin, out, call)["result"]["content"][0]["text"]
        self.assertTrue(second.startswith("[TokenSafe Anti-Stuck] This exact apply_edits call"), second[:120])

        # The exit the diagnosis named lands on the first try.
        reply = self._ask(stdin, out, _call(3, "apply_edits", {
            "root": self.site, "verify": "off",
            "edits": [{"path": "index.css", "hunks": [{"start_line": 1, "end_line": 50, "replacement": ["REPL"]}]}],
        }))
        self.assertNotIn("isError", reply["result"], reply)
        with open(path) as handle:
            self.assertEqual(handle.read(), "REPL\n")

    def test_dict_names_its_root_and_falls_back_to_the_live_repo(self):
        for locale in ("en", "ru"):
            os.makedirs(os.path.join(self.site, "messages", locale))
            with open(os.path.join(self.site, "messages", locale, "landing.ts"), "w") as handle:
                handle.write(BASE_TS)
        stdin, out, _thread = self.serve()
        named = self._ask(stdin, out, _call(
            1, "run_helper", {"action": "dict", "command": "lint --locale ru --json", "root": self.site}
        ))
        self.assertNotIn("isError", named["result"], named)
        with patch.object(mcp, "_recent_hook_workspace", return_value=self.site):
            implicit = self._ask(stdin, out, _call(
                2, "run_helper", {"action": "dict", "command": "lint --locale ru --json"}
            ))
        self.assertNotIn("isError", implicit["result"], implicit)

    def test_the_advertised_schemas_carry_the_new_shapes(self):
        stdin, out, _thread = self.serve()
        reply = self._ask(stdin, out, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {tool["name"]: tool for tool in reply["result"]["tools"]}
        hunk = tools["apply_edits"]["inputSchema"]["properties"]["edits"]["items"]["properties"]["hunks"]["items"]
        # A hunk may carry its replacement in replacement_file, so the schema
        # requires one of the two instead of 'replacement' alone.
        self.assertEqual(hunk["anyOf"], [{"required": ["replacement"]},
                                            {"required": ["replacement_file"]}])
        self.assertIn("replacement", hunk["properties"])
        self.assertIn("replacement_file", hunk["properties"])
        self.assertIn("match_whitespace", hunk["properties"])
        self.assertIn("root", tools["run_helper"]["inputSchema"]["properties"])
        # Scenario C omits alias keys (pattern/file_path) from default TOOLS; FULL_TOOLS keeps them.
        from tokensafe.mcp_server import FULL_TOOLS
        full_tools = {t["name"]: t for t in FULL_TOOLS}
        full_search_props = full_tools["scoped_search"]["inputSchema"]["properties"]
        self.assertIn("pattern", full_search_props)
        self.assertIn("file_path", full_search_props)
        full_batch_props = full_search_props["queries"]["items"]["properties"]
        self.assertIn("pattern", full_batch_props)

    def test_guards_follow_the_new_policy(self):
        # `cd site && git add -A` from a folder of repositories: the neighbour's
        # gitignored .env is none of this command's business.
        self.assertFalse(TokenSafeGuard.inspect_command("cd site && git add -A", cwd=self.workspace).blocked)
        self.assertTrue(TokenSafeGuard.inspect_command("git add .env", cwd=self.site).blocked)

        big = os.path.join(self.site, "big.py")
        with open(big, "w") as handle:
            handle.write("\n".join(f"def f{i}():\n    return {i}" for i in range(60)) + "\n")
        with open(big) as handle:
            content = handle.read() + "\n\ndef extra():\n    return 1\n"
        verdict = guard_write(big, content, agent="claude_code", session_id="tr")
        self.assertEqual(verdict["decision"], "allow")
        self.assertEqual(verdict["saved_tokens"], 0)
        from tokensafe.metrics import MetricsTracker
        self.assertGreater(MetricsTracker().get_summary()["output_overspend_tokens"], 0)

        # The Antigravity hook path: the same rewrite is not stopped any more.
        payload = {"toolCall": {"name": "write_file", "args": {"Path": big, "Content": content}},
                   "conversationId": "tr_hook"}
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            hook_main()
        self.assertEqual(json.loads(mock_out.getvalue())["decision"], "allow")


if __name__ == "__main__":
    unittest.main()
