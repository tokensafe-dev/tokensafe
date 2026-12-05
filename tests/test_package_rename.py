"""The Python package installs as `tokensafe`, not the generic top-level `src`.

Configs written by older installs still launch `<install>/src/mcp_server.py`
or `python -m src.proxy`; the legacy shims in src/ must keep those working, and
`tokensafe install` must rewrite them to the new location.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tokensafe import installer
from tokensafe.installer import AGENTS_REGISTRY, AgentInstaller


def _isolated_env(workdir):
    env = dict(os.environ)
    env["TOKENSAFE_DATA_DIR"] = workdir
    env["TOKENSAFE_HOME"] = workdir
    env["TOKENSAFE_DB_PATH"] = os.path.join(workdir, "metrics.db")
    env["TOKENSAFE_MCP_AUTORELOAD"] = "0"
    env["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
    env.pop("PYTHONPATH", None)
    return env


class PackageLayoutTests(unittest.TestCase):
    def test_installer_writes_new_server_path(self):
        self.assertEqual(
            installer.MCP_SERVER_PATH,
            os.path.join(installer.PROJECT_ROOT, "tokensafe", "mcp_server.py"),
        )
        self.assertTrue(os.path.isfile(installer.MCP_SERVER_PATH))

    def test_legacy_shim_holds_launchers_only(self):
        shim = os.path.join(ROOT, "src")
        modules = sorted(f for f in os.listdir(shim) if f.endswith(".py"))
        self.assertEqual(modules, ["__init__.py", "cli.py", "mcp_server.py", "proxy.py"])

    def test_wheel_does_not_ship_src(self):
        try:
            import tomllib
        except ImportError:
            self.skipTest("tomllib needs Python 3.11+")
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as handle:
            cfg = tomllib.load(handle)
        include = cfg["tool"]["setuptools"]["packages"]["find"]["include"]
        self.assertEqual(include, ["tokensafe*"])
        for target in cfg["project"]["scripts"].values():
            self.assertTrue(target.startswith("tokensafe."), target)

    def test_running_mcp_server_recognised_at_both_paths(self):
        for path in ("/opt/tokensafe/src/mcp_server.py",
                     "/opt/site-packages/tokensafe/mcp_server.py"):
            self.assertTrue(AgentInstaller._is_tokensafe_mcp_command(f"python3 {path}"), path)
        self.assertFalse(AgentInstaller._is_tokensafe_mcp_command("python3 /opt/other/mcp_server.py"))


class LegacyConfigTests(unittest.TestCase):
    def setUp(self):
        self.workdir = tempfile.mkdtemp(prefix="ts_rename_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.workdir, ignore_errors=True))

    def test_legacy_mcp_server_path_still_serves(self):
        request = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "t", "version": "0"}},
        }) + "\n"
        run = subprocess.run(
            [sys.executable, os.path.join(ROOT, "src", "mcp_server.py")],
            input=request.encode("utf-8"), capture_output=True,
            env=_isolated_env(self.workdir), cwd=self.workdir, timeout=90,
        )
        out = run.stdout.decode("utf-8", "replace")
        replies = [json.loads(line) for line in out.splitlines() if line.strip().startswith("{")]
        self.assertTrue(any(r.get("id") == 1 and "result" in r for r in replies),
                        out + run.stderr.decode("utf-8", "replace"))

    def test_legacy_module_launch_forwards(self):
        # launchd/systemd units from older installs run `python -m src.proxy`
        # with WorkingDirectory=<install root>; `-m src.cli` uses the same path.
        run = subprocess.run(
            [sys.executable, "-m", "src.cli", "--help"],
            capture_output=True, text=True, env=_isolated_env(self.workdir), cwd=ROOT, timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("tokensafe", run.stdout.lower())

    def test_install_rewrites_legacy_server_path(self):
        config = os.path.join(self.workdir, "config.toml")
        with open(config, "w", encoding="utf-8") as handle:
            handle.write('[mcp_servers.tokensafe]\ncommand = "/old/python3"\n'
                         'args = ["/old/tokensafe/src/mcp_server.py"]\n')
        orig = AGENTS_REGISTRY["codex"]
        AGENTS_REGISTRY["codex"] = {"name": "OpenAI Codex", "type": "codex_toml",
                                    "config_path": config, "detect_path": self.workdir}
        try:
            ok, msg = AgentInstaller.install_mcp_config("codex")
        finally:
            AGENTS_REGISTRY["codex"] = orig
        self.assertTrue(ok, msg)
        raw = open(config, encoding="utf-8").read()
        self.assertNotIn("src/mcp_server.py", raw)
        # MCP entries point at the stable root (version-independent), so an
        # npm/npx/pip upgrade does not leave a timestamped package path behind.
        self.assertIn("tokensafe/mcp_server.py", raw.replace("\\\\", "/"))


if __name__ == "__main__":
    unittest.main()
