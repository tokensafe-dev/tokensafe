"""`tokensafe oumv doctor`: per-provider adapter presence, handshake-confirmed
liveness, readiness without .tokensafe/oumv.json, and the lone-file graph."""

import http.server
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tokensafe import oumv_home, retrofit
from tokensafe.oumv_gateway import OUMVGateway
from tokensafe.retrofit import run_doctor


class _HandshakeHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - stdlib handler API
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps({
            "jsonrpc": "2.0", "id": 1,
            "result": {"protocolVersion": "1.8.0",
                       "runtimeInfo": {"name": "doctor-test", "version": "1.0.0"},
                       "capabilities": {}},
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _Base(unittest.TestCase):
    def setUp(self):
        self.ws = os.path.realpath(tempfile.mkdtemp(prefix="ts_doctor_ws_"))
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="ts_doctor_home_"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = patch.dict(os.environ, {"TOKENSAFE_HOME": self.home})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("VIRTUAL_ENV", None)
        # Never let the TokenSafe interpreter's own site-packages decide a test.
        fallback = patch.object(retrofit, "_tokensafe_interpreter_can_import", return_value=False)
        fallback.start()
        self.addCleanup(fallback.stop)
        OUMVGateway._workspace_states.clear()
        OUMVGateway._port_liveness.clear()
        self.addCleanup(OUMVGateway._workspace_states.clear)

    def write(self, rel, text):
        path = os.path.join(self.ws, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text if isinstance(text, str) else json.dumps(text))
        return path

    def item(self, slot="backend"):
        return run_doctor(self.ws)["adapter_readiness"][slot]

    def assertNoFakeVerdict(self, item):
        self.assertNotIn("no adapter published", item["evidence"])


class NodePresenceTest(_Base):
    def test_express_installed_in_node_modules(self):
        self.write("package.json", {"dependencies": {"express": "^4.19.0"}})
        self.assertFalse(self.item()["installed"])
        self.assertIn("node_modules/tokensafe-backend-node missing", self.item()["evidence"])
        self.write("node_modules/tokensafe-backend-node/package.json", {"name": "tokensafe-backend-node"})
        item = self.item()
        self.assertTrue(item["installed"])
        self.assertTrue(item["ready"])
        self.assertIn("node_modules/tokensafe-backend-node installed", item["evidence"])

    def test_hoisted_monorepo_install_counts(self):
        self.write("package.json", {"name": "mono", "workspaces": ["apps/*"]})
        self.write("apps/api/package.json", {"dependencies": {"fastify": "^4.0.0"}})
        self.write("node_modules/tokensafe-backend-node/package.json", {"name": "tokensafe-backend-node"})
        item = self.item()
        self.assertEqual(item["framework"], "fastify")
        self.assertTrue(item["installed"], item["evidence"])

    def test_declared_dependency_counts_and_says_so(self):
        self.write("package.json", {"dependencies": {"express": "^4"},
                                    "devDependencies": {"tokensafe-backend-node": "0.16.0"}})
        item = self.item()
        self.assertTrue(item["installed"])
        self.assertIn("declares tokensafe-backend-node in devDependencies", item["evidence"])

    def test_elysia_uses_the_node_package(self):
        self.write("package.json", {"dependencies": {"elysia": "^1.0.0"}})
        item = self.item()
        self.assertEqual(item["provider"], "elysia")
        self.assertNoFakeVerdict(item)
        self.write("node_modules/tokensafe-backend-node/package.json", {"name": "tokensafe-backend-node"})
        self.assertTrue(self.item()["installed"])

    def test_next_uses_the_node_check_not_tokensafe_ui(self):
        self.write("package.json", {"dependencies": {"next": "15.3.0", "react": "19.0.0"}})
        self.write("node_modules/tokensafe-ui/package.json", {"name": "tokensafe-ui"})
        item = self.item("frontend")
        self.assertEqual(item["profile"], "backend")
        self.assertFalse(item["installed"], item["evidence"])
        self.assertIn("tokensafe-backend-node", item["evidence"])
        self.write("node_modules/tokensafe-backend-node/package.json", {"name": "tokensafe-backend-node"})
        item = self.item("frontend")
        self.assertTrue(item["installed"])
        self.assertTrue(item["ready"])


class PythonPresenceTest(_Base):
    GIT = "git+https://github.com/tokensafe-dev/tokensafe-backend.git#subdirectory=python"

    def test_requirements_line_is_parsed(self):
        self.write("requirements.txt", f"fastapi>=0.110\ntokensafe-backend-python @ {self.GIT}\n")
        item = self.item()
        self.assertTrue(item["installed"])
        self.assertIn("requirements.txt declares tokensafe-backend-python", item["evidence"])

    def test_pyproject_git_url_is_parsed(self):
        self.write("pyproject.toml", '[project]\nname = "x"\ndependencies = ["fastapi", '
                                     f'"tokensafe_backend_python @ {self.GIT}"]\n')
        self.assertTrue(self.item()["installed"])

    def test_substring_tokensafe_is_not_a_declaration(self):
        self.write("requirements.txt", "fastapi\n# tokensafe adapter comes later\ntokensafe-tools==1.0\n")
        item = self.item()
        self.assertFalse(item["installed"], item["evidence"])
        self.assertIn("pip install", item["evidence"])

    def _fake_python(self, exit_code):
        path = self.write(".venv/bin/python", f"#!/bin/sh\nexit {exit_code}\n")
        os.chmod(path, 0o755)

    def test_project_interpreter_probe_finds_the_adapter(self):
        self.write("requirements.txt", "fastapi\n")
        self._fake_python(0)
        item = self.item()
        self.assertTrue(item["installed"])
        self.assertIn("project interpreter .venv/bin/python", item["evidence"])

    def test_project_interpreter_without_the_adapter_is_authoritative(self):
        self.write("requirements.txt", "fastapi\n")
        self._fake_python(3)
        with patch.object(retrofit, "_tokensafe_interpreter_can_import", return_value=True):
            item = self.item()
        self.assertFalse(item["installed"])
        self.assertIn("not importable in the project interpreter", item["evidence"])

    def test_failed_probe_is_reported_as_unknown_not_as_missing(self):
        # A probe that could not run (spawn failure, timeout on a loaded machine)
        # says nothing about the adapter. Reporting it as "not importable"
        # invented a verdict — and made the suite fail only on busy boxes.
        self.write("requirements.txt", "fastapi\n")
        self._fake_python(0)
        with patch.object(retrofit, "_interpreter_can_import", return_value=None):
            item = self.item()
        self.assertIn("could not be probed", item["evidence"])
        self.assertNotIn("not importable in the project interpreter", item["evidence"])

    def test_probe_budget_survives_a_loaded_machine(self):
        # Spawning an interpreter on a box running several agents can take
        # seconds; a 3 s budget turned that into a false "not installed".
        import inspect

        default = inspect.signature(retrofit._interpreter_can_import).parameters["timeout"].default
        self.assertGreaterEqual(default, 5.0)

    def test_tokensafe_interpreter_is_a_labelled_last_fallback(self):
        self.write("requirements.txt", "fastapi\n")
        with patch.object(retrofit, "_tokensafe_interpreter_can_import", return_value=True):
            item = self.item()
        self.assertTrue(item["installed"])
        self.assertIn("TokenSafe's own interpreter only", item["evidence"])


class OtherProvidersTest(_Base):
    def test_go_mod_requirement(self):
        self.write("go.mod", "module x\n\nrequire github.com/gin-gonic/gin v1.10.0\n")
        self.assertFalse(self.item()["installed"])
        self.write("go.mod", "module x\n\nrequire (\n\tgithub.com/gin-gonic/gin v1.10.0\n"
                             "\tgithub.com/tokensafe-dev/tokensafe-backend/go v0.22.1\n)\n")
        item = self.item()
        self.assertTrue(item["installed"])
        self.assertIn("go.mod requires tokensafe-backend/go", item["evidence"])

    def test_spring_is_a_sidecar(self):
        self.write("pom.xml", "<project><artifactId>spring-boot-starter-web</artifactId></project>")
        item = self.item()
        self.assertTrue(item["installed"])
        self.assertEqual(item["mode"], "sidecar")
        self.assertIn("tokensafe run-backend java", item["evidence"])
        self.assertIn("not checked whether it is running", item["evidence"])
        self.assertFalse(item["live"])
        self.assertNoFakeVerdict(item)

    def test_php_is_a_sidecar(self):
        self.write("composer.json", {"require": {"laravel/framework": "^11.0"}})
        item = self.item()
        self.assertTrue(item["installed"])
        self.assertEqual(item["mode"], "sidecar")
        self.assertIn("tokensafe run-backend php", item["evidence"])

    def test_dotnet_package_reference(self):
        csproj = '<Project Sdk="Microsoft.NET.Sdk.Web"><ItemGroup>{}</ItemGroup></Project>'
        self.write("Api/Api.csproj", csproj.format(""))
        item = self.item()
        self.assertFalse(item["installed"])
        self.assertIn("dotnet add package TokenSafe.Oumv", item["evidence"])
        self.assertNoFakeVerdict(item)
        self.write("Api/Api.csproj", csproj.format(
            '<PackageReference Include="TokenSafe.Oumv.AspNetCore" Version="0.8.0" />'))
        item = self.item()
        self.assertTrue(item["installed"])
        self.assertIn("references TokenSafe.Oumv", item["evidence"])

    def test_unsupported_framework_says_not_supported_yet(self):
        self.write("package.json", {"dependencies": {"svelte": "^5.0.0", "vite": "^5.0.0"}})
        item = self.item("frontend")
        self.assertIn("not supported yet", item["evidence"])
        self.assertFalse(item["ready"])


class LivenessAndReadinessTest(_Base):
    def _live_url(self):
        server = http.server.HTTPServer(("127.0.0.1", 0), _HandshakeHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/__oumv/rpc"

    def _dead_url(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        return f"http://127.0.0.1:{port}/__oumv/rpc"

    def _react_app(self):
        self.write("package.json", {"dependencies": {"react": "^18.3.1"}, "devDependencies": {"vite": "^5.4.0"}})

    def test_stale_descriptor_is_not_live(self):
        self._react_app()
        path = OUMVGateway.global_runtime_file(self.ws)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"workspaceRoot": self.ws, "frontend": {"url": self._dead_url()}}, fh)
        os.chmod(path, 0o600)
        doc = run_doctor(self.ws)
        item = doc["adapter_readiness"]["frontend"]
        self.assertFalse(item["live"])
        self.assertTrue(item["stale"])
        self.assertFalse(item["ready"])
        self.assertFalse(doc["ready_for_agent"])
        self.assertFalse(doc["runtime_beacon_present"])
        self.assertIn("frontend", doc["stale_runtimes"])
        self.assertIn("no live OUMV handshake", item["evidence"])

    def test_live_handshake_makes_the_profile_ready_without_oumv_json(self):
        self._react_app()
        path = OUMVGateway.global_runtime_file(self.ws)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"workspaceRoot": self.ws, "frontend": {"url": self._live_url()}}, fh)
        os.chmod(path, 0o600)
        started = time.monotonic()
        doc = run_doctor(self.ws)
        self.assertLess(time.monotonic() - started, 5.0)
        item = doc["adapter_readiness"]["frontend"]
        self.assertFalse(item["installed"])
        self.assertTrue(item["live"])
        self.assertTrue(item["ready"])
        self.assertFalse(doc["config_present"])
        self.assertTrue(doc["ready_for_agent"], doc["blocking"])
        self.assertTrue(doc["runtime_beacon_present"])

    def test_ready_for_agent_without_oumv_json(self):
        self.write("package.json", {"dependencies": {"express": "^4"}})
        self.write("node_modules/tokensafe-backend-node/package.json", {"name": "tokensafe-backend-node"})
        doc = run_doctor(self.ws)
        self.assertFalse(doc["config_present"])
        self.assertTrue(doc["ready_for_agent"], doc["blocking"])

    def test_out_of_repo_policy_deny_blocks_readiness(self):
        self.write("package.json", {"dependencies": {"express": "^4"}})
        self.write("node_modules/tokensafe-backend-node/package.json", {"name": "tokensafe-backend-node"})
        policy = oumv_home.policy_file(self.ws)
        os.makedirs(os.path.dirname(policy), exist_ok=True)
        with open(policy, "w", encoding="utf-8") as fh:
            json.dump({"permissions": {"observe": False}}, fh)
        doc = run_doctor(self.ws)
        self.assertFalse(doc["ready_for_agent"])
        self.assertFalse(doc["permissions"]["observe"])
        self.assertTrue(any("observe" in reason for reason in doc["blocking"]), doc["blocking"])


