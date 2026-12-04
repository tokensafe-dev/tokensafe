"""
Unit tests for the egress-economy write guard (v3.0.0 guard, v5.8.0 policy).

The ask/deny steering below is the opt-in TOKENSAFE_OUTPUT_GUARD=enforce policy;
the shipped default (measure) is covered by TestOutputGuardMeter at the end.
"""
import json
import os
import tempfile
import unittest

from tokensafe.adapter_core import canonical_tool_name, guard_edit_rewrite, guard_write


class TestGuardWrite(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="tokensafe_gw_")
        self.addCleanup(__import__("shutil").rmtree, self._tmp, ignore_errors=True)
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self._tmp, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_TELEMETRY_DISABLED", None)
        from tokensafe import metrics as metrics_mod
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        self.path = os.path.join(self._tmp, "app.py")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("\n".join(f"def existing_fn_{i}():\n    return {i}" for i in range(30)))

    def test_enforce_small_delta_asks_with_edit_hint(self):
        new_content = "\n".join(f"def existing_fn_{i}():\n    return {i}" for i in range(28))
        new_content += "\n\ndef brand_new_fn():\n    return 42"
        _guard_mode(self, "enforce")
        verdict = guard_write(self.path, new_content, agent="claude_code", session_id="gw1")
        self.assertEqual(verdict["decision"], "ask")
        self.assertIn("Edit", verdict["reason"])
        self.assertEqual(verdict["saved_tokens"], 0)

    def test_enforce_wholesale_rewrite_of_large_file_denies(self):
        new_content = "\n".join(f"# totally different line {i}" for i in range(60))
        _guard_mode(self, "enforce")
        verdict = guard_write(self.path, new_content, agent="claude_code", session_id="gw1")
        self.assertEqual(verdict["decision"], "deny")
        self.assertIn("Edit", verdict["reason"])

    def test_new_file_allows(self):
        verdict = guard_write(os.path.join(self._tmp, "brand_new.py"), "print('hi')\n", agent="claude_code")
        self.assertEqual(verdict["decision"], "allow")

    def test_append_allows(self):
        verdict = guard_write(self.path, "more", append=True, agent="claude_code")
        self.assertEqual(verdict["decision"], "allow")

    def test_small_existing_file_allows(self):
        small = os.path.join(self._tmp, "small.py")
        with open(small, "w", encoding="utf-8") as f:
            f.write("a = 1\nb = 2\n")
        verdict = guard_write(small, "a = 2\nb = 3\nc = 4\n", agent="claude_code")
        self.assertEqual(verdict["decision"], "allow")

    def test_empty_content_allows(self):
        self.assertEqual(guard_write(self.path, "", agent="claude_code")["decision"], "allow")
        self.assertEqual(guard_write("", "content", agent="claude_code")["decision"], "allow")

    def test_enforce_edit_rewriting_most_of_file_asks(self):
        with open(self.path, "r", encoding="utf-8") as f:
            existing = f.read()
        _guard_mode(self, "enforce")
        verdict = guard_edit_rewrite(
            self.path, {"new_string": existing + "\n# tail"}, agent="claude_code", session_id="gw1"
        )
        self.assertEqual(verdict["decision"], "ask")
        self.assertIn("hunks", verdict["reason"])
        self.assertEqual(verdict["saved_tokens"], 0)

    def test_small_edit_allows(self):
        verdict = guard_edit_rewrite(
            self.path,
            {"old_string": "def existing_fn_0():\n    return 0", "new_string": "def existing_fn_0():\n    return 1"},
            agent="claude_code",
        )
        self.assertEqual(verdict["decision"], "allow")

    def test_small_file_rewrite_allows(self):
        small = os.path.join(self._tmp, "small_edit.py")
        with open(small, "w", encoding="utf-8") as f:
            f.write("a = 1\nb = 2\n")
        verdict = guard_edit_rewrite(small, {"new_string": "a = 3\nb = 4\nc = 5\n"}, agent="claude_code")
        self.assertEqual(verdict["decision"], "allow")

    def test_edit_rewrite_kill_switch_wins_over_enforce(self):
        with open(self.path, "r", encoding="utf-8") as f:
            existing = f.read()
        _guard_mode(self, "enforce")
        os.environ["TOKENSAFE_EDIT_REWRITE_GUARD"] = "0"
        try:
            verdict = guard_edit_rewrite(self.path, {"new_string": existing}, agent="claude_code")
        finally:
            os.environ.pop("TOKENSAFE_EDIT_REWRITE_GUARD", None)
        self.assertEqual(verdict["decision"], "allow")

    def test_batch_tool_names_map_to_batch_edit(self):
        for name in ("apply_edits", "tokensafe:apply_edits", "mcp__tokensafe__apply_edits", "apply_patch"):
            self.assertEqual(canonical_tool_name(name), "batch_edit")


