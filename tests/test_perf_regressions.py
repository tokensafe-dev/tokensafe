"""Regression tests for the hot-path optimizations: incremental transcript
fold, token-count memo, file-hash memo, delivered-snapshot coalescing is in
test_delivered_pointer, the `git add -A` sensitive-file check, the OUMV
negative scan cache and the merged rg pass in batch search."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tokensafe import history_compactor as hc
from tokensafe.history_compactor import HistoryCompactor
from tokensafe import tokenizer
from tokensafe.tokenizer import TokenCounter, count_tokens
from tokensafe import agent_firewall
from tokensafe.agent_firewall import AgentFirewall
from tokensafe.guard import TokenSafeGuard
from tokensafe.oumv_gateway import OUMVGateway
from tokensafe import batch_search


def _step(role, text, tool=None):
    content = [{"type": "text", "text": text}]
    if tool:
        name, args = tool
        content.append({"type": "tool_use", "name": name, "input": args})
    return json.dumps({"type": role, "message": {"role": role, "content": content}})


def _reference_fold(path, n):
    """The fold computed from scratch, with no incremental state."""
    with HistoryCompactor._fold_lock:
        HistoryCompactor._fold_cache.clear()
    return HistoryCompactor.fold_transcript(path, n)


class TestIncrementalFold(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "t.jsonl")
        env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": os.path.join(self._tmp.name, "data")})
        env.start()
        self.addCleanup(env.stop)
        with HistoryCompactor._fold_lock:
            HistoryCompactor._fold_cache.clear()

    def _lines(self, k):
        lines = []
        for i in range(k):
            lines.append(_step("user", f"Please refactor the module number {i} carefully " + "token budget words " * 200))
            lines.append(_step("assistant", f"Reading file {i}", ("Read", {"file_path": f"/r/src/m{i}.py"})))
            lines.append(_step("assistant", f"Editing file {i}", ("Edit", {"file_path": f"/r/src/m{i}.py"})))
            lines.append(_step("assistant", f"Running tests {i}", ("Bash", {"command": f"pytest -k t{i}"})))
        return lines

    def test_appending_matches_a_fresh_fold(self):
        lines = self._lines(6)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines[:5]) + "\n")
        HistoryCompactor.fold_transcript(self.path, 5)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines[5:]) + "\n")
        incremental = HistoryCompactor.fold_transcript(self.path, len(lines))
        self.assertIsNotNone(incremental[0])
        self.assertEqual(incremental, _reference_fold(self.path, len(lines)))
        self.assertEqual(HistoryCompactor.transcript_turns(self.path), len(lines))

    def test_only_new_bytes_are_parsed(self):
        lines = self._lines(4)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        HistoryCompactor.transcript_turns(self.path)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(_step("user", "one more prompt that is long enough") + "\n")
        calls = []
        real = hc._apply_transcript_line
        with patch.object(hc, "_apply_transcript_line", side_effect=lambda st, ln: (calls.append(ln), real(st, ln))):
            self.assertEqual(HistoryCompactor.transcript_turns(self.path), len(lines) + 1)
        self.assertEqual(len([c for c in calls if c.strip()]), 1)

    def test_rewritten_file_is_read_again(self):
        lines = self._lines(5)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        HistoryCompactor.fold_transcript(self.path, len(lines))
        # Prune-style rewrite in place: drop early lines, keep the inode.
        with open(self.path, "r+", encoding="utf-8") as f:
            f.seek(0)
            f.truncate()
            f.write("\n".join(lines[8:]) + "\n" + "\n".join(lines[:2]) + "\n")
        got = HistoryCompactor.fold_transcript(self.path, 20)
        self.assertEqual(got, _reference_fold(self.path, 20))

    def test_partial_last_line_counts_but_is_not_cached(self):
        lines = self._lines(4)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))  # no trailing newline
        self.assertEqual(HistoryCompactor.transcript_turns(self.path), len(lines))
        with open(self.path, "a", encoding="utf-8") as f:
            f.write("\n" + lines[0] + "\n")
        self.assertEqual(HistoryCompactor.transcript_turns(self.path), len(lines) + 1)
        self.assertEqual(
            HistoryCompactor.fold_transcript(self.path, 99), _reference_fold(self.path, 99)
        )

    def test_state_persists_across_processes(self):
        lines = self._lines(4)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        HistoryCompactor.transcript_turns(self.path, persist=True)
        with HistoryCompactor._fold_lock:
            HistoryCompactor._fold_cache.clear()  # a new hook process
        with patch.object(hc, "_apply_transcript_line") as apply:
            self.assertEqual(HistoryCompactor.transcript_turns(self.path, persist=True), len(lines))
        apply.assert_not_called()

    def test_measure_matches_fold_mass(self):
        lines = self._lines(3)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        _ledger, orig, _f, _s = HistoryCompactor.fold_transcript(self.path, 12)
        self.assertEqual(HistoryCompactor.measure_transcript(self.path), orig)

    def test_digest_matches_the_step_based_builder(self):
        lines = self._lines(3)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        _l, _o, _f, stats = HistoryCompactor.fold_transcript(self.path, 12)
        steps = [json.loads(ln) for ln in lines]
        _text, digest = HistoryCompactor.build_orientation_digest(
            steps, {"m0.py", "m1.py", "m2.py"}, {"m0.py", "m1.py", "m2.py"}, ["pytest"]
        )
        self.assertEqual(stats["orientation_digest"], digest)


class TestTokenMemo(unittest.TestCase):
    def test_memo_returns_the_same_count_without_recounting(self):
        text = "def handler(request):\n    return compute(request)  # x\n" * 40
        expected = TokenCounter._count_uncached(text, tokenizer._get_tiktoken_encoding())
        with tokenizer._MEMO_LOCK:
            tokenizer._MEMO.clear()
        self.assertEqual(count_tokens(text), expected)
        with patch.object(TokenCounter, "_count_uncached", side_effect=AssertionError("recounted")):
            self.assertEqual(count_tokens(text), expected)

    def test_memo_is_bounded(self):
        with tokenizer._MEMO_LOCK:
            tokenizer._MEMO.clear()
        with patch.object(tokenizer, "_MEMO_MAX", 5):
            for i in range(20):
                count_tokens(f"{i} " + "x" * tokenizer._MEMO_MIN_CHARS)
            self.assertLessEqual(len(tokenizer._MEMO), 5)


class TestFileHashMemo(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "a.py")
        with open(self.path, "w") as f:
            f.write("aaaa")

    def test_same_size_rewrite_with_restored_mtime_is_rehashed(self):
        first = AgentFirewall._file_content_hash(self.path)
        st = os.stat(self.path)
        time.sleep(0.01)
        with open(self.path, "w") as f:
            f.write("bbbb")
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertNotEqual(AgentFirewall._file_content_hash(self.path), first)

    def test_unchanged_file_is_hashed_once(self):
        AgentFirewall._file_content_hash(self.path)
        with patch.object(agent_firewall.hashlib, "sha256", side_effect=AssertionError("rehashed")):
            AgentFirewall._file_content_hash(self.path)

    def test_missing_file(self):
        self.assertEqual(AgentFirewall._file_content_hash(self.path + ".none"), "")


@unittest.skipUnless(shutil.which("git"), "git not installed")
class TestGitAddSensitiveCheck(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        self._git("init", "-q")
        self._git("config", "user.email", "t@example.invalid")
        self._git("config", "user.name", "t")
        self._write("app.py", "x = 1\n")
        self._git("add", "app.py")
        self._git("commit", "-q", "-m", "init")

    def _git(self, *args):
        subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True)

    def _write(self, rel, text):
        path = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def find(self):
        with patch.object(TokenSafeGuard, "_load_gitignore_patterns", side_effect=AssertionError("fallback walk")):
            return TokenSafeGuard._find_unignored_sensitive_file(self.repo)

    def test_untracked_env_is_found_even_in_a_subdir(self):
        self._write("svc/.env", "K=v\n")
        self.assertEqual(self.find(), "svc/.env")

    def test_ignored_env_is_not_found(self):
        self._write(".gitignore", ".env\n")
        self._write(".env", "K=v\n")
        self.assertIsNone(self.find())

    def test_tracked_env_only_counts_when_changed(self):
        self._write(".env", "K=v\n")
        self._git("add", "-f", ".env")
        self._git("commit", "-q", "-m", "env")
        self.assertIsNone(self.find())
        self._write(".env", "K=changed\n")
        self.assertEqual(self.find(), ".env")

    def test_example_files_are_not_sensitive(self):
        self._write(".env.example", "K=\n")
        self.assertIsNone(self.find())


class TestOumvNegativeCache(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        saved = dict(OUMVGateway._workspace_states)
        self.addCleanup(lambda: (OUMVGateway._workspace_states.clear(), OUMVGateway._workspace_states.update(saved)))
        OUMVGateway._workspace_states.clear()

    def test_no_runtime_is_not_reprobed_on_every_call(self):
        with patch.object(OUMVGateway, "_probe_candidates", return_value=None) as probe:
            for _ in range(5):
                self.assertEqual(OUMVGateway.get_endpoints(self._tmp.name), (None, None))
        self.assertEqual(probe.call_count, 2)  # one scan: frontend + backend


class TestMergedRgPass(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        with open(os.path.join(self.root, "a.py"), "w") as f:
            f.write("alpha = 1\nBeta = alpha\nfoobar()\n")
        with open(os.path.join(self.root, "b.py"), "w") as f:
            f.write("beta()\n" * 30)

    def test_group_key(self):
        key = batch_search._rg_group_key
        self.assertIsNotNone(key({"pattern": "x"}, self.root))
        self.assertIsNone(key({"pattern": "x", "type": "regex"}, self.root))
        self.assertIsNone(key({"pattern": ""}, self.root))
        self.assertIsNone(key({"pattern": "x", "path": "missing"}, self.root))
        self.assertNotEqual(key({"pattern": "x"}, self.root), key({"pattern": "x", "case_sensitive": True}, self.root))

    def test_text_queries_share_one_pass(self):
        queries = [{"pattern": "alpha"}, {"pattern": "beta"}, {"pattern": "x", "type": "regex"}]
        fake = [([{"file": "a.py", "line": 1, "content": "alpha = 1"}], {}), ([], {})]
        with patch.object(batch_search.shutil, "which", return_value="/usr/bin/rg"), \
                patch.object(batch_search, "_run_rg_text_group", return_value=fake) as group, \
                patch.object(batch_search, "_run_rg_query", return_value=[]) as single:
            res = batch_search.execute_batch_search(queries, cwd=self.root)
        group.assert_called_once()
        self.assertEqual(single.call_count, 1)  # only the regex query
        self.assertEqual(res["results"][0]["matches"][0]["file"], "a.py")
        self.assertEqual(res["results"][0]["source"], "ripgrep")

    def test_failed_group_falls_back_per_query(self):
        queries = [{"pattern": "alpha"}, {"pattern": "beta"}]
        with patch.object(batch_search.shutil, "which", return_value="/usr/bin/rg"), \
                patch.object(batch_search, "_run_rg_text_group", return_value=None), \
                patch.object(batch_search, "_run_rg_query", return_value=None):
            res = batch_search.execute_batch_search(queries, cwd=self.root)
        self.assertEqual([r["source"] for r in res["results"]], ["python", "python"])
        self.assertEqual(res["results"][0]["count"], 2)

    @unittest.skipUnless(shutil.which("rg"), "ripgrep not installed")
    def test_merged_pass_matches_single_queries(self):
        pats = ["alpha", "beta", "foo", "foobar"]
        group = batch_search._run_rg_text_group(pats, self.root, max_results=[25, 5, 25, 25])
        self.assertIsNotNone(group)
        for pat, (matches, stats) in zip(pats, group):
            single = batch_search._run_rg_query(pat, self.root, max_results=25 if pat != "beta" else 5)
            key = lambda m: (m["file"], m["line"])
            if pat == "beta":
                self.assertEqual(len(matches), 5)
                self.assertEqual(stats.get("stopped_reason"), "max_results")
            else:
                self.assertEqual(sorted(matches, key=key), sorted(single, key=key))


if __name__ == "__main__":
    unittest.main()
