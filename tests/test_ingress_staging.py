"""Lossless ingress staging: sections, handles, retrieval, stats."""

import os
import tempfile
import unittest
from unittest import mock

from tokensafe import ingress_staging


PROMPT = """# Task

Refactor the billing pipeline.

## Context

The database error appears when orders are read. logs follow.

```
Traceback: database error
  at orders.py:42
```

## Requirements

- keep the API stable
- add a regression test
- do not touch the migration
"""


class TestIngressStaging(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = os.path.join(self.tmp.name, "data")
        os.environ["TOKENSAFE_DATA_DIR"] = self.data_dir
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.data_dir, "metrics.db")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        threshold_patch = mock.patch("tokensafe.ingress_staging.threshold", return_value=50)
        threshold_patch.start()
        self.addCleanup(threshold_patch.stop)

    def test_split_sections_keeps_headings_and_code_blocks(self):
        sections = ingress_staging.split_sections(PROMPT)
        titles = [s.title for s in sections if s.title]
        self.assertIn("Task", titles)
        self.assertIn("Context", titles)
        self.assertIn("Requirements", titles)
        code = [s for s in sections if "Traceback" in s.text]
        self.assertTrue(code)
        self.assertIn("orders.py:42", code[0].text)

    def test_stage_below_threshold_is_none(self):
        with mock.patch("tokensafe.ingress_staging.threshold", return_value=100000):
            self.assertIsNone(ingress_staging.stage("fix the bug", "claude_code", "s1"))

    def test_stage_returns_a_recoverable_handle(self):
        staged = ingress_staging.stage(PROMPT, "claude_code", "s1")
        self.assertIsNotNone(staged)
        self.assertIn("[Ingress staged #", staged["context_text"])
        self.assertIn("ingress_show", staged["context_text"])
        section = ingress_staging.show(staged["hash"], section=0)
        self.assertTrue(section["ok"])
        self.assertIn("Refactor the billing pipeline", section["text"])

    def test_query_finds_the_error_section(self):
        staged = ingress_staging.stage(PROMPT, "claude_code", "s1")
        found = ingress_staging.show(staged["hash"], query="database error")
        self.assertTrue(found["ok"])
        self.assertIn("Traceback: database error", found["text"])

    def test_index_is_returned_without_a_section(self):
        staged = ingress_staging.stage(PROMPT, "claude_code", "s1")
        index = ingress_staging.show(staged["hash"])
        self.assertTrue(index["ok"])
        self.assertTrue(index["sections"])
        self.assertNotIn("text", index)

    def test_truncation_is_explicit(self):
        staged = ingress_staging.stage(PROMPT, "claude_code", "s1")
        found = ingress_staging.show(staged["hash"], section=0, max_tokens=200)
        self.assertTrue(found["ok"])
        if found.get("truncated"):
            self.assertIn("section truncated", found["text"])

    def test_stats_counts_staged_and_fetched(self):
        staged = ingress_staging.stage(PROMPT, "claude_code", "s1")
        ingress_staging.show(staged["hash"], section=0)
        result = ingress_staging.stats()
        self.assertGreaterEqual(result["staged"], 1)
        self.assertGreaterEqual(result["fetched"], 1)

    def test_compact_for_injection_marks_ingress(self):
        from tokensafe.adapter_core import compact_for_injection

        # Injection is only honest when the host replaces the prompt; put the
        # adapter in that mode explicitly (the default is advisory).
        with mock.patch.dict(os.environ, {"TOKENSAFE_TOCP_MODE": "replace"}, clear=False):
            context, meta = compact_for_injection(PROMPT, "claude_code", "s1")
        self.assertTrue(meta.get("ingress_staged"))
        self.assertIn("[Ingress staged #", context)
        self.assertEqual(meta.get("tier"), "INGRESS")

    def test_advisory_mode_never_injects_additive_context(self):
        from tokensafe.adapter_core import compact_for_injection

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TOKENSAFE_TOCP_MODE", None)
            context, meta = compact_for_injection(PROMPT, "claude_code", "s1")
        self.assertEqual(context, "")
        self.assertEqual(meta.get("skipped"), "additive_injection")

    def test_short_prompt_keeps_the_old_path(self):
        from tokensafe.adapter_core import compact_for_injection

        with mock.patch("tokensafe.ingress_staging.threshold", return_value=100000):
            context, meta = compact_for_injection("fix the login bug please", "claude_code", "s1")
        self.assertFalse(meta.get("ingress_staged"))
        self.assertNotIn("[Ingress staged", context)

    def test_proxy_handle_helper(self):
        staged = ingress_staging.stage(PROMPT, "proxy", "p1")
        merged = ingress_staging.append_handle("summary", staged)
        self.assertIn("summary", merged)
        self.assertIn("[Ingress staged #", merged)


if __name__ == "__main__":
    unittest.main()
