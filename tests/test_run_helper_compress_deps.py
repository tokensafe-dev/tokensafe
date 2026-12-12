"""Wave F of the 2026-12-11 MCP audit: run_helper actions.

- `compress` documented `code`/`command` inputs but read only `prompt`, so a
  request to compact source returned the empty PASS_THROUGH payload — which
  reads like "nothing to save" rather than "wrong argument".
- `deps` documented `root`/`cwd` but never consulted them: a lockfile relative
  to the named project resolved against the session workspace or stayed
  relative. A missing `package_name` also failed without saying what to pass.
- `guard`'s description promised "shell/code safety" while it is a protocol and
  destructive-command check, not a sandbox.
"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp


class _Base(unittest.TestCase):
    def setUp(self):
        quota_ok = {"tier": "team", "max_tokens_monthly": 10_000_000, "is_quota_exceeded": False}
        patcher = patch.object(mcp.LicenseManager, "check_quota", return_value=quota_ok)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ws = tempfile.mkdtemp(prefix="ts_wavef_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)

    def call(self, **args):
        res = mcp.handle_tool_call("run_helper", args)
        text = "".join(
            part.get("text", "") for part in (res.get("content") or [])
            if isinstance(part, dict)
        )
        return bool(res.get("isError")), text


class CompressTest(_Base):
    def test_code_is_compacted(self):
        is_error, text = self._compress(code="def apply_discount(amount, percent):\n    return amount * 0.9\n")
        self.assertFalse(is_error, text)
        self.assertIn("compact_text", text)
        self.assertNotIn('"original_text": ""', text)

    def test_a_command_is_compacted(self):
        is_error, text = self._compress(command="grep -rn TAX_RATE src | head -20")
        self.assertFalse(is_error, text)
        self.assertIn("grep -rn TAX_RATE", text)

    def test_an_empty_request_names_the_arguments(self):
        is_error, text = self._compress()
        self.assertTrue(is_error, text)
        self.assertIn("compress needs text", text)
        self.assertIn("`prompt`", text)

    def _compress(self, **args):
        args["action"] = "compress"
        return self.call(**args)


class DepsTest(_Base):
    def setUp(self):
        super().setUp()
        self.proj = os.path.join(self.ws, "site")
        os.makedirs(os.path.join(self.proj, "node_modules", "left-pad"), exist_ok=True)
        lock = {
            "lockfileVersion": 3,
            "packages": {"": {"name": "site"},
                         "node_modules/left-pad": {"version": "1.3.0"}},
        }
        import json
        with open(os.path.join(self.proj, "package-lock.json"), "w", encoding="utf-8") as handle:
            json.dump(lock, handle)

    def test_root_selects_the_lockfile(self):
        is_error, text = self.call(action="deps", package_name="left-pad", root=self.proj)
        self.assertFalse(is_error, text)
        self.assertIn("1.3.0", text)

    def test_a_missing_package_name_is_actionable(self):
        is_error, text = self.call(action="deps", root=self.proj)
        self.assertTrue(is_error, text)
        self.assertIn("package_name", text)
        self.assertIn("deps", text)

    def test_an_unknown_package_reports_not_found(self):
        is_error, text = self.call(action="deps", package_name="no-such-pkg", root=self.proj)
        self.assertFalse(is_error, text)
        self.assertIn('"found": false', text)


class GuardDescriptionTest(unittest.TestCase):
    def test_the_tool_says_what_guard_actually_checks(self):
        tools = {tool["name"]: tool for tool in mcp.TOOLS}
        description = tools["run_helper"]["description"]
        self.assertIn("not a sandbox", description)
        self.assertIn("deps", description)
        self.assertIn("compress", description)


if __name__ == "__main__":
    unittest.main()