class ZeroFootprintAutoLiveTest(_Base):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TOKENSAFE_OUMV_AUTO_LIVE", None)

    def _react_vite_app(self, with_node_modules=True):
        self.write(
            "package.json",
            {"dependencies": {"react": "^18.3.1"}, "devDependencies": {"vite": "^5.4.0"}},
        )
        if with_node_modules:
            os.makedirs(os.path.join(self.ws, "node_modules"), exist_ok=True)

    def _dead_url(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        return f"http://127.0.0.1:{port}/__oumv/rpc"

    def test_auto_live_makes_vite_frontend_ready_without_local_adapter(self):
        self._react_vite_app(with_node_modules=True)
        with patch.object(
            retrofit, "resolve_tokensafe_ui_cli",
            return_value=(["/usr/local/bin/tokensafe-ui"], "global PATH"),
        ):
            doc = run_doctor(self.ws)
        item = doc["adapter_readiness"]["frontend"]
        self.assertFalse(item["installed"])
        self.assertFalse(item["live"])
        self.assertTrue(item["auto_live"])
        self.assertEqual(item["mode"], "zero-footprint")
        self.assertTrue(item["ready"])
        self.assertTrue(doc["ready_for_agent"], doc["blocking"])
        self.assertEqual(doc["blocking"], [])
        self.assertIn("zero-footprint auto-live via tokensafe-ui (global PATH)", item["evidence"])

    def test_missing_tokensafe_ui_cli_disables_auto_live(self):
        self._react_vite_app(with_node_modules=True)
        with patch.object(retrofit, "resolve_tokensafe_ui_cli", return_value=None):
            doc = run_doctor(self.ws)
        item = doc["adapter_readiness"]["frontend"]
        self.assertFalse(item["auto_live"])
        self.assertFalse(item["ready"])
        self.assertFalse(doc["ready_for_agent"])

    def test_missing_node_modules_disables_auto_live(self):
        self._react_vite_app(with_node_modules=False)
        with patch.object(
            retrofit, "resolve_tokensafe_ui_cli",
            return_value=(["/usr/local/bin/tokensafe-ui"], "global PATH"),
        ):
            doc = run_doctor(self.ws)
        item = doc["adapter_readiness"]["frontend"]
        self.assertFalse(item["auto_live"])
        self.assertFalse(item["ready"])
        self.assertFalse(doc["ready_for_agent"])

    def test_non_auto_policy_disables_auto_live_and_explains_why(self):
        self._react_vite_app(with_node_modules=True)
        for mode in ("attach", "off"):
            with self.subTest(mode=mode):
                self.write(".tokensafe/oumv.json", {"autoLive": mode})
                with patch.object(
                    retrofit, "resolve_tokensafe_ui_cli",
                    return_value=(["/usr/local/bin/tokensafe-ui"], "global PATH"),
                ):
                    doc = run_doctor(self.ws)
                item = doc["adapter_readiness"]["frontend"]
                self.assertFalse(item["auto_live"])
                self.assertFalse(item["ready"])
                self.assertFalse(doc["ready_for_agent"])
                self.assertIn(f"auto-live is {mode}", item["evidence"])

    def test_stale_runtime_disables_auto_live(self):
        self._react_vite_app(with_node_modules=True)
        path = OUMVGateway.global_runtime_file(self.ws)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"workspaceRoot": self.ws, "frontend": {"url": self._dead_url()}}, fh)
        os.chmod(path, 0o600)
        with patch.object(
            retrofit, "resolve_tokensafe_ui_cli",
            return_value=(["/usr/local/bin/tokensafe-ui"], "global PATH"),
        ):
            doc = run_doctor(self.ws)
        item = doc["adapter_readiness"]["frontend"]
        self.assertTrue(item["stale"])
        self.assertFalse(item["auto_live"])
        self.assertFalse(item["ready"])
        self.assertFalse(doc["ready_for_agent"])

    def test_observe_policy_denial_blocks_even_when_auto_live(self):
        self._react_vite_app(with_node_modules=True)
        policy = oumv_home.policy_file(self.ws)
        os.makedirs(os.path.dirname(policy), exist_ok=True)
        with open(policy, "w", encoding="utf-8") as fh:
            json.dump({"permissions": {"observe": False}}, fh)
        with patch.object(
            retrofit, "resolve_tokensafe_ui_cli",
            return_value=(["/usr/local/bin/tokensafe-ui"], "global PATH"),
        ):
            doc = run_doctor(self.ws)
        item = doc["adapter_readiness"]["frontend"]
        self.assertTrue(item["auto_live"])
        self.assertFalse(doc["ready_for_agent"])
        self.assertIn("observe", doc["policy_denials"])


