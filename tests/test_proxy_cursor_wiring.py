"""Cursor / Grok Build proxy wiring through the app's Electron state store.

Cursor keeps the model base URL in `state.vscdb` (`applicationUser` JSON:
`openAIBaseUrl` + `useOpenAIKey`), not in `settings.json`, and its API key lives
in safeStorage where a shell cannot write it. Grok Build is the same app (same
bundle id and data folder), so one wiring serves both. The store is opaque, so
the tests pin the safety properties: back up first, refuse while the app runs,
verify by reading back, and restore on unwire.
"""

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.installer import AgentInstaller

KEY = ("src.vs.platform.reactivestorage.browser."
       "reactiveStorageServiceImpl.persistentStorage.applicationUser")


class TestCursorWiring(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="tokensafe-cursor-")
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        self.db = os.path.join(self._tmp, "state.vscdb")
        self.backup = os.path.join(self._tmp, "wiring_backup.json")
        self._write_state({
            "openAIBaseUrl": "https://api.openai.com/v1",
            "useOpenAIKey": False,
            "userAddedModels": ["gpt-4o"],
            "unrelated": {"keep": True},
        })
        for patcher in (
            patch.object(AgentInstaller, "_cursor_state_db", staticmethod(lambda: self.db)),
            patch.object(AgentInstaller, "_wiring_backup_path", staticmethod(lambda: self.backup)),
            patch.object(AgentInstaller, "_cursor_app_running", staticmethod(lambda: False)),
            patch.object(AgentInstaller, "proxy_health", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _write_state(self, state):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS ItemTable (key TEXT PRIMARY KEY, value BLOB)")
            conn.execute("INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
                         (KEY, json.dumps(state)))
            conn.commit()
        finally:
            conn.close()

    def _state(self):
        conn = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT value FROM ItemTable WHERE key = ?", (KEY,)).fetchone()
        finally:
            conn.close()
        return json.loads(row[0])

    def test_wiring_sets_the_base_url_and_keeps_every_other_field(self):
        ok, message = AgentInstaller._wire_cursor_provider()
        self.assertTrue(ok, message)
        state = self._state()
        self.assertEqual(state["openAIBaseUrl"], "http://127.0.0.1:8765/v1")
        # The app's own switch is not ours to flip: without a pasted key it would
        # point a working subscription setup at a key that is not there.
        self.assertFalse(state["useOpenAIKey"])
        self.assertIn("Use OpenAI API Key", message)
        self.assertEqual(state["userAddedModels"], ["gpt-4o"])
        self.assertEqual(state["unrelated"], {"keep": True})
        self.assertTrue(os.path.exists(self.db + ".tokensafe-backup"))

    def test_a_setup_that_already_uses_its_own_key_is_reported_as_wired(self):
        self._write_state({"openAIBaseUrl": "https://api.openai.com/v1",
                           "useOpenAIKey": True})
        ok, message = AgentInstaller._wire_cursor_provider()
        self.assertTrue(ok, message)
        self.assertTrue(self._state()["useOpenAIKey"])
        self.assertIn("Cursor wired", message)

    def test_a_second_run_does_not_touch_the_store(self):
        AgentInstaller._wire_cursor_provider()
        before = os.path.getmtime(self.db)
        ok, message = AgentInstaller._wire_cursor_provider()
        self.assertTrue(ok)
        self.assertIn("already points", message)
        self.assertEqual(os.path.getmtime(self.db), before)

    def test_unwiring_restores_the_previous_values(self):
        AgentInstaller._wire_cursor_provider()
        ok, message = AgentInstaller._unwire_cursor_provider()
        self.assertTrue(ok, message)
        state = self._state()
        self.assertEqual(state["openAIBaseUrl"], "https://api.openai.com/v1")
        self.assertFalse(state["useOpenAIKey"])
        self.assertEqual(state["userAddedModels"], ["gpt-4o"])

    def test_unwiring_removes_a_value_that_was_not_there_before(self):
        self._write_state({"useOpenAIKey": None, "userAddedModels": []})
        AgentInstaller._wire_cursor_provider()
        AgentInstaller._unwire_cursor_provider()
        state = self._state()
        self.assertNotIn("openAIBaseUrl", state)
        self.assertNotIn("useOpenAIKey", state)

    def test_a_running_app_is_refused_and_the_store_is_untouched(self):
        before = self._state()
        with patch.object(AgentInstaller, "_cursor_app_running", staticmethod(lambda: True)):
            ok, message = AgentInstaller._wire_cursor_provider()
        self.assertFalse(ok)
        self.assertIn("quit it", message)
        self.assertEqual(self._state(), before)

    def test_unwiring_refuses_while_the_app_runs(self):
        AgentInstaller._wire_cursor_provider()
        with patch.object(AgentInstaller, "_cursor_app_running", staticmethod(lambda: True)):
            ok, message = AgentInstaller._unwire_cursor_provider()
        self.assertFalse(ok)
        self.assertIn("quit it", message)

    def test_an_unreadable_store_falls_back_to_the_ui_step(self):
        with open(self.db, "wb") as f:
            f.write(b"not a database")
        ok, message = AgentInstaller._wire_cursor_provider()
        self.assertFalse(ok)
        self.assertIn("Override OpenAI Base URL", message)

    def test_no_store_means_cursor_is_not_installed(self):
        os.remove(self.db)
        ok, message = AgentInstaller._wire_cursor_provider()
        self.assertTrue(ok)
        self.assertIn("not installed", message)


class TestGrokDetection(unittest.TestCase):
    def test_a_cursor_leftover_is_not_reported_as_grok_build(self):
        # The two share `~/Library/Application Support/Cursor`; only a Grok-specific
        # artifact (bundle, ~/.grok or the `grok` binary) counts as installed.
        with patch("tokensafe.installer.shutil.which", return_value=None), \
                patch("tokensafe.installer.os.path.exists", return_value=False):
            self.assertFalse(AgentInstaller._is_real_agent_installed(
                "grok", {"detect_path": os.path.join(os.path.expanduser("~"), ".grok")}))

    def test_the_grok_registry_entry_writes_the_shared_cursor_mcp_file(self):
        from tokensafe.installer import AGENTS_REGISTRY
        self.assertIn("grok", AGENTS_REGISTRY)
        self.assertEqual(AGENTS_REGISTRY["grok"]["config_path"],
                         AGENTS_REGISTRY["cursor"]["config_path"])
        self.assertEqual(AGENTS_REGISTRY["grok"]["type"], "cursor_env")


if __name__ == "__main__":
    unittest.main()
