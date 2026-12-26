"""Tests for the local GUI control panel (`tokensafe panel`).

The suite is hermetic: every test points TOKENSAFE_HOME / TOKENSAFE_DATA_DIR /
TOKENSAFE_DB_PATH at a scratch directory, so it never reads or writes the real
machine state. The server tests use a real loopback socket on an ephemeral port.
"""

import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from tokensafe import panel  # noqa: F401  (package import smoke)
from tokensafe.metrics import MetricsTracker
from tokensafe.oumv_home import permission_denial, policy_file, ws_id
from tokensafe.panel import actions, data, discovery, jobs
from tokensafe.panel import server as panel_server
from tokensafe.version_checker import CURRENT_VERSION


class PanelTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = self.tmp.name
        self.home = os.path.join(self.root, "home")
        self.data_dir = os.path.join(self.root, "data")
        os.makedirs(self.home, exist_ok=True)
        os.makedirs(self.data_dir, exist_ok=True)
        self.env = mock.patch.dict(
            os.environ,
            {
                "TOKENSAFE_HOME": self.home,
                "TOKENSAFE_DATA_DIR": self.data_dir,
                "TOKENSAFE_DB_PATH": os.path.join(self.data_dir, "metrics.db"),
                "TOKENSAFE_TELEMETRY_DISABLED": "1",
            },
            clear=False,
        )
        self.env.start()
        data.invalidate()
        actions.invalidate()
        discovery.set_session_root(None)

    def tearDown(self):
        discovery.set_session_root(None)
        data.invalidate()
        actions.invalidate()
        self.env.stop()
        self.tmp.cleanup()

    def project(self, name="app"):
        path = os.path.join(self.root, name)
        os.makedirs(os.path.join(path, ".tokensafe"), exist_ok=True)
        with open(os.path.join(path, "package.json"), "w", encoding="utf-8") as handle:
            json.dump({"name": name, "dependencies": {"react": "^18.0.0"}}, handle)
        return path

    def write_repo_config(self, path, payload):
        target = os.path.join(path, ".tokensafe", "oumv.json")
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        return target

    @staticmethod
    def _read(path):
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()


class TestMetricsSeries(PanelTestBase):
    def test_daily_series_is_dense_and_today_is_live(self):
        tracker = MetricsTracker()
        tracker.record_event("s1", "TOOL_READ", 1000, 200, measurement="measured")
        tracker.record_event("s1", "PROMPT", 500, 400, measurement="estimated")
        daily = tracker.get_daily_saved(14)
        self.assertEqual(len(daily), 14)
        self.assertEqual(daily[-1]["saved"], 800)  # measured only
        self.assertTrue(all("date" in point and "saved" in point for point in daily))
        today = tracker.get_today_saved()
        self.assertEqual(today["steps"], 1)  # measured only
        self.assertEqual(today["saved"], 800)

    def test_overview_headline_is_measured_only(self):
        tracker = MetricsTracker()
        tracker.record_event("s1", "TOOL_READ", 1000, 100, measurement="measured")
        tracker.record_event("s1", "PROMPT", 1000, 900, measurement="estimated")
        data.invalidate()
        payload = data.overview()
        self.assertEqual(payload["stats"]["measured"], 900)
        self.assertEqual(payload["stats"]["estimated"], 100)
        self.assertNotEqual(payload["stats"]["measured"], 1000)
        self.assertEqual(payload["versions"]["tokensafe"], CURRENT_VERSION)
        self.assertEqual(len(payload["stats"]["daily"]), 14)
        self.assertIn("oumv_adoption", payload["stats"])
        environment = payload["quality"]["environment"]
        self.assertGreaterEqual(environment["total_static_tokens_per_turn"], 0)
        self.assertIn("rules_issues", environment)


