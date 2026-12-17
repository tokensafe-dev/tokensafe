"""Regressions: exact version stamps, per-root read cache keys, verify="auto" test selection.

1. `if_modified_since` treated a file restored with an OLDER mtime (git checkout,
   backup restore) as unchanged, and compared at one-second precision.
2. The delivered/pointer read cache was keyed by a path rebuilt from the session
   root (ignoring the call's `root`), so a read in worktree B was recorded under
   worktree A's file and served there as a pointer hit.
3. `verify="auto"` passed edited SOURCES to pytest, which collected nothing
   (exit 5) and was reported as a failed verification.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

import tokensafe.mcp_server as mcp
from tokensafe.batch_editor import (
    detect_verify_command,
    execute_batch_edits,
    resolve_auto_verify,
)
from tokensafe.superseded import _extract_paths_from_args


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _python3_has_pytest() -> bool:
    """Whether the `python3` the verifier spawns can import pytest.

    `import pytest` in this process answers a different question: the suite may
    run under a venv that has pytest while the verify command names the system
    `python3`, and the test then asserted exit 5 against "No module named
    pytest" (exit 1).
    """
    python3 = shutil.which("python3")
    if not python3:
        return False
    try:
        return subprocess.run(
            [python3, "-m", "pytest", "--version"],
            capture_output=True, text=True, timeout=60,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class _IsolatedState(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ts_regress_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        data = os.path.join(self.tmp, "data")
        env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": data,
            "TOKENSAFE_DB_PATH": os.path.join(data, "metrics.db"),
        })
        env.start()
        self.addCleanup(env.stop)
        session = patch.object(mcp, "_mcp_session_id", return_value="regress-session")
        session.start()
        self.addCleanup(session.stop)
        mcp._IN_PROCESS_DELIVERED.clear()
        mcp._DELIVERED_SESSION = ""
        self.addCleanup(mcp._IN_PROCESS_DELIVERED.clear)

    def _read(self, args):
        res = mcp.handle_tool_call("smart_read_file", args)
        return "".join(p.get("text", "") for p in res.get("content") or [])


class TestIfModifiedSinceIsExact(_IsolatedState):
    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.tmp, "sample.py")
        _write(self.path, "def hello():\n    return 42\n")
        # A fixed mtime with a sub-second part, well in the past.
        self.mtime_ns = 1_700_000_000_123_456_789
        os.utime(self.path, ns=(self.mtime_ns, self.mtime_ns))

    def test_exact_ns_stamp_is_unchanged(self):
        text = self._read({"path": self.path, "if_modified_since": str(self.mtime_ns)})
        self.assertIn("[TS: unchanged]", text)
        # The stub hands out an exact version token: mtime_ns plus size.
        size = os.path.getsize(self.path)
        self.assertIn(f"version {self.mtime_ns}:{size}", text)

    def test_restored_file_with_older_mtime_is_not_unchanged(self):
        stamp = str(self.mtime_ns)
        _write(self.path, "def hello():\n    return 7\n")
        older = self.mtime_ns - 3_600 * 1_000_000_000
        os.utime(self.path, ns=(older, older))
        text = self._read({"path": self.path, "if_modified_since": stamp})
        self.assertNotIn("[TS: unchanged]", text)
        self.assertIn("return 7", text)

    def test_older_iso_stamp_on_a_restored_file_is_not_unchanged(self):
        iso = datetime.fromtimestamp(self.mtime_ns // 1_000_000_000).isoformat(timespec="seconds")
        older = self.mtime_ns - 10 * 1_000_000_000
        os.utime(self.path, ns=(older, older))
        text = self._read({"path": self.path, "if_modified_since": iso})
        self.assertIn("def hello", text)

    def test_sub_second_change_is_seen_with_a_ns_stamp(self):
        stamp = str(self.mtime_ns)
        later = self.mtime_ns + 1_000  # same second, 1 microsecond later
        os.utime(self.path, ns=(later, later))
        text = self._read({"path": self.path, "if_modified_since": stamp})
        self.assertNotIn("[TS: unchanged]", text)

    def test_second_precision_iso_still_matches_its_own_second(self):
        iso = datetime.fromtimestamp(self.mtime_ns // 1_000_000_000).isoformat(timespec="seconds")
        text = self._read({"path": self.path, "if_modified_since": iso})
        self.assertIn("[TS: unchanged]", text)

    def test_microsecond_iso_compares_at_microsecond_precision(self):
        exact = datetime.fromtimestamp(self.mtime_ns // 1_000_000_000).replace(
            microsecond=(self.mtime_ns // 1_000) % 1_000_000
        )
        self.assertIn("[TS: unchanged]", self._read({
            "path": self.path, "if_modified_since": exact.isoformat(timespec="microseconds"),
        }))
        later = self.mtime_ns + 5_000  # +5 microseconds
        os.utime(self.path, ns=(later, later))
        self.assertNotIn("[TS: unchanged]", self._read({
            "path": self.path, "if_modified_since": exact.isoformat(timespec="microseconds"),
        }))

    def test_unchanged_stub_mtime_carries_utc_offset(self):
        text = self._read({"path": self.path, "if_modified_since": str(self.mtime_ns)})
        match = re.search(r"mtime ([^,]+),", text)
        self.assertIsNotNone(match, text)
        stamp = match.group(1)
        self.assertTrue(stamp.endswith("+00:00"), stamp)
        # The offset-bearing stamp round-trips as the same (unchanged) version.
        again = self._read({"path": self.path, "if_modified_since": stamp})
        self.assertIn("[TS: unchanged]", again)

    def test_version_token_checks_the_size(self):
        size = os.path.getsize(self.path)
        self.assertIn("[TS: unchanged]", self._read({
            "path": self.path, "if_modified_since": f"{self.mtime_ns}:{size}",
        }))
        text = self._read({"path": self.path, "if_modified_since": f"{self.mtime_ns}:{size + 1}"})
        self.assertNotIn("[TS: unchanged]", text)

    def test_parser_accepts_iso_and_integer_forms(self):
        self.assertEqual(mcp._parse_if_modified_since(str(self.mtime_ns)), (self.mtime_ns, 1, None))
        self.assertEqual(mcp._parse_if_modified_since("1700000000"), (1_700_000_000 * 10**9, 10**9, None))
        self.assertEqual(mcp._parse_if_modified_since("1700000000123"), (1_700_000_000_123 * 10**6, 10**6, None))
        self.assertEqual(mcp._parse_if_modified_since("123:45"), (123, 1, 45))
        parsed = mcp._parse_if_modified_since("2023-11-14T22:13:20.5+00:00")
        self.assertEqual(parsed, (1_700_000_000_500_000_000, 10**8, None))
        self.assertEqual(
            mcp._parse_if_modified_since("2023-11-14T22:13:20Z"),
            (1_700_000_000 * 10**9, 10**9, None),
        )
        self.assertIsNone(mcp._parse_if_modified_since("not a stamp"))

    def test_diff_since_time_stamp_is_exact_too(self):
        stamp = str(self.mtime_ns)
        older = self.mtime_ns - 3_600 * 1_000_000_000
        _write(self.path, "def hello():\n    return 9\n")
        os.utime(self.path, ns=(older, older))
        text = self._read({"path": self.path, "diff_since": stamp})
        self.assertNotIn("[TS: unchanged]", text)


class TestReadCacheIsKeyedPerRoot(_IsolatedState):
    def setUp(self):
        super().setUp()
        self.root_a = os.path.join(self.tmp, "A")
        self.root_b = os.path.join(self.tmp, "B")
        for root, tag in ((self.root_a, "alpha"), (self.root_b, "beta")):
            body = f"def {tag}_fn():\n    return '{tag}'\n" + "\n".join(
                f"def {tag}_{i}(): return {i}" for i in range(40)
            )
            _write(os.path.join(root, "app.py"), body)
        for target, value in (("_workspace_root", self.root_a), ("_client_supports_pointers", True)):
            p = patch.object(mcp, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def test_a_read_in_root_b_is_not_a_pointer_hit_in_root_a(self):
        first = self._read({"path": "app.py", "root": self.root_b})
        self.assertIn("beta_fn", first)
        in_a = self._read({"path": "app.py"})
        self.assertNotIn("Pointer Hit", in_a)
        self.assertIn("alpha_fn", in_a)
        self.assertNotIn("beta_fn", in_a)

    def test_the_delivered_key_is_the_file_actually_read(self):
        self._read({"path": "app.py", "root": self.root_b})
        keys = {key[0] for key in mcp._IN_PROCESS_DELIVERED}
        self.assertIn(os.path.join(self.root_b, "app.py"), keys)
        self.assertNotIn(os.path.join(self.root_a, "app.py"), keys)

    def test_a_repeat_read_in_the_same_root_still_points(self):
        self._read({"path": "app.py", "root": self.root_b})
        again = self._read({"path": "app.py", "root": self.root_b})
        self.assertIn("Pointer Hit", again)

    def test_superseded_pruning_resolves_paths_against_the_call_root(self):
        in_b = _extract_paths_from_args({"path": "app.py", "root": self.root_b})
        in_a = _extract_paths_from_args({"path": "app.py", "cwd": self.root_a})
        self.assertEqual(in_b, [os.path.join(self.root_b, "app.py")])
        self.assertNotEqual(in_a, in_b)
        edits = _extract_paths_from_args({"cwd": self.root_a, "edits": [{"path": "app.py"}]})
        self.assertEqual(edits, [os.path.join(self.root_a, "app.py")])


class TestVerifyAutoSelectsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ts_verify_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # Test selection is under test here, not whether this machine has pytest.
        pytest_present = patch("tokensafe.project_commands._python_module_available", return_value=True)
        pytest_present.start()
        self.addCleanup(pytest_present.stop)
        batch_pytest_present = patch("tokensafe.batch_editor._python_module_available", return_value=True)
        batch_pytest_present.start()
        self.addCleanup(batch_pytest_present.stop)
        _write(os.path.join(self.tmp, "pyproject.toml"), "[project]\nname = 'demo'\n")
        _write(os.path.join(self.tmp, "pkg", "__init__.py"), "")
        _write(os.path.join(self.tmp, "pkg", "calc.py"), "def add(a, b):\n    return a + b\n")
        _write(os.path.join(self.tmp, "pkg", "orphan.py"), "VALUE = 1\n")
        _write(
            os.path.join(self.tmp, "tests", "test_calc.py"),
            "from pkg.calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        )

    def test_a_source_maps_to_its_test_file(self):
        argv = detect_verify_command(self.tmp, files=["pkg/calc.py"])
        self.assertEqual(argv, ["python3", "-m", "pytest", "-q", "tests/test_calc.py"])
        self.assertNotIn("pkg/calc.py", argv)

    def test_an_edited_test_runs_itself(self):
        argv = detect_verify_command(self.tmp, files=["tests/test_calc.py"])
        self.assertEqual(argv, ["python3", "-m", "pytest", "-q", "tests/test_calc.py"])

    def test_sibling_and_suffix_conventions_map(self):
        _write(os.path.join(self.tmp, "pkg", "util.py"), "X = 1\n")
        _write(os.path.join(self.tmp, "pkg", "util_test.py"), "def test_x():\n    pass\n")
        _write(os.path.join(self.tmp, "pkg", "io.py"), "Y = 1\n")
        _write(os.path.join(self.tmp, "tests", "pkg", "test_io.py"), "def test_y():\n    pass\n")
        self.assertEqual(
            detect_verify_command(self.tmp, files=["pkg/util.py", "pkg/io.py"]),
            ["python3", "-m", "pytest", "-q", "pkg/util_test.py", "tests/pkg/test_io.py"],
        )

    def test_nothing_maps_skips_with_a_clear_note(self):
        argv, note = resolve_auto_verify(self.tmp, files=["pkg/orphan.py"])
        self.assertIsNone(argv)
        self.assertIn("no test file maps", note)
        self.assertIn("pkg/orphan.py", note)

    def test_partial_mapping_runs_the_mapped_tests_and_names_the_rest(self):
        argv, note = resolve_auto_verify(self.tmp, files=["pkg/calc.py", "pkg/orphan.py"])
        self.assertEqual(argv[-1], "tests/test_calc.py")
        self.assertNotIn("pkg/orphan.py", argv)
        self.assertIn("pkg/orphan.py", note)

    def test_conftest_or_non_python_edits_run_the_whole_suite(self):
        _write(os.path.join(self.tmp, "conftest.py"), "")
        self.assertEqual(detect_verify_command(self.tmp, files=["conftest.py"]), ["python3", "-m", "pytest", "-q"])
        self.assertEqual(detect_verify_command(self.tmp, files=["README.md"]), ["python3", "-m", "pytest", "-q"])
        self.assertEqual(detect_verify_command(self.tmp), ["python3", "-m", "pytest", "-q"])

    def test_other_runners_are_unchanged(self):
        go = os.path.join(self.tmp, "gomod")
        _write(os.path.join(go, "go.mod"), "module demo\n")
        self.assertEqual(detect_verify_command(go, files=["svc/handler.go"]), ["go", "test", "./svc"])
        node = os.path.join(self.tmp, "node")
        _write(os.path.join(node, "package.json"), '{"scripts": {"test": "vitest run"}}')
        self.assertEqual(detect_verify_command(node, files=["src/a.ts"]), ["npm", "test", "--silent"])

    def test_unmapped_edit_is_reported_unverified_not_failed(self):
        edits = [{"path": "pkg/orphan.py", "hunks": [{"target": "VALUE = 1", "replacement": ["VALUE = 2"]}]}]
        res = execute_batch_edits(edits=edits, verify="auto", cwd=self.tmp)
        self.assertTrue(res["success"])
        self.assertIsNone(res["verify"]["passed"])
        self.assertIn("no test file maps", res["verify"]["note"])
        with open(os.path.join(self.tmp, "pkg", "orphan.py"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "VALUE = 2\n")

    @unittest.skipUnless(shutil.which("python3"), "python3 not on PATH")
    def test_pytest_exit_5_is_no_tests_collected_not_a_failure(self):
        if not _python3_has_pytest():
            self.skipTest("python3 cannot import pytest")
        # An explicit command that collects nothing: pytest exits 5.
        _write(os.path.join(self.tmp, "tests", "test_empty.py"), "VALUE = 0\n")
        edits = [{"path": "pkg/orphan.py", "hunks": [{"target": "VALUE = 1", "replacement": ["VALUE = 3"]}]}]
        res = execute_batch_edits(
            edits=edits,
            verify="python3 -m pytest -q tests/test_empty.py",
            strict_verify=True,
            cwd=self.tmp,
        )
        self.assertEqual(res["verify"]["exit_code"], 5, res["verify"].get("output"))
        self.assertIsNone(res["verify"]["passed"])
        self.assertTrue(res["verify"]["no_tests_collected"])
        self.assertTrue(res["success"])
        self.assertFalse(res.get("rolled_back", False))
        with open(os.path.join(self.tmp, "pkg", "orphan.py"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "VALUE = 3\n")

    def test_pytest_exit_5_from_auto_is_unverified_without_pytest_installed(self):
        import subprocess

        calls = []

        from tokensafe.proc_run import ProcResult

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            return ProcResult("exited", 5, "no tests ran in 0.01s\n", "", 0.01, 0)

        edits = [{"path": "pkg/calc.py", "hunks": [{"target": "return a + b", "replacement": ["return (a + b)"]}]}]
        with patch("tokensafe.proc_run.run_cancellable", side_effect=fake_run):
            res = execute_batch_edits(edits=edits, verify="auto", strict_verify=True, cwd=self.tmp)
        self.assertEqual(calls, [["python3", "-m", "pytest", "-q", "tests/test_calc.py"]])
        self.assertTrue(res["success"])
        self.assertIsNone(res["verify"]["passed"])
        self.assertTrue(res["verify"]["no_tests_collected"])
        self.assertFalse(res.get("rolled_back", False))

    def test_a_real_failure_is_still_a_failure(self):
        import subprocess

        from tokensafe.proc_run import ProcResult

        def fake_run(argv, **kwargs):
            return ProcResult("exited", 1, "1 failed\n", "", 0.01, 0)

        edits = [{"path": "pkg/calc.py", "hunks": [{"target": "return a + b", "replacement": ["return a - b"]}]}]
        with patch("tokensafe.proc_run.run_cancellable", side_effect=fake_run):
            res = execute_batch_edits(edits=edits, verify="auto", cwd=self.tmp)
        self.assertFalse(res["success"])
        self.assertIs(res["verify"]["passed"], False)

    def test_unittest_exit_5_is_no_tests_ran(self):
        if sys.version_info < (3, 12):
            self.skipTest("unittest exits 5 for no tests only on Python 3.12+")
        os.makedirs(os.path.join(self.tmp, "empty_tests"), exist_ok=True)
        edits = [{"path": "pkg/orphan.py", "hunks": [{"target": "VALUE = 1", "replacement": ["VALUE = 5"]}]}]
        res = execute_batch_edits(
            edits=edits,
            verify="python3 -m unittest discover -s empty_tests",
            strict_verify=True,
            cwd=self.tmp,
        )
        self.assertEqual(res["verify"]["exit_code"], 5, res["verify"].get("output"))
        self.assertIsNone(res["verify"]["passed"])
        self.assertTrue(res["success"])

    def test_verify_auto_runs_the_mapped_test_and_passes(self):
        if not _python3_has_pytest():
            self.skipTest("python3 cannot import pytest")
        edits = [{"path": "pkg/calc.py", "hunks": [{"target": "return a + b", "replacement": ["return b + a"]}]}]
        res = execute_batch_edits(edits=edits, verify="auto", cwd=self.tmp)
        self.assertTrue(res["success"], res.get("verify"))
        self.assertTrue(res["verify"]["passed"], res["verify"].get("output"))
        self.assertIn("tests/test_calc.py", res["verify"]["command"])

    def test_mcp_render_marks_an_unverified_edit(self):
        edits = [{"path": "pkg/orphan.py", "hunks": [{"target": "VALUE = 1", "replacement": ["VALUE = 4"]}]}]
        with patch.object(mcp, "_mcp_session_id", return_value="regress-verify"), \
                patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": os.path.join(self.tmp, "data")}):
            res = mcp.handle_tool_call("apply_edits", {"edits": edits, "verify": "auto", "cwd": self.tmp})
        text = "".join(p.get("text", "") for p in res.get("content") or [])
        self.assertIn("UNVERIFIED", text)
        self.assertNotIn("✖ FAIL", text)


if __name__ == "__main__":
    unittest.main()
