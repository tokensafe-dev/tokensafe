import unittest
from unittest.mock import patch

from tokensafe.bench import live_dev


class TestLiveDevBench(unittest.TestCase):
    def test_live_dev_session_respects_existing_server_ownership(self):
        with patch("tokensafe.oumv_gateway.OUMVGateway.get_live_ports", return_value=[5173]), \
             patch("tokensafe.oumv_gateway.OUMVGateway.get_endpoints", return_value=({"url": "http://127.0.0.1:5173"}, None)), \
             patch("tokensafe.dev_supervisor.start") as mock_start, \
             patch("tokensafe.dev_supervisor.stop") as mock_stop:
            with live_dev.LiveDevSession("/tmp", open_browser=False) as sess:
                self.assertFalse(sess.owned)
                self.assertTrue(sess.info["live"])
                self.assertEqual(sess.info["origin"], "existing")
            mock_start.assert_not_called()
            mock_stop.assert_not_called()

    def test_live_dev_session_stops_server_it_started(self):
        with patch("tokensafe.oumv_gateway.OUMVGateway.get_live_ports", side_effect=[[], [5174]]), \
             patch("tokensafe.oumv_gateway.OUMVGateway.get_endpoints", return_value=({"url": "http://127.0.0.1:5174"}, None)), \
             patch("tokensafe.dev_supervisor.start", return_value={"pid": 4321, "url": "http://127.0.0.1:5174"}) as mock_start, \
             patch("tokensafe.dev_supervisor.wait_live", return_value={"live": True, "live_ports": [5174], "url": "http://127.0.0.1:5174"}), \
             patch("tokensafe.dev_supervisor.stop") as mock_stop:
            with live_dev.LiveDevSession("/tmp", open_browser=False) as sess:
                self.assertTrue(sess.owned)
                self.assertEqual(sess.info["origin"], "spawned")
                self.assertEqual(sess.info["live_ports"], [5174])
            mock_start.assert_called_once()
            mock_stop.assert_called_once()

    def test_run_mechanics_probes_all_six_actions_and_renders_markdown(self):
        calls = []

        def fake_handle(tool_name, args):
            calls.append((tool_name, args.get("action"), args.get("query")))
            return {"content": [{"type": "text", "text": '{"live": true, "mode": "FULLSTACK_PULSE"}'}]}

        with patch("tokensafe.mcp.protocol.handle_tool_call", side_effect=fake_handle):
            rows = live_dev.run_mechanics(
                "/tmp",
                target_file="src/App.tsx",
                target_symbol="App",
            )
        self.assertEqual(
            [r["probe"] for r in rows],
            ["status", "observe_L0", "observe_L1", "understand_causality", "understand_impact", "verify"],
        )
        self.assertEqual(len(calls), 6)
        for r in rows:
            self.assertTrue(r["ok"])
            self.assertTrue(r["live_detected"])
            self.assertGreaterEqual(r["bytes"], 10)
            self.assertGreaterEqual(r["tokens"], 1)

        md = live_dev.render_markdown({
            "repo": "/tmp",
            "repo_name": "tmp",
            "generated_at": "2026-12-24T00:00:00Z",
            "model": "deepseek-chat",
            "runs": 1,
            "budget_usd": 0.6,
            "dev_session": {"live": True, "origin": "spawned", "url": "http://127.0.0.1:5174", "live_ports": [5174]},
            "mechanics": rows,
            "arm_summary": [{
                "arm": "default",
                "runs": 1,
                "solved": 1,
                "turns_per_solved": 4.0,
                "median_bytes_per_call": 1200.0,
                "usd_per_solved": 0.002,
                "oumv_tasks": 1,
                "tool_tasks": {"oumv": 1, "smart_read_file": 1},
            }],
        })
        self.assertIn("## Live mechanics", md)
        self.assertIn("## Live agent A/B eval", md)
        self.assertIn("`understand_causality`", md)
        self.assertIn("1/1", md)
        self.assertFalse(live_dev._detect_live('{"mode": "FULLSTACK_PULSE", "staticAnalysis": {"mode": "STATIC_OFFLINE_PULSE"}}'))
        self.assertTrue(live_dev._detect_live('{"mode": "FULLSTACK_PULSE", "frontend": {"status": "ok", "url": "http://localhost:5173"}}'))

    def test_oumv_gateway_discovers_direct_child_runtime_in_multi_repo_container(self):
        import json
        import os
        import tempfile
        from tokensafe.oumv_gateway import OUMVGateway

        saved_home = os.environ.get("TOKENSAFE_HOME")
        with tempfile.TemporaryDirectory() as tmp:
            ts_home = os.path.join(tmp, "tshome")
            container = os.path.join(tmp, "container")
            web = os.path.join(container, "web")
            deep = os.path.join(container, "sub", "deepweb")
            os.makedirs(web, exist_ok=True)
            os.makedirs(deep, exist_ok=True)
            with open(os.path.join(web, "package.json"), "w", encoding="utf-8") as fh:
                fh.write('{"name": "web"}\n')
            with open(os.path.join(deep, "package.json"), "w", encoding="utf-8") as fh:
                fh.write('{"name": "deepweb"}\n')
            os.environ["TOKENSAFE_HOME"] = ts_home
            try:
                for app_dir, port in ((web, 5173), (deep, 5174)):
                    lp = OUMVGateway.global_runtime_file(app_dir)
                    os.makedirs(os.path.dirname(lp), exist_ok=True)
                    with open(lp, "w", encoding="utf-8") as fh:
                        json.dump({
                            "workspaceRoot": os.path.realpath(app_dir),
                            "frontend": {"url": f"http://127.0.0.1:{port}/__oumv/rpc"},
                        }, fh)
                    os.chmod(lp, 0o600)
                web_lp = OUMVGateway.global_runtime_file(web)
                deep_lp = OUMVGateway.global_runtime_file(deep)
                children = OUMVGateway._child_runtime_files(container)
                self.assertIn(web_lp, children)
                self.assertNotIn(deep_lp, children)
                with patch.object(OUMVGateway, "_is_port_open", return_value=True):
                    self.assertEqual(OUMVGateway.get_live_ports(container), [5173])
            finally:
                if saved_home is None:
                    os.environ.pop("TOKENSAFE_HOME", None)
                else:
                    os.environ["TOKENSAFE_HOME"] = saved_home


if __name__ == "__main__":
    unittest.main()
