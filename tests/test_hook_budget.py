import json
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tokensafe import hook_budget


class ExtractModelVisibleTest(unittest.TestCase):
    def test_claude_additional_context(self):
        out = {"hookSpecificOutput": {"additionalContext": "hello", "permissionDecisionReason": "why"}}
        self.assertEqual(hook_budget.extract_model_visible_text(out), "hello\nwhy")

    def test_antigravity_counts_system_message_not_render_info(self):
        out = {
            "injectSteps": [
                {"systemMessage": {"systemMessage": "model sees this", "render_info": {"markdown": "user only"}}},
                {"systemMessage": {"systemMessage": "", "render_info": {"markdown": "banner " * 50}}},
            ]
        }
        self.assertEqual(hook_budget.extract_model_visible_text(out), "model sees this")

    def test_allow_has_no_reason_but_deny_does(self):
        self.assertEqual(hook_budget.extract_model_visible_text({"decision": "allow", "reason": "x"}), "")
        self.assertEqual(hook_budget.extract_model_visible_text({"decision": "deny", "reason": "x"}), "x")
        self.assertEqual(hook_budget.extract_model_visible_text({"decision": "continue", "reason": "y"}), "y")

    def test_empty_and_non_dict(self):
        self.assertEqual(hook_budget.extract_model_visible_text({}), "")
        self.assertEqual(hook_budget.extract_model_visible_text(None), "")


class BudgetReportTest(unittest.TestCase):
    def test_apply_baseline_ratchet(self):
        rows = [
            {"key": "a", "tokens": 600, "budget": 350, "ok": False},
            {"key": "b", "tokens": 40, "budget": 80, "ok": True},
        ]
        hook_budget.apply_baseline(rows, {"a": 610, "b": 40})
        # over-target row stays allowed up to baseline + small band
        self.assertTrue(rows[0]["gate_ok"])
        self.assertFalse(rows[0]["ok"])
        self.assertTrue(rows[1]["gate_ok"])

        rows = [{"key": "a", "tokens": 700, "budget": 350}]
        hook_budget.apply_baseline(rows, {"a": 610})
        self.assertFalse(rows[0]["gate_ok"])

        rows = [{"key": "b", "tokens": 90, "budget": 80}]
        hook_budget.apply_baseline(rows, {"b": 40})
        self.assertFalse(rows[0]["gate_ok"])

    def test_report_payload_lists_over_budget(self):
        rows = [{"key": "x", "host": "h", "event": "E", "phase": "p", "tokens": 99, "budget": 10, "ok": False}]
        payload = hook_budget.report_payload(rows)
        self.assertIn("x", payload["over_budget"])
        self.assertFalse(payload["ok"])
        self.assertIn("OVER", hook_budget.render_report(payload))

    def test_load_budgets_overrides_defaults(self):
        import tempfile

        fd, path = tempfile.mkstemp(suffix=".json")
        try:
            os.write(fd, json.dumps({"claude_code:SessionStart:default": 9}).encode())
            os.close(fd)
            budgets = hook_budget.load_budgets(path)
            self.assertEqual(budgets["claude_code:SessionStart:default"], 9)
            self.assertEqual(budgets["kimi:SessionStart:default"], 350)
        finally:
            os.unlink(path)


class DoctorCliTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._cache = {}

    def _run(self, *args):
        if args not in self._cache:
            proc = subprocess.run(
                [sys.executable, "-m", "tokensafe.cli", "doctor", "--hook-budget", *args],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=180,
            )
            self._cache[args] = proc
        return self._cache[args]

    def test_json_report_exits_zero_without_strict(self):
        proc = self._run("--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertIn("rows", data)
        self.assertIn("over_budget", data)
        self.assertGreater(len(data["rows"]), 10)

    def test_strict_with_baseline_passes(self):
        baseline = os.path.join(ROOT, "scripts", "hook_budget_baseline.json")
        proc = self._run("--json", "--strict", "--baseline", baseline)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["gate_ok"])


if __name__ == "__main__":
    unittest.main()
