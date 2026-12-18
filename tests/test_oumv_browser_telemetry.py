"""Browser telemetry in live OUMV verify results (stage 4.2)."""

import os
import sys
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.oumv_gateway import OUMVGateway  # noqa: E402


class TestBrowserTelemetryNormalization(unittest.TestCase):
    def test_bounds_lists_and_summarises(self):
        raw = {
            "errors": [f"e{i}" for i in range(25)],
            "networkErrors": [f"n{i}" for i in range(40)],
            "layoutShift": {"cls": 0.04},
            "aria": {"ok": True},
        }
        out = OUMVGateway._normalize_browser_telemetry(raw)
        self.assertEqual(len(out["errors"]), 10)
        self.assertEqual(len(out["networkErrors"]), 20)
        self.assertEqual(out["layoutShift"], {"cls": 0.04})
        self.assertEqual(out["aria"], {"ok": True})
        self.assertIn("console errors: 10", out["summary"])
        self.assertIn("network errors: 20", out["summary"])
        self.assertIn("layoutShift cls=0.04", out["summary"])
        self.assertIn("aria ok=True", out["summary"])

    def test_aria_violations_counted(self):
        out = OUMVGateway._normalize_browser_telemetry({"aria": {"violations": ["a", "b"]}})
        self.assertIn("aria violations: 2", out["summary"])

    def test_non_dict_returns_empty(self):
        self.assertEqual(OUMVGateway._normalize_browser_telemetry("nope"), {})
        self.assertEqual(OUMVGateway._normalize_browser_telemetry(None), {})


class TestVerifyAppliesTelemetry(unittest.TestCase):
    def test_live_verify_normalises_browser_telemetry(self):
        canned = {
            "status": "PASSED",
            "browserTelemetry": {
                "errors": [f"e{i}" for i in range(15)],
                "networkErrors": [],
                "layoutShift": {"score": 0.01},
                "aria": {"violations": ["x"]},
            },
        }
        with patch.object(OUMVGateway, "_resolve_client_url", return_value="http://127.0.0.1:9"), \
             patch.object(OUMVGateway, "_enforce_write_policy", return_value=None), \
             patch.object(OUMVGateway, "_rpc_call", return_value=dict(canned)):
            res = OUMVGateway.verify(target="cart", action="click", workspace_dir=PROJECT_ROOT)
        self.assertIsInstance(res, dict)
        telemetry = res.get("browserTelemetry")
        self.assertIsInstance(telemetry, dict)
        self.assertEqual(len(telemetry["errors"]), 10)
        self.assertIn("layoutShift score=0.01", telemetry["summary"])
        self.assertIn("aria violations: 1", telemetry["summary"])


if __name__ == "__main__":
    unittest.main()
