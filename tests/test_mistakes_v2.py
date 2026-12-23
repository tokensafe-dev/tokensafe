import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

from tokensafe.mistakes import MistakesLedger


class TestMistakesLedgerV2(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_m2_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.makedirs(os.path.join(self.tmp, ".tokensafe"), exist_ok=True)
        MistakesLedger._revalidation_ts.clear()

    def _ledger(self):
        return os.path.join(self.tmp, ".tokensafe", "mistakes.jsonl")

    def _write_entries(self, entries):
        with open(self._ledger(), "w", encoding="utf-8") as fh:
            for e in entries:
                fh.write(json.dumps(e) + "\n")

    def test_unanchored_command_and_inline_ttl_decay(self):
        now = time.time()
        self._write_entries([
            {"summary": "Command failed: pnpm install err", "source": "command_failure", "timestamp": now - 3 * 3600, "active": True},
            {"summary": "Command failed: python3 -c boom", "source": "command_failure", "timestamp": now - 45 * 60, "active": True},
            {"summary": "TypeError in auth.py", "source": "manual", "file": "auth.py", "timestamp": now - 24 * 3600, "active": True},
            {"summary": "Command failed: go test timeout", "source": "command_failure", "timestamp": now - 10 * 60, "active": True},
        ])
        prompt = MistakesLedger.get_guard_prompt(project_root=self.tmp, max_items=5, include_team=False)
        self.assertIsNotNone(prompt)
        self.assertNotIn("pnpm install", prompt)
        self.assertNotIn("python3 -c", prompt)
        self.assertIn("auth.py", prompt)
        self.assertIn("go test timeout", prompt)

    def test_command_family_resolves_sibling_command(self):
        MistakesLedger.record_failure(
            summary="Command failed: pnpm install EACCES",
            source="command_failure",
            command="pnpm install",
            project_root=self.tmp,
        )
        resolved = MistakesLedger.resolve_command_failures(
            "CI=true pnpm install --no-frozen-lockfile --store-dir /tmp/store",
            project_root=self.tmp,
        )
        self.assertEqual(resolved, 1)
        active = MistakesLedger.list_mistakes(project_root=self.tmp, active_only=True)
        self.assertEqual(active, [])

    def test_bulk_git_diff_invalidation_on_commit_change(self):
        subprocess.run(["git", "init", "-b", "main", self.tmp], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", self.tmp, "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", self.tmp, "config", "user.name", "Test"], check=True)
        f1 = os.path.join(self.tmp, "service.py")
        open(f1, "w", encoding="utf-8").write("x = 1\n")
        subprocess.run(["git", "-C", self.tmp, "add", "service.py"], check=True)
        subprocess.run(["git", "-C", self.tmp, "commit", "-m", "init"], check=True, stdout=subprocess.DEVNULL)
        old_head = subprocess.check_output(["git", "-C", self.tmp, "rev-parse", "HEAD"], text=True).strip()

        self._write_entries([
            {"summary": "bug in service.py", "source": "manual", "rel_path": "service.py", "git_head": old_head, "active": True},
        ])
        open(f1, "w", encoding="utf-8").write("x = 2\n")
        subprocess.run(["git", "-C", self.tmp, "add", "service.py"], check=True)
        subprocess.run(["git", "-C", self.tmp, "commit", "-m", "fix service"], check=True, stdout=subprocess.DEVNULL)

        changed = MistakesLedger.revalidate_against_code(project_root=self.tmp)
        self.assertEqual(changed, 1)
        rows = [json.loads(ln) for ln in open(self._ledger(), encoding="utf-8") if ln.strip()]
        self.assertFalse(rows[0]["active"])
        self.assertEqual(rows[0]["resolved_reason"], "superseded_by_commit")


if __name__ == "__main__":
    unittest.main()
