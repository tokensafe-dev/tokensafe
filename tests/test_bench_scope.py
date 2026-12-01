"""Prevention for -32011 target_not_unique and -32009 target_not_found.

The measured matrix v5 left one outlier: the model omitted startLine/endLine, the
runtime rejected the hunk, and the model paid a re-read before retrying. These
tests pin the halves of the fix — a deterministic window fill, the pure decision
(never guess between two candidates) and the one-retry wrapper that uses the
window the agent just read. Matrix v6 added the opposite failure: a hunk built
from the code the model expected (-32009) must go back to the model, never be
silently retried.
"""
import os
import unittest
from pathlib import Path

from tokensafe.bench.go_target import (
    GoWorkspace,
    SYSTEM_OUMV,
    choose_scoped_hunk,
    fill_missing_hunk_windows,
)
from tokensafe.bench.react_target import SYSTEM_TOKENSAFE as REACT_SYSTEM_TOKENSAFE, task_prompt as react_task_prompt

APP = "benchmark/sandboxes/vanilla_gin/app.go"


def ambiguity(lines, hunk=0, reason="target_not_unique"):
    return {"reason": reason, "hunk": hunk, "count": len(lines), "lines": list(lines)}


class ChooseScopedHunkTest(unittest.TestCase):
    def test_scopes_to_the_single_occurrence_inside_the_read_window(self):
        hunks = [{"target": "return nil, err", "replacement": "return nil, err"}]
        chosen = choose_scoped_hunk(hunks, ambiguity([12, 40]), (10, 20))

        self.assertIsNotNone(chosen)
        scoped, scope = chosen
        self.assertEqual(scope, {"hunk": 0, "startLine": 10, "endLine": 14})
        self.assertEqual(scoped[0]["startLine"], 10)
        self.assertEqual(scoped[0]["endLine"], 14)
        # The original list is not mutated: a retry must never leak into the error path.
        self.assertNotIn("startLine", hunks[0])

    def test_refuses_to_guess_between_two_occurrences_in_the_window(self):
        hunks = [{"target": "return nil, err", "replacement": "return nil, err"}]
        self.assertIsNone(choose_scoped_hunk(hunks, ambiguity([12, 14]), (10, 20)))

    def test_refuses_when_no_occurrence_is_in_the_window(self):
        hunks = [{"target": "return nil, err", "replacement": "return nil, err"}]
        self.assertIsNone(choose_scoped_hunk(hunks, ambiguity([40, 44]), (10, 20)))

    def test_refuses_without_a_window_and_for_other_error_reasons(self):
        hunks = [{"target": "x", "replacement": "y"}]
        self.assertIsNone(choose_scoped_hunk(hunks, ambiguity([12]), None))
        self.assertIsNone(choose_scoped_hunk(hunks, ambiguity([12], reason="target_not_found"), (10, 20)))
        self.assertIsNone(choose_scoped_hunk([], ambiguity([12]), (10, 20)))

    def test_second_hunk_stays_unscoped_and_the_first_is_preserved(self):
        hunks = [
            {"target": "a", "replacement": "b"},
            {"target": "return nil, err", "replacement": "return nil, fmt.Errorf(\"x: %w\", err)"},
        ]
        chosen = choose_scoped_hunk(hunks, ambiguity([31], hunk=1), (30, 40))

        self.assertIsNotNone(chosen)
        scoped, _ = chosen
        self.assertNotIn("startLine", scoped[0])
        self.assertEqual(scoped[1]["startLine"], 30)
        self.assertEqual(scoped[1]["endLine"], 33)

    def test_multi_line_target_gets_a_window_that_covers_it(self):
        target = "if err != nil {\n\treturn nil, err\n}"
        hunks = [{"target": target, "replacement": "if err != nil {\n\treturn nil, fmt.Errorf(\"wrapped: %w\", err)\n}"}]
        chosen = choose_scoped_hunk(hunks, ambiguity([50]), (45, 60))

        self.assertIsNotNone(chosen)
        _, scope = chosen
        # Three-line target plus the two guard lines on each side.
        self.assertEqual(scope["startLine"], 48)
        self.assertEqual(scope["endLine"], 54)


class FillMissingHunkWindowsTest(unittest.TestCase):
    def test_missing_bounds_are_taken_from_the_read_window(self):
        hunks = [{"target": "return nil, err", "replacement": "return nil, fmt.Errorf(\"x: %w\", err)"}]
        filled, notes = fill_missing_hunk_windows(hunks, (10, 20))

        self.assertEqual(filled[0]["startLine"], 10)
        self.assertEqual(filled[0]["endLine"], 20)
        self.assertEqual(notes, [{"hunk": 0, "startLine": 10, "endLine": 20}])
        # The caller's list is never mutated.
        self.assertNotIn("startLine", hunks[0])

    def test_partial_bounds_keep_the_given_side(self):
        hunks = [{"target": "x", "replacement": "y", "startLine": 14}]
        filled, _ = fill_missing_hunk_windows(hunks, (10, 20))
        self.assertEqual(filled[0]["startLine"], 14)
        self.assertEqual(filled[0]["endLine"], 20)

    def test_inverted_range_from_a_partial_bound_is_clamped_to_the_target_span(self):
        hunks = [{"target": "a\nb\nc", "replacement": "z", "startLine": 40}]
        filled, _ = fill_missing_hunk_windows(hunks, (10, 20))
        self.assertEqual(filled[0]["endLine"], 42)

    def test_complete_hunks_and_missing_windows_are_untouched(self):
        hunks = [{"target": "x", "replacement": "y", "startLine": 3, "endLine": 4}]
        filled, notes = fill_missing_hunk_windows(hunks, (10, 20))
        self.assertIs(filled[0], hunks[0])
        self.assertEqual(notes, [])
        self.assertEqual(fill_missing_hunk_windows(hunks, None), (hunks, []))
        self.assertEqual(fill_missing_hunk_windows([], (10, 20)), ([], []))