class TestDiscovery(PanelTestBase):
    def test_session_root_and_manual_entry_dedupe(self):
        path = self.project()
        discovery.set_session_root(path)
        discovery.add_project(path)
        items = discovery.known_projects()
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["manual"])
        self.assertTrue(items[0]["exists"])
        self.assertEqual(items[0]["id"], ws_id(path))

    def test_manual_round_trip_and_remove(self):
        path = self.project("alpha")
        discovery.add_project(path)
        state_path = discovery.state_path()
        self.assertTrue(os.path.isfile(state_path))
        with open(state_path, "r", encoding="utf-8") as handle:
            persisted = json.load(handle)
        self.assertEqual(os.path.realpath(persisted["projects"][0]["path"]), os.path.realpath(path))
        self.assertTrue(discovery.remove_project(path))
        self.assertFalse(discovery.remove_project(path))

    def test_inject_state_is_discovered(self):
        path = self.project("wired")
        inject = os.path.join(self.home, "inject", ws_id(path))
        os.makedirs(inject, exist_ok=True)
        with open(os.path.join(inject, "config.json"), "w", encoding="utf-8") as handle:
            json.dump({"path": os.path.join(path, ".tokensafe", "oumv.json")}, handle)
        with mock.patch("tokensafe.paths.is_transient_dir", return_value=False):
            items = discovery.known_projects()
            found = discovery.find_by_id(ws_id(path))
        self.assertIn(os.path.realpath(path), [os.path.realpath(item["path"]) for item in items])
        self.assertEqual(found["path"], os.path.realpath(path))

    def test_add_rejects_missing_directory(self):
        with self.assertRaises(ValueError):
            discovery.add_project(os.path.join(self.root, "nope"))


class TestPermissions(PanelTestBase):
    def test_off_writes_out_of_repo_deny_and_keeps_repo_config(self):
        path = self.project()
        repo_config = self.write_repo_config(path, {
            "version": 1,
            "project": {"name": "app"},
            "oumv": {"enabled": True, "profiles": ["frontend"]},
            "permissions": {"observe": True, "mutate": True},
        })
        before = self._read(repo_config)

        result = actions.set_permission(path, "mutate", False)
        self.assertFalse(result["enabled"])
        self.assertTrue(os.path.isfile(policy_file(path)))
        with open(policy_file(path), "r", encoding="utf-8") as handle:
            policy = json.load(handle)
        self.assertIs(policy["permissions"]["mutate"], False)
        self.assertIsNotNone(permission_denial(path, "mutate"))
        self.assertEqual(self._read(repo_config), before)

        refreshed = actions.effective_permissions(path)
        self.assertFalse(refreshed["mutate"]["enabled"])

        actions.set_permission(path, "mutate", True)
        self.assertIsNone(permission_denial(path, "mutate"))
        self.assertTrue(actions.effective_permissions(path)["mutate"]["enabled"])

    def test_on_preserves_unrelated_config_keys(self):
        path = self.project()
        repo_config = self.write_repo_config(path, {
            "version": 1,
            "project": {"name": "custom-name"},
            "oumv": {"enabled": True, "profiles": ["frontend"]},
            "adapters": {"frontend": {"provider": "react", "framework": "react", "mode": "hybrid"}},
            "permissions": {"observe": True, "mutate": False},
        })
        actions.set_permission(path, "mutate", True)
        with open(repo_config, "r", encoding="utf-8") as handle:
            config = json.load(handle)
        self.assertEqual(config["project"]["name"], "custom-name")
        self.assertEqual(config["adapters"]["frontend"]["provider"], "react")
        self.assertIs(config["permissions"]["mutate"], True)

    def test_unknown_permission_is_refused(self):
        path = self.project()
        with self.assertRaises(ValueError):
            actions.set_permission(path, "productionRuntime", False)

    def test_unknown_action_is_refused(self):
        path = self.project()
        with self.assertRaises(ValueError):
            actions.run(path, "rm -rf", {})


