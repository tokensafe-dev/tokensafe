"""Regression tests for latent static/runtime bugs fixed in Phase 0."""

import builtins
import json
import os
import shutil
import struct
import tempfile
import threading
import unittest
import zlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tokensafe import cli
from tokensafe.commands.stats import handle_telemetry
from tokensafe.image_downscale import ImageDownscaler
from tokensafe.oumv_gateway import OUMVGateway
from tokensafe.team_cache import TeamCache


def _make_minimal_png(width: int, height: int) -> bytes:
    """Build a valid RGB PNG using only the Python standard library."""

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw_rows = b"".join(b"\x00" + (b"\xff\x00\x00" * width) for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw_rows))
        + _chunk(b"IEND", b"")
    )


class TestStaticBugRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="tokensafe_phase0_")
        self.addCleanup(shutil.rmtree, self.tmp_dir, ignore_errors=True)
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.tmp_dir,
                "TOKENSAFE_DB_PATH": os.path.join(self.tmp_dir, "metrics.db"),
                "TOKENSAFE_TELEMETRY_DISABLED": "1",
                "TOKENSAFE_TESTS": "1",
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_team_cache_put_outbox_fallback_posts_without_unbound_local(self):
        cloud_url = "https://api.tokensafe.dev"
        TeamCache._clear_cooldown(cloud_url, "put")
        self.addCleanup(TeamCache._clear_cooldown, cloud_url, "put")

        posted = threading.Event()
        captured: dict = {}

        def _fake_urlopen(req, timeout=1.5, context=None):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            resp = MagicMock()
            resp.status = 200
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            posted.set()
            return resp

        with patch.dict(os.environ, {"TOKENSAFE_TEAM_CACHE": "1"}), \
             patch.object(TeamCache, "_get_cloud_url", return_value=cloud_url), \
             patch.object(TeamCache, "_is_team_tier", return_value=(True, "TS2.test-key")), \
             patch("tokensafe.team_policy.TeamPolicy.is_sync_allowed", return_value=True), \
             patch("tokensafe.team_outbox.enqueue", return_value=False), \
             patch("tokensafe.team_signing.TeamSigning.sign_entry", return_value={}), \
             patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            TeamCache.put("SKELETON", "phase0_key", "def ok(): pass", tokens_saved=42)
            self.assertTrue(posted.wait(timeout=2.0), "fallback worker thread did not post payload")

        self.assertEqual(captured["url"], f"{cloud_url}/api/team/cache")
        body = captured["body"]
        self.assertEqual(body["license_key"], "TS2.test-key")
        self.assertEqual(body["type"], "SKELETON")
        self.assertEqual(body["tokens_saved"], 42)

    def test_oumv_understand_why_state_delegates_without_name_error(self):
        sample_py = os.path.join(self.tmp_dir, "sample.py")
        with open(sample_py, "w", encoding="utf-8") as fh:
            fh.write("def hello() -> str:\n    return 'hi'\n")

        with patch("tokensafe.oumv_gateway.get_active_workspace", return_value=self.tmp_dir), \
             patch.object(OUMVGateway, "get_endpoints", return_value=(None, None)), \
             patch.object(OUMVGateway, "mark_oumv_used"):
            res = OUMVGateway.understand(
                query="why_state",
                target=sample_py,
                runtime="auto",
                workspace_dir=self.tmp_dir,
                request_id="req-phase0",
            )

        self.assertIsInstance(res, dict)
        self.assertEqual(res.get("query"), "causality")

    def test_cli_telemetry_sync_delegates_to_cli_main(self):
        fake_main = MagicMock(return_value="synced")
        mock_cli = SimpleNamespace(
            sys=cli.sys,
            os=cli.os,
            re=cli.re,
            json=cli.json,
            shutil=cli.shutil,
            shlex=cli.shlex,
            subprocess=cli.subprocess,
            time=cli.time,
            Optional=cli.Optional,
            List=cli.List,
            Dict=cli.Dict,
            Any=cli.Any,
            Tuple=cli.Tuple,
            MetricsTracker=cli.MetricsTracker,
            oumv_policy=cli.oumv_policy,
            command_registry=cli.command_registry,
            SCRIPT_DIR=cli.SCRIPT_DIR,
            PROJECT_ROOT=cli.PROJECT_ROOT,
            _run_wrapped_command=cli._run_wrapped_command,
            summarize_unittest_output=cli.summarize_unittest_output,
            _describe_age=cli._describe_age,
            _first_path_arg=cli._first_path_arg,
            _run_config_command=cli._run_config_command,
            main=fake_main,
        )
        result = handle_telemetry("telemetry", ["telemetry", "sync", "--dry-run"], mock_cli)
        self.assertEqual(result, "synced")
        fake_main.assert_called_once_with(["sync", "--dry-run"])

        sync_handler = MagicMock()
        with patch.dict(cli.COMMAND_HANDLERS, {"sync": sync_handler}):
            cli.main(["telemetry", "sync"])
        sync_handler.assert_called_once()
        self.assertEqual(sync_handler.call_args.args[0], "sync")
        self.assertEqual(sync_handler.call_args.args[1], ["sync"])

    def test_image_downscale_fallback_returns_original_path_without_engines(self):
        img_path = os.path.join(self.tmp_dir, "tiny.png")
        with open(img_path, "wb") as fh:
            fh.write(_make_minimal_png(32, 32))

        real_import = builtins.__import__

        def _block_pil(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "PIL" or name.startswith("PIL."):
                raise ImportError("PIL blocked for fallback test")
            return real_import(name, globals, locals, fromlist, level)

        with patch("tokensafe.image_downscale.get_image_dimensions", return_value=(32, 32)), \
             patch("builtins.__import__", side_effect=_block_pil), \
             patch("tokensafe.image_downscale.shutil.which", return_value=None):
            res = ImageDownscaler.optimize(img_path, max_edge=16, cache_dir=self.tmp_dir)

        self.assertTrue(res["success"])
        self.assertFalse(res["was_downscaled"])
        self.assertEqual(res["original_path"], img_path)
        self.assertEqual(res["optimized_path"], img_path)
        self.assertEqual(res["dimensions"], (32, 32))

    def test_uninstall_mcp_config_unknown_type_returns_tuple_not_none(self):
        from tokensafe.installer import AgentInstaller

        fake_registry = {"fake_agent": {"type": "unknown_future_type"}}
        with patch.dict("tokensafe.installer.AGENTS_REGISTRY", fake_registry):
            res = AgentInstaller.uninstall_mcp_config("fake_agent")
        self.assertEqual(res, (False, "Unsupported type"))

    def test_strip_managed_block_unclosed_marker_preserves_trailing_content(self):
        from tokensafe.installer import AgentInstaller

        lines = [
            'model = "gpt-5"\n',
            f"{AgentInstaller._CODEX_BLOCK_START}\n",
            "[model_providers.tokensafe]\n",
            'base_url = "http://127.0.0.1:8765/v1"\n',
            "\n",
            "[mcp_servers.other]\n",
            'command = "other-mcp"\n',
        ]
        stripped = AgentInstaller._strip_managed_block(
            lines,
            AgentInstaller._CODEX_BLOCK_START,
            AgentInstaller._CODEX_BLOCK_END,
        )
        joined = "".join(stripped)
        self.assertIn('model = "gpt-5"', joined)
        self.assertNotIn("model_providers.tokensafe", joined)
        self.assertIn("[mcp_servers.other]", joined)
        self.assertIn('command = "other-mcp"', joined)

    def test_release_pyproject_bump_preserves_python_version(self):
        import sys

        scripts_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import release

        sample = (
            "[project]\n"
            'version = "5.26.5"\n'
            "[tool.mypy]\n"
            'python_version = "3.10"\n'
            "[tool.ty.environment]\n"
            'python-version = "3.10"\n'
        )
        pyproject = os.path.join(self.tmp_dir, "pyproject.toml")
        with open(pyproject, "w", encoding="utf-8") as fh:
            fh.write(sample)

        changed = release.replace_in_file(
            "pyproject.toml",
            r'(?m)^(version\s*=\s*)"[^"]+"',
            r'\g<1>"5.26.6"',
            root_dir=self.tmp_dir,
        )
        self.assertTrue(changed)
        with open(pyproject, "r", encoding="utf-8") as fh:
            updated = fh.read()
        self.assertIn('version = "5.26.6"', updated)
        self.assertIn('python_version = "3.10"', updated)
        self.assertIn('python-version = "3.10"', updated)


if __name__ == "__main__":
    unittest.main()
