"""Output compaction must keep every failing test, every error line and the verdict.

Outputs are the formats real runners print; the go and cargo ones were captured
from `go test ./...` and `cargo test` runs.
"""
import unittest

from tokensafe.build_parsers import BuildOutputParser
from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe.format_parsers.compiler_errors import CompilerErrorCompactor
from tokensafe.output_fold import fold_lines
from tokensafe.test_failure_compactor import (
    _format_short_fails,
    compact_failing_test_output,
    failing_tests,
    reports_failure,
)
from tokensafe.test_parsers import TestOutputParser

GO = "".join(
    ["# ex.com/g/b [ex.com/g/b.test]\nb/b_test.go:3:27: undefined: undefinedFn\n--- FAIL: TestTable (0.00s)\n"]
    + [f"    --- FAIL: TestTable/case_{i:02d} (0.00s)\n        a_test.go:4: got {i} want {i + 1}\n" for i in range(30)]
    + ["FAIL\nFAIL\tex.com/g/a\t0.492s\nFAIL\tex.com/g/b [build failed]\nok  \tex.com/g/c\t0.487s\nFAIL\n"]
)
CARGO = "".join(
    ["   Compiling ex v0.1.0 (/w)\nrunning 1 test\ntest t::ok ... ok\n\n"
     "test result: ok. 1 passed; 0 failed; 0 ignored; finished in 0.00s\n\nrunning 16 tests\n"]
    + [f"test case_{i:02d} ... FAILED\n" for i in range(16)]
    + ["\nfailures:\n\n"]
    + [f"---- case_{i:02d} stdout ----\nthread 'case_{i:02d}' panicked at tests/it.rs:{i}:24:\n"
       f"assertion `left == right` failed: msg {i}\n\n" for i in range(16)]
    + ["test result: FAILED. 0 passed; 16 failed; 0 ignored; finished in 0.00s\n"]
)
JEST_SUITE = "\n".join(
    [f"PASS src/a{i}.test.ts" for i in range(20)]
    + ["FAIL src/broken.test.ts", "  ● Test suite failed to run", "", "    Cannot find module './nope'", "",
       "Test Suites: 1 failed, 20 passed, 21 total", "Tests:       60 passed, 60 total", "jest"])
VITEST_SUITE = "\n".join(
    [" RUN  v1.6.0 /app vitest"] + [f" ✓ src/a{i}.test.ts (3)" for i in range(20)]
    + [" FAIL  src/broken.test.ts", "Error: Failed to resolve import", " Test Files  1 failed | 20 passed (21)",
       "      Tests  60 passed (60)"])
JEST = "\n".join(
    ["jest", "FAIL src/m.test.ts"]
    + [line for i in range(15) for line in (
        f"  ● math › adds {i:02d}", "", f"    Expected: {i}", f"    Received: {i + 1}", "")]
    + ["Test Suites: 1 failed, 1 total", "Tests:       15 failed, 2 passed, 17 total"])
BUN = "\n".join(
    ["bun test v1.1.0"] + [line for i in range(12) for line in (
        "error: expect(received).toBe(expected)", f"Expected: {i}", f"Received: {i + 1}", f"(fail) sum > adds {i:02d} [0.10ms]")]
    + [" 3 pass", " 12 fail", "Ran 15 tests across 1 files. [20.00ms]"])
PYTEST_ERROR = "\n".join(
    ["=" * 20 + " test session starts " + "=" * 20, "pytest-8.0"] + ["tests/t.py " + "." * 60] * 8
    + ["=" * 20 + " ERRORS " + "=" * 20, "____ ERROR at setup of test_db ____", "E   ConnectionError: refused",
       "=" * 20 + " short test summary info " + "=" * 20, "ERROR tests/t.py::test_db - ConnectionError: refused",
       "=" * 10 + " 10 passed, 1 error in 2.00s " + "=" * 10])
TWO_UNITTESTS = (
    "FAIL: test_a (tests.x.T.test_a)\nAssertionError: 1 != 2\n" + "log\n" * 60
    + "Ran 5 tests in 0.1s\n\nFAILED (failures=1)\n" + "log\n" * 60 + "Ran 3 tests in 0.1s\n\nOK\n")


def pytest_output(count, same):
    out = ["=" * 20 + " test session starts " + "=" * 20, "pytest-8.0", "=" * 30 + " FAILURES " + "=" * 30]
    for i in range(count):
        check = "assert 1 == 2" if same else f"assert {i} == {i + 1}"
        out += [f"_________________ test_bad_{i:02d} _________________", "", f"    def test_bad_{i:02d}():",
                f">       {check}", f"E       {check}", "", f"tests/test_x.py:{10 + i * 3}: AssertionError"]
    out.append("=" * 20 + " short test summary info " + "=" * 20)
    out += [f"FAILED tests/test_x.py::test_bad_{i:02d} - assert" for i in range(count)]
    out.append("=" * 15 + f" {count} failed, 5 passed in 1.23s " + "=" * 15)
    return "\n".join(out)


