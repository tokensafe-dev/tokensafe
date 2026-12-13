import json
import os
import tempfile
import unittest
from unittest.mock import patch
from tokensafe.command_sanitizer import CommandSanitizer

class TestCommandSanitizer(unittest.TestCase):
    def test_git_diff_lockfile_exclusion(self):
        cmd = "git diff HEAD~1"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertIn("':!package-lock.json'", new_cmd)
        self.assertIn("':!pnpm-lock.yaml'", new_cmd)
        self.assertGreater(saved, 1000)

    def test_git_diff_already_constrained(self):
        cmd = "git diff -- ':!package-lock.json'"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNone(new_cmd)

    def test_git_log_capping(self):
        cmd = "git log"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertIn("-n 10", new_cmd)

    def test_git_log_capping(self):
        cmd = "git log"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertIn("-n 10", new_cmd)

    def test_git_status_porcelain_and_cap(self):
        cmd = "git status"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertIn("--porcelain", new_cmd)
        self.assertGreater(saved, 500)

    def test_git_status_already_porcelain_untouched(self):
        cmd = "git status --porcelain"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNone(new_cmd)

    def test_docker_build_is_wrapped_and_keeps_its_exit_code(self):
        cmd = "docker build -t myapp ."
        with patch.object(CommandSanitizer, "_is_tokensafe_available", return_value=True):
            new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertTrue(new_cmd.startswith("tokensafe wrap "))
        self.assertIn("docker build -t myapp .", new_cmd)
        # A tail pipeline would report tail's status instead of the build's.
        self.assertNotIn("tail -50", new_cmd)

    def test_docker_compose_build_is_wrapped(self):
        cmd = "docker compose build api"
        with patch.object(CommandSanitizer, "_is_tokensafe_available", return_value=True):
            new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertIn("docker compose build api", new_cmd)
        self.assertNotIn("tail -50", new_cmd)

    def test_docker_logs_tail_untouched(self):
        cmd = "docker logs --tail 50 app"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNone(new_cmd)

    def test_pytest_quiet_traceback(self):
        cmd = "pytest tests/"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertIn("-q --tb=short", new_cmd)

    def test_find_node_modules_pruning(self):
        cmd = "find . -name '*.ts'"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertIn("-not -path '*/node_modules/*'", new_cmd)

    def test_grep_sanitization(self):
        cmd = "grep -rn 'getUserBalance' ."
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertIn("--exclude-dir=", new_cmd)
        self.assertIn("head -n 30", new_cmd)

    def test_git_grep_sanitization(self):
        cmd = "git -C /some/path grep -rn '5+' frontend/ || true"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertIn("':!bun.lock'", new_cmd)
        self.assertIn("':!*.lock'", new_cmd)
        # Excludes must stay on the git grep stage; the `|| true` no-op tail
        # must be untouched and never receive a bogus mid-compound cap.
        self.assertIn("|| true", new_cmd)
        self.assertNotIn("|| true | head", new_cmd)
        self.assertLess(new_cmd.index(":!*.lock"), new_cmd.index("|| true"))

    def test_piped_grep_places_excludes_before_pipe(self):
        cmd = "grep -rn 'func' . | head -n 30"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertTrue(new_cmd.endswith("| head -n 30"))
        self.assertIn("--exclude='*.lock'", new_cmd)

    def test_ls_command_sanitization(self):
        for cmd in ("ls -la frontend", "ls -lah", "ls -l frontend/src", "ls -al"):
            new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
            self.assertIsNone(new_cmd)

        # Unflagged ls is unchanged too
        cmd_clean = "ls frontend"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd_clean)
        self.assertIsNone(new_cmd)


