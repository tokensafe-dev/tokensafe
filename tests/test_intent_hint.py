"""Tests for the local (zero-LLM) intent hint and local template learning."""

import os
import tempfile
import unittest

from tokensafe.compactor import PromptCompactor


class IntentHintTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = self._tmp.name
        os.environ.pop("TOKENSAFE_CLOUD_DISTILL", None)
        from tokensafe.distiller_cache import DistillationCache
        DistillationCache.clear()
        DistillationCache._local_learn_counts.clear()

    def tearDown(self):
        if self._old_data_dir is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._old_data_dir
        self._tmp.cleanup()

    def test_fenced_prompt_gets_short_hint(self):
        prompt = (
            "Проверь этот код и исправь ошибку:\n\n"
            "```python\ndef f(x):\n    return x + 1\n```\n"
        )
        res = PromptCompactor.compact(prompt, enable_distill=False)
        hint = res["hint_text"]
        self.assertTrue(hint.startswith("("))
        self.assertIn("[python:", hint)
        self.assertNotIn("__TSPH", hint)
        self.assertLess(res["hint_tokens"], res["original_tokens"])

    def test_hint_is_deterministic_and_capped(self):
        prompt = "Please refactor " + " ".join(["the module"] * 40) + " in src/app.py"
        first = PromptCompactor.compact(prompt, enable_distill=False)["hint_text"]
        second = PromptCompactor.compact(prompt, enable_distill=False)["hint_text"]
        self.assertEqual(first, second)
        if '"' in first:
            intent = first.split('"')[1]
            words = intent.split()
            self.assertLessEqual(len(words), PromptCompactor.HINT_MAX_WORDS + 4)

    def test_pass_through_has_no_hint(self):
        res = PromptCompactor.compact("git status", enable_distill=False)
        self.assertEqual(res["tier"], "PASS_THROUGH")
        self.assertEqual(res["hint_text"], "")

    def test_local_template_learned_after_second_sighting(self):
        from tokensafe.distiller_cache import DistillationCache
        p1 = "Исправь функцию get_balance в wallet.ts чтобы она не падала"
        p2 = "Исправь функцию validate_token в auth.ts чтобы она не падала"
        p3 = "Исправь функцию process_order в orders.py чтобы она не падала"
        PromptCompactor.compact(p1, enable_distill=False)
        self.assertIsNone(DistillationCache.get(p1, allow_l3=False))
        PromptCompactor.compact(p2, enable_distill=False)
        self.assertIsNotNone(DistillationCache.get(p1, allow_l3=False))
        cached = DistillationCache.get(p3, allow_l3=False)
        self.assertIsNotNone(cached)
        self.assertIn("orders.py", cached)
        self.assertIn("process_order", cached)


if __name__ == "__main__":
    unittest.main()
