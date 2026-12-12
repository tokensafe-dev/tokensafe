"""Edit-time OUMV nudge for repos outside the session root.

sess_ba3e8135 edited five repositories in 3,394 tool calls with zero `oumv`
calls, although the SessionStart brief already said "before editing another repo
call tokensafe:oumv(action='status', workspace_dir='<repo>')". A line read once
at session start is not enough: the nudge has to arrive with the edit. It rides
the apply_edits result, once per foreign root, and only when that root really
has an OUMV-supported stack.
"""
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp
from tokensafe.mcp_server import handle_tool_call

APP_SOURCE = "export const App = () => 1\n"


class ForeignRootNudgeTest(unittest.TestCase):
    def setUp(self):
        self._orig_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_db_path = os.environ.get("TOKENSAFE_DB_PATH")
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_foreign_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        data_dir = os.path.join(self.tmp, "_data")
        os.makedirs(data_dir, exist_ok=True)
        os.environ["TOKENSAFE_DATA_DIR"] = data_dir
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(data_dir, "metrics.db")
        self.addCleanup(self._restore_env)

        self.session_root = os.path.join(self.tmp, "engine")
        self.foreign = os.path.join(self.tmp, "app")
        self.plain = os.path.join(self.tmp, "plain")
        for root in (self.session_root, self.foreign, self.plain):
            os.makedirs(os.path.join(root, "src"), exist_ok=True)
            open(os.path.join(root, ".git"), "w").close()
        self._write(self.session_root, "app.py", "def a():\n    return 1\n")
        self._write(self.foreign, "src/App.jsx", APP_SOURCE)
        self._write(
            self.foreign,
            "package.json",
            json.dumps({
                "name": "foreign",
                "private": True,
                "dependencies": {"react": "^18.3.1", "react-dom": "^18.3.1"},
                "devDependencies": {"vite": "^5.4.0", "@vitejs/plugin-react": "^4.3.0"},
            }),
        )
        # A plain Python library has no OUMV adapter: no nudge is honest there.
        self._write(self.plain, "requirements.txt", "requests\n")
        self._write(self.plain, "src/main.py", "def p():\n    return 1\n")
        # The session root is the server's workspace; do not depend on the
        # process cwd or on whatever ContextVar a previous test left behind.
        patcher = patch.object(mcp, "_workspace_root", return_value=self.session_root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _restore_env(self):
        if self._orig_data_dir is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._orig_data_dir
        if self._orig_db_path is None:
            os.environ.pop("TOKENSAFE_DB_PATH", None)
        else:
            os.environ["TOKENSAFE_DB_PATH"] = self._orig_db_path

    @staticmethod
    def _write(root, rel, content):
        path = os.path.join(root, rel)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)

    def _edit(self, root, path, target, replacement):
        return handle_tool_call("apply_edits", {
            "cwd": root,
            # replacement as an array of lines: the string form is rejected from 5.15.
            "edits": [{"path": path, "hunks": [{"target": target, "replacement": [replacement]}]}],
        })

    def test_first_edit_in_a_supported_foreign_root_nudges_oumv(self):
        result = self._edit(self.foreign, "src/App.jsx", "export const App = () => 1", "export const App = () => 2")
        text = result["content"][0]["text"]
        self.assertNotIn("isError", result, text)
        self.assertIn("is outside this session's root", text)
        self.assertIn("action='brief'", text)
        self.assertIn("action='status' only when the root/stack is unknown", text)
        self.assertNotIn("tokensafe:", text)
        self.assertIn(os.path.realpath(self.foreign), text)
        with open(os.path.join(self.foreign, "src", "App.jsx"), encoding="utf-8") as handle:
            self.assertIn("=> 2", handle.read())

    def test_the_nudge_is_one_shot_per_root(self):
        self._edit(self.foreign, "src/App.jsx", "export const App = () => 1", "export const App = () => 2")
        second = self._edit(self.foreign, "src/App.jsx", "export const App = () => 2", "export const App = () => 3")
        self.assertNotIn("is outside this session's root", second["content"][0]["text"])

    def test_same_root_edit_is_silent(self):
        result = self._edit(self.session_root, "app.py", "def a():\n    return 1", "def a():\n    return 2")
        self.assertNotIn("is outside this session's root", result["content"][0]["text"])

    def test_unsupported_foreign_root_is_silent(self):
        result = self._edit(self.plain, "src/main.py", "def p():\n    return 1", "def p():\n    return 2")
        self.assertNotIn("is outside this session's root", result["content"][0]["text"])

    def test_batch_warnings_reach_the_agent(self):
        """execute_batch_edits already returns wide-hunk warnings; the handler
        used to drop them, so the agent never saw the cost of a rewrite-sized hunk."""
        stubbed = {
            "success": True,
            "applied_count": 1,
            "applied_files": [{"path": "app.py", "hunks": 1}],
            "failed_files": [],
            "warnings": [{"path": "app.py", "message": "replacement re-emits ~90% of a 60-line file"}],
        }
        with patch("tokensafe.batch_editor.execute_batch_edits", return_value=stubbed):
            result = handle_tool_call("apply_edits", {
                "cwd": self.session_root,
                "edits": [{"path": "app.py", "hunks": [{"target": "def a():", "replacement": "def b():"}]}],
            })
        text = result["content"][0]["text"]
        self.assertIn("replacement re-emits ~90% of a 60-line file", text)


if __name__ == "__main__":
    unittest.main()
