import os
import subprocess
import tempfile
import unittest

from tokensafe import worktree
from tokensafe.graph_engine import GraphEngine


def _git(cwd: str, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


class TestWorktreeDetection(unittest.TestCase):
    def setUp(self):
        worktree.clear_cache()

    def test_linked_worktree_mismatch_and_root_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            main_repo = os.path.join(tmp, "repo")
            os.makedirs(main_repo)
            _git(main_repo, "init", "-b", "main")
            _git(main_repo, "config", "user.email", "test@example.com")
            _git(main_repo, "config", "user.name", "Test")
            with open(os.path.join(main_repo, "app.py"), "w", encoding="utf-8") as f:
                f.write("def main():\n    return 1\n")
            _git(main_repo, "add", ".")
            _git(main_repo, "commit", "-m", "init")

            wt_dir = os.path.join(main_repo, ".claude", "worktrees", "feat")
            os.makedirs(os.path.dirname(wt_dir), exist_ok=True)
            _git(main_repo, "worktree", "add", "-b", "feat", wt_dir)

            sub = os.path.join(wt_dir, "pkg")
            os.makedirs(sub, exist_ok=True)

            # Root lookup from inside nested worktree MUST stop at wt_dir, not main_repo.
            self.assertEqual(
                os.path.realpath(GraphEngine.find_project_root(sub)),
                os.path.realpath(wt_dir),
            )
            self.assertTrue(worktree.is_linked_worktree(wt_dir))
            self.assertFalse(worktree.is_linked_worktree(main_repo))

            mismatch = worktree.detect_worktree_mismatch(wt_dir, main_repo)
            self.assertIsNotNone(mismatch)
            assert mismatch is not None
            self.assertEqual(mismatch.branch, "feat")
            self.assertIn("Worktree mismatch", mismatch.notice)

            # Unrelated repo must NOT trigger mismatch.
            other = os.path.join(tmp, "other")
            os.makedirs(other)
            _git(other, "init", "-b", "main")
            _git(other, "config", "user.email", "test@example.com")
            _git(other, "config", "user.name", "Test")
            with open(os.path.join(other, "x.py"), "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            _git(other, "add", ".")
            _git(other, "commit", "-m", "init")
            self.assertIsNone(worktree.detect_worktree_mismatch(wt_dir, other))


if __name__ == "__main__":
    unittest.main()
