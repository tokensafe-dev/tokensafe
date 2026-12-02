import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

from tokensafe.metrics import MetricsTracker


class MetricsWriterConcurrencyTest(unittest.TestCase):
    """§6 single-writer semantics: the ledger must never lose a concurrent write.

    The design keeps one transaction per call on a per-thread connection with WAL,
    instead of a background writer thread: hook processes are short-lived and a
    flusher would lose events on SIGKILL. These tests pin the property that made
    that choice safe — concurrent writers serialize, none vanish.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_metrics_writer_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.db = os.path.join(self.tmp, "metrics.db")
        self.tracker = MetricsTracker(db_path=self.db)

    def _count(self) -> int:
        conn = sqlite3.connect(self.db, timeout=10.0)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        finally:
            conn.close()

    def test_concurrent_threads_record_every_event(self):
        def worker(index: int) -> None:
            for _ in range(25):
                self.tracker.record_event(
                    session_id=f"thread-{index}",
                    event_type="FILE_READ",
                    original_tokens=10,
                    optimized_tokens=5,
                )

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
        self.assertFalse(any(thread.is_alive() for thread in threads), "a writer thread hung")
        self.assertEqual(self._count(), 8 * 25)

    def test_concurrent_processes_record_every_event(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = (
            "import sys;"
            f"sys.path.insert(0, {root!r});"
            "from tokensafe.metrics import MetricsTracker;"
            f"tracker = MetricsTracker(db_path={self.db!r});"
            "[tracker.record_event('proc', 'FILE_READ', 10, 5) for _ in range(25)]"
        )
        processes = [
            subprocess.Popen(
                [sys.executable, "-c", code],
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env={**os.environ, "TOKENSAFE_HOME": self.tmp},
            )
            for _ in range(4)
        ]
        for process in processes:
            _, stderr = process.communicate(timeout=120)
            self.assertEqual(process.returncode, 0, stderr[-400:])
        self.assertEqual(self._count(), 4 * 25)


if __name__ == "__main__":
    unittest.main()
