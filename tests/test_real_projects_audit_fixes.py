"""Regression tests for Go route extraction, OUMV gateway/brief/tools, census, dict, and guard audit fixes."""

try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch


class TestGoRoutesAndExclusions(unittest.TestCase):
    def _make_graph(self, root: str):
        from tokensafe.graph_engine import CodeGraph
        return CodeGraph(root)

    def test_go_chi_lowercase_and_nested_route_prefixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            api_dir = os.path.join(tmp, "internal", "api")
            os.makedirs(api_dir)
            with open(os.path.join(api_dir, "server.go"), "w", encoding="utf-8") as f:
                f.write(
                    'package api\n'
                    'func NewServer() {\n'
                    '  r := chi.NewRouter()\n'
                    '  r.Get("/api/config", s.getConfig)\n'
                    '  r.Route("/api", func(r chi.Router) {\n'
                    '    r.Group(func(r chi.Router) {\n'
                    '      r.Post("/bonus/checkin", s.postBonusCheckIn)\n'
                    '    })\n'
                    '  })\n'
                    '}\n'
                )
            g = self._make_graph(tmp)
            g.scan()
            eps = g.file_endpoints.get("internal/api/server.go", [])
            routes = {(ep[2], ep[0]) for ep in eps}
            self.assertIn(("GET", "/api/config"), routes)
            self.assertIn(("POST", "/api/bonus/checkin"), routes)

    def test_go122_servemux_routes_and_route_index(self):
        from tokensafe import route_index
        with tempfile.TemporaryDirectory() as tmp:
            api_dir = os.path.join(tmp, "apps", "server", "internal", "api")
            os.makedirs(api_dir)
            rel = "apps/server/internal/api/api.go"
            with open(os.path.join(tmp, rel), "w", encoding="utf-8") as f:
                f.write(
                    'package api\n'
                    'func (s *Server) Routes() http.Handler {\n'
                    '  mux := http.NewServeMux()\n'
                    '  mux.HandleFunc("POST /api/auth", s.handleAuth)\n'
                    '  mux.Handle("GET /api/player", s.authed(s.handlePlayer))\n'
                    '  return mux\n'
                    '}\n'
                )
            g = self._make_graph(tmp)
            g.scan()
            routes = {(ep[2], ep[0]) for ep in g.file_endpoints.get(rel, [])}
            self.assertIn(("POST", "/api/auth"), routes)
            self.assertIn(("GET", "/api/player"), routes)
            hits, _ = route_index.find_registrations(tmp, "POST", "/api/auth", files=[rel])
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0].verb, "POST")
            self.assertEqual(hits[0].route, "/api/auth")

    def test_tsx_tests_scripts_excluded_from_backend_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            for rel, body in [
                ("frontend/src/wallet/WalletConnect.tsx", 'export function C() { return api\n.get("/api/config"); }\n'),
                ("tests/protobufApi.test.ts", 'app.get("/test-only", () => "ok");\n'),
                ("scripts/check.ts", 'fetch("/admin/health");\n'),
                ("frontend/src/lib/api.ts", 'fetch("/**");\nfetch("/*/*");\n'),
            ]:
                full = os.path.join(tmp, rel)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "w", encoding="utf-8") as f:
                    f.write(body)
            g = self._make_graph(tmp)
            g.scan()
            self.assertEqual(g.file_endpoints.get("frontend/src/wallet/WalletConnect.tsx", []), [])
            self.assertEqual(g.file_endpoints.get("tests/protobufApi.test.ts", []), [])
            self.assertEqual(g.file_endpoints.get("scripts/check.ts", []), [])
            self.assertEqual(g.file_api_calls.get("frontend/src/lib/api.ts", []), [])