CASES = {
    "go": (GO, "go test ./...", [f"TestTable/case_{i:02d}" for i in range(30)] + ["undefinedFn", "ex.com/g/b"]),
    "cargo": (CARGO, "cargo test", [f"case_{i:02d}" for i in range(16)]),
    "jest suite": (JEST_SUITE, "npx jest", ["src/broken.test.ts", "Cannot find module"]),
    "vitest suite": (VITEST_SUITE, "npx vitest run", ["src/broken.test.ts", "Failed to resolve import"]),
    "jest": (JEST, "npx jest", [f"adds {i:02d}" for i in range(15)] + ["Received: 3"]),
    "bun": (BUN, "bun test", [f"adds {i:02d}" for i in range(12)]),
    "pytest error": (PYTEST_ERROR, "pytest", ["test_db", "ConnectionError"]),
    "pytest": (pytest_output(30, False), "pytest", [f"test_bad_{i:02d}" for i in range(30)]),
    "pytest identical": (pytest_output(30, True), "pytest", [f"test_bad_{i:02d}" for i in range(30)]),
    "two unittest runs": (TWO_UNITTESTS, "python3 -m unittest a; python3 -m unittest b", ["test_a"]),
}


class TestFailuresSurviveCompaction(unittest.TestCase):
    def check(self, render):
        for label, (raw, command, must) in CASES.items():
            with self.subTest(label):
                out = render(raw, command)
                self.assertEqual([name for name in must if name not in out], [])
                self.assertNotRegex(out, r"(?m)^(?:✓|PASS:)")

    def test_runner_parser(self):
        self.check(lambda raw, _cmd: TestOutputParser.compact(raw)[0])

    def test_failure_compactor(self):
        self.check(lambda raw, _cmd: compact_failing_test_output(raw, enable_delta=False)[0])

    def test_build_parser(self):
        self.check(lambda raw, cmd: BuildOutputParser.compact(raw, exit_code=0, cmd=cmd)[0])

    def test_hook_output_for_failing_and_masked_exit_codes(self):
        # `go test ./... | tail` reports 0 for a red run.
        for code in (0, 1):
            self.check(lambda raw, cmd: (CommandSanitizer.compact_tool_output(
                "Bash", {"stdout": raw, "exit_code": code}, cmd) or (raw,))[0])
            self.check(lambda raw, _cmd: CommandSanitizer.compact_test_output(raw, code))

    def test_error_and_failure_kinds_stay_apart(self):
        lines = [f"FAILED tests/test_x.py::test_{i:02d} - assert" for i in range(12)]
        lines[3] = "ERROR tests/test_x.py::test_03 - assert"
        out = "\n".join(_format_short_fails(lines))
        self.assertIn("ERROR [1x] - assert: tests/test_x.py::test_03", out)
        for i in range(12):
            self.assertIn(f"test_{i:02d}", out)


class TestGreenRunsStillCompact(unittest.TestCase):
    def test_passing_output_is_not_taken_for_a_failure(self):
        for raw in (
            "ok  \tex.com/a\t0.1s\nok  \tex.com/b\t0.2s\n", "Tests: 5 passed, 5 total", "0 failed", "12 pass\n 0 fail",
            "test result: ok. 3 passed; 0 failed;", "ERROR    root:app.py:12 handled", "  ● Console\n",
            "=== 3 passed, 1 warning in 0.10s ===", "not ok 3 - later # TODO flaky", "ok 1 - a\n# fail 0",
        ):
            self.assertFalse(reports_failure(raw), raw)
            self.assertEqual(failing_tests(raw), {}, raw)

    def test_green_go_run(self):
        raw = "\n".join(f"ok  \tex.com/p{i}\t0.1s" for i in range(8))
        self.assertEqual(TestOutputParser.compact(raw), ("✓ PASS: all 8 packages passed (go test)", True))


class TestCompilerErrors(unittest.TestCase):
    def test_every_tsc_location_survives(self):
        raw = "\n".join(f"src/f{i}.ts({i + 1},5): error TS2304: Cannot find name 'ReactElementWithLongName'." for i in range(40))
        out, done = CompilerErrorCompactor.compact_tsc(raw)
        self.assertTrue(done)
        self.assertLess(len(out), len(raw) / 2)
        for i in range(40):
            self.assertIn(f"src/f{i}.ts:{i + 1}:5", out)

    def test_every_distinct_tsc_message_survives(self):
        raw = "\n".join(f"src/f{i % 3}.ts({i + 1},5): error TS{2300 + i}: Problem {i:02d}." for i in range(25))
        out, _ = CompilerErrorCompactor.compact_tsc(raw)
        for i in range(25):
            self.assertIn(f"Problem {i:02d}.", out)

    def test_every_lint_location_survives(self):
        raw = "\n".join(f"src/mod{i}.py:{i + 1}:1: F401 `os` imported but unused in this module" for i in range(30))
        out, done = CompilerErrorCompactor.compact_linter_and_build(raw)
        self.assertTrue(done)
        for i in range(30):
            self.assertIn(f"mod{i}.py:{i + 1}:1", out)
        self.assertIn("also at (src/): mod2.py:3:1 mod3.py:4:1", out)

    def test_cargo_build_warnings_are_named(self):
        raw = "   Compiling ex v0.1.0\nwarning: unused variable: `x`\n  --> src/lib.rs:1:5\n    Finished dev [x] target(s) in 1s\n"
        out, _ = BuildOutputParser.compact(raw, exit_code=0, cmd="cargo build")
        self.assertIn("warning: unused variable: `x`", out)

    def test_tap_failures_are_error_lines(self):
        raw = [f"ok {i} - case" for i in range(200)]
        raw[100] = "not ok 100 - broken case"
        self.assertIn(raw[100], fold_lines(raw))


if __name__ == "__main__":
    unittest.main()
