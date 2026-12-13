"""`tokensafe config` and `tokensafe telemetry` — the two switches a user needs.

The point of these tests is honesty, not formatting: a `set` that the env will
override must say so, `telemetry off` must actually stop the next sync, and an
invalid value must leave the file alone.
"""

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import cli, config_store, telemetry_sync


def _run(argv):
    """Runs main() and returns (exit_code, stdout)."""
    buffer = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(buffer):
        try:
            cli.main(argv)
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, buffer.getvalue()


class _DataDir(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        for var in ("TOKENSAFE_DATA_DIR", "TOKENSAFE_TELEMETRY_DISABLED",
                    "TOKENSAFE_MCP_ENFORCEMENT", "TOKENSAFE_VERIFY_DEFAULT",
                    "TOKENSAFE_HISTORY_FOLD_MIN_PCT"):
            os.environ.pop(var, None)
        patcher = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self._tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        # The data dir is read from the env on every call, but the metrics
        # database path is memoized by some trackers: reset it between tests.
        self.addCleanup(lambda: os.environ.pop("TOKENSAFE_DATA_DIR", None))

    def _config(self):
        return config_store.read_config()


class TestConfigCommand(_DataDir):
    def test_show_marks_unset_keys_and_the_file(self):
        code, out = _run(["config"])
        self.assertEqual(code, 0)
        self.assertIn(config_store.config_path(), out)
        for key in config_store.CONFIG_KEYS:
            self.assertIn(key, out)
        self.assertIn("(unset)", out)

    def test_set_writes_the_file_and_snapshots_the_change(self):
        code, out = _run(["config", "set", "mcp_enforcement", "deny"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self._config()["mcp_enforcement"], "deny")
        self.assertTrue(config_store.list_snapshots(), "a write must be reversible")
        self.assertIn("Undo with: tokensafe config restore", out)

    def test_set_warns_when_the_environment_wins(self):
        with patch.dict(os.environ, {"TOKENSAFE_VERIFY_DEFAULT": "off"}):
            code, out = _run(["config", "set", "verify_default", "auto"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self._config()["verify_default"], "auto")
        self.assertIn("TOKENSAFE_VERIFY_DEFAULT", out,
                      "saying 'done' while the env still wins would be the lie")

    def test_invalid_value_is_refused_and_the_file_untouched(self):
        code, out = _run(["config", "set", "mcp_enforcement", "ban"])
        self.assertNotEqual(code, 0)
        self.assertIn("off|advise|deny", out)
        self.assertNotIn("mcp_enforcement", self._config())

    def test_unknown_key_is_refused(self):
        code, out = _run(["config", "set", "nope", "1"])
        self.assertNotEqual(code, 0)
        self.assertIn("unknown config key", out)
        self.assertEqual(self._config(), {})

    def test_restore_puts_the_previous_document_back(self):
        _run(["config", "set", "mcp_enforcement", "deny"])
        _run(["config", "set", "mcp_enforcement", "off"])
        code, out = _run(["config", "restore"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self._config().get("mcp_enforcement"), "deny",
                         "restore must undo the newest change, not the oldest")

    def test_restore_on_a_fresh_machine_removes_the_file(self):
        path = config_store.config_path()
        _run(["config", "set", "verify_default", "off"])
        self.assertTrue(os.path.isfile(path))
        code, out = _run(["config", "restore"])
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.isfile(path),
                         "the snapshot was taken before the file existed; restoring it "
                         "must not leave an empty document behind")

    def test_unset_removes_the_key(self):
        _run(["config", "set", "history_fold_min_pct", "70"])
        self.assertEqual(self._config()["history_fold_min_pct"], 70)
        code, out = _run(["config", "unset", "history_fold_min_pct"])
        self.assertEqual(code, 0, out)
        self.assertNotIn("history_fold_min_pct", self._config())


class TestTelemetryCommand(_DataDir):
    def test_off_writes_the_switch_and_sync_honours_it(self):
        code, out = _run(["telemetry", "off"])
        self.assertEqual(code, 0, out)
        self.assertTrue(self._config()["telemetry_disabled"])
        self.assertTrue(telemetry_sync._telemetry_disabled())

        with patch("urllib.request.urlopen") as dial:
            result = telemetry_sync.TelemetrySync.sync(timeout=1.0)
        dial.assert_not_called()
        self.assertTrue(result["success"])
        self.assertEqual(result["synced_events"], 0)
        self.assertIn("disabled", result["message"].lower())

    def test_on_clears_the_switch(self):
        _run(["telemetry", "off"])
        code, out = _run(["telemetry", "on"])
        self.assertEqual(code, 0, out)
        self.assertNotIn("telemetry_disabled", self._config())
        self.assertFalse(telemetry_sync._telemetry_disabled())

    def test_status_reads_local_state_without_dialling(self):
        with patch("urllib.request.urlopen") as dial:
            code, out = _run(["telemetry"])
        self.assertEqual(code, 0)
        dial.assert_not_called()
        self.assertIn("Pending sync", out)
        self.assertIn(telemetry_sync._get_cloud_url(), out)
        self.assertIn("License state", out)

    def test_env_var_still_disables_with_no_config_file(self):
        with patch.dict(os.environ, {"TOKENSAFE_TELEMETRY_DISABLED": "1"}):
            self.assertTrue(telemetry_sync._telemetry_disabled())
            code, out = _run(["telemetry"])
        self.assertEqual(code, 0)
        self.assertIn("switched off", out)


if __name__ == "__main__":
    unittest.main()