class TestOumvGatewayBriefAndTools(unittest.TestCase):
    def test_status_redacts_session_and_auth_tokens(self):
        from tokensafe.oumv_gateway import OUMVGateway
        fake_fe = {
            "kind": "frontend",
            "name": "react",
            "url": "http://localhost:5199/__oumv/rpc",
            "sessionToken": "tok-a",
            "authToken": "tok-b",
        }
        with patch.object(OUMVGateway, "scan"), \
             patch.object(OUMVGateway, "_drop_stale_descriptor_endpoints", return_value=[]), \
             patch.object(OUMVGateway, "_state_for", return_value={"fe": fake_fe, "be": None}), \
             patch("tokensafe.retrofit.detect_project_stack_cached", return_value={"frontend": {"framework": "react", "provider": "react", "oumv_supported": True}, "backend": None, "packages": []}):
            res = OUMVGateway.status(workspace_dir="/tmp", warm_graph=False)
        fe = res["frontend"]
        self.assertNotIn("sessionToken", fe)
        self.assertNotIn("authToken", fe)
        self.assertTrue(fe.get("authenticated"))

    def test_graph_refuses_multi_repo_container(self):
        from tokensafe.oumv_gateway import OUMVGateway
        with patch("tokensafe.repo_layout.multi_repo_children", return_value=["service-backend", "service-core"]):
            res = OUMVGateway.graph(workspace_dir="/fake/workspace")
        self.assertEqual(res.get("error"), "MULTI_REPO_CONTAINER")
        self.assertEqual(res.get("repos"), ["service-backend", "service-core"])

    def test_graph_paginates_large_results(self):
        from tokensafe.oumv_gateway import OUMVGateway
        big = {
            "mode": "UNIFIED_CROSS_STACK_GRAPH",
            "nodes": [{"id": f"n{i}"} for i in range(120)],
            "edges": [{"source": f"n{i}", "target": f"n{i+1}"} for i in range(80)],
        }
        with patch("tokensafe.mcp._shared._multi_repo_children", return_value=[]), \
             patch("tokensafe.cross_stack.discover_federated_repos", return_value=[]), \
             patch("tokensafe.cross_stack.build_unified_graph", return_value=big), \
             patch.object(OUMVGateway, "get_endpoints", return_value=(None, None)), \
             patch.object(OUMVGateway, "list_services", return_value={}):
            res = OUMVGateway.graph(workspace_dir="/fake/repo", limit=25, offset=0)
        self.assertEqual(len(res["nodes"]), 25)
        self.assertEqual(len(res["edges"]), 25)
        self.assertEqual(res["totalNodes"], 120)
        self.assertEqual(res["totalEdges"], 80)
        self.assertTrue(res["truncated"])
        self.assertEqual(res["nextCursor"], 25)

    def test_oumv_tools_reads_payload_level_and_emits_compact_json(self):
        from tokensafe.mcp import oumv_tools
        captured = {}
        def fake_observe(**kwargs):
            captured.update(kwargs)
            return {"level": kwargs["level"], "items": [1, 2, 3]}
        with patch("tokensafe.oumv_gateway.OUMVGateway.observe", side_effect=fake_observe):
            res = oumv_tools.handle_oumv_action(
                "oumv_observe",
                {"payload": {"level": 1}, "workspace_dir": "/tmp"},
                MagicMock(), {}, False,
            )
        self.assertEqual(captured["level"], "L1")
        text = res["content"][0]["text"]
        self.assertNotIn("\n  ", text)
        self.assertEqual(json.loads(text)["level"], "L1")

    def test_brief_language_aware_exported_detection(self):
        from tokensafe.oumv_brief import _is_symbol_exported
        sym_go_pub = MagicMock(signature="type Store struct {", line_start=1)
        sym_go_pub.name = "Store"
        sym_go_priv = MagicMock(signature="func helper()", line_start=2)
        sym_go_priv.name = "helper"
        self.assertTrue(_is_symbol_exported(".go", sym_go_pub, "type Store struct {", []))
        self.assertFalse(_is_symbol_exported(".go", sym_go_priv, "func helper()", []))

        sym_py_pub = MagicMock(signature="def run():", line_start=1)
        sym_py_pub.name = "run"
        sym_py_priv = MagicMock(signature="def _run():", line_start=1)
        sym_py_priv.name = "_run"
        self.assertTrue(_is_symbol_exported(".py", sym_py_pub, "def run():", []))
        self.assertFalse(_is_symbol_exported(".py", sym_py_priv, "def _run():", []))

        sym_ts = MagicMock(signature=".post(", line_start=3)
        sym_ts.name = "sponsorshipRoutes"
        lines = ["export const sponsorshipRoutes = new Elysia()", "  .get('/a', h)", "  .post('/b', h)"]
        self.assertTrue(_is_symbol_exported(".ts", sym_ts, ".post(", lines))

    def test_understand_dependencies(self):
        from tokensafe.oumv_gateway import OUMVGateway
        fake_graph = MagicMock()
        fake_graph._as_repo_rel.return_value = "src/a.ts"
        fake_graph.edges = {"file:src/a.ts": {"file:src/b.ts", "file:src/c.ts", "call:foo"}}
        with patch("tokensafe.graph_engine.GraphEngine.get_instance", return_value=fake_graph):
            res = OUMVGateway.understand(query="dependencies", target="src/a.ts", workspace_dir="/tmp")
        self.assertEqual(res["dependencies"], ["src/b.ts", "src/c.ts"])
        self.assertEqual(res["total"], 2)