class LoneFileGraphTest(unittest.TestCase):
    def setUp(self):
        from tokensafe.graph_engine import GraphEngine
        self.engine = GraphEngine
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="ts_lone_"))
        self.data = tempfile.mkdtemp(prefix="ts_lone_data_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data, "TOKENSAFE_TELEMETRY_DISABLED": "1"})
        env.start()
        self.addCleanup(env.stop)
        # No project marker above the file, whatever the host's parent dirs hold.
        root = patch.object(GraphEngine, "find_project_root", side_effect=lambda p: os.path.dirname(os.path.abspath(p)))
        root.start()
        self.addCleanup(root.stop)

    def _files(self, count):
        for i in range(count):
            with open(os.path.join(self.dir, f"sib_{i}.py"), "w", encoding="utf-8") as fh:
                fh.write(f"def sib_{i}():\n    return {i}\n")
        target = os.path.join(self.dir, "target.py")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("def target():\n    return 1\n")
        return target

    def test_crowded_directory_indexes_only_the_file(self):
        target = self._files(300)
        with patch.object(self.engine, "_LONE_DIR_MAX_FILES", 50), \
                patch.object(self.engine, "get_instance", side_effect=AssertionError("directory crawl")):
            started = time.monotonic()
            graph, rel = self.engine.for_file(target)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0)
        self.assertEqual(rel, "target.py")
        self.assertEqual(list(graph.file_symbols), ["target.py"])
        self.assertTrue(any(s.name == "target" for s in graph.symbols.values()))

    def test_small_markerless_directory_is_still_crawled(self):
        target = self._files(3)
        self.engine._instances.pop(self.dir, None)
        self.addCleanup(self.engine._instances.pop, self.dir, None)
        graph, rel = self.engine.for_file(target)
        self.assertEqual(rel, "target.py")
        self.assertEqual(len(graph.file_symbols), 4)


if __name__ == "__main__":
    unittest.main()