class TestTestRunnerWatchGuard(unittest.TestCase):
    """Agents launch JS test runners in the background and block until process
    exit; watch mode or an unclosed jest handle means the process never
    terminates and the agent waits forever. Every test-runner command must be
    forced into run-once mode."""

    def test_yarn_test_with_jest_fingerprint_gets_force_exit_and_ci(self):
        cmd = (
            "yarn test --watchAll=false "
            "src/components/AnomalyDetectionUtility/AnomalyMitigationHistory.test.tsx "
            "src/pages/AnomalyPage/AnomalyMitigationDetails.test.tsx"
        )
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertTrue(new_cmd.startswith("CI=true "))
        self.assertTrue(new_cmd.endswith("--forceExit"))
        self.assertIn("--watchAll=false", new_cmd)
        self.assertGreater(saved, 0)
        self.assertIn("forceExit", reason)

    def test_yarn_test_bare_watchall_normalized(self):
        new_cmd, saved, reason = CommandSanitizer.sanitize("yarn test --watchAll")
        self.assertIsNotNone(new_cmd)
        self.assertIn("--watchAll=false", new_cmd)
        self.assertTrue(new_cmd.startswith("CI=true "))
        self.assertTrue(new_cmd.endswith("--forceExit"))

    def test_npx_jest_bare_watch_normalized(self):
        new_cmd, saved, reason = CommandSanitizer.sanitize("npx jest --watch src/a.test.ts")
        self.assertIn("--watch=false", new_cmd)
        self.assertNotIn(" --watch ", new_cmd)
        self.assertTrue(new_cmd.startswith("CI=true "))
        self.assertTrue(new_cmd.endswith("--forceExit"))

    def test_react_scripts_test_treated_as_jest(self):
        new_cmd, saved, reason = CommandSanitizer.sanitize("react-scripts test --watch")
        self.assertIn("--watch=false", new_cmd)
        self.assertIn("--forceExit", new_cmd)
        self.assertTrue(new_cmd.startswith("CI=true "))

    def test_vitest_rewritten_to_run_and_watch_dropped(self):
        new_cmd, saved, reason = CommandSanitizer.sanitize("vitest --watch src/a.test.tsx")
        self.assertEqual(new_cmd, "CI=true vitest run src/a.test.tsx")
        self.assertIn("vitest run", reason)

    def test_bare_vitest_gets_run(self):
        new_cmd, saved, reason = CommandSanitizer.sanitize("vitest src/a.test.tsx")
        self.assertEqual(new_cmd, "CI=true vitest run src/a.test.tsx")

    def test_vitest_watch_false_gets_run(self):
        new_cmd, saved, reason = CommandSanitizer.sanitize("vitest --watch=false src/a.test.tsx")
        self.assertEqual(new_cmd, "CI=true vitest run --watch=false src/a.test.tsx")

    def test_vitest_run_with_watch_dropped(self):
        new_cmd, saved, reason = CommandSanitizer.sanitize("vitest run --watch")
        self.assertEqual(new_cmd, "CI=true vitest run")

    def test_npm_test_args_forwarded_with_separator(self):
        new_cmd, saved, reason = CommandSanitizer.sanitize("npm test --watchAll=false a.test.tsx")
        self.assertEqual(new_cmd, "CI=true npm test -- --watchAll=false a.test.tsx --forceExit")

    def test_npm_test_with_separator_left_intact(self):
        cmd = "npm test -- --watchAll=false a.test.tsx"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertEqual(new_cmd, "CI=true npm test -- --watchAll=false a.test.tsx --forceExit")

    def test_npm_custom_script_args_forwarded(self):
        new_cmd, saved, reason = CommandSanitizer.sanitize("npm run test:e2e a.test.tsx")
        self.assertEqual(new_cmd, "CI=true npm run test:e2e -- a.test.tsx")

    def test_generic_runner_gets_ci_only(self):
        new_cmd, saved, reason = CommandSanitizer.sanitize("yarn test src/a.test.ts")
        self.assertEqual(new_cmd, "CI=true yarn test src/a.test.ts")
        self.assertIn("unknown test runner", reason)
        self.assertNotIn("--forceExit", new_cmd)

    def test_generic_runner_with_ci_already_set_untouched(self):
        self.assertEqual(CommandSanitizer.sanitize("CI=true yarn test src/a.test.ts"), (None, 0, ""))

    def test_fully_equipped_command_untouched(self):
        cmd = "CI=true yarn test --watchAll=false --forceExit a.test.tsx"
        self.assertEqual(CommandSanitizer.sanitize(cmd), (None, 0, ""))

    def test_ci_true_vitest_run_untouched(self):
        self.assertEqual(CommandSanitizer.sanitize("CI=true vitest run"), (None, 0, ""))

    def test_tokensafe_tests_never_rewritten(self):
        self.assertEqual(CommandSanitizer.sanitize("tokensafe tests"), (None, 0, ""))

    def test_non_test_commands_untouched(self):
        for cmd in ("echo hello", "yarn lint", "cat jest.config.json", "ls jest.config"):
            with self.subTest(cmd=cmd):
                self.assertEqual(CommandSanitizer.sanitize(cmd), (None, 0, ""))

    def test_pytest_still_handled_by_its_own_rule(self):
        new_cmd, saved, reason = CommandSanitizer.sanitize("pytest tests/test_foo.py")
        self.assertIsNotNone(new_cmd)
        self.assertIn("--tb=short", new_cmd)
        self.assertIn("short traceback", reason)

    def test_compound_command_only_test_stage_rewritten(self):
        new_cmd, saved, reason = CommandSanitizer.sanitize("cd app && yarn test --watchAll=false a.test.tsx")
        self.assertTrue(new_cmd.startswith("cd app && CI=true "))
        self.assertTrue(new_cmd.endswith("--forceExit"))

    def test_preexisting_ci_env_prefix_respected(self):
        new_cmd, saved, reason = CommandSanitizer.sanitize("CI=true yarn jest --watch a.test.ts")
        self.assertFalse(new_cmd.startswith("CI=true CI=true"))
        self.assertIn("--watch=false", new_cmd)
        self.assertIn("--forceExit", new_cmd)

    # -- package.json peek (opaque test scripts) ----------------------------------

    def test_package_json_jest_script_unlocks_full_treatment(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as fh:
                json.dump({"scripts": {"test": "react-scripts test"}}, fh)
            new_cmd, saved, reason = CommandSanitizer.sanitize("yarn test src/a.test.tsx", cwd=tmp)
            self.assertEqual(new_cmd, "CI=true yarn test src/a.test.tsx --watch=false --forceExit")
            self.assertIn("forceExit", reason)

    def test_package_json_jest_script_with_baked_watch(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as fh:
                json.dump({"scripts": {"test": "jest --watch"}}, fh)
            new_cmd, saved, reason = CommandSanitizer.sanitize("yarn test", cwd=tmp)
            self.assertEqual(new_cmd, "CI=true yarn test --watch=false --forceExit")

    def test_package_json_vitest_script_stays_ci_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as fh:
                json.dump({"scripts": {"test": "vitest"}}, fh)
            new_cmd, saved, reason = CommandSanitizer.sanitize("yarn test src/a.test.tsx", cwd=tmp)
            self.assertEqual(new_cmd, "CI=true yarn test src/a.test.tsx")

    def test_package_json_unknown_script_stays_ci_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as fh:
                json.dump({"scripts": {"test": "mocha --watch"}}, fh)
            new_cmd, saved, reason = CommandSanitizer.sanitize("yarn test src/a.test.tsx", cwd=tmp)
            self.assertEqual(new_cmd, "CI=true yarn test src/a.test.tsx")
            self.assertNotIn("--forceExit", new_cmd)

    def test_missing_package_json_falls_back_to_generic(self):
        with tempfile.TemporaryDirectory() as tmp:
            new_cmd, saved, reason = CommandSanitizer.sanitize("yarn test src/a.test.tsx", cwd=tmp)
            self.assertEqual(new_cmd, "CI=true yarn test src/a.test.tsx")

    def test_cd_prefix_resolves_package_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = os.path.join(tmp, "app")
            os.mkdir(app_dir)
            with open(os.path.join(app_dir, "package.json"), "w", encoding="utf-8") as fh:
                json.dump({"scripts": {"test": "react-scripts test"}}, fh)
            new_cmd, saved, reason = CommandSanitizer.sanitize("cd app && yarn test src/a.test.tsx", cwd=tmp)
            self.assertEqual(
                new_cmd,
                "cd app && CI=true yarn test src/a.test.tsx --watch=false --forceExit",
            )

    def test_quoted_cd_target_resolves_package_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = os.path.join(tmp, "my app")
            os.mkdir(app_dir)
            with open(os.path.join(app_dir, "package.json"), "w", encoding="utf-8") as fh:
                json.dump({"scripts": {"test": "react-scripts test"}}, fh)
            new_cmd, saved, reason = CommandSanitizer.sanitize('cd "my app" && yarn test', cwd=tmp)
            self.assertEqual(new_cmd, 'cd "my app" && CI=true yarn test --watch=false --forceExit')

    def test_cargo_test_quiet(self):
        cmd = "cargo test"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertEqual(new_cmd, "cargo test -- --quiet")
        self.assertGreater(saved, 0)

    def test_compact_test_output_pytest(self):
        raw = "rootdir: /app\ncollected 5 items\n\n==== 5 passed in 0.15s ===="
        res = CommandSanitizer.compact_test_output(raw, exit_code=0)
        self.assertEqual(res, "PASS: 5 passed in 0.15s")

    def test_compact_test_output_unittest(self):
        raw = "...\n----------------------------------------------------------------------\nRan 3 tests in 0.002s\n\nOK"
        res = CommandSanitizer.compact_test_output(raw, exit_code=0)
        self.assertEqual(res, "PASS: Ran 3 tests in 0.002s (OK)")

    def test_compact_test_output_failure_preserved(self):
        raw = "FAIL: test_something\nAssertionError: False != True"
        res = CommandSanitizer.compact_test_output(raw, exit_code=1)
        self.assertEqual(res, raw)

    def test_compact_tool_output_shell_dict_stdout(self):
        raw = "rootdir: /app\ncollected 5 items\n" + "x" * 500 + "\n==== 5 passed in 0.15s ===="
        res = CommandSanitizer.compact_tool_output("Bash", {"stdout": raw, "exit_code": 0})
        self.assertIsNotNone(res)
        compacted, orig, new = res
        self.assertTrue(compacted.startswith("PASS: 5 passed"))
        self.assertEqual(orig, len(raw))
        self.assertLess(new, orig)

    def test_compact_tool_output_string_response_has_no_status(self):
        # A bare string carries no exit code. Compaction ends in a PASS/FAIL
        # verdict, so without a status the honest answer is "not applicable".
        raw = "Ran 3 tests in 0.002s\nOK\n" + "z" * 450
        self.assertIsNone(CommandSanitizer.compact_tool_output("bash", raw))

    def test_compact_tool_output_requires_a_test_command(self):
        raw = "Ran 3 tests in 0.002s\nOK\n" + "z" * 450
        # Reading a log that mentions a runner is not running the runner.
        self.assertIsNone(
            CommandSanitizer.compact_tool_output(
                "bash", {"stdout": raw, "exit_code": 0}, command="cat run.log"
            )
        )
        res = CommandSanitizer.compact_tool_output(
            "bash", {"stdout": raw, "exit_code": 0}, command="python -m pytest -q"
        )
        self.assertIsNotNone(res)
        self.assertIn("PASS: Ran 3 tests in 0.002s", res[0])

    def test_compact_tool_output_non_shell_ignored(self):
        self.assertIsNone(CommandSanitizer.compact_tool_output("Read", {"content": "x" * 900}))
        self.assertIsNone(CommandSanitizer.compact_tool_output("", {"stdout": "x" * 900}))

    def test_compact_tool_output_short_ignored(self):
        self.assertIsNone(CommandSanitizer.compact_tool_output("Bash", {"stdout": "OK", "exit_code": 0}))

    def test_compact_tool_output_failure_untouched(self):
        raw = "Traceback (most recent call last):\n" + "y" * 500
        # exit code 1 explicitly
        self.assertIsNone(CommandSanitizer.compact_tool_output("Bash", {"stdout": raw, "exitCode": 1}))
        # unknown exit code + failure markers
        self.assertIsNone(CommandSanitizer.compact_tool_output("Bash", {"stdout": raw}))

    def test_compact_tool_output_error_key_means_failure(self):
        raw = "some verbose output\n" + "e" * 500
        self.assertIsNone(CommandSanitizer.compact_tool_output("Bash", {"stdout": raw, "error": "oom"}))

    def test_git_push_no_progress(self):
        cmd = "git push origin main"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertIn("--no-progress", new_cmd)
        self.assertGreater(saved, 0)

    def test_cosmetic_rewrites_below_the_threshold_are_skipped(self):
        with patch.object(
            CommandSanitizer, "_optimize_stage",
            return_value=("ls -1", 50, "cosmetic flag swap", None),
        ):
            self.assertEqual(CommandSanitizer.sanitize("ls -la"), (None, 0, ""))

        with patch.object(
            CommandSanitizer, "_optimize_stage",
            return_value=("ls -1", 200, "useful rewrite", None),
        ):
            new_cmd, saved, _reason = CommandSanitizer.sanitize("ls -la")
        self.assertEqual(new_cmd, "ls -1")
        self.assertEqual(saved, 200)

    def test_the_threshold_is_tunable(self):
        with patch.dict(os.environ, {"TOKENSAFE_MIN_COMMAND_SAVINGS": "0"}), \
             patch.object(
                 CommandSanitizer, "_optimize_stage",
                 return_value=("ls -1", 50, "cosmetic flag swap", None),
             ):
            self.assertEqual(CommandSanitizer.sanitize("ls -la")[0], "ls -1")

    def test_git_push_already_has_quiet_or_no_progress(self):
        for cmd in ("git push --no-progress origin main", "git push -q origin main", "git push --quiet"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(CommandSanitizer.sanitize(cmd)[0])

    def test_git_commit_wrapped_when_message_provided(self):
        with tempfile.TemporaryDirectory() as tmp:
            husky_dir = os.path.join(tmp, ".husky")
            os.mkdir(husky_dir)
            with open(os.path.join(husky_dir, "pre-commit"), "w") as f:
                f.write("npm test\n")
            cmd = 'git commit -m "feat(ads): add ad network"'
            new_cmd, saved, reason = CommandSanitizer.sanitize(cmd, cwd=tmp)
            self.assertIsNotNone(new_cmd)
            self.assertTrue(new_cmd.startswith("tokensafe wrap "))
            self.assertIn("git commit", new_cmd)

    def test_git_commit_without_message_not_wrapped(self):
        with tempfile.TemporaryDirectory() as tmp:
            husky_dir = os.path.join(tmp, ".husky")
            os.mkdir(husky_dir)
            with open(os.path.join(husky_dir, "pre-commit"), "w") as f:
                f.write("npm test\n")
            cmd = "git commit"
            new_cmd, saved, reason = CommandSanitizer.sanitize(cmd, cwd=tmp)
            self.assertIsNone(new_cmd)

    def test_git_commit_without_hooks_not_wrapped(self):
        with tempfile.TemporaryDirectory() as tmp:
            cmd = 'git commit -m "feat: no hooks"'
            new_cmd, saved, reason = CommandSanitizer.sanitize(cmd, cwd=tmp)
            self.assertIsNone(new_cmd)

    def test_bun_test_wrapped(self):
        cmd = "bun test src/modules/ads/ads.test.ts"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertTrue(new_cmd.startswith("tokensafe wrap "))
        self.assertIn("bun test", new_cmd)
        self.assertIn("CI=true", new_cmd)

    def test_python_unittest_wrapped(self):
        cmd = "python3 -m unittest discover tests"
        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd)
        self.assertIsNotNone(new_cmd)
        self.assertTrue(new_cmd.startswith("tokensafe wrap "))
        self.assertIn("python3 -m unittest discover tests", new_cmd)

    def test_compound_git_pipeline_sanitization(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = os.path.join(tmp, "app")
            os.mkdir(app_dir)
            husky_dir = os.path.join(app_dir, ".husky")
            os.mkdir(husky_dir)
            with open(os.path.join(husky_dir, "pre-commit"), "w") as f:
                f.write("npm test\n")
            cmd = 'cd app && git add . && git commit -m "feat: test" && git push origin main'
            new_cmd, saved, reason = CommandSanitizer.sanitize(cmd, cwd=tmp)
            self.assertIsNotNone(new_cmd)
            self.assertIn("tokensafe wrap 'git commit -m \"feat: test\"'", new_cmd)
            self.assertIn("git push --no-progress origin main", new_cmd)
        self.assertIn("git push --no-progress origin main", new_cmd)

    def test_compact_test_output_bun(self):
        raw = "47 pass\n0 fail\n207 expect() calls\nRan 47 tests across 1 file. [1125.00ms]"
        res = CommandSanitizer.compact_test_output(raw, exit_code=0)
        self.assertEqual(res, "PASS: Ran 47 tests across 1 file. [1125.00ms] (bun test)")



class TestRewriteKillSwitch(unittest.TestCase):
    """One switch turns every rewrite rule off, and says so."""

    CMD = "git log"

    def test_default_is_enabled_and_rewrites(self):
        os.environ.pop("TOKENSAFE_SANITIZE_DISABLE", None)
        self.assertEqual(CommandSanitizer.rewrite_policy()["source"], "default")
        new_cmd, _saved, _reason = CommandSanitizer.sanitize(self.CMD)
        self.assertEqual(new_cmd, "git log -n 10 --oneline")

    def test_switch_disables_every_rule_and_reports_why(self):
        with patch.dict(os.environ, {"TOKENSAFE_SANITIZE_DISABLE": "1"}):
            policy = CommandSanitizer.rewrite_policy()
            self.assertFalse(policy["enabled"])
            self.assertEqual(policy["source"], "env")
            self.assertEqual(policy["env"], "TOKENSAFE_SANITIZE_DISABLE")
            # Byte-identical command, zero claimed savings: not a silent no-op.
            self.assertEqual(CommandSanitizer.sanitize(self.CMD), (None, 0, ""))

    def test_switch_accepts_off_spellings_but_not_zero(self):
        for value in ("true", "yes", "ON"):
            with patch.dict(os.environ, {"TOKENSAFE_SANITIZE_DISABLE": value}):
                self.assertFalse(CommandSanitizer.rewrite_policy()["enabled"])
        for value in ("0", "false", "no", ""):
            with patch.dict(os.environ, {"TOKENSAFE_SANITIZE_DISABLE": value}):
                self.assertTrue(CommandSanitizer.rewrite_policy()["enabled"])


if __name__ == "__main__":
    unittest.main()
