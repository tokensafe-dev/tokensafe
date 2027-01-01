try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scripts import bench_proxy_live  # noqa: E402


class TestBenchProxyLiveIsolation(unittest.TestCase):
    def _capture_run(self, task, arm="plain+proxy"):
        captured = {}

        def fake_plain_tools(tool_root, workspace, test_cmd=""):
            captured["tool_root"] = tool_root
            captured["workspace"] = workspace
            return {}

        def fake_profile_tools(tool_root, workspace, profile, test_cmd=""):
            captured["tool_root"] = tool_root
            captured["workspace"] = workspace
            captured["profile"] = profile
            return [], {}

        def fake_run_agent(*args, **kwargs):
            captured["active_ws_env"] = os.environ.get("TOKENSAFE_ACTIVE_WORKSPACE")
            captured["ws_exists_during_run"] = os.path.isdir(captured["workspace"])
            return {"usage": {"input_tokens": 0, "cache_hit_tokens": 0, "output_tokens": 0, "usd": 0.0}, "steps": 0}

        with mock.patch.object(bench_proxy_live, "_plain_tools", side_effect=fake_plain_tools), \
                mock.patch.object(bench_proxy_live, "_profile_tools", side_effect=fake_profile_tools), \
                mock.patch.object(bench_proxy_live, "run_agent", side_effect=fake_run_agent), \
                mock.patch.object(bench_proxy_live, "DeepSeekClient"):
            bench_proxy_live._run_one(
                arm=arm,
                task=task,
                proxy_url="http://127.0.0.1:9999/v1",
                model="deepseek-chat",
                max_steps=1,
                budget_usd=0.05,
                audit_path=os.path.join(tempfile.gettempdir(), "nonexistent_audit.jsonl"),
                foreign_noise=False,
            )
        return captured

    def test_fixture_task_uses_isolated_tmp_ws_as_root(self):
        task = {
            "id": "fixture-test",
            "repo": "docs/eval-fixtures/fullstack-oumv",
            "prompt": "noop",
            "oracle": [],
        }
        for arm in ("plain+proxy", "default+proxy"):
            captured = self._capture_run(task, arm=arm)
            self.assertEqual(captured["tool_root"], captured["workspace"])
            self.assertNotEqual(os.path.realpath(captured["tool_root"]), os.path.realpath(bench_proxy_live.ROOT))
            self.assertEqual(captured["active_ws_env"], captured["workspace"])
            self.assertTrue(captured["ws_exists_during_run"])

    def test_repo_wide_task_uses_root_without_copying_git(self):
        task = {
            "id": "repo-wide-test",
            "prompt": "noop",
            "oracle": [],
        }
        seen_git = []
        real_copytree = bench_proxy_live.shutil.copytree

        def spy_copytree(src, dst, *args, **kwargs):
            seen_git.append(os.path.exists(os.path.join(src, ".git")))
            return real_copytree(src, dst, *args, **kwargs)

        with mock.patch.object(bench_proxy_live.shutil, "copytree", side_effect=spy_copytree):
            captured = self._capture_run(task, arm="default+proxy")

        self.assertEqual(seen_git, [])
        self.assertEqual(captured["tool_root"], bench_proxy_live.ROOT)
        self.assertNotEqual(captured["workspace"], bench_proxy_live.ROOT)
        self.assertEqual(captured["active_ws_env"], bench_proxy_live.ROOT)


if __name__ == "__main__":
    unittest.main()
