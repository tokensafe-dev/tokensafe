"""UTF-8 stdio: a Windows code page must not kill the server or a hook.

The MCP server wrote ``json.dumps(..., ensure_ascii=False)`` to a cp1252 pipe;
one non-Latin-1 character raised ``UnicodeEncodeError``, the loop caught it by
exiting, and every later tool call in that session failed. Hooks read stdin
with the same code page and silently degraded to ``{}``.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

from tokensafe.stdio_io import ensure_utf8_stdio

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Utf8StdioTest(unittest.TestCase):
    def test_reconfigure_makes_the_stream_utf8(self):
        ensure_utf8_stdio()
        self.assertEqual((sys.stdout.encoding or "").lower().replace("_", "-"), "utf-8")

    def test_a_cp1252_stream_cannot_print_the_arrow(self):
        env = dict(os.environ, PYTHONIOENCODING="cp1252")
        broken = subprocess.run(
            [sys.executable, "-c", "print('→')"],
            capture_output=True,
            env=env,
            cwd=ROOT,
        )
        self.assertNotEqual(broken.returncode, 0)

        fixed = subprocess.run(
            [
                sys.executable,
                "-c",
                "from tokensafe.stdio_io import ensure_utf8_stdio; ensure_utf8_stdio(); print('→')",
            ],
            capture_output=True,
            env=env,
            cwd=ROOT,
        )
        self.assertEqual(fixed.returncode, 0, fixed.stderr)
        self.assertIn("→", fixed.stdout.decode("utf-8"))

    def test_hook_payload_with_non_ascii_workspace_survives_cp1252(self):
        workdir = tempfile.mkdtemp(prefix="tokensafe_utf8_hook_")
        payload = json.dumps({"workspacePaths": [os.path.join(workdir, "José — приложение")]})
        env = dict(os.environ, PYTHONIOENCODING="cp1252")
        env["TOKENSAFE_DATA_DIR"] = workdir
        env["TOKENSAFE_HOME"] = workdir
        env["TOKENSAFE_DB_PATH"] = os.path.join(workdir, "metrics.db")
        run = subprocess.run(
            [sys.executable, os.path.join(ROOT, "hooks", "post_tool_use.py")],
            input=payload.encode("utf-8"),
            capture_output=True,
            env=env,
            cwd=ROOT,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr.decode("utf-8", "replace"))
        self.assertEqual(run.stdout.strip(), b"{}")

    def test_the_proxy_banner_survives_a_cp1252_pipe(self):
        """proxy.log 2026-12-16: six UnicodeEncodeError on the ⚡ banner.

        The print sits before serve_forever(), so the daemon exited instead of
        serving. A cp1252 stdout must not be able to do that."""
        env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONUTF8="0")
        run = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from tokensafe.proxy_pkg.server import run_proxy; "
                "from tokensafe.stdio_io import ensure_utf8_stdio; "
                "ensure_utf8_stdio(); "
                "print(f'\\n\u26a1 TokenSafe Local AI Proxy running')",
            ],
            capture_output=True,
            env=env,
            cwd=ROOT,
        )
        self.assertEqual(run.returncode, 0, run.stderr.decode("utf-8", "replace"))
        self.assertIn("TokenSafe Local AI Proxy", run.stdout.decode("utf-8", "replace"))

    def test_run_proxy_switches_stdout_to_utf8_before_the_banner(self):
        """The banner is unencodable on cp1252; run_proxy must fix the stream first."""
        import inspect

        from tokensafe.proxy_pkg import server as proxy_server

        source = inspect.getsource(proxy_server.run_proxy)
        banner = source.index("TokenSafe Local AI Proxy running")
        guard = source.index("ensure_utf8_stdio()")
        self.assertLess(guard, banner, "ensure_utf8_stdio must run before the banner print")

    def test_the_mcp_server_answers_after_a_non_ascii_file_read(self):
        workdir = tempfile.mkdtemp(prefix="tokensafe_utf8_mcp_")
        target = os.path.join(workdir, "note.md")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("# Note\n\narrow → emoji 😀\n")

        requests = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "smart_read_file",
                            "arguments": {"path": target, "force_full": True},
                        },
                    }
                ),
            ]
        ) + "\n"
        env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONUTF8="0")
        env["TOKENSAFE_DATA_DIR"] = workdir
        env["TOKENSAFE_HOME"] = workdir
        env["TOKENSAFE_DB_PATH"] = os.path.join(workdir, "metrics.db")
        env["TOKENSAFE_MCP_AUTORELOAD"] = "0"
        run = subprocess.run(
            [sys.executable, os.path.join(ROOT, "tokensafe", "mcp_server.py")],
            input=requests.encode("utf-8"),
            capture_output=True,
            env=env,
            cwd=ROOT,
            timeout=90,
        )
        out = run.stdout.decode("utf-8", "replace")
        lines = [line for line in out.splitlines() if line.strip().startswith("{")]
        self.assertGreaterEqual(len(lines), 2, out + run.stderr.decode("utf-8", "replace"))
        replies = [json.loads(line) for line in lines]
        ids = {reply.get("id") for reply in replies}
        self.assertIn(1, ids)
        self.assertIn(2, ids)
        self.assertIn("→", out)


if __name__ == "__main__":
    unittest.main()
