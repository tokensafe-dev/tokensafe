"""Unit tests for code-aware MistakesLedger invalidation (TS-INT-06..09)."""

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from tokensafe.mistakes import MistakesLedger


def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


class TestMistakesInvalidation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_mistakes_inv_")
        MistakesLedger._revalidation_ts.clear()

    def tearDown(self):
        MistakesLedger._revalidation_ts.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_code_anchor_and_revalidate_on_file_change(self):
        fpath = os.path.join(self.tmp, "src", "service.py")
        _write(fpath, "def compute(x):\n    return x + 1\n")

        entry = MistakesLedger.record_failure(
            summary="TypeError in compute",
            file_path=fpath,
            source="loop_detector",
            project_root=self.tmp,
            symbol="compute",
        )
        self.assertEqual(entry["rel_path"], "src/service.py")
        self.assertTrue(entry["content_sha256"])
        self.assertEqual(entry["symbol"], "compute")
        self.assertTrue(entry["symbol_sha256"])

        # Unchanged file stays active
        self.assertEqual(MistakesLedger.revalidate_against_code(self.tmp), 0)
        self.assertEqual(len(MistakesLedger.list_mistakes(self.tmp, active_only=True)), 1)

        # Editing the symbol invalidates the mistake automatically
        _write(fpath, "def compute(x):\n    return int(x) + 1\n")
        self.assertEqual(MistakesLedger.revalidate_against_code(self.tmp), 1)
        self.assertEqual(len(MistakesLedger.list_mistakes(self.tmp, active_only=True)), 0)
        all_rows = MistakesLedger.list_mistakes(self.tmp, active_only=False)
        self.assertEqual(all_rows[0]["status"], "resolved")
        self.assertEqual(all_rows[0]["resolved_reason"], "symbol_changed")

    def test_resolve_file_failures_matches_rel_path_and_all_sources(self):
        a = os.path.join(self.tmp, "pkg_a", "utils.py")
        b = os.path.join(self.tmp, "pkg_b", "utils.py")
        _write(a, "# a\n")
        _write(b, "# b\n")

        MistakesLedger.record_failure("loop err A", file_path=a, source="loop_detector", project_root=self.tmp)
        MistakesLedger.record_failure("revert err B", file_path=b, source="git_revert", project_root=self.tmp)

        resolved = MistakesLedger.resolve_file_failures(a, source_prefix=None, project_root=self.tmp)
        self.assertEqual(resolved, 1)
        active = MistakesLedger.list_mistakes(self.tmp, active_only=True)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["rel_path"], "pkg_b/utils.py")

    def test_resolve_command_failures_on_success(self):
        MistakesLedger.record_failure(
            summary="pytest failed (exit 1)",
            source="command_failure",
            details="$ pytest tests/test_auth.py\nAssertionError",
            project_root=self.tmp,
            command="pytest tests/test_auth.py",
        )
        MistakesLedger.record_failure(
            summary="unrelated fail",
            source="command_failure",
            details="$ go test ./...",
            project_root=self.tmp,
            command="go test ./...",
        )

        self.assertEqual(
            MistakesLedger.resolve_command_failures("pytest   tests/test_auth.py", project_root=self.tmp),
            1,
        )
        active = MistakesLedger.list_mistakes(self.tmp, active_only=True)
        self.assertEqual(len(active), 1)
        self.assertIn("unrelated", active[0]["summary"])

    def test_team_mistake_tombstone_and_code_anchor_filter(self):
        fpath = os.path.join(self.tmp, "app.py")
        _write(fpath, "print('v2')\n")
        old_sha = "0" * 64
        repo = MistakesLedger._team_repo_fingerprint(self.tmp)
        now = time.time()

        entries = [
            # Resolved tombstone must be dropped
            {"repo": repo, "timestamp": now, "status": "resolved", "summary": "fixed bug"},
            # Stale content_sha256 must be dropped
            {"repo": repo, "timestamp": now, "rel_path": "app.py", "content_sha256": old_sha, "summary": "stale bug"},
            # Active entry without mismatch is kept
            {"repo": repo, "timestamp": now, "summary": "valid team warning"},
        ]
        filtered = MistakesLedger._filter_team_mistakes(entries, self.tmp, now)
        self.assertEqual([e["summary"] for e in filtered], ["valid team warning"])

        # broadcast_resolution sends same hash key with status=resolved
        with patch("tokensafe.team_cache.TeamCache.put") as mock_put:
            MistakesLedger.broadcast_resolution(
                {"file": "app.py", "rel_path": "app.py", "summary": "some bug"},
                project_root=self.tmp,
                reason="code_changed",
            )
            self.assertTrue(mock_put.called)
            ctype, _h, payload_raw = mock_put.call_args[0][:3]
            self.assertEqual(ctype, "TEAM_MISTAKE")
            payload = json.loads(payload_raw)
            self.assertEqual(payload["status"], "resolved")
            self.assertEqual(payload["resolved_reason"], "code_changed")

    def test_revalidate_on_deleted_file(self):
        fpath = os.path.join(self.tmp, "gone.py")
        _write(fpath, "x = 1\n")
        MistakesLedger.record_failure("old error", file_path=fpath, source="loop_guard", project_root=self.tmp)
        os.remove(fpath)
        self.assertEqual(MistakesLedger.revalidate_against_code(self.tmp), 1)
        self.assertEqual(MistakesLedger.list_mistakes(self.tmp, active_only=True), [])

    def test_git_commit_invalidation(self):
        subprocess.run(["git", "init", "-q", self.tmp], check=True)
        subprocess.run(["git", "-C", self.tmp, "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", self.tmp, "config", "user.name", "Test"], check=True)
        fpath = os.path.join(self.tmp, "mod.py")
        _write(fpath, "v = 1\n")
        subprocess.run(["git", "-C", self.tmp, "add", "mod.py"], check=True)
        subprocess.run(["git", "-C", self.tmp, "commit", "-q", "-m", "init"], check=True)

        entry = MistakesLedger.record_failure("mod err", file_path=fpath, project_root=self.tmp)
        old_head = entry["git_head"]
        self.assertTrue(len(old_head) == 40)

        # Simulate a new commit touching mod.py while keeping content_sha256 check tested via git path
        _write(fpath, "v = 2\n")
        subprocess.run(["git", "-C", self.tmp, "add", "mod.py"], check=True)
        subprocess.run(["git", "-C", self.tmp, "commit", "-q", "-m", "fix mod"], check=True)
        new_head = MistakesLedger._read_git_head(self.tmp)
        self.assertTrue(MistakesLedger._git_file_changed_since(old_head, new_head, "mod.py", self.tmp))
        self.assertEqual(MistakesLedger.revalidate_against_code(self.tmp), 1)


if __name__ == "__main__":
    unittest.main()