class TestStackInjectCatalogGuardCensus(unittest.TestCase):
    def test_compact_detected_stack_deduplicates_dual_manifest_dirs(self):
        from tokensafe.stack_summary import compact_detected_stack
        raw = {
            "package_managers": ["bun", "go"],
            "packages": [
                {"role": "backend", "path": "apps/connector", "framework": "chi", "provider": "go", "oumvSupported": True, "status": "ready"},
                {"role": "package", "path": "apps/connector", "framework": "node", "provider": "node", "oumvSupported": False, "reason": "no fw"},
                {"role": "package", "path": "packages/shared", "framework": "node", "provider": "node", "oumvSupported": False, "reason": "no fw"},
            ],
        }
        out = compact_detected_stack(raw)
        self.assertEqual(len(out["packages"]), 1)
        self.assertEqual(out["otherPackages"]["package"]["paths"], ["packages/shared"])

    def test_detect_project_stack_descends_nested_monorepo(self):
        from tokensafe.retrofit import detect_project_stack
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = os.path.join(tmp, "my-monorepo", "apps", "backend")
            os.makedirs(app_dir)
            with open(os.path.join(app_dir, "package.json"), "w", encoding="utf-8") as f:
                json.dump({"dependencies": {"elysia": "^1.0.0"}}, f)
            stack = detect_project_stack(tmp)
            self.assertIsNotNone(stack.get("backend"))
            self.assertEqual(stack["backend"]["framework"], "elysia")

    def test_auto_inject_go_nethttp_vs_chi_classification(self):
        from tokensafe.auto_inject import plan as plan_inject
        with patch("tokensafe.auto_inject.detect_project_stack") as m_stack, \
             patch("tokensafe.auto_inject.go_patch_state") as m_go:
            m_stack.return_value = {
                "packages": [
                    {"role": "backend", "path": "svc-chi", "provider": "go", "framework": "chi", "oumvSupported": True},
                    {"role": "backend", "path": "svc-http", "provider": "go", "framework": "net/http", "oumvSupported": True},
                ],
                "frontend": None,
                "backend": {"provider": "go", "framework": "chi"},
            }
            m_go.side_effect = lambda ws, root=".", framework=None: (
                {"patched": False, "entrypoint": "svc-chi/cmd/workers/main.go", "framework": "nethttp"}
                if root == "svc-chi"
                else {"patched": False, "entrypoint": None, "framework": None}
            )
            plan = plan_inject("/tmp")
        kinds = {a["app"]: a["kind"] for a in plan["actions"]}
        self.assertEqual(kinds["svc-chi"], "go_one_line_patch")
        self.assertEqual(kinds["svc-http"], "go_manual_recipe")

    def test_i18n_catalog_rejects_parent_i18n_dir_and_finds_depth4_locales(self):
        from tokensafe.i18n_catalog import resolve_messages_dir
        with tempfile.TemporaryDirectory() as tmp:
            i18n_dir = os.path.join(tmp, "frontend", "src", "i18n")
            loc_dir = os.path.join(i18n_dir, "locales")
            os.makedirs(loc_dir)
            with open(os.path.join(i18n_dir, "I18nProvider.tsx"), "w", encoding="utf-8") as f:
                f.write("export const x = 1;\n")
            for loc in ("en.json", "ru.json"):
                with open(os.path.join(loc_dir, loc), "w", encoding="utf-8") as f:
                    json.dump({"hello": loc}, f)
            resolved = resolve_messages_dir(tmp)
            self.assertEqual(resolved, os.path.abspath(loc_dir))

    def test_secret_redactor_allows_public_env_var_mentions_in_markdown(self):
        from tokensafe.secret_redactor import SecretRedactor
        env_name = "VITE" + "_DEMO_API_KEY"
        md_snippet = f"Warning: client variable `{env_name}` is public."
        blocked_md, _ = SecretRedactor.check_secret_fallback(md_snippet, "audit_report.md")
        blocked_ts, _ = SecretRedactor.check_secret_fallback(
            f"const k = import.meta.env.{env_name};", "src/hook.ts"
        )
        self.assertFalse(blocked_md)
        self.assertTrue(blocked_ts)

    def test_census_excludes_claude_worktrees_and_bun_cache(self):
        from tokensafe.census import run_census
        with tempfile.TemporaryDirectory() as tmp:
            for rel in [
                "src/app.ts",
                ".claude/worktrees/wt1/dup.ts",
                ".bun-cache/pkg/index.js",
            ]:
                full = os.path.join(tmp, rel)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "w", encoding="utf-8") as f:
                    f.write("export const x = 1;\n")
            report = run_census(tmp)
            self.assertEqual(report.total_files, 1)

    def test_guard_audit_exits_2_on_violations(self):
        import subprocess, sys
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "bad.py"), "w", encoding="utf-8") as f:
                f.write('import os\nAPI_KEY = os.environ.get("API_KEY", "' + "x" * 24 + '98765")\n')
            env = {**os.environ, "PYTHONPATH": os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))}
            proc = subprocess.run(
                [sys.executable, "-m", "tokensafe.cli", "guard", "audit", tmp],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(proc.returncode, 2)

    def test_graph_json_flag_outputs_valid_json(self):
        import subprocess, sys
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.py"), "w", encoding="utf-8") as f:
                f.write("def foo():\n    return 1\n")
            env = {**os.environ, "PYTHONPATH": os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))}
            proc = subprocess.run(
                [sys.executable, "-m", "tokensafe.cli", "graph", tmp, "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertIn("god_nodes", payload)
            self.assertIn("total_files", payload)

    def test_extract_file_route_index_go_chi_and_elysia(self):
        from tokensafe.graph.routes import extract_file_route_index, format_file_route_banner
        go_src = (
            'package server\n'
            'func mount(mux chi.Router) {\n'
            '    mux.Route("/stats", func(r chi.Router) {\n'
            '        r.Post("/auth", authHandler)\n'
            '        r.Get("/auth/me", meHandler)\n'
            '    })\n'
            '}\n'
        )
        rows = extract_file_route_index(go_src, "internal/server/stats.go")
        self.assertEqual([(m, r) for _l, m, r in rows], [("POST", "/stats/auth"), ("GET", "/stats/auth/me")])
        banner = format_file_route_banner(go_src, "internal/server/stats.go")
        self.assertIn("POST /stats/auth", banner)

        ts_src = (
            'import { Elysia } from "elysia";\n'
            'export const adminRoutes = new Elysia({ prefix: "/admin" })\n'
            '  .get("/redis-info", () => ({}))\n'
            '  .post("/redis-command", () => ({}));\n'
        )
        ts_rows = extract_file_route_index(ts_src, "src/routes/admin-migration.ts")
        self.assertEqual([(m, r) for _l, m, r in ts_rows], [("GET", "/admin/redis-info"), ("POST", "/admin/redis-command")])

    def test_explore_direct_path_includes_route_banner_on_folded_file(self):
        from tokensafe.graph.explore import explore_codebase
        with tempfile.TemporaryDirectory() as tmp:
            rel = "internal/server/routes.go"
            full = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            pad = "\n".join(f"func helper{i}() int {{ return {i} }}" for i in range(95))
            with open(full, "w", encoding="utf-8") as fh:
                fh.write('package server\nfunc mount(mux chi.Router) {\n  mux.Route("/v1", func(r chi.Router) {\n    r.Post("/login", loginHandler)\n  })\n}\n' + pad + "\n")
            res = explore_codebase(tmp, path=rel)
            self.assertTrue(res["found"])
            self.assertIn("POST /v1/login", res["text"])

    def test_eval_mem_injects_notes_and_skips_unsolved_in_clean_mode(self):
        from tokensafe.eval_harness import run_matrix
        from tokensafe.project_memory import ProjectMemory
        class _SpyClient:
            model = "fake-mem"
            def __init__(self):
                self.prompts = []
            def chat(self, messages, tools=None, **kwargs):
                self.prompts.append(messages[0]["content"])
                if not any(m.get("role") == "tool" for m in messages):
                    idx = len(self.prompts)
                    ans = "alpha config answer_ok"
                    return ({"role": "assistant", "tool_calls": [{"id": f"c{idx}", "type": "function", "function": {"name": "write_answer", "arguments": json.dumps({"content": ans})}}]}, {"prompt_tokens": 50, "completion_tokens": 10})
                return ({"role": "assistant", "content": "done"}, {"prompt_tokens": 50, "completion_tokens": 10})
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "app.py"), "w", encoding="utf-8") as fh:
                fh.write("X = 1\n")
            tasks = [
                {"id": "t1", "prompt": "Check alpha config", "oracle": [{"name": "ok", "regex": "answer_ok"}]},
                {"id": "t2", "prompt": "Check alpha config again", "oracle": [{"name": "ok", "regex": "answer_ok"}]},
            ]
            client = _SpyClient()
            report = run_matrix(tasks, ["default+mem"], tmp, client, runs=1, max_steps=3, budget_usd=1.0, sequential=True)
            self.assertEqual(report["arms"]["default+mem"]["solved"], 2)
            self.assertTrue(any("Reference notes [T/A]:" in p for p in client.prompts))
            self.assertTrue(any("Task t1: solved" in p for p in client.prompts))
            # Ensure unsolved note is skipped in clean mem mode while kept in mem_naive
            seen = {}
            orig_rem = ProjectMemory.remember
            def _capture(self_mem, kind, text, **kw):
                seen.setdefault(kw.get("source", ""), []).append(text)
                return orig_rem(self_mem, kind, text, **kw)
            class _FailClient:
                model = "fake-fail"
                def chat(self, messages, tools=None, **kwargs):
                    return ({"role": "assistant", "content": "nope"}, {"prompt_tokens": 50, "completion_tokens": 5})
            with patch.object(ProjectMemory, "remember", _capture):
                run_matrix([{"id": "tf", "prompt": "Impossible", "oracle": [{"name": "x", "regex": "ZZZ"}]}], ["default+mem", "default+mem_naive"], tmp, _FailClient(), runs=1, max_steps=2, budget_usd=1.0, sequential=True)
            self.assertEqual(seen.get("tool", []), [])
            self.assertTrue(any("unsolved" in t for t in seen.get("auto_stop", [])))

    def test_benchmark_real_compiles_without_syntax_warning(self):
        import subprocess, sys
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        proc = subprocess.run(
            [sys.executable, "-W", "error::SyntaxWarning", "-m", "py_compile", os.path.join(root, "tokensafe", "benchmark_real.py")],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_bench_oumv_json_mode_emits_pure_json_on_stdout(self):
        import io, contextlib
        from unittest.mock import patch
        from tokensafe.commands import oumv as oumv_cmd
        fake_report = {"target": "go", "tasks": [], "results": []}
        fake_cli = MagicMock()
        fake_cli.sys = __import__("sys")
        fake_cli.os = os
        fake_cli.re = __import__("re")
        fake_cli.json = json
        fake_cli.shutil = __import__("shutil")
        fake_cli.shlex = __import__("shlex")
        fake_cli.subprocess = __import__("subprocess")
        fake_cli.time = __import__("time")
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with patch("tokensafe.bench.runner.run_matrix", return_value=fake_report), \
             patch("tokensafe.bench.runner.write_artifacts", return_value={"markdown": "/tmp/a.md", "json": "/tmp/a.json"}), \
             contextlib.redirect_stdout(out_buf), \
             contextlib.redirect_stderr(err_buf):
            oumv_cmd.handle_bench_oumv("bench-oumv", ["--target", "go", "--json"], fake_cli)
        parsed = json.loads(out_buf.getvalue())
        self.assertEqual(parsed, fake_report)
        self.assertIn("artifacts:", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
