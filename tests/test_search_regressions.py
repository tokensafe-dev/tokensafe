"""Regressions for the scoped_search text path (batch_search + ScopedSearch).

1. ripgrep output was split with a greedy `^(.*):(\\d+):(.*)$`, so a matched line
   holding `10:30:45` moved part of the text into the path and the line number.
2. The pure-Python fallback opened FIFOs (blocking forever), had no byte or file
   caps, and ran on after the caller's timeout.
3. An identifier query that found a declaration hid every usage and mention.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from tokensafe import batch_search
from tokensafe.batch_search import (
    SearchBudget,
    _parse_rg_json,
    _read_regular_file,
    _run_python_text_search,
    _run_rg_query,
    execute_batch_search,
)


def _rg_match(path, line_number, text):
    return json.dumps({
        "type": "match",
        "data": {
            "path": {"text": path},
            "lines": {"text": text + "\n"},
            "line_number": line_number,
            "absolute_offset": 0,
            "submatches": [],
        },
    })


_REAL_WHICH = shutil.which


def _which_without_rg(name, *args, **kwargs):
    if name == "rg":
        return None
    return _REAL_WHICH(name, *args, **kwargs)


class _TempWorkspace(unittest.TestCase):
    def setUp(self):
        self.ws = os.path.realpath(tempfile.mkdtemp(prefix="tokensafe_search_reg_"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)

    def _write(self, rel, content):
        path = os.path.join(self.ws, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        mode = "wb" if isinstance(content, bytes) else "w"
        with open(path, mode) as handle:
            handle.write(content)
        return path


class RipgrepParseTest(_TempWorkspace):
    def test_colons_in_the_matched_text_do_not_shift_the_split(self):
        out = _rg_match(os.path.join(self.ws, "logs", "app.py"), 7, "started at 10:30:45 ok")
        matches = _parse_rg_json(out, self.ws)
        self.assertEqual(matches, [{
            "file": os.path.join("logs", "app.py"),
            "line": 7,
            "content": "started at 10:30:45 ok",
        }])

    def test_colons_in_the_path_and_digits_after_them(self):
        weird = os.path.join(self.ws, "a:12:b.txt")
        out = "\n".join([
            json.dumps({"type": "begin", "data": {"path": {"text": weird}}}),
            _rg_match(weird, 3, "x 1:2:3 y"),
            json.dumps({"type": "summary", "data": {}}),
        ])
        matches = _parse_rg_json(out, self.ws)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["file"], "a:12:b.txt")
        self.assertEqual(matches[0]["line"], 3)
        self.assertEqual(matches[0]["content"], "x 1:2:3 y")

    def test_non_utf8_paths_arrive_as_base64_bytes(self):
        import base64
        raw = os.path.join(self.ws, "f.py").encode()
        out = json.dumps({"type": "match", "data": {
            "path": {"bytes": base64.b64encode(raw).decode()},
            "lines": {"bytes": base64.b64encode(b"t = '10:30'\n").decode()},
            "line_number": 2,
        }})
        matches = _parse_rg_json(out, self.ws)
        self.assertEqual(matches[0]["file"], "f.py")
        self.assertEqual(matches[0]["content"], "t = '10:30'")

    def test_run_rg_query_uses_json_output(self):
        out = _rg_match(os.path.join(self.ws, "m.py"), 4, "when = '10:30:45'")
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        with mock.patch.object(batch_search.shutil, "which", return_value="/fake/rg"), \
                mock.patch.object(batch_search.subprocess, "run", side_effect=fake_run):
            matches = _run_rg_query("10:30", self.ws)
        self.assertIn("--json", seen["cmd"])
        self.assertEqual(matches, [{"file": "m.py", "line": 4, "content": "when = '10:30:45'"}])

    def test_an_rg_timeout_keeps_the_streamed_matches(self):
        out = (_rg_match(os.path.join(self.ws, "m.py"), 1, "hit 10:30") + "\n" + '{"type":"mat').encode()

        def fake_run(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"), output=out)

        stats = {}
        with mock.patch.object(batch_search.shutil, "which", return_value="/fake/rg"), \
                mock.patch.object(batch_search.subprocess, "run", side_effect=fake_run):
            matches = _run_rg_query("hit", self.ws, stats=stats)
        self.assertEqual(stats.get("stopped_reason"), "time_budget")
        self.assertEqual([m["line"] for m in matches], [1])

    @unittest.skipUnless(_REAL_WHICH("rg"), "ripgrep is not installed")
    def test_real_ripgrep_with_a_time_in_the_line(self):
        self._write("clock.py", "ALARM = '10:30:45'\n")
        matches = _run_rg_query("ALARM", self.ws)
        self.assertEqual(matches, [{"file": "clock.py", "line": 1, "content": "ALARM = '10:30:45'"}])


class PythonFallbackLimitsTest(_TempWorkspace):
    def _batch_without_rg(self, queries, **kwargs):
        with mock.patch.object(batch_search.shutil, "which", side_effect=_which_without_rg):
            return execute_batch_search(queries, cwd=self.ws, **kwargs)

    def _run_bounded(self, fn, limit=10.0):
        """Runs fn in a thread so a regression fails the test instead of hanging it."""
        box = {}
        worker = threading.Thread(target=lambda: box.setdefault("res", fn()), daemon=True)
        worker.start()
        worker.join(limit)
        self.assertFalse(worker.is_alive(), "search hung")
        return box["res"]

    @unittest.skipIf(sys.platform.startswith("win") or not hasattr(os, "mkfifo"), "FIFOs are POSIX-only")
    def test_a_fifo_in_the_tree_is_skipped_not_opened(self):
        self._write("real.py", "needle = 1\n")
        fifo = os.path.join(self.ws, "pipe.py")
        os.mkfifo(fifo)
        res = self._run_bounded(lambda: self._batch_without_rg([{"pattern": "needle", "type": "text"}]))
        q = res["results"][0]
        self.assertNotIn("error", q)
        self.assertEqual([m["file"] for m in q["matches"]], ["real.py"])
        self.assertEqual(q["source"], "python")
        self.assertFalse(q["partial"])

    @unittest.skipIf(sys.platform.startswith("win") or not hasattr(os, "mkfifo"), "FIFOs are POSIX-only")
    def test_a_fifo_named_as_the_target_does_not_block(self):
        fifo = os.path.join(self.ws, "pipe.txt")
        os.mkfifo(fifo)
        self.assertIsNone(self._run_bounded(lambda: _read_regular_file(fifo, 1024)))
        res = self._run_bounded(lambda: self._batch_without_rg(
            [{"pattern": "x", "type": "text", "path": "pipe.txt"}]))
        self.assertEqual(res["results"][0]["count"], 0)

    def test_per_file_cap_cuts_a_large_file(self):
        self._write("big.txt", "a\n" * 600 + "needle\n")
        stats = {}
        matches = _run_python_text_search("needle", self.ws, stats=stats, max_file_bytes=1000)
        self.assertEqual(matches, [])
        self.assertEqual(stats["files_cut"], 1)
        self.assertEqual(stats["bytes_scanned"], 1000)

    def test_total_byte_and_file_caps_stop_the_walk(self):
        for idx in range(6):
            self._write(f"f{idx}.txt", "x" * 100 + "\n")
        stats = {}
        _run_python_text_search("needle", self.ws, stats=stats, max_total_bytes=250)
        self.assertEqual(stats["stopped_reason"], "byte_budget")
        self.assertLessEqual(stats["bytes_scanned"], 250)
        stats = {}
        _run_python_text_search("needle", self.ws, stats=stats, max_files=2)
        self.assertEqual(stats["stopped_reason"], "file_budget")
        self.assertEqual(stats["scanned_files"], 2)

    def test_an_expired_budget_stops_before_reading(self):
        self._write("a.py", "needle\n")
        budget = SearchBudget(0)
        stats = {}
        self.assertEqual(_run_python_text_search("needle", self.ws, budget=budget, stats=stats), [])
        self.assertEqual(stats["stopped_reason"], "time_budget")
        self.assertEqual(stats["scanned_files"], 0)

    def test_the_batch_deadline_reports_partial_and_stops_its_workers(self):
        for idx in range(200):
            self._write(f"d/f{idx:03d}.py", "nothing here\n")
        real_read = batch_search._read_regular_file
        calls = []

        def slow_read(path, limit):
            calls.append(path)
            time.sleep(0.02)
            return real_read(path, limit)

        before = set(threading.enumerate())
        start = time.monotonic()
        with mock.patch.object(batch_search, "_read_regular_file", side_effect=slow_read):
            res = self._batch_without_rg(
                [{"pattern": "needle", "type": "text"}, {"pattern": "absent", "type": "text"}],
                deadline_s=0.3,
            )
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, 0.3 + batch_search._DEADLINE_GRACE_SECONDS + 0.5)
            for q in res["results"]:
                self.assertTrue(q["partial"], q)
                self.assertEqual(q["stopped_reason"], "time_budget")
            self.assertIn("_coverage:", res["summary_md"])
            self.assertIn("partial: deadline reached", res["summary_md"])
            # Workers check the shared deadline themselves: none keeps reading.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                extra = [t for t in threading.enumerate() if t not in before and t.is_alive()]
                if not extra:
                    break
                time.sleep(0.02)
            self.assertEqual(extra, [])
            settled = len(calls)
            time.sleep(0.1)
            self.assertEqual(len(calls), settled)
        self.assertLess(len(calls), 400)

    def test_rg_missing_and_complete_search_reports_no_caps(self):
        self._write("a.py", "needle 10:30:45\n")
        res = self._batch_without_rg([{"pattern": "needle", "type": "text"}])
        q = res["results"][0]
        self.assertEqual(q["matches"], [{"file": "a.py", "line": 1, "content": "needle 10:30:45"}])
        self.assertFalse(q["partial"])
        self.assertFalse(q["truncated"])
        self.assertNotIn("_partial", res["summary_md"])


class DeclarationKeepsTextMatchesTest(_TempWorkspace):
    def setUp(self):
        super().setUp()
        self._env = {k: os.environ.get(k) for k in ("TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH")}
        os.makedirs(os.path.join(self.ws, ".git"), exist_ok=True)
        data = os.path.join(self.ws, "_data")
        os.makedirs(data, exist_ok=True)
        os.environ["TOKENSAFE_DATA_DIR"] = data
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(data, "metrics.db")
        self._write("src/totals.ts", "export function computeGrandTotal(xs: number[]) {\n  return 0;\n}\n")
        self._write("src/cart.ts", "import { computeGrandTotal } from './totals';\nconst t = computeGrandTotal([1]);\n")
        self._write("src/messages.ts", "export const MSG = \"computeGrandTotal failed\";\n")

    def tearDown(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _search(self, **kwargs):
        from tokensafe.graph_engine import GraphEngine
        from tokensafe.scoped_search import ScopedSearch
        GraphEngine.get_instance(self.ws).scan(force=True)
        return ScopedSearch.search("computeGrandTotal", project_path=self.ws, **kwargs)

    def test_declaration_first_then_usages_and_mentions(self):
        res = self._search()
        self.assertEqual(res["source"], "graph_symbol_index", res["markdown"])
        first = res["matches"][0]
        self.assertEqual((first["file"], first["line"]), ("src/totals.ts", 1))
        self.assertTrue(first.get("declaration"))
        rest = [(m["file"], m["line"]) for m in res["matches"][1:]]
        self.assertIn(("src/cart.ts", 2), rest)
        self.assertIn(("src/messages.ts", 1), rest)
        # The declaration line is not repeated as a text hit.
        self.assertNotIn(("src/totals.ts", 1), rest)
        self.assertEqual(res["declaration_matches"], 1)
        self.assertEqual(res["text_matches"], len(rest))
        self.assertIn("src/cart.ts", res["markdown"])
        self.assertIn("declaration(s) first", res["markdown"])

    def test_merged_results_respect_max_results(self):
        res = self._search(max_results=2)
        self.assertEqual(len(res["matches"]), 2)
        self.assertTrue(res["matches"][0].get("declaration"))
        self.assertTrue(res["truncated"])


if __name__ == "__main__":
    unittest.main()
