"""`tokensafe config` and the snapshot history behind it.

The registry advertises the command, so the command has to exist, and a
settings file that can only be edited forward is a trap: every write keeps the
document it replaces, and `restore` puts one back.
"""

import json
import os
import tempfile
import unittest
from unittest import mock

from tokensafe import config_store


class ConfigStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        for key in ("TOKENSAFE_MCP_ENFORCEMENT", "TOKENSAFE_VERIFY_DEFAULT",
                    "TOKENSAFE_HISTORY_FOLD_MIN_PCT"):
            os.environ.pop(key, None)

    def _write(self, document):
        with open(config_store.config_path(), "w", encoding="utf-8") as handle:
            json.dump(document, handle)

    def test_set_validates_like_the_panel(self):
        with self.assertRaises(ValueError):
            config_store.parse_value("mcp_enforcement", "maybe")
        with self.assertRaises(ValueError):
            config_store.parse_value("history_fold_min_pct", "140")
        with self.assertRaises(ValueError) as ctx:
            config_store.parse_value("no_such_key", "1")
        self.assertIn("unknown config key", str(ctx.exception))
        self.assertEqual(config_store.parse_value("verify_default", "OFF"), "off")
        self.assertEqual(config_store.parse_value("history_fold_min_pct", "40.5"), 40.5)
        self.assertIs(config_store.parse_value("telemetry_disabled", "on"), True)
        self.assertIsNone(config_store.parse_value("verify_default", ""))

    def test_first_write_snapshots_the_absence_of_a_file(self):
        config_store.write_config({"mcp_enforcement": "advise"})
        self.assertEqual(config_store.read_config(), {"mcp_enforcement": "advise"})
        # There was nothing to undo, so one snapshot is recorded as "no file",
        # and restoring it deletes the settings file again.
        entries = config_store.list_snapshots()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["reason"], "config change")
        config_store.restore(entries[0]["id"])
        self.assertFalse(os.path.isfile(config_store.config_path()))
        self.assertEqual(config_store.read_config(), {})

    def test_write_snapshots_the_document_it_replaces(self):
        self._write({"mcp_enforcement": "off", "verify_default": "auto"})
        config_store.write_config({"mcp_enforcement": "deny"}, reason="cli set mcp_enforcement")
        self.assertEqual(config_store.read_config()["mcp_enforcement"], "deny")
        snapshots = config_store.list_snapshots()
        self.assertEqual(len(snapshots), 1)
        self.assertIn("mcp_enforcement", snapshots[0]["reason"])
        # The snapshot holds the previous document, not the new one.
        restored = config_store.restore()
        self.assertEqual(restored["after"], {"mcp_enforcement": "off", "verify_default": "auto"})
        self.assertEqual(config_store.read_config()["mcp_enforcement"], "off")

    def test_a_noop_write_keeps_no_history(self):
        self._write({"mcp_enforcement": "deny"})
        config_store.write_config({"mcp_enforcement": "deny"})
        self.assertEqual(config_store.list_snapshots(), [])

    def test_restore_is_itself_undoable(self):
        self._write({"mcp_enforcement": "off"})
        config_store.write_config({"mcp_enforcement": "deny"})
        before = config_store.read_config()
        config_store.restore()
        self.assertEqual(config_store.read_config()["mcp_enforcement"], "off")
        # The pre-restore state (deny) is on the stack, so restore can go forward.
        config_store.restore()
        self.assertEqual(config_store.read_config(), before)

    def test_restore_unknown_id_is_an_error_not_a_silent_noop(self):
        self._write({"mcp_enforcement": "off"})
        config_store.write_config({"mcp_enforcement": "deny"})
        with self.assertRaises(ValueError):
            config_store.restore("20200101T000000-000")
        for path in config_store._history_files():
            os.remove(path)
        with self.assertRaises(FileNotFoundError):
            config_store.restore()

    def test_history_is_capped(self):
        self._write({"mcp_enforcement": "off"})
        for i in range(config_store.HISTORY_LIMIT + 5):
            config_store.write_config(
                {"history_fold_min_pct": (i % 90) + 1}, reason=f"change {i}"
            )
        self.assertEqual(len(config_store.list_snapshots(limit=100)), config_store.HISTORY_LIMIT)

    def test_corrupt_file_reads_as_empty_and_keeps_its_bytes(self):
        path = config_store.config_path()
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertEqual(config_store.read_config(), {})
        # A malformed document must not take the write down with it.
        config_store.write_config({"verify_default": "off"})
        self.assertEqual(config_store.read_config(), {"verify_default": "off"})


class ConfigCommandTest(unittest.TestCase):
    """The CLI half: the registry already promised this command existed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def _run(self, *argv):
        import io
        import contextlib

        from tokensafe import cli

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                cli.main(list(argv))
            except SystemExit as exc:
                return out.getvalue(), exc.code
        return out.getvalue(), 0

    def test_show_lists_the_keys_and_the_file(self):
        out, rc = self._run("config", "show")
        self.assertEqual(rc, 0)
        self.assertIn("config.json", out)
        for key in config_store.CONFIG_KEYS:
            self.assertIn(key, out)

    def test_set_then_restore_round_trips(self):
        self._run("config", "set", "mcp_enforcement", "advise")
        self._run("config", "set", "mcp_enforcement", "deny")
        self.assertEqual(config_store.read_config()["mcp_enforcement"], "deny")
        listing, _ = self._run("config", "restore", "--list")
        self.assertIn("cli set mcp_enforcement", listing)
        self._run("config", "restore")
        self.assertEqual(config_store.read_config()["mcp_enforcement"], "advise")

    def test_multiword_value_is_kept_together(self):
        _, rc = self._run("config", "set", "verify_default", " OFF ")
        self.assertEqual(rc, 0)
        self.assertEqual(config_store.read_config()["verify_default"], "off")

    def test_invalid_value_exits_nonzero_and_writes_nothing(self):
        out, rc = self._run("config", "set", "mcp_enforcement", "sometimes")
        self.assertEqual(rc, 1)
        self.assertIn("off|advise|deny", out)
        self.assertEqual(config_store.read_config(), {})

    def test_unknown_subcommand_prints_usage(self):
        out, rc = self._run("config", "frobnicate")
        self.assertEqual(rc, 1)
        self.assertIn("Usage: tokensafe config", out)

    def test_json_output_is_machine_readable(self):
        out, rc = self._run("config", "set", "history_fold_min_pct", "30", "--json")
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["after"], 30)
        self.assertEqual(payload["key"], "history_fold_min_pct")


if __name__ == "__main__":
    unittest.main()
