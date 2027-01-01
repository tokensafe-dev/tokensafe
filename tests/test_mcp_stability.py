"""MCP server, OUMV and dev-supervisor defects found by probing."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp
from tokensafe import dev_supervisor, json_repair, oumv_home, retrofit
from tokensafe.inject import node
from tokensafe.mcp import _shared, protocol
from tokensafe.oumv_formatter import _diff_list
from tokensafe.oumv_gateway import OUMVGateway


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="ts_mcp_stab_"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.dir, name)

    def write(self, name, data):
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with open(self.path(name), "wb") as handle:
            handle.write(data)

    def read(self, name):
        with open(self.path(name), "rb") as handle:
            return handle.read()


class WireTest(TempDirCase):
    def serve(self, *lines):
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("".join(line + "\n" for line in lines))), patch("sys.stdout", out):
            mcp.run_mcp_server()
        return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]

    def test_bad_json_is_answered_and_the_server_goes_on(self):
        replies = self.serve("{not json", '{"jsonrpc":"2.0","id":7,"method":"ping"}')
        self.assertEqual(replies[0]["error"]["code"], -32700)
        self.assertEqual(replies[-1]["id"], 7)

    def test_a_batch_gets_an_answer_for_every_request(self):
        replies = self.serve('[{"jsonrpc":"2.0","id":1,"method":"ping"},{"jsonrpc":"2.0","id":2,"method":"ping"}]')
        flat = [r for reply in replies for r in (reply if isinstance(reply, list) else [reply])]
        self.assertEqual(sorted(r["id"] for r in flat), [1, 2])

    def test_an_edit_whose_arguments_were_cut_off_writes_nothing(self):
        self.write("a.txt", b"one\n")
        whole = json.dumps({"root": self.dir, "verify": "off",
                            "edits": [{"path": "new.txt", "create": "first line\nsecond line\n"}]})
        cut = whole[:whole.index("second")]
        replies = self.serve(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                         "params": {"name": "apply_edits", "arguments": cut}}))
        self.assertTrue(replies[0]["result"]["isError"])
        self.assertIn("nothing was written", replies[0]["result"]["content"][0]["text"])
        self.assertEqual(os.listdir(self.dir), ["a.txt"])

    def test_commas_inside_strings_survive_repair(self):
        args = json_repair.parse_tool_arguments('{"replacement": "f(a, ]) {,}", "x": [1,],}')
        self.assertEqual(args["replacement"], "f(a, ]) {,}")

    def test_only_an_open_string_or_nested_value_counts_as_cut(self):
        self.assertTrue(json_repair.is_cut_short('{"a": ["x'))
        self.assertTrue(json_repair.is_cut_short('{"a": ["x"'))
        self.assertFalse(json_repair.is_cut_short('{"a": ["x"]'))

    def test_a_timeout_after_the_write_says_the_edit_is_on_disk(self):
        call = protocol._ToolCall(1, "apply_edits", {})
        call.ctx.written_paths = ["a.py"]
        reply = protocol._timeout_error(call, 5.0)
        self.assertFalse(reply.get("isError"))
        self.assertIn("IS on disk (a.py)", reply["content"][0]["text"])


class PagingTest(unittest.TestCase):
    def test_lines_are_split_at_newlines_only(self):
        self.assertEqual(_shared._split_lines("a\x0cb\u2028c\x85d\r\ntwo\n"), ["a\x0cb\u2028c\x85d", "two"])

    def test_a_notice_in_front_of_a_full_page_does_not_fold_it(self):
        content = "".join(f"line {i} {'y' * 40}\n" for i in range(1, 400))
        for budget in (_shared._slice_budget_bytes(),):
            _prefetch, page, cut = _shared._page_range_slice("", "f.txt", 1, content)
            self.assertIsNotNone(cut)
            text = (f"// {'quota notice ' * 30}\n// [TOCP Raw Slice: lines 1-{cut - 1} of f.txt]\n"
                    + page + _shared._slice_continuation(cut, 399))
            self.assertGreater(len(text), budget)
            shaped = protocol._shape_result("smart_read_file", {"content": [{"type": "text", "text": text}]},
                                            {"path": "f.txt", "start_line": 1, "end_line": 399})
            self.assertIn(page, shaped["content"][0]["text"])


class OumvTest(TempDirCase):
    def mutate(self, name, symbol, replacement):
        return OUMVGateway.mutate(path=name, symbol=symbol, replacement=replacement, workspace_dir=self.dir,
                                  expected_version=OUMVGateway._hash_version(self.path(name)))

    def test_symbol_edit_after_a_form_feed_hits_the_symbol(self):
        self.write("a.py", "# x\x0cy\u2028z\n\ndef a():\n    return 1\n\n\ndef b():\n    return 2\n".encode())
        self.mutate("a.py", "a", "def a():\n    return 9\n")
        self.assertEqual(self.read("a.py").decode(),
                         "# x\x0cy\u2028z\n\ndef a():\n    return 9\n\n\ndef b():\n    return 2\n")

    def test_symbol_edit_keeps_crlf(self):
        self.write("a.py", b"def a():\r\n    return 1\r\n\r\n\r\ndef b():\r\n    return 2\r\n")
        self.mutate("a.py", "a", "def a():\n    return 9\n")
        self.assertEqual(self.read("a.py"), b"def a():\r\n    return 9\r\n\r\n\r\ndef b():\r\n    return 2\r\n")

    @unittest.skipIf(os.name == "nt", "symlinks")
    def test_a_symlink_stays_a_symlink(self):
        self.write("real.py", b"x = 1\n")
        os.symlink("real.py", self.path("link.py"))
        self.mutate("link.py", None, "x = 2\n")
        self.assertTrue(os.path.islink(self.path("link.py")))
        self.assertEqual(self.read("real.py"), b"x = 2\n")

    def test_diagnose_ends_when_its_packet_stays_too_big(self):
        errors = {"traces": [{"url": "/x" * 4000, "status": 500}]}
        calls = []

        def count(_text):
            calls.append(1)
            if len(calls) > 50:
                raise AssertionError("diagnose never stops trimming")
            return 10 ** 6

        with patch.object(OUMVGateway, "observe", return_value=errors), \
                patch.object(OUMVGateway, "understand", return_value={"a": 1}), \
                patch("tokensafe.tokenizer.count_tokens", count):
            OUMVGateway.diagnose(target="A", workspace_dir=self.dir)

    def test_the_advertised_diagnose_action_is_known(self):
        with patch.object(OUMVGateway, "diagnose", return_value={"errors": []}):
            reply = mcp._dispatch_tool_call("oumv", {"action": "diagnose", "target": "A", "workspace_dir": self.dir})
        self.assertNotIn("nknown tool", reply["content"][0]["text"])

    def test_a_list_change_ids_cannot_name_is_sent_whole(self):
        self.assertIsNone(_diff_list([{"id": "a"}, {"id": "b"}], [{"id": "b"}, {"id": "a"}]))
        self.assertIsNone(_diff_list([{"id": "a", "v": 1}, {"id": "a", "v": 2}], [{"id": "a", "v": 2}]))
        self.assertEqual(_diff_list([{"id": "a"}], [{"id": "a"}, {"id": "b"}])["added"], [{"id": "b"}])

    def test_an_empty_lock_file_blocks_for_seconds_not_a_minute(self):
        lock = self.path("x.lock")
        self.write("x.lock", b"")
        old = time.time() - 10
        os.utime(lock, (old, old))
        self.assertTrue(oumv_home._is_lock_stale(lock, 60.0))

    def test_an_unreadable_policy_is_not_replaced_by_defaults(self):
        policy = b'{"permissions": {"mutate": false,}}'
        self.write(".tokensafe/oumv.json", policy)
        retrofit.generate_config(self.dir, stack={"backend": {"provider": "node"}})
        self.assertEqual(self.read(".tokensafe/oumv.json"), policy)

    def test_inject_and_revert_keep_crlf(self):
        self.write("package.json", b'{"name": "x", "dependencies": {"express": "4"}}')
        source = b"const express = require('express');\r\nconst app = express();\r\napp.listen(3000);\r\n"
        self.write("server.js", source)
        apply = getattr(node, [n for n in dir(node) if n.startswith("apply_node")][0])
        with patch.object(node, "_install_node_package", return_value={"status": "installed", "command": "x"}):
            apply(self.dir)
        patched = self.read("server.js")
        self.assertNotEqual(patched, source)
        self.assertEqual(patched.count(b"\n"), patched.count(b"\r\n"))
        node.revert_node_patch(self.dir)
        self.assertEqual(self.read("server.js"), source)


@unittest.skipIf(os.name == "nt", "process groups")
class DevSupervisorTest(TempDirCase):
    def test_a_process_that_got_the_old_pid_is_not_killed(self):
        dev_supervisor.start(self.dir, argv_override=[sys.executable, "-c", "raise SystemExit(1)"], origin="auto")
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        state = dev_supervisor._discovery().get_dev_state(self.dir)
        state["procStart"] = "Thu Jan 1 00:00:00 1970"
        dev_supervisor._discovery().set_dev_state(self.dir, dict(state, pid=other.pid))
        self.assertFalse(dev_supervisor.status(self.dir)["running"])
        dev_supervisor.stop(self.dir)
        time.sleep(0.3)
        self.assertIsNone(other.poll())


if __name__ == "__main__":
    unittest.main()
