"""scoped_search regex alias and the explicit verify-off advisory."""

import os
import shutil
import tempfile
import unittest

from tokensafe.mcp_server import FULL_TOOLS, TOOLS, handle_tool_call

SOURCE = "alpha = 1\nbeta = 2\ngamma = 3\n"


class _TempRepoTest(unittest.TestCase):
    def setUp(self):
        self._orig_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_db_path = os.environ.get("TOKENSAFE_DB_PATH")
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_followup_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        data_dir = os.path.join(self.tmp, "_data")
        os.makedirs(data_dir, exist_ok=True)
        os.environ["TOKENSAFE_DATA_DIR"] = data_dir
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(data_dir, "metrics.db")
        for name in ("a.py", "b.py"):
            with open(os.path.join(self.tmp, name), "w", encoding="utf-8") as handle:
                handle.write(SOURCE)

    def tearDown(self):
        if self._orig_data_dir is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._orig_data_dir
        if self._orig_db_path is None:
            os.environ.pop("TOKENSAFE_DB_PATH", None)
        else:
            os.environ["TOKENSAFE_DB_PATH"] = self._orig_db_path


class ScopedSearchRegexAliasTest(_TempRepoTest):
    def test_both_profiles_declare_the_regex_alias(self):
        # Scenario C keeps canonical `mode='regex'` in default TOOLS and alias `regex` in FULL_TOOLS.
        default_schema = next(t for t in TOOLS if t["name"] == "scoped_search")["inputSchema"]
        self.assertIn("regex", default_schema["properties"]["mode"]["enum"])
        full_schema = next(t for t in FULL_TOOLS if t["name"] == "scoped_search")["inputSchema"]
        self.assertIn("regex", full_schema["properties"])
        self.assertIn("pattern", full_schema["properties"])
        self.assertIn("file_path", full_schema["properties"])

    def test_regex_key_is_a_regex_query(self):
        res = handle_tool_call("scoped_search", {
            "regex": "alpha|beta",
            "path": self.tmp,
            "scope": "code",
            "max_results": 10,
        })
        text = res["content"][0]["text"]
        self.assertNotIn("isError", res)
        self.assertIn("alpha", text)
        self.assertIn("beta", text)

    def test_batch_item_accepts_the_regex_key(self):
        res = handle_tool_call("scoped_search", {
            "root": self.tmp,
            "queries": [{"regex": "alpha|beta", "path": "."}],
        })
        text = res["content"][0]["text"]
        self.assertNotIn("isError", res)
        self.assertIn("alpha", text)


class VerifyOffAdvisoryTest(_TempRepoTest):
    def _write_override(self):
        os.makedirs(os.path.join(self.tmp, ".tokensafe"), exist_ok=True)
        with open(os.path.join(self.tmp, ".tokensafe", "verify.json"), "w", encoding="utf-8") as handle:
            handle.write('{"command": ["true"]}')

    def _edit(self, name, old, new):
        return {
            "path": name,
            # replacement as an array of lines: the string form is rejected from 5.15.
            "hunks": [{"target": old, "replacement": [new]}],
        }

    def test_multi_file_explicit_off_names_the_project_command(self):
        self._write_override()
        res = handle_tool_call("apply_edits", {
            "root": self.tmp,
            "verify": "off",
            "edits": [
                self._edit("a.py", "alpha = 1", "alpha = 10"),
                self._edit("b.py", "beta = 2", "beta = 20"),
            ],
        })
        text = res["content"][0]["text"]
        self.assertIn("verification skipped (verify='off')", text)
        self.assertIn("project test command: true [override]", text)

    def test_single_hunk_off_names_the_skipped_verification(self):
        res = handle_tool_call("apply_edits", {
            "root": self.tmp,
            "verify": "off",
            "edits": [self._edit("a.py", "alpha = 1", "alpha = 10")],
        })
        self.assertIn("verification skipped (verify='off')", res["content"][0]["text"])

    def test_multi_file_off_without_a_command_says_so(self):
        res = handle_tool_call("apply_edits", {
            "root": self.tmp,
            "verify": "off",
            "edits": [
                self._edit("a.py", "alpha = 1", "alpha = 10"),
                self._edit("b.py", "beta = 2", "beta = 20"),
            ],
        })
        self.assertIn("no project test command declared", res["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
