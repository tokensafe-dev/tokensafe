"""Delivered pointers survive a server restart only when they are still true.

A Vite/Next session is often resumed the next day: the host restores the history,
the MCP server is a new process, and the old in-memory map is empty — so every
`smart_read_file` re-emits a payload the model already has. Persisting the
(hash, epoch) pair makes the pointer honest after a restart, and a fold bumps the
epoch so a pointer can never claim content the fold removed.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp


class TestDeliveredPointerPersistence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_delivered_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.tmp})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.session = patch.object(mcp, "_mcp_session_id", return_value="mcp:zcode")
        self.session.start()
        self.addCleanup(self.session.stop)
        self._conv_token = mcp._HOST_CONVERSATION.set(("", False))
        self.addCleanup(mcp._HOST_CONVERSATION.reset, self._conv_token)
        self._reset_state()

    def _reset_state(self):
        # A process exit flushes pending deliveries (atexit).
        mcp._flush_delivered_snapshot()
        mcp._IN_PROCESS_DELIVERED.clear()
        mcp._DELIVERED_SESSION_CACHE.clear()
        mcp._DELIVERED_SESSION = ""
        mcp._EPOCH_GEN = 0
        mcp._delivered_dirty = False
        mcp._delivered_last_write = 0.0
        mcp._delivered_timer = None

    def tearDown(self):
        self._reset_state()

    def test_writes_are_coalesced(self):
        with patch("tokensafe.atomic_io.write_text_atomic") as write:
            mcp._save_delivered_snapshot()  # a write just happened
            write.reset_mock()
            for index in range(50):
                mcp._remember_delivered(f"/ws/g{index}.py", "", "signature", f"h{index}")
            self.assertEqual(write.call_count, 0)
            mcp._flush_delivered_snapshot()
            self.assertEqual(write.call_count, 1)
            mcp._flush_delivered_snapshot()  # nothing pending
            self.assertEqual(write.call_count, 1)

    def test_a_restart_restores_the_pointer_for_the_same_session(self):
        mcp._remember_delivered("/ws/app.py", "", "signature", "hash-1")
        mcp._flush_delivered_snapshot()
        self.assertTrue(os.path.exists(mcp._delivered_snapshot_path("mcp:zcode")))

        # New process: in-memory state is gone, the session id is the same.
        self._reset_state()
        mcp._ensure_delivered_loaded()
        self.assertEqual(
            mcp._IN_PROCESS_DELIVERED.get(("/ws/app.py", "", "signature")),
            ("hash-1", 0),
        )

    def test_a_fold_drops_every_pointer(self):
        mcp._remember_delivered("/ws/app.py", "", "signature", "hash-1")
        mcp._bump_delivered_epoch()
        self.assertEqual(mcp._IN_PROCESS_DELIVERED, {})

        self._reset_state()
        mcp._ensure_delivered_loaded()
        self.assertEqual(mcp._EPOCH_GEN, 1)
        self.assertEqual(mcp._IN_PROCESS_DELIVERED, {})

    def test_a_zero_spill_fold_drops_only_that_reads_pointer(self):
        path = os.path.join(self.tmp, "big.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(f"line {i} = {i}" for i in range(2000)))
        abs_path = mcp._read_cache_key(path)
        mcp._remember_delivered(abs_path, "", "signature", "hash-1")
        mcp._remember_delivered("/ws/other.py", "", "signature", "hash-2")

        mcp._shape_result(
            "smart_read_file",
            {"content": [{"type": "text", "text": "x" * 20000}]},
            {"path": path},
        )

        self.assertNotIn((abs_path, "", "signature"), mcp._IN_PROCESS_DELIVERED)
        # Unrelated pointers are not collateral damage.
        self.assertIn(("/ws/other.py", "", "signature"), mcp._IN_PROCESS_DELIVERED)

    def test_a_different_session_does_not_inherit_entries(self):
        mcp._remember_delivered("/ws/app.py", "", "signature", "hash-1")
        self._reset_state()
        with patch.object(mcp, "_mcp_session_id", return_value="mcp:other"):
            mcp._ensure_delivered_loaded()
        self.assertEqual(mcp._IN_PROCESS_DELIVERED, {})

    def test_a_corrupt_snapshot_degrades_to_no_pointers(self):
        path = mcp._delivered_snapshot_path("mcp:zcode")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        mcp._ensure_delivered_loaded()
        self.assertEqual(mcp._IN_PROCESS_DELIVERED, {})

    def test_the_snapshot_is_capped(self):
        limit = mcp._DELIVERED_MAX_ENTRIES
        for index in range(limit + 20):
            mcp._remember_delivered(f"/ws/f{index}.py", "", "signature", f"hash-{index}")
        self.assertLessEqual(len(mcp._IN_PROCESS_DELIVERED), limit)
        mcp._flush_delivered_snapshot()
        with open(mcp._delivered_snapshot_path("mcp:zcode"), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        self.assertLessEqual(len(data["entries"]), limit)
        # The most recent read is the one that must survive.
        self.assertIn(mcp._delivered_key(f"/ws/f{limit + 19}.py", "", "signature"), data["entries"])


if __name__ == "__main__":
    unittest.main()