def _guard_mode(test, mode=None):
    """Pins TOKENSAFE_OUTPUT_GUARD for one test (None = unset, the shipped default)."""
    saved = os.environ.get("TOKENSAFE_OUTPUT_GUARD")

    def _restore():
        if saved is None:
            os.environ.pop("TOKENSAFE_OUTPUT_GUARD", None)
        else:
            os.environ["TOKENSAFE_OUTPUT_GUARD"] = saved

    os.environ.pop("TOKENSAFE_OUTPUT_GUARD", None)
    if mode is not None:
        os.environ["TOKENSAFE_OUTPUT_GUARD"] = mode
    test.addCleanup(_restore)


class TestOutputGuardMeter(unittest.TestCase):
    """Shipped default: a PreToolUse hook runs after the content was billed, so the
    guard lets the write through and meters the overspend instead of saving."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="tokensafe_gw_")
        self.addCleanup(__import__("shutil").rmtree, self._tmp, ignore_errors=True)
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self._tmp, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_TELEMETRY_DISABLED", None)
        from tokensafe import metrics as metrics_mod
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        self.path = os.path.join(self._tmp, "app.py")
        self.existing = "\n".join(f"def existing_fn_{i}():\n    return {i}" for i in range(30))
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(self.existing)
        _guard_mode(self)

    def _events(self):
        """(saved_tokens, details) of every OUTPUT_GUARD event in the test DB."""
        from tokensafe.metrics import MetricsTracker
        with MetricsTracker()._get_connection() as conn:
            rows = conn.execute(
                "SELECT saved_tokens, details FROM events WHERE event_type = 'OUTPUT_GUARD'"
            ).fetchall()
        return [(r["saved_tokens"], json.loads(r["details"] or "{}")) for r in rows]

    def test_small_delta_rewrite_is_allowed_and_metered(self):
        verdict = guard_write(self.path, self.existing + "\n\ndef brand_new_fn():\n    return 42",
                              agent="claude_code", session_id="gw1")
        self.assertEqual(verdict["decision"], "allow")
        self.assertEqual(verdict["saved_tokens"], 0)
        (saved, details), = self._events()
        self.assertEqual(saved, 0)
        self.assertEqual(details["decision"], "allow")
        self.assertGreater(details["overspend_tokens"], 0)
        self.assertGreater(details["surgical_edit_tokens"], 0)

    def test_wholesale_rewrite_is_allowed_and_meters_no_overspend(self):
        new_content = "\n".join(f"# totally different line {i}" for i in range(60))
        verdict = guard_write(self.path, new_content, agent="claude_code", session_id="gw1")
        self.assertEqual(verdict["decision"], "allow")
        (saved, details), = self._events()
        self.assertEqual(saved, 0)
        # An edit of a real rewrite re-emits the old text too: it costs more.
        self.assertEqual(details["overspend_tokens"], 0)

    def test_summary_exposes_output_overspend(self):
        guard_write(self.path, self.existing + "\n\nx = 1", agent="claude_code", session_id="gw1")
        from tokensafe.metrics import MetricsTracker
        summary = MetricsTracker().get_summary()
        self.assertGreater(summary["output_overspend_tokens"], 0)
        self.assertEqual(summary["output_overspend_events"], 1)

    def test_off_allows_without_metering(self):
        _guard_mode(self, "off")
        verdict = guard_write(self.path, self.existing + "\n\nx = 1", agent="claude_code", session_id="gw1")
        self.assertEqual(verdict["decision"], "allow")
        self.assertEqual(self._events(), [])

    def test_edit_rewriting_most_of_file_is_allowed_and_metered(self):
        verdict = guard_edit_rewrite(
            self.path, {"old_string": self.existing, "new_string": self.existing + "\n# tail"},
            agent="claude_code", session_id="gw1",
        )
        self.assertEqual(verdict["decision"], "allow")
        self.assertEqual(verdict["saved_tokens"], 0)
        (saved, details), = self._events()
        self.assertEqual(saved, 0)
        self.assertEqual(details["decision"], "allow")
        # Only the appended line differs from the old text: the rest of what the
        # edit re-emitted is overspend.
        self.assertGreater(details["overspend_tokens"], 0)

    def test_edit_without_old_text_meters_unknown_overspend(self):
        verdict = guard_edit_rewrite(
            self.path, {"new_string": self.existing + "\n# tail"}, agent="claude_code"
        )
        self.assertEqual(verdict["decision"], "allow")
        (_saved, details), = self._events()
        self.assertIsNone(details["overspend_tokens"])


if __name__ == "__main__":
    unittest.main()
