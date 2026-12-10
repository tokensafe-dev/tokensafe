"""The shared price table: prefixes, config override and the unpriced case."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import pricing


class TestPricing(unittest.TestCase):
    def setUp(self):
        self.data_dir = tempfile.mkdtemp(prefix="tokensafe_pricing_")
        self.env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data_dir})
        self.env.start()
        os.environ.pop("TOKENSAFE_AGENT_PRICES_JSON", None)

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def _write_config(self, payload):
        with open(os.path.join(self.data_dir, "pricing.json"), "w", encoding="utf-8") as fh:
            json.dump(payload, fh)

    def test_family_prefix_matches_versioned_model(self):
        rates = pricing.price_for("claude-sonnet-4-5-20250929")
        self.assertEqual(rates["input_miss"], 3.0)
        self.assertEqual(rates["input_hit"], 0.30)
        self.assertEqual(rates["input_write"], 3.75)
        self.assertEqual(rates["output"], 15.0)

    def test_longest_prefix_wins(self):
        # `claude-opus` is a longer key than `claude`, so an opus model must not
        # borrow the sonnet rates.
        self.assertEqual(pricing.price_for("claude-opus-4-1")["output"], 75.0)
        self.assertEqual(pricing.price_for("claude-haiku-4-5")["output"], 5.0)

    def test_unknown_model_is_unpriced_not_zero(self):
        cost = pricing.usd("acme-1", 1_000_000, 0, 0, 0)
        self.assertFalse(cost["priced"])
        self.assertEqual(cost["usd"], 0.0)

    def test_config_file_overrides_defaults(self):
        self._write_config({
            "snapshot": "2026-12-11",
            "models": {"acme-1": {"input_miss": 1.0, "input_hit": 0.1, "input_write": 1.2, "output": 2.0}},
        })
        cost = pricing.usd("acme-1", 1_000_000, 1_000_000, 0, 1_000_000)
        self.assertTrue(cost["priced"])
        self.assertAlmostEqual(cost["usd"], 1.0 + 0.1 + 1.2, places=6)
        self.assertEqual(pricing.snapshot(), "2026-12-11")

    def test_env_override_still_works_for_the_agent_loop(self):
        with patch.dict(os.environ, {"TOKENSAFE_AGENT_PRICES_JSON": json.dumps(
            {"deepseek-flash": {"input_miss": 9.0, "input_hit": 1.0, "output": 3.0}}
        )}):
            cost = pricing.usd("deepseek-flash", 1_000_000, 0, 0)
        self.assertAlmostEqual(cost["usd"], 9.0, places=6)

    def test_missing_write_rate_falls_back_to_miss(self):
        self._write_config({"models": {"acme-2": {"input_miss": 2.0, "input_hit": 0.2, "output": 4.0}}})
        rates = pricing.price_for("acme-2")
        self.assertEqual(rates["input_write"], 2.0)

    def test_agent_shim_keeps_positional_signature(self):
        from tokensafe.agent.pricing import usd as agent_usd

        cost = agent_usd("deepseek-chat", 1_000_000, 0, 0)
        self.assertAlmostEqual(cost["usd"], 0.27, places=6)
        self.assertTrue(cost["priced"])


if __name__ == "__main__":
    unittest.main()
