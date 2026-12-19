"""Regression tests for bugs identified in the 2026-12-19 PW3 & GuardZ Antigravity logs."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe.dependency_prefetcher import DependencyPrefetcher
from tokensafe.project_commands import _js_manager
from tokensafe.transcript_recall import _dedupe_transcript_pairs, _strip_tokensafe_noise, search
from tokensafe.win_paths import is_plugin_dir


class SessionLog20261219FixesTests(unittest.TestCase):
    def test_command_sanitizer_avoids_posix_ci_on_powershell_and_windows(self):
        cmd = 'git show 7f79d07 --stat; Write-Host "---TESTS---"; bun test'
        rewritten, _saved, _reason = CommandSanitizer.sanitize(cmd)
        if rewritten is not None:
            self.assertNotIn("CI=true", rewritten)

        with mock.patch("tokensafe.command_sanitizer.os.name", "nt"):
            rewritten_nt, _saved_nt, _reason_nt = CommandSanitizer.sanitize("bun test src/a.test.ts")
            if rewritten_nt is not None:
                self.assertNotIn("CI=true", rewritten_nt)

    def test_command_sanitizer_still_sets_ci_on_posix_bun_test(self):
        rewritten, _saved, _reason = CommandSanitizer.sanitize("bun test src/a.test.ts")
        self.assertIsNotNone(rewritten)
        self.assertIn("CI=true", rewritten)

    def test_win_paths_flags_antigravity_programs_install_dir(self):
        self.assertTrue(is_plugin_dir(r"C:\Users\client\AppData\Local\Programs\antigravity"))
        self.assertTrue(is_plugin_dir("/Applications/Antigravity.app/Contents/Resources"))
        self.assertFalse(is_plugin_dir(r"D:\GuardZ"))

    def test_js_manager_walks_up_monorepo_for_bun_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, ".git"))
            os.makedirs(os.path.join(tmp, "apps", "api"))
            with open(os.path.join(tmp, "bun.lock"), "w", encoding="utf-8") as fh:
                fh.write("{}")
            self.assertEqual(_js_manager(os.path.join(tmp, "apps", "api")), "bun")

    def test_tokensafe_tests_delegates_outside_engine_checkout(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [sys.executable, os.path.join(repo_root, "bin", "tokensafe"), "tests"],
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotIn("unittest", proc.stdout + proc.stderr)
            self.assertIn("No project test runner detected", proc.stdout + proc.stderr)

    def test_post_tool_use_failure_summary_prefers_error_over_banner(self):
        from hooks.post_tool_use import (
            _failure_summary,
            _is_hook_induced_ci_error,
            _is_test_runner_command,
        )

        self.assertTrue(_is_test_runner_command("bun test packages/db"))
        self.assertTrue(_is_test_runner_command("tokensafe wrap 'CI=true bun test'"))
        self.assertTrue(_is_hook_induced_ci_error("'CI' is not recognized as an internal or external command"))
        summary = _failure_summary(
            "line1\nline2",
            1,
            "fatal: cannot fetch origin\n---BUNNY/LOCAL PROCS---\n",
        )
        self.assertIn("fatal: cannot fetch origin", summary)
        self.assertNotIn("BUNNY/LOCAL PROCS", summary)

    def test_dependency_prefetcher_dedupes_within_session(self):
        DependencyPrefetcher._SESSION_CACHE.clear()
        with tempfile.TemporaryDirectory() as tmp:
            dep = os.path.join(tmp, "helper.py")
            main = os.path.join(tmp, "main.py")
            with open(dep, "w", encoding="utf-8") as fh:
                fh.write("def foo(x: int) -> int:\n    return x\n")
            with open(main, "w", encoding="utf-8") as fh:
                fh.write("from helper import foo\nprint(foo(1))\n")
            first, _ = DependencyPrefetcher.prefetch_for_session(main, session_id="sess-a")
            second, _ = DependencyPrefetcher.prefetch_for_session(main, session_id="sess-a")
            other, _ = DependencyPrefetcher.prefetch_for_session(main, session_id="sess-b")
            self.assertTrue(first)
            self.assertEqual(second, "")
            self.assertTrue(other)

    def test_transcript_recall_dedupes_pairs_and_strips_tocp_noise(self):
        with tempfile.TemporaryDirectory() as tmp:
            full = os.path.join(tmp, "transcript_full.jsonl")
            compact = os.path.join(tmp, "transcript.jsonl")
            for p in (full, compact):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps({"role": "assistant", "content": "hi"}) + "\n")
            deduped = _dedupe_transcript_pairs([("antigravity", compact), ("antigravity", full)])
            self.assertEqual(deduped, [("antigravity", full)])

            noisy = (
                "// [TOCP PREFETCHED DEPENDENCIES: Signatures attached]\n"
                "// • guards.ts -> class AdminCache\n"
                "// [End Prefetched Signatures]\n"
                "Real useful answer\n"
                "⚡ **TokenSafe**: +100 measured"
            )
            cleaned = _strip_tokensafe_noise(noisy)
            self.assertIn("Real useful answer", cleaned)
            self.assertNotIn("TOCP PREFETCHED", cleaned)
            self.assertNotIn("TokenSafe", cleaned)

    def test_transcript_recall_excludes_current_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            cur_dir = os.path.join(tmp, "sess-current")
            old_dir = os.path.join(tmp, "sess-old")
            os.makedirs(cur_dir)
            os.makedirs(old_dir)
            cur_file = os.path.join(cur_dir, "transcript_full.jsonl")
            old_file = os.path.join(old_dir, "transcript_full.jsonl")
            with open(cur_file, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"role": "assistant", "content": "deepseek current turn"}) + "\n")
            with open(old_file, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"role": "assistant", "content": "deepseek prior session"}) + "\n")
            with (
                mock.patch("tokensafe.transcript_recall.discover", return_value=[("antigravity", cur_file), ("antigravity", old_file)]),
                mock.patch("tokensafe.transcript_recall.lookup_session", return_value={"agent": "antigravity", "path": cur_file}),
            ):
                res = search(query="deepseek", scope="project", session_id="sess-current", exclude_current=True)
            self.assertEqual(len(res["results"]), 1)
            self.assertIn("prior session", res["results"][0]["snippet"])

    def test_smart_bundle_respects_line_ranges_and_keeps_multiline_imports_intact(self):
        from tokensafe.mcp.read_tools import handle_smart_bundle

        class DummyTracker:
            def record_event(self, **kwargs):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "a.ts")
            b = os.path.join(tmp, "b.ts")
            content = (
                "import {\n"
                "  foo,\n"
                "  bar,\n"
                '} from "./dep";\n'
                "export function alpha() {\n"
                "  return foo() + bar();\n"
                "}\n"
            )
            for p in (a, b):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(content)
            res = handle_smart_bundle(
                "smart_read_file",
                {"targets": [{"path": a, "start_line": 5, "end_line": 7}, {"path": b, "symbol": "alpha"}]},
                DummyTracker(),
                {},
                False,
            )
            text = res["content"][0]["text"]
            self.assertIn("// --- L5-L7", text)
            self.assertIn("return foo() + bar();", text)
            self.assertNotIn("Shared imports", text)


if __name__ == "__main__":
    unittest.main()
