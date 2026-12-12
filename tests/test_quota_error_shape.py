"""Wave I of the 2026-12-11 MCP audit: a paused tool must not look like data.

When the monthly limit is reached, `smart_bundle` and the API surface map
answered with `isError: false` and only a banner. An agent reads that as "the
tool returned nothing", so it retried the same call instead of understanding
the quota state. Tools that can still degrade (a capped search, a raw diff, a
first-250-lines read) keep answering normally.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp


class QuotaShapeTest(unittest.TestCase):
    def setUp(self):
        self.quota = {
            "tier": "guest", "monthly_saved": 99_999, "monthly_limit": 50_000,
            "is_quota_exceeded": True, "warning": "QUOTA ALERT",
        }
        patcher = patch.object(mcp.LicenseManager, "check_quota", return_value=self.quota)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(mcp.LicenseManager, "should_emit_quota_banner", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ws = tempfile.mkdtemp(prefix="ts_wavei_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)

    def call(self, name, **args):
        args.setdefault("root", self.ws)
        res = mcp.handle_tool_call(name, args)
        text = "".join(
            part.get("text", "") for part in (res.get("content") or [])
            if isinstance(part, dict)
        )
        return res, text

    def test_smart_bundle_is_an_error_with_a_code(self):
        res, text = self.call("smart_read_file", targets=[{"path": "a.py"}])
        self.assertTrue(res.get("isError"), text)
        self.assertEqual((res.get("structuredContent") or {}).get("error"), "quota_exceeded")
        self.assertIn("paused", text)

    def test_the_api_surface_is_an_error_with_a_code(self):
        res, text = self.call("repo_map", view="api")
        self.assertTrue(res.get("isError"), text)
        self.assertEqual((res.get("structuredContent") or {}).get("error"), "quota_exceeded")

    def test_a_capped_search_still_answers(self):
        with open(os.path.join(self.ws, "a.py"), "w", encoding="utf-8") as handle:
            handle.write("needle = 1\n")
        res, text = self.call("scoped_search", query="needle")
        self.assertFalse(res.get("isError"), text)
        self.assertIn("a.py", text)


if __name__ == "__main__":
    unittest.main()