class TestCommands(PanelTestBase):
    def test_catalog_is_an_allowlist(self):
        ids = {entry["id"] for entry in jobs.catalog()}
        self.assertIn("oumv-doctor", ids)
        self.assertIn("savings", ids)
        self.assertNotIn("rm", ids)
        with self.assertRaises(ValueError):
            jobs.start("rm -rf /")

    def test_invalid_locale_is_refused(self):
        path = self.project()
        discovery.set_session_root(path)
        with self.assertRaises(ValueError):
            jobs.start("dict-lint", path, {"locale": "../etc"})

    def test_project_command_needs_a_project(self):
        with self.assertRaises(ValueError):
            jobs.start("oumv-doctor", None)

    def test_managed_python_is_a_real_executable(self):
        executable = jobs.python_executable()
        self.assertTrue(os.path.isfile(executable))
        self.assertTrue(os.access(executable, os.X_OK))

    def test_run_streams_and_finishes(self):
        job = jobs.start("savings")
        self.assertTrue(job.get("id"))
        deadline = time.time() + 60
        snapshot = job
        while time.time() < deadline:
            snapshot = jobs.view(job["id"], 0) or {}
            if snapshot.get("status") in ("done", "failed", "cancelled"):
                break
            time.sleep(0.25)
        self.assertIn(snapshot.get("status"), ("done", "failed"))
        self.assertTrue(snapshot.get("offset") is not None)
        if snapshot.get("status") == "done":
            self.assertEqual(snapshot.get("exit_code"), 0)
            self.assertTrue(snapshot.get("output"))