class ApplyEditScopedTest(unittest.TestCase):
    def make_workspace(self, window):
        ws = object.__new__(GoWorkspace)
        ws.dir = Path("/tmp/oumv-bench-test/go")
        ws._read_windows = {}
        if window is not None:
            ws._read_windows[ws._window_key(APP)] = window
        return ws

    def test_first_attempt_carries_the_window_the_agent_read(self):
        """A hunk without bounds is sent scoped, so -32011 never has to fire."""
        ws = self.make_workspace((10, 20))
        calls = []

        def fake_oumv(method, params):
            calls.append((method, params))
            return {"status": "APPLIED", "hunksApplied": 1, "path": APP}

        ws.oumv = fake_oumv
        result = ws.apply_edit_scoped(
            APP,
            "sha256:abc",
            mode="patch",
            hunks=[{"target": "return nil, err", "replacement": "return nil, fmt.Errorf(\"x: %w\", err)"}],
        )

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["hunks"][0]["startLine"], 10)
        self.assertEqual(calls[0][1]["hunks"][0]["endLine"], 20)
        self.assertEqual(result["prefilledWindows"]["hunks"], [{"hunk": 0, "startLine": 10, "endLine": 20}])

    def test_explicit_bounds_are_forwarded_unchanged_and_not_annotated(self):
        ws = self.make_workspace((10, 20))
        calls = []

        def fake_oumv(method, params):
            calls.append((method, params))
            return {"status": "APPLIED", "hunksApplied": 1, "path": APP}

        ws.oumv = fake_oumv
        result = ws.apply_edit_scoped(
            APP,
            "sha256:abc",
            mode="patch",
            hunks=[{"target": "x", "replacement": "y", "startLine": 44, "endLine": 44}],
        )

        self.assertEqual(calls[0][1]["hunks"][0]["startLine"], 44)
        self.assertEqual(calls[0][1]["hunks"][0]["endLine"], 44)
        self.assertNotIn("prefilledWindows", result)

    def test_one_deterministic_retry_returns_the_edit_with_auto_scoped_note(self):
        ws = self.make_workspace((10, 20))
        calls = []

        def fake_oumv(method, params):
            calls.append((method, params))
            if len(calls) == 1:
                return {
                    "error": {
                        "code": -32011,
                        "message": "VALIDATION_FAILED: hunk 0 target occurs 2 times",
                        "data": ambiguity([12, 40]),
                    }
                }
            return {"status": "APPLIED", "hunksApplied": 1, "path": APP}

        ws.oumv = fake_oumv
        result = ws.apply_edit_scoped(
            APP,
            "sha256:abc",
            mode="patch",
            hunks=[{"target": "return nil, err", "replacement": "return nil, fmt.Errorf(\"x: %w\", err)"}],
        )

        self.assertEqual(len(calls), 2, "exactly one retry, never a loop")
        self.assertEqual(result["status"], "APPLIED")
        self.assertEqual(result["autoScoped"]["startLine"], 10)
        self.assertEqual(result["autoScoped"]["endLine"], 14)
        self.assertEqual(calls[1][1]["hunks"][0]["startLine"], 10)
        self.assertEqual(calls[1][1]["expectedVersion"], "sha256:abc")

    def test_other_error_codes_are_not_retried(self):
        ws = self.make_workspace((10, 20))
        calls = []

        def fake_oumv(method, params):
            calls.append((method, params))
            return {"error": {"code": -32001, "message": "CONFLICT_DETECTED: stale version"}}

        ws.oumv = fake_oumv
        result = ws.apply_edit_scoped(APP, "sha256:old", mode="patch", hunks=[{"target": "x", "replacement": "y"}])

        self.assertEqual(len(calls), 1)
        self.assertEqual(result["error"]["code"], -32001)

    def test_target_not_found_is_never_auto_retried(self):
        """-32009 means the text is genuinely absent: the model must re-derive it.

        Matrix v6 lost a whole session because the harness swallowed this error
        and the model never saw `nearest`/`suggestedWindow`; a second identical
        attempt would have cost the same call again.
        """
        ws = self.make_workspace((10, 20))
        calls = []

        def fake_oumv(method, params):
            calls.append((method, params))
            return {
                "error": {
                    "code": -32009,
                    "message": "RESOURCE_NOT_FOUND: hunk 0 target not found",
                    "data": {"reason": "target_not_found", "hunk": 0, "nearest": "c.JSON(http.StatusOK, p)"},
                }
            }

        ws.oumv = fake_oumv
        result = ws.apply_edit_scoped(
            APP,
            "sha256:abc",
            mode="patch",
            hunks=[{"target": "c.JSON(http.StatusCreated, p)", "replacement": "c.JSON(http.StatusOK, p)"}],
        )

        self.assertEqual(len(calls), 1, "-32009 must not be retried")
        self.assertEqual(result["error"]["code"], -32009)
        self.assertEqual(result["error"]["data"]["nearest"], "c.JSON(http.StatusOK, p)")

    def test_two_candidates_inside_the_window_go_back_to_the_model(self):
        ws = self.make_workspace((10, 20))
        calls = []

        def fake_oumv(method, params):
            calls.append((method, params))
            return {"error": {"code": -32011, "message": "...", "data": ambiguity([12, 14])}}

        ws.oumv = fake_oumv
        result = ws.apply_edit_scoped(
            APP,
            "sha256:abc",
            mode="patch",
            hunks=[{"target": "return nil, err", "replacement": "x"}],
        )

        self.assertEqual(len(calls), 1)
        self.assertEqual(result["error"]["code"], -32011)
        self.assertEqual(result["error"]["data"]["lines"], [12, 14])

    def test_other_error_codes_are_not_retried(self):
        ws = self.make_workspace((10, 20))
        calls = []

        def fake_oumv(method, params):
            calls.append((method, params))
            return {"error": {"code": -32001, "message": "CONFLICT_DETECTED: stale version"}}

        ws.oumv = fake_oumv
        result = ws.apply_edit_scoped(APP, "sha256:old", mode="patch", hunks=[{"target": "x", "replacement": "y"}])

        self.assertEqual(len(calls), 1)
        self.assertEqual(result["error"]["code"], -32001)

    def test_read_windows_are_remembered_from_l3_and_get_source(self):
        ws = self.make_workspace(None)
        ws._remember_read_window(
            "oumv/observe",
            {"level": "L3", "data": {"path": APP, "source": "package main", "startLine": 5, "endLine": 25}},
        )
        ws._remember_read_window(
            "oumv/getSource", {"path": APP, "source": "x", "startLine": 30, "endLine": 33}
        )
        # getSource after observe is the freshest thing the agent read.
        self.assertEqual(ws._read_windows[ws._window_key(APP)], (30, 33))
        # A result without a source body is not a read and must not move the window.
        ws._remember_read_window("oumv/observe", {"level": "L2", "data": {"path": APP, "startLine": 1, "endLine": 2}})
        self.assertEqual(ws._read_windows[ws._window_key(APP)], (30, 33))


