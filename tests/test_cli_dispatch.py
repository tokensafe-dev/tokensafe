import unittest
import sys
import os
import io
import json
import tempfile
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.cli import main


class TestCLIDispatch(unittest.TestCase):
    def test_cli_help(self):
        fake_out = io.StringIO()
        with patch("sys.argv", ["tokensafe", "help"]), patch("sys.stdout", fake_out):
            main()
        self.assertIn("TokenSafe CLI", fake_out.getvalue())
        self.assertIn("expand-ref", fake_out.getvalue())
        self.assertIn("doctor", fake_out.getvalue())

    def test_memory_add_and_confirm(self):
        from tokensafe.project_memory import ProjectMemory

        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as data:
            env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": data})
            env.start()
            self.addCleanup(env.stop)
            out = io.StringIO()
            with patch("sys.stdout", out):
                main(["memory", "add", "Never use BM25 for Russian prompts", "--why", "synonyms miss", "--root", ws])
            self.assertIn("author=user", out.getvalue())
            stored = ProjectMemory(ws).visible_entries("decisions")
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0]["why"], "synonyms miss")

            candidate = ProjectMemory(ws).add_pending("Serialize refresh rotation with a per-user lock")
            out = io.StringIO()
            with patch("sys.stdout", out):
                main(["memory", "confirm", candidate["id"], "--root", ws])
            self.assertIn("confirmed", out.getvalue())
            self.assertEqual(len(ProjectMemory(ws).visible_entries("decisions")), 2)

            out = io.StringIO()
            with patch("sys.stdout", out):
                main(["memory", "stats", "--days", "30", "--root", ws])
            self.assertIn("user constraint(s)", out.getvalue())
            self.assertIn("acceptance", out.getvalue())

    def test_oumv_status_accepts_workspace_dir_in_both_forms(self):
        """`oumv status --workspace_dir <repo>` must answer for that repo: the
        routing brief and the apply_edits nudge both point at the flag."""
        from tokensafe.oumv_gateway import OUMVGateway
        calls = []

        def fake_status(workspace_dir=None, warm_graph=True, verbose=False):
            calls.append(workspace_dir)
            return {
                "frontend": {"status": "OK", "name": "n/a"},
                "backend": {"status": "OK", "name": "n/a"},
                "workspace": workspace_dir,
            }

        with tempfile.TemporaryDirectory() as tmp:
            for argv in (["--workspace_dir", tmp], [f"--workspace_dir={tmp}"]):
                with patch.object(OUMVGateway, "status", side_effect=fake_status), \
                     patch("sys.stdout", io.StringIO()):
                    main(["oumv", "status", *argv])
        self.assertEqual(calls, [tmp, tmp])

    def test_oumv_adoption_json(self):
        import json
        fake_out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "TOKENSAFE_DATA_DIR": tmp,
                "TOKENSAFE_DB_PATH": os.path.join(tmp, "metrics.db"),
                "TOKENSAFE_TELEMETRY_DISABLED": "1",
            }), patch("sys.stdout", fake_out):
                main(["oumv", "adoption", "--json"])
        payload = json.loads(fake_out.getvalue())
        self.assertEqual(payload["window_days"], 30)
        self.assertIn("oumv_call_share", payload)
        self.assertIn("oumv_backed_share", payload)

    def test_cli_expand_ref_found(self):
        from tokensafe.stash import stash_block
        _, marker = stash_block("SECRET_BLOCK_XYZ", source="cli_test")
        hash8 = marker.split("#")[1].split(" ")[0]
        fake_out = io.StringIO()
        with patch("sys.argv", ["tokensafe", "expand-ref", hash8]), patch("sys.stdout", fake_out):
            main()
        self.assertIn("SECRET_BLOCK_XYZ", fake_out.getvalue())

    def test_cli_expand_ref_missing(self):
        with patch("sys.argv", ["tokensafe", "expand-ref", "nonexist8"]):
            with self.assertRaises(SystemExit) as cm:
                main()
            self.assertEqual(cm.exception.code, 1)

    def test_cli_optimize_image(self):
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"not a real image")
            tmp = f.name
        try:
            fake_out = io.StringIO()
            with patch("sys.argv", ["tokensafe", "optimize-image", tmp]), patch("sys.stdout", fake_out):
                main()
            self.assertIn("Using original file", fake_out.getvalue())
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def test_cli_prune_superseded(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write('{"type": "tool_result", "content": "hello"}\n')
            tmp = f.name
        try:
            fake_out = io.StringIO()
            with patch("sys.argv", ["tokensafe", "prune-superseded", tmp]), patch("sys.stdout", fake_out):
                main()
            self.assertIn("Pruned 0 superseded", fake_out.getvalue())
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def test_cli_mistakes_flow(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_out = io.StringIO()
            with patch("os.getcwd", return_value=tmpdir), \
                 patch("sys.argv", ["tokensafe", "mistakes", "record", "--file", "app.py", "--reason", "Dead end test"]), \
                 patch("sys.stdout", fake_out):
                main()
            self.assertIn("Recorded mistake", fake_out.getvalue())

            fake_out2 = io.StringIO()
            with patch("os.getcwd", return_value=tmpdir), \
                 patch("sys.argv", ["tokensafe", "mistakes", "list"]), \
                 patch("sys.stdout", fake_out2):
                main()
            self.assertIn("Dead end test", fake_out2.getvalue())

            fake_out3 = io.StringIO()
            with patch("os.getcwd", return_value=tmpdir), \
                 patch("sys.argv", ["tokensafe", "mistakes", "clear"]), \
                 patch("sys.stdout", fake_out3):
                main()
            self.assertIn("Cleared 1 mistake", fake_out3.getvalue())

    def test_cli_search_and_index(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fpath = os.path.join(tmpdir, "test.py")
            with open(fpath, "w", encoding="utf-8") as f:
                f.write("def unique_search_keyword_777(): pass\n")

            fake_out = io.StringIO()
            with patch("sys.argv", ["tokensafe", "index", tmpdir]), patch("sys.stdout", fake_out):
                main()
            self.assertIn("SQLite FTS5 Full-Text Indexer", fake_out.getvalue())

            fake_out2 = io.StringIO()
            with patch("sys.argv", ["tokensafe", "search", "unique_search_keyword_777", "--path", tmpdir]), patch("sys.stdout", fake_out2):
                main()
            self.assertIn("unique_search_keyword_777", fake_out2.getvalue())


class TestCLIDev(unittest.TestCase):
    """`tokensafe dev` must explain itself instead of launching into nothing."""

    def _workspace(self, files):
        tmp = tempfile.mkdtemp(prefix="tokensafe_dev_")
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        for rel, payload in files.items():
            path = os.path.join(tmp, rel)
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(payload)
        return tmp

    def test_dev_help_prints_usage_without_launching(self):
        fake_out = io.StringIO()
        with patch("tokensafe.cli.subprocess.run", side_effect=AssertionError("must not launch")):
            with patch("sys.stdout", fake_out):
                main(["dev", "--help"])
        out = fake_out.getvalue()
        self.assertIn("tokensafe dev [path]", out)
        self.assertIn("Vite", out)

    def test_dev_refuses_a_directory_without_a_vite_frontend(self):
        ws = self._workspace({"package.json": '{"name":"plain","dependencies":{"express":"^4.0.0"}}'})
        fake_out = io.StringIO()
        with patch("tokensafe.cli.subprocess.run", side_effect=AssertionError("must not launch")):
            with patch("sys.stdout", fake_out):
                with self.assertRaises(SystemExit) as cm:
                    main(["dev", ws])
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("No Vite frontend", fake_out.getvalue())

    def test_dev_runs_the_nested_frontend_not_the_monorepo_root(self):
        ws = self._workspace(
            {
                "package.json": '{"name":"monorepo","private":true}',
                "apps/web/package.json": '{"name":"web","dependencies":{"react":"^19.0.0","vite":"^6.0.0"}}',
            }
        )
        launched = {}

        class _Proc:
            returncode = 0

        def fake_run(cmd, cwd=None, env=None):
            launched["cmd"], launched["cwd"] = cmd, cwd
            return _Proc()

        fake_out = io.StringIO()
        with patch("tokensafe.cli.subprocess.run", side_effect=fake_run):
            with patch("sys.stdout", fake_out):
                with self.assertRaises(SystemExit) as cm:
                    main(["dev", ws])
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(os.path.realpath(launched["cwd"]), os.path.realpath(os.path.join(ws, "apps", "web")))
        self.assertIn(os.path.join("apps", "web"), " ".join(launched["cmd"]))
        self.assertIn("apps/web", fake_out.getvalue())
    def test_dev_accepts_the_framework_flag_in_both_forms(self):
        ws = self._workspace({"package.json": '{"name":"web","dependencies":{"vue":"^3.5.0"},"devDependencies":{"vite":"^6.0.0"}}'})
        launched = {}

        class _Proc:
            returncode = 0

        def fake_run(cmd, cwd=None, env=None):
            launched["cmd"] = cmd
            return _Proc()

        for argv in (["--framework", "vue"], ["--framework=vue"]):
            fake_out = io.StringIO()
            with patch("tokensafe.cli.subprocess.run", side_effect=fake_run):
                with patch("sys.stdout", fake_out):
                    with self.assertRaises(SystemExit) as cm:
                        main(["dev", ws, *argv])
            self.assertEqual(cm.exception.code, 0)
            self.assertIn("--framework=vue", " ".join(launched["cmd"]))
            self.assertNotIn("Ignoring unsupported", fake_out.getvalue())
            self.assertNotIn(os.path.join(ws, "vue"), fake_out.getvalue())

    def test_dev_rejects_an_unknown_framework_before_detecting(self):
        ws = self._workspace({"package.json": '{"name":"web","dependencies":{"react":"^19.0.0"}}'})
        fake_out = io.StringIO()
        with patch("tokensafe.cli.subprocess.run", side_effect=AssertionError("must not launch")):
            with patch("sys.stdout", fake_out):
                with self.assertRaises(SystemExit) as cm:
                    main(["dev", ws, "--framework", "svelte"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("svelte", fake_out.getvalue())

    def test_dev_refuses_a_framework_that_does_not_match_the_app(self):
        ws = self._workspace({"package.json": '{"name":"web","dependencies":{"react":"^19.0.0"},"devDependencies":{"vite":"^6.0.0"}}'})
        fake_out = io.StringIO()
        with patch("tokensafe.cli.subprocess.run", side_effect=AssertionError("must not launch")):
            with patch("sys.stdout", fake_out):
                with self.assertRaises(SystemExit) as cm:
                    main(["dev", ws, "--framework", "vue"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("does not match", fake_out.getvalue())

    def test_tests_json_and_one_line_verdict_preserve_returncode(self):
        from types import SimpleNamespace
        fake_proc = SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="Ran 12 tests in 0.45s\n\nFAILED (failures=1)\n",
            status="exited",
            orphaned=False,
            pgid=None,
        )
        fake_out = io.StringIO()
        with patch("tokensafe.proc_run.run_cancellable", return_value=fake_proc):
            with patch("sys.stdout", fake_out):
                with self.assertRaises(SystemExit) as cm:
                    main(["tests", "--json"])
        self.assertEqual(cm.exception.code, 1)
        payload = json.loads(fake_out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["ran"], 12)
        self.assertEqual(payload["rc"], 1)
        self.assertEqual(payload["verdict"], "Ran 12 · FAIL · 0.5s · rc=1")

    def test_run_wrapped_command_propagates_nonzero_rc(self):
        from types import SimpleNamespace
        from tokensafe.cli import _run_wrapped_command
        fake_proc = SimpleNamespace(
            returncode=2,
            stdout="Ran 4 tests in 0.1s\nOK\n",
            stderr="",
            status="exited",
            orphaned=False,
            pgid=None,
        )
        fake_out = io.StringIO()
        with patch("tokensafe.proc_run.run_cancellable", return_value=fake_proc):
            with patch("sys.stdout", fake_out):
                rc = _run_wrapped_command("pytest -q", emit_json=True)
        self.assertEqual(rc, 2)
        payload = json.loads(fake_out.getvalue())
        self.assertEqual(payload["rc"], 2)
        self.assertEqual(payload["verdict"], "Ran 4 · FAIL · 0.1s · rc=2")

    def test_run_wrapped_command_keeps_compact_diagnostic_output_unfolded(self):
        from types import SimpleNamespace
        from tokensafe.cli import _run_wrapped_command
        compact_json = json.dumps({f"k{i}": f"v{i}" for i in range(60)}, indent=2)
        self.assertGreater(len(compact_json.splitlines()), 40)
        self.assertLess(len(compact_json), 4096)
        fake_proc = SimpleNamespace(
            returncode=0, stdout=compact_json + "\n", stderr="",
            status="exited", orphaned=False, pgid=None,
        )
        buf = io.StringIO()
        with patch("tokensafe.proc_run.run_cancellable", return_value=fake_proc), \
             patch("sys.stdout", buf):
            rc = _run_wrapped_command("python3 diag.py")
        self.assertEqual(rc, 0)
        self.assertNotIn("omitted by TokenSafe", buf.getvalue())
        self.assertIn('"k30": "v30"', buf.getvalue())

        big_stdout = "\n".join(f"item {i}: " + ("x" * 60) for i in range(150)) + "\n"
        fake_big = SimpleNamespace(
            returncode=0, stdout=big_stdout, stderr="",
            status="exited", orphaned=False, pgid=None,
        )
        buf2 = io.StringIO()
        with patch("tokensafe.proc_run.run_cancellable", return_value=fake_big), \
             patch("sys.stdout", buf2):
            rc2 = _run_wrapped_command("python3 big.py")
        self.assertEqual(rc2, 0)
        self.assertIn("omitted by TokenSafe", buf2.getvalue())

if __name__ == "__main__":
    unittest.main()