class TestServer(PanelTestBase):
    def setUp(self):
        super().setUp()
        self.server, self.port = panel_server.create_server("127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        super().tearDown()

    def request(self, path, token=True, method="GET", body=None, headers=None):
        merged = {}
        if headers:
            merged.update(headers)
        if token:
            merged["X-Panel-Token"] = self.server.token
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            merged["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=payload, headers=merged, method=method)
        return urllib.request.urlopen(req, timeout=15)

    def status(self, path, **kwargs):
        try:
            response = self.request(path, **kwargs)
            return response.status
        except urllib.error.HTTPError as exc:
            return exc.code

    def test_index_injects_token_and_csp(self):
        response = self.request("/")
        html = response.read().decode("utf-8")
        self.assertEqual(response.status, 200)
        self.assertIn('name="panel-token"', html)
        self.assertIn(self.server.token, html)
        self.assertNotIn("__PANEL_TOKEN__", html)
        self.assertIn("Content-Security-Policy", response.headers)

    def test_api_requires_the_panel_token(self):
        self.assertEqual(self.status("/api/overview", token=False), 403)
        response = self.request("/api/overview")
        payload = json.loads(response.read().decode("utf-8"))
        self.assertIn("versions", payload)
        self.assertEqual(payload["versions"]["tokensafe"], CURRENT_VERSION)

    def test_static_assets_are_allowlisted(self):
        css = self.request("/assets/app.css")
        self.assertEqual(css.status, 200)
        self.assertIn("text/css", css.headers.get("Content-Type", ""))
        self.assertEqual(self.status("/assets/nope.js"), 404)
        self.assertEqual(self.status("/assets/../server.py"), 404)

    def test_cross_origin_post_is_refused(self):
        status = self.status(
            "/api/projects",
            method="POST",
            body={"path": self.project()},
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(status, 403)

    def test_unknown_action_is_a_bad_request(self):
        path = self.project()
        discovery.set_session_root(path)
        status = self.status(
            f"/api/projects/{ws_id(path)}/actions",
            method="POST",
            body={"action": "shell", "params": {}},
        )
        self.assertEqual(status, 400)

    def test_projects_payload_and_add_remove(self):
        path = self.project("added")
        response = self.request("/api/projects", method="POST", body={"path": path})
        payload = json.loads(response.read().decode("utf-8"))
        created = payload["project"]
        self.assertEqual(created["path"], os.path.realpath(path))
        self.assertTrue(created["manual"])

        listing = json.loads(self.request("/api/projects").read().decode("utf-8"))
        ids = [item["id"] for item in listing["projects"]]
        self.assertIn(created["id"], ids)

        removed = self.request(f"/api/projects/{created['id']}", method="DELETE")
        self.assertTrue(json.loads(removed.read().decode("utf-8"))["removed"])

    def test_team_endpoint_returns_the_dashboard_shape(self):
        response = self.request("/api/team")
        self.assertEqual(response.status, 200)
        payload = json.loads(response.read().decode("utf-8"))
        # No team license in the test environment: the card must say why and
        # still answer with the local view instead of failing the request.
        self.assertIn("available", payload)
        self.assertIsInstance(payload.get("local"), list)
        if not payload["available"]:
            self.assertTrue(payload.get("reason"))
        self.assertEqual(self.status("/api/team", token=False), 403)

    def test_config_roundtrip_and_env_overrides(self):
        # This is the one panel test that writes the real config file, and the
        # proxy suite (cloud-distill fold) reads it in the same process: restore
        # whatever was there so the suites stay order-independent.
        cfg_path = os.path.join(self.data_dir, "config.json")
        if os.path.exists(cfg_path):
            with open(cfg_path, "rb") as handle:
                previous = handle.read()

            def _restore(previous=previous):
                with open(cfg_path, "wb") as handle:
                    handle.write(previous)
            self.addCleanup(_restore)
        else:
            self.addCleanup(lambda: os.path.exists(cfg_path) and os.remove(cfg_path))
        snapshot = json.loads(self.request("/api/config").read().decode("utf-8"))
        self.assertIn("config", snapshot)
        self.assertIn("env_overrides", snapshot)
        saved = self.request("/api/config", method="PUT", body={
            "mcp_enforcement": "deny",
            "verify_default": "off",
        })
        payload = json.loads(saved.read().decode("utf-8"))
        self.assertEqual(payload["config"]["mcp_enforcement"], "deny")
        self.assertEqual(payload["config"]["verify_default"], "off")
        with open(os.path.join(self.data_dir, "config.json"), "r", encoding="utf-8") as handle:
            on_disk = json.load(handle)
        self.assertEqual(on_disk["mcp_enforcement"], "deny")
        # Invalid values are refused with a 400.
        self.assertEqual(
            self.status("/api/config", method="PUT", body={"mcp_enforcement": "ban"}), 400)
        # Env overrides are listed and marked as winning.
        with mock.patch.dict(os.environ, {"TOKENSAFE_VERIFY_DEFAULT": "off"}):
            snapshot2 = json.loads(self.request("/api/config").read().decode("utf-8"))
        row = next(r for r in snapshot2["env_overrides"] if r["var"] == "TOKENSAFE_VERIFY_DEFAULT")
        self.assertTrue(row["wins"])
        self.assertEqual(row["value"], "off")


class TestTeamDashboardData(unittest.TestCase):
    def test_local_counters_are_exposed_in_the_team_payload(self):
        from unittest import mock
        from tokensafe.panel import data

        data.invalidate("team")
        snapshot = {"PROMPT": {"gets": 4, "hits": 3, "misses": 1, "bytes": 2048,
                               "latency_ms_total": 80.0, "latency_ms_max": 30.0}}
        with mock.patch("tokensafe.team_cache.TeamCache.team_dashboard",
                        return_value={"available": False, "reason": "no license"}), \
                mock.patch("tokensafe.team_cache.TeamCache.metrics_snapshot",
                           return_value=snapshot):
            payload = data.team_dashboard()
        local = payload["local"][0]
        self.assertEqual(local["cache_type"], "PROMPT")
        self.assertAlmostEqual(local["hit_rate"], 0.75)
        self.assertAlmostEqual(local["avg_latency_ms"], 20.0)
        self.assertEqual(local["bytes"], 2048)
        data.invalidate("team")


class TestPanelHardening(PanelTestBase):
    def test_strict_port_fails_when_busy_and_port_fallback_opts_in(self):
        holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        self.addCleanup(holder.close)
        busy_port = holder.getsockname()[1]

        with mock.patch("tokensafe.panel.server._find_port_owner_pid", return_value=42424):
            with self.assertRaises(panel_server.PortInUseError) as ctx:
                panel_server.create_server("127.0.0.1", busy_port)
        self.assertIn(f"port {busy_port} is in use", str(ctx.exception))
        self.assertIn("pid 42424", str(ctx.exception))
        self.assertEqual(panel.run(port=busy_port, host="127.0.0.1", open_browser=False), 3)

        srv, actual_port = panel_server.create_server("127.0.0.1", busy_port, port_fallback=True)
        try:
            self.assertGreater(actual_port, busy_port)
        finally:
            srv.server_close()

    def test_text_asset_reloads_on_mtime_change_without_restart(self):
        assets_copy = os.path.join(self.root, "assets_copy")
        shutil.copytree(panel_server.ASSETS_DIR, assets_copy)
        with mock.patch.object(panel_server, "ASSETS_DIR", assets_copy):
            srv, port = panel_server.create_server("127.0.0.1", 0)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/assets/app.css", timeout=5) as r1:
                    before = r1.read().decode("utf-8")
                css_path = os.path.join(assets_copy, "app.css")
                updated = before + "\n/* live-reload-marker */\n"
                with open(css_path, "w", encoding="utf-8") as handle:
                    handle.write(updated)
                st = os.stat(css_path)
                os.utime(css_path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/assets/app.css", timeout=5) as r2:
                    after = r2.read().decode("utf-8")
                self.assertIn("live-reload-marker", after)
                with self.assertRaises(urllib.error.HTTPError) as missing_err:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/assets/nope.css", timeout=5)
                self.assertEqual(missing_err.exception.code, 404)
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=5)

    def test_panel_status_prints_state_and_cli_rejects_unknown_flag(self):
        srv, port = panel_server.create_server("127.0.0.1", 0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            state_file = os.path.join(self.data_dir, "panel_state.json")
            panel._write_state(state_file, "127.0.0.1", port, self.root)
            st = panel.status(state_file)
            self.assertTrue(st["running"])
            self.assertEqual(st["pid"], os.getpid())
            self.assertEqual(st["assets_dir"], os.path.abspath(panel_server.ASSETS_DIR))
            from tokensafe.cli import main as cli_main
            with self.assertRaises(SystemExit) as cm:
                cli_main(["panel", "--bogus-flag"])
            self.assertEqual(cm.exception.code, 2)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5)

    def test_dns_rebinding_host_header_rejected(self):
        srv, port = panel_server.create_server("127.0.0.1", 0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/",
                headers={"Host": f"evil.example:{port}"},
            )
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(err.exception.code, 403)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5)

    def test_project_oumv_exposes_auto_live_zero_footprint_readiness(self):
        proj = self.project("vite-auto")
        with open(os.path.join(proj, "package.json"), "w", encoding="utf-8") as handle:
            json.dump({"name": "vite-auto", "dependencies": {"react": "^19.0.0"}, "devDependencies": {"vite": "^6.0.0"}}, handle)
        os.makedirs(os.path.join(proj, "node_modules"), exist_ok=True)
        actions.invalidate(proj)
        with mock.patch("tokensafe.retrofit.resolve_tokensafe_ui_cli", return_value=(["/usr/local/bin/tokensafe-ui"], "global PATH")), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TOKENSAFE_OUMV_AUTO_LIVE", None)
            payload = actions.project_oumv(proj)
        doctor = payload["doctor"]
        self.assertTrue(doctor["ready_for_agent"], doctor["blocking"])
        fe = doctor["adapter_readiness"]["frontend"]
        self.assertTrue(fe["auto_live"])
        self.assertFalse(fe["installed"])
        self.assertEqual(fe["mode"], "zero-footprint")

if __name__ == "__main__":
    unittest.main()