class PromptContractTest(unittest.TestCase):
    """The prompts are the harness: a regression here is a regression in the matrix."""

    def test_go_oumv_prompt_pins_target_to_the_observe_slice(self):
        self.assertIn("THE EXACT TEXT AS IT APPEARS IN THE SLICE", SYSTEM_OUMV)
        self.assertIn("broken code", SYSTEM_OUMV)
        self.assertIn("MUST carry startLine and endLine", SYSTEM_OUMV)
        # The L3 payload names the handler's callees; the prompt forbids L2 and any
        # search for a name the payload already located.
        self.assertIn("`calls`", SYSTEM_OUMV)
        self.assertIn("never L2", SYSTEM_OUMV)
        self.assertIn("Do not search for a name the payload already located", SYSTEM_OUMV)
        # -32009 recovery, and the symbol-mode fallback when copying is hard.
        self.assertIn("-32009", SYSTEM_OUMV)
        self.assertIn("error.data.nearest", SYSTEM_OUMV)
        self.assertIn("suggestedWindow", SYSTEM_OUMV)
        self.assertIn('mode="symbol"', SYSTEM_OUMV)
        # Inline verify: edit + verdict in one call, with run_command for stateful tasks.
        self.assertIn("verify={target:", SYSTEM_OUMV)
        self.assertIn("run_command", SYSTEM_OUMV)

    def test_react_tokensafe_prompt_requires_the_literal_auto(self):
        self.assertIn('verify="auto"', REACT_SYSTEM_TOKENSAFE)
        self.assertIn('MUST be the literal string "auto"', REACT_SYSTEM_TOKENSAFE)
        self.assertIn("Never pass an `npx", REACT_SYSTEM_TOKENSAFE)
        self.assertIn("start_line/end_line", REACT_SYSTEM_TOKENSAFE)
        self.assertIn("ts_scoped_search", REACT_SYSTEM_TOKENSAFE)
        self.assertIn("ts_smart_read_file", REACT_SYSTEM_TOKENSAFE)

    def test_react_task_prompt_names_the_oracle_through_npm_test(self):
        prompt = react_task_prompt("search-filter")
        self.assertIn("npm test", prompt)
        self.assertIn("tsx src/bin/oracle-runner.ts", prompt)
        self.assertIn('verify="auto"', prompt)


if __name__ == "__main__":
    unittest.main()
