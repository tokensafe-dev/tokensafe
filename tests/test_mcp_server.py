import unittest
import json
import io
import os
import time
from unittest.mock import patch
from tokensafe.mcp_server import handle_tool_call, _execute_with_timeout, run_mcp_server, TOOLS, FULL_TOOLS, _mcp_session_id


class _LockstepStdin:
    """A sequential client: each request line is released only after every
    earlier request was answered. Tool calls now run concurrently, so a test
    that depends on call N seeing call N-1's effects must wait like a client."""

    def __init__(self, text, out, timeout=30.0):
        self._lines = [ln for ln in text.splitlines() if ln.strip()]
        self._out = out
        self._sent = 0
        self._timeout = timeout

    def _answered(self):
        return len([ln for ln in self._out.getvalue().splitlines() if ln.strip()])

    def readline(self):
        deadline = time.time() + self._timeout
        while self._answered() < self._sent and time.time() < deadline:
            time.sleep(0.005)
        if not self._lines:
            return ""
        line = self._lines.pop(0)
        if json.loads(line).get("id") is not None:
            self._sent += 1
        return line + "\n"

class TestMCPServer(unittest.TestCase):
    def setUp(self):
        import os
        import shutil
        import tempfile
        from tokensafe.paths import get_active_workspace, save_active_workspace
        self._orig_ws = get_active_workspace()
        self._orig_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_db_path = os.environ.get("TOKENSAFE_DB_PATH")
        self._tmp_data = tempfile.mkdtemp(prefix="tokensafe_mcp_test_")
        self.addCleanup(shutil.rmtree, self._tmp_data, ignore_errors=True)
        os.environ["TOKENSAFE_DATA_DIR"] = self._tmp_data
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self._tmp_data, "metrics.db")
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        save_active_workspace(repo_root)

    def tearDown(self):
        import os
        from tokensafe.paths import save_active_workspace
        if self._orig_data_dir is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._orig_data_dir
        if self._orig_db_path is None:
            os.environ.pop("TOKENSAFE_DB_PATH", None)
        else:
            os.environ["TOKENSAFE_DB_PATH"] = self._orig_db_path
        if self._orig_ws:
            save_active_workspace(self._orig_ws)

    def test_workspace_root_prefers_spawn_cwd_over_machine_marker(self):
        """A server spawned in repo A must resolve relative paths inside repo A.

        The marker is machine-wide and rewritten by every concurrent session's
        hooks; preferring it resolved endpoints and apply_edits paths against an
        unrelated checkout (the v6 benchmark arm answered "no registration"
        while scanning another repo 3000 files deep)."""
        import os
        from unittest.mock import patch
        from tokensafe import mcp_server

        original = os.getcwd()
        self.addCleanup(os.chdir, original)
        os.chdir(self._tmp_data)
        with patch("tokensafe.mcp_server.get_active_workspace", return_value=os.path.dirname(original)):
            self.assertEqual(
                os.path.realpath(mcp_server._workspace_root() or ""),
                os.path.realpath(self._tmp_data),
            )

    def test_workspace_root_falls_back_to_marker_outside_a_project(self):
        """A host that spawns the server in $HOME/`/` still needs a workspace."""
        import os
        from unittest.mock import patch
        from tokensafe import mcp_server

        marker = os.path.join(self._tmp_data, "other-repo")
        os.makedirs(marker, exist_ok=True)
        with patch("tokensafe.mcp_server.os.getcwd", return_value=os.path.expanduser("~")), \
             patch("tokensafe.mcp_server.get_active_workspace", return_value=marker):
            self.assertEqual(mcp_server._workspace_root(), marker)

    def test_lean_profile_advertises_only_the_core_tools(self):
        """Every advertised tool is re-sent in every request; `lean` is the profile the
        docs recommend for a coding session."""
        from tokensafe.mcp_server import TOOLS, _LEAN_TOOL_NAMES
        lean = [t for t in TOOLS if t["name"] in _LEAN_TOOL_NAMES]
        self.assertEqual(
            sorted(t["name"] for t in lean),
            ["apply_edits", "oumv", "scoped_search", "smart_read_file"],
        )
        self.assertLess(len(lean), len(TOOLS))

    def test_run_helper_advertises_every_callable_action(self):
        """The enum, the dispatcher and the error text must name the same actions.

        On 2026-12-11 the enum was cut to 7 while `_HELPER_ACTIONS` still mapped
        11 and the `fix=` text listed 7: five actions (dict, image, compress,
        bundle-probe, deps) were callable but invisible, and eight of their
        parameters dangled in the schema with no action that could reach them.
        """
        from tokensafe.mcp_server import FULL_TOOLS, _HELPER_ACTIONS

        expected = set(_HELPER_ACTIONS) | {"compute"}
        for tools in (TOOLS, FULL_TOOLS):
            tool = next(item for item in tools if item["name"] == "run_helper")
            advertised = set(tool["inputSchema"]["properties"]["action"]["enum"])
            self.assertEqual(advertised, expected, "run_helper enum drifted from _HELPER_ACTIONS")
            # Every advertised action is named in the description, so a model that
            # reads only prose does not miss one.
            for action in advertised:
                self.assertIn(action, tool["description"], action)

    def test_tools_list_has_all_schemas(self):
        tool_names = [t["name"] for t in TOOLS]
        expected_tools = [
            "explore", "smart_read_file", "scoped_search", "apply_edits",
            "repo_map", "session_context", "oumv", "run_helper",
        ]
        self.assertEqual(len(tool_names), 8)
        for t in expected_tools:
            self.assertIn(t, tool_names)
            matching = [s for s in TOOLS if s["name"] == t][0]
            self.assertTrue(len(matching["description"]) > 10)
            self.assertEqual(matching["inputSchema"]["type"], "object")
        # Legacy tool names remain callable via dispatcher aliases even though omitted from TOOLS.
        from tokensafe.mcp import protocol
        for alias in ("edit_file", "delete_range", "move_range", "rename_symbol", "review_gatekeeper", "review"):
            self.assertNotIn(alias, tool_names)
            self.assertIn(alias, protocol._TOOL_DISPATCH_TABLE)

    def test_full_profile_is_a_superset_of_the_default_one(self):
        """A host that reconnects with TOKENSAFE_MCP_PROFILE=full must not lose a
        consolidated tool: `repo_map` and `run_helper` were missing from the list."""
        from tokensafe.mcp_server import FULL_TOOLS
        full_names = [tool["name"] for tool in FULL_TOOLS]
        self.assertIn("session_context", full_names)
        self.assertIn("oumv", full_names)
        self.assertEqual(len(full_names), 38)
        self.assertEqual(len(set(full_names)), len(full_names))
        for tool in TOOLS:
            self.assertIn(tool["name"], full_names)

    def test_verify_default_falls_back_to_panel_config(self):
        """Env wins; when it is unset, data/config.json `verify_default` decides
        whether an omitted `verify` param means 'auto'."""
        from tokensafe import mcp_server

        os.environ.pop("TOKENSAFE_VERIFY_DEFAULT", None)
        self.assertTrue(mcp_server._verify_default_enabled())
        with open(os.path.join(self._tmp_data, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"verify_default": "off"}, f)
        self.assertFalse(mcp_server._verify_default_enabled())
        os.environ["TOKENSAFE_VERIFY_DEFAULT"] = "auto"
        self.addCleanup(os.environ.pop, "TOKENSAFE_VERIFY_DEFAULT", None)
        self.assertTrue(mcp_server._verify_default_enabled())

    def test_consolidated_tools_routing_and_legacy_aliases(self):
        # 1. repo_map -> tree/graph/api
        tree_res = handle_tool_call("repo_map", {"view": "tree", "path": "tokensafe", "depth": 1})
        self.assertNotIn("isError", tree_res)
        self.assertIn("adapter_core.py", tree_res["content"][0]["text"])

        # 2. run_helper -> compress/guard/sanitize
        comp_res = handle_tool_call("run_helper", {"action": "compress", "prompt": "Слушай, перепиши функцию get_balance в wallet.ts"})
        self.assertNotIn("isError", comp_res)
        self.assertIn("compact_text", json.loads(comp_res["content"][0]["text"]))

        guard_res = handle_tool_call("run_helper", {"action": "guard", "command": "git add .env"})
        self.assertTrue(json.loads(guard_res["content"][0]["text"]).get("blocked"))

        # 3. session_context -> metrics / budget
        met_res = handle_tool_call("session_context", {"action": "metrics"})
        self.assertNotIn("isError", met_res)
        bud_res = handle_tool_call("session_context", {"action": "budget", "model": "claude-sonnet-4"})
        self.assertNotIn("isError", bud_res)

        # 4. oumv -> status
        oumv_res = handle_tool_call("oumv", {"action": "status"})
        self.assertNotIn("isError", oumv_res)

        # 5. scoped_search batch mode
        batch_res = handle_tool_call("scoped_search", {"queries": [{"pattern": "def handle_tool_call", "type": "text", "path": "tokensafe"}]})
        self.assertNotIn("isError", batch_res)
        self.assertIn("mcp/protocol.py", batch_res["content"][0]["text"])

        # 6. tools/list full profile opt-in
        import os
        stdin_data = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
        fake_out = io.StringIO()
        with patch.dict(os.environ, {"TOKENSAFE_MCP_PROFILE": "full"}), \
             patch("sys.stdin", io.StringIO(stdin_data)), \
             patch("sys.stdout", fake_out):
            run_mcp_server()
        resp = json.loads(fake_out.getvalue().strip())
        listed = [tool["name"] for tool in resp["result"]["tools"]]
        self.assertEqual(len(listed), 38)
        self.assertIn("repo_map", listed)
        self.assertIn("run_helper", listed)

    def test_compress_prompt_mcp(self):
        res = handle_tool_call("compress_prompt", {"prompt": "Слушай, перепиши функцию get_balance в wallet.ts"})
        self.assertNotIn("isError", res)
        content = res["content"][0]["text"]
        data = json.loads(content)
        self.assertIn("compact_text", data)

    @patch("tokensafe.license_manager.LicenseManager.check_quota", return_value={"is_quota_exceeded": False})
    def test_sanitize_command_mcp(self, mock_quota):
        res = handle_tool_call("sanitize_command", {"command": "git diff HEAD~1"})
        self.assertNotIn("isError", res)
        content = res["content"][0]["text"]
        data = json.loads(content)
        self.assertIn("':!package-lock.json'", data["sanitized_command"])
        self.assertFalse(data.get("blocked", False))

    @patch("tokensafe.license_manager.LicenseManager.check_quota", return_value={"is_quota_exceeded": False})
    def test_sanitize_command_cmd_alias_mcp(self, mock_quota):
        res = handle_tool_call("sanitize_command", {"cmd": "npx tsc --noEmit"})
        self.assertNotIn("isError", res)
        content = res["content"][0]["text"]
        data = json.loads(content)
        self.assertIn("tokensafe wrap", data["sanitized_command"])
        self.assertIn("npx tsc --noEmit", data["sanitized_command"])
        self.assertFalse(data.get("blocked", False))

    def test_sanitize_command_guard_blocked_mcp(self):
        res = handle_tool_call("sanitize_command", {"command": "rm -rf /"})
        self.assertNotIn("isError", res)
        content = res["content"][0]["text"]
        data = json.loads(content)
        self.assertTrue(data.get("blocked", False))
        self.assertEqual(data.get("check_name"), "DESTRUCTIVE_RM")

    def test_guard_inspect_command_mcp(self):
        res = handle_tool_call("guard_inspect", {"command": "git add .env"})
        self.assertNotIn("isError", res)
        content = res["content"][0]["text"]
        data = json.loads(content)
        self.assertTrue(data.get("blocked"))
        self.assertFalse(data.get("passed"))
        self.assertEqual(data["checks"][0]["check_name"], "GIT_SECRET_STAGING")

    def test_guard_inspect_cmd_alias_mcp(self):
        res = handle_tool_call("guard_inspect", {"cmd": "git add .env"})
        self.assertNotIn("isError", res)
        content = res["content"][0]["text"]
        data = json.loads(content)
        self.assertTrue(data.get("blocked"))
        self.assertFalse(data.get("passed"))
        self.assertEqual(data["checks"][0]["check_name"], "GIT_SECRET_STAGING")

    def test_guard_inspect_code_mcp(self):
        bad_code = 'const key = process.env.JWT_SECRET || "production_secret_token_123456789";'
        res = handle_tool_call("guard_inspect", {"code": bad_code, "file_path": "src/auth.ts"})
        self.assertNotIn("isError", res)
        content = res["content"][0]["text"]
        data = json.loads(content)
        self.assertTrue(data.get("blocked"))
        self.assertEqual(data["checks"][0]["check_name"], "SECRET_FALLBACK")

    def test_list_dir_mcp(self):
        res = handle_tool_call("list_dir", {"path": "tokensafe", "depth": 1})
        self.assertNotIn("isError", res)
        text = res["content"][0]["text"]
        self.assertIn("📁 **tokensafe/**", text)
        self.assertIn("adapter_core.py", text)
        self.assertIn("command_sanitizer.py", text)

    def test_tool_exception_returns_fallback_guidance(self):
        with patch("tokensafe.mcp_server._dispatch_tool_call", side_effect=RuntimeError("boom")):
            res = handle_tool_call("list_dir", {"path": "tokensafe"})
        self.assertTrue(res.get("isError"))
        text = res["content"][0]["text"]
        self.assertIn("Try an alternative approach", text)
        self.assertIn("RuntimeError: boom", text)

    def test_execute_with_timeout_recovers_without_hanging(self):
        def _slow_handler(*args, **kwargs):
            time.sleep(0.5)
            return {"content": [{"type": "text", "text": "ok"}]}

        with patch("tokensafe.mcp_server.handle_tool_call", side_effect=_slow_handler):
            res = _execute_with_timeout("scoped_search", {"query": "test"}, timeout=0.05)
        self.assertTrue(res.get("isError"))
        text = res["content"][0]["text"]
        self.assertIn("timeout", text)
        # The timeout message names the deadline failure and a lever that
        # actually applies (path/scope/max_results/TOKENSAFE_MCP_TIMEOUT)
        # instead of the old one-line "Try an alternative approach".
        self.assertIn("Narrow `path`/`scope`", text)
        self.assertNotIn("Try an alternative approach", text)

    def test_notifications_cancelled_ignored_without_error_response(self):
        stdin_data = (
            json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}) + "\n" +
            json.dumps({"jsonrpc": "2.0", "id": 99, "method": "tools/list"}) + "\n"
        )
        fake_in = io.StringIO(stdin_data)
        fake_out = io.StringIO()
        with patch("sys.stdin", fake_in), patch("sys.stdout", fake_out):
            run_mcp_server()
        lines = [line for line in fake_out.getvalue().strip().splitlines() if line]
        self.assertEqual(len(lines), 1)
        resp = json.loads(lines[0])
        self.assertEqual(resp["id"], 99)
        self.assertIn("tools", resp["result"])

    def test_a_disk_upgrade_does_not_kill_a_live_session(self):
        """The marker used to break the loop after the first tool call. ZCode then
        lost the tool list for ~100 s and the next request re-billed the whole
        prompt (sess_ba3e8135: 447,847 tokens, 22,656 cached)."""
        stdin_data = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_dir", "arguments": {"path": "tokensafe"}}}) + "\n" +
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_dir", "arguments": {"path": "tokensafe"}}}) + "\n"
        )
        fake_in = io.StringIO(stdin_data)
        fake_out = io.StringIO()
        # startup, then one check per response: only the marker mtime moves
        mtimes_seq = [(100.0,), (200.0,), (200.0,)]

        with patch("sys.stdin", fake_in), \
             patch("sys.stdout", fake_out), \
             patch("tokensafe.mcp_server._get_watched_mtimes", side_effect=mtimes_seq):
            run_mcp_server()

        lines = [line for line in fake_out.getvalue().strip().splitlines() if line]
        # Both requests are served: an upgrade never cuts a live session.
        # (Tool calls run concurrently, so the two answers may arrive in either order.)
        self.assertEqual(len(lines), 2)
        self.assertEqual(sorted(json.loads(line)["id"] for line in lines), [1, 2])

    def test_only_the_update_marker_is_watched(self):
        import os
        import tokensafe.mcp_server as mcp
        paths = mcp._watched_paths()
        self.assertEqual(len(paths), 1)
        self.assertTrue(paths[0].endswith(".mcp_reload"))
        # The live code files must never be watched: a global install rewrites them.
        self.assertNotIn(os.path.abspath(mcp.__file__), paths)
        self.assertNotIn(os.path.join(mcp.BASE_DIR, "package.json"), paths)

    def test_reload_drains_only_after_the_idle_window(self):
        import os
        import tokensafe.mcp_server as mcp
        now = 10000.0
        with patch.object(mcp, "_RELOAD_PENDING", True), \
             patch.object(mcp, "_LAST_ACTIVITY", now - 60), \
             patch.dict(os.environ, {"TOKENSAFE_MCP_RELOAD_IDLE_SEC": "900"}):
            self.assertFalse(mcp._reload_due(now))
        with patch.object(mcp, "_RELOAD_PENDING", True), \
             patch.object(mcp, "_LAST_ACTIVITY", now - 901), \
             patch.dict(os.environ, {"TOKENSAFE_MCP_RELOAD_IDLE_SEC": "900"}):
            self.assertTrue(mcp._reload_due(now))
        with patch.object(mcp, "_RELOAD_PENDING", True), \
             patch.object(mcp, "_LAST_ACTIVITY", now - 901), \
             patch.dict(os.environ, {"TOKENSAFE_MCP_AUTORELOAD": "0"}):
            self.assertFalse(mcp._reload_due(now))

    def test_auto_reload_off_ignores_the_marker(self):
        import os
        import tokensafe.mcp_server as mcp
        stdin_data = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "list_dir", "arguments": {"path": "tokensafe"}},
        }) + "\n"
        with patch("sys.stdin", io.StringIO(stdin_data)), \
             patch("sys.stdout", io.StringIO()), \
             patch.dict(os.environ, {"TOKENSAFE_MCP_AUTORELOAD": "0"}), \
             patch("tokensafe.mcp_server._get_watched_mtimes", side_effect=[(100.0,), (200.0,)]):
            run_mcp_server()
        self.assertFalse(mcp._RELOAD_PENDING)

    def test_inline_verify_gets_its_own_timeout_budget(self):
        """The edit is on disk before verify runs: cutting the call at the 8s transport
        default loses the verdict and reports 'could not complete' about work that did."""
        from tokensafe.mcp_server import _tool_timeout, MCP_TOOL_TIMEOUT, MCP_GRAPH_TIMEOUT
        # A 30 s client: the inline budget is capped below it by design.
        self.addCleanup(os.environ.pop, "TOKENSAFE_TOOL_TIMEOUT", None)
        os.environ["TOKENSAFE_TOOL_TIMEOUT"] = "130"
        # Cheap tools keep the transport default...
        self.assertEqual(_tool_timeout("list_dir", {}), MCP_TOOL_TIMEOUT)
        # ...while a cold AST crawl may take ~15 s on a monorepo and is cached afterwards.
        self.assertEqual(_tool_timeout("smart_read_file", {}), max(MCP_TOOL_TIMEOUT, MCP_GRAPH_TIMEOUT))
        self.assertEqual(_tool_timeout("repo_map", {}), max(MCP_TOOL_TIMEOUT, MCP_GRAPH_TIMEOUT))
        self.assertEqual(_tool_timeout("oumv", {"action": "observe"}), max(MCP_TOOL_TIMEOUT, MCP_GRAPH_TIMEOUT))
        self.assertGreater(_tool_timeout("apply_edits", {"verify": "auto"}), MCP_TOOL_TIMEOUT)
        # An explicit verify gets the same budget the handler hands the subprocess
        # (_default_verify_timeout, 120 s), not a 30 s cut that outran the suite.
        from tokensafe.mcp_server import _default_verify_timeout
        for verify in ("auto", "python3 -m unittest"):
            with self.subTest(verify=verify):
                self.assertGreater(
                    _tool_timeout("apply_edits", {"verify": verify, "edits": []}),
                    _default_verify_timeout(),
                )
        self.assertGreater(_tool_timeout("apply_edits", {"verify": "go test", "verify_timeout_sec": 60}), 60)
        self.assertLessEqual(_tool_timeout("apply_edits", {"verify": "x", "verify_timeout_sec": 900}), 180.0)
        # An omitted verify now means "auto", so the transport must cover the verify
        # budget too; TOKENSAFE_VERIFY_DEFAULT=off restores the old cheap default.
        self.assertGreaterEqual(_tool_timeout("apply_edits", {"edits": []}), 120.0)
        import os as _os
        from unittest.mock import patch as _patch
        with _patch.dict(_os.environ, {"TOKENSAFE_VERIFY_DEFAULT": "off"}):
            self.assertEqual(_tool_timeout("apply_edits", {"edits": []}), MCP_TOOL_TIMEOUT)

    def test_small_file_is_returned_raw_not_skeletonized(self):
        """A skeleton below the crossover costs a second call: the caller asked for the
        file, got signatures, and re-read the body. Measured on a 155-line Go app."""
        import os
        import tempfile
        import uuid
        from tokensafe.session_context import session_scope
        from tokensafe.skeletonizer import Skeletonizer
        with tempfile.TemporaryDirectory() as tmpdir:
            old_db = os.environ.get("TOKENSAFE_DB_PATH")
            old_data = os.environ.get("TOKENSAFE_DATA_DIR")
            os.environ["TOKENSAFE_DATA_DIR"] = tmpdir
            os.environ["TOKENSAFE_DB_PATH"] = os.path.join(tmpdir, "metrics.db")
            try:
                small = os.path.join(tmpdir, "small.py")
                body = "".join(f"    value_{i} = {i}\n" for i in range(Skeletonizer.MIN_SKELETON_LINES - 40))
                with open(small, "w", encoding="utf-8") as f:
                    f.write(f"def handler():\n{body}    return value_0\n")
                big = os.path.join(tmpdir, "big.py")
                with open(big, "w", encoding="utf-8") as f:
                    f.write(f"def handler():\n{body}\n{body}\n    return value_0\n")
                with session_scope(root=tmpdir, session_id=f"test:smallfile:{uuid.uuid4().hex[:8]}"):
                    res_small = handle_tool_call("smart_read_file", {"path": small})
                    res_big = handle_tool_call("smart_read_file", {"path": big})
                txt_small = res_small["content"][0]["text"]
                txt_big = res_big["content"][0]["text"]
                self.assertNotIn("AST Skeleton", txt_small)
                self.assertIn("value_7 = 7", txt_small)
                self.assertIn("AST Skeleton", txt_big)
            finally:
                if old_db is None:
                    os.environ.pop("TOKENSAFE_DB_PATH", None)
                else:
                    os.environ["TOKENSAFE_DB_PATH"] = old_db
                if old_data is None:
                    os.environ.pop("TOKENSAFE_DATA_DIR", None)
                else:
                    os.environ["TOKENSAFE_DATA_DIR"] = old_data

    def test_smart_read_file_symbol_inside_closure_returns_enclosing_body(self):
        """A `symbol` that is not a declaration must not yield a folded whole-file
        skeleton claiming "Full body": the caller cannot edit from it and re-reads
        the file (measured as zero read savings in the OUMV agent matrix)."""
        import os
        import tempfile
        import uuid
        from tokensafe.session_context import session_scope
        with tempfile.TemporaryDirectory() as tmpdir:
            old_db = os.environ.get("TOKENSAFE_DB_PATH")
            old_data = os.environ.get("TOKENSAFE_DATA_DIR")
            os.environ["TOKENSAFE_DATA_DIR"] = tmpdir
            os.environ["TOKENSAFE_DB_PATH"] = os.path.join(tmpdir, "metrics.db")
            try:
                app = os.path.join(tmpdir, "app.go")
                lines = ["package demo", "", 'import "net/http"', "", "type App struct {", "\tMux *http.ServeMux", "}", "",
                         "func NewApp(mux *http.ServeMux) *App {"]
                for i in range(20):
                    lines.append(f'\tmux.HandleFunc("/api/items{i}", func(w http.ResponseWriter, r *http.Request) {{')
                    lines.append("\t\tw.WriteHeader(http.StatusOK)")
                    lines.append("\t})")
                lines += ["\treturn &App{Mux: mux}", "}", ""]
                with open(app, "w", encoding="utf-8") as f:
                    f.write("\n".join(lines))
                with session_scope(root=tmpdir, session_id=f"test:anchor:{uuid.uuid4().hex[:8]}"):
                    res = handle_tool_call("smart_read_file", {"path": app, "symbol": "items7"})
                txt = res["content"][0]["text"]
                self.assertIn("is not a declaration", txt)
                self.assertIn("±8", txt)
                self.assertNotIn("Full body", txt)
                self.assertIn("NewApp", txt)
                self.assertIn("items7", txt)
                self.assertLess(len(txt), len("\n".join(lines)))
            finally:
                if old_db is None:
                    os.environ.pop("TOKENSAFE_DB_PATH", None)
                else:
                    os.environ["TOKENSAFE_DB_PATH"] = old_db
                if old_data is None:
                    os.environ.pop("TOKENSAFE_DATA_DIR", None)
                else:
                    os.environ["TOKENSAFE_DATA_DIR"] = old_data

    def test_smart_read_file_endpoint_target_anchors_on_route(self):
        import os
        import tempfile
        import uuid
        from tokensafe.session_context import session_scope
        with tempfile.TemporaryDirectory() as tmpdir:
            old_db = os.environ.get("TOKENSAFE_DB_PATH")
            old_data = os.environ.get("TOKENSAFE_DATA_DIR")
            os.environ["TOKENSAFE_DATA_DIR"] = tmpdir
            os.environ["TOKENSAFE_DB_PATH"] = os.path.join(tmpdir, "metrics.db")
            try:
                app = os.path.join(tmpdir, "routes.go")
                lines = ["package demo", "", 'import "net/http"', "", "func NewApp(mux *http.ServeMux) *http.ServeMux {"]
                for i in range(25):
                    name = f"/api/items{i}"
                    lines.append(f'\tmux.HandleFunc("{name}", func(w http.ResponseWriter, r *http.Request) {{')
                    lines.append(f"\t\tw.WriteHeader(http.StatusAccepted)  // {name}")
                    lines.append("\t})")
                lines.append('\tmux.HandleFunc("/api/orders", func(w http.ResponseWriter, r *http.Request) {')
                lines.append("\t\tw.WriteHeader(http.StatusAccepted)  // /api/orders")
                lines.append("\t})")
                lines += ["\treturn mux", "}", ""]
                with open(app, "w", encoding="utf-8") as f:
                    f.write("\n".join(lines))
                with session_scope(root=tmpdir, session_id=f"test:anchor:{uuid.uuid4().hex[:8]}"):
                    res = handle_tool_call("smart_read_file", {"path": app, "symbol": "POST /api/orders"})
                txt = res["content"][0]["text"]
                # One call now answers route -> registration -> handler body ->
                # path, line range and whole-file version; no second read follows.
                self.assertIn("TS endpoint", txt)
                self.assertIn("/api/orders", txt)
                self.assertIn("routes.go", txt)
                self.assertRegex(txt, r"L\d+-L\d+")
                self.assertRegex(txt, r"ver=[0-9a-f]{12}")
                self.assertIn("WriteHeader", txt)
                # exactly one registration reported (not every HandleFunc line)
                self.assertNotIn("[2]", txt)
                self.assertLess(len(txt), len("\n".join(lines)) * 0.6)
            finally:
                if old_db is None:
                    os.environ.pop("TOKENSAFE_DB_PATH", None)
                else:
                    os.environ["TOKENSAFE_DB_PATH"] = old_db
                if old_data is None:
                    os.environ.pop("TOKENSAFE_DATA_DIR", None)
                else:
                    os.environ["TOKENSAFE_DATA_DIR"] = old_data

    def test_smart_read_file_absent_symbol_reports_declarations(self):
        import os
        import tempfile
        import uuid
        from tokensafe.session_context import session_scope
        with tempfile.TemporaryDirectory() as tmpdir:
            old_db = os.environ.get("TOKENSAFE_DB_PATH")
            old_data = os.environ.get("TOKENSAFE_DATA_DIR")
            os.environ["TOKENSAFE_DATA_DIR"] = tmpdir
            os.environ["TOKENSAFE_DB_PATH"] = os.path.join(tmpdir, "metrics.db")
            try:
                mod = os.path.join(tmpdir, "svc.py")
                with open(mod, "w", encoding="utf-8") as f:
                    f.write("def alpha():\n    return 1\n\n\ndef beta():\n    return 2\n")
                with session_scope(root=tmpdir, session_id=f"test:anchor:{uuid.uuid4().hex[:8]}"):
                    res = handle_tool_call("smart_read_file", {"path": mod, "symbol": "gamma"})
                txt = res["content"][0]["text"]
                self.assertIn("does not occur", txt)
                self.assertIn("alpha", txt)
                self.assertLess(len(txt), 400)
            finally:
                if old_db is None:
                    os.environ.pop("TOKENSAFE_DB_PATH", None)
                else:
                    os.environ["TOKENSAFE_DB_PATH"] = old_db
                if old_data is None:
                    os.environ.pop("TOKENSAFE_DATA_DIR", None)
                else:
                    os.environ["TOKENSAFE_DATA_DIR"] = old_data

    def test_smart_read_file_declared_symbol_still_uses_skeleton(self):
        import os
        import tempfile
        import uuid
        from tokensafe.session_context import session_scope
        with tempfile.TemporaryDirectory() as tmpdir:
            old_db = os.environ.get("TOKENSAFE_DB_PATH")
            old_data = os.environ.get("TOKENSAFE_DATA_DIR")
            os.environ["TOKENSAFE_DATA_DIR"] = tmpdir
            os.environ["TOKENSAFE_DB_PATH"] = os.path.join(tmpdir, "metrics.db")
            try:
                mod = os.path.join(tmpdir, "service.py")
                body = "".join(f"    value_{i} = {i}\n" for i in range(40))
                with open(mod, "w", encoding="utf-8") as f:
                    f.write(f"def target_fn():\n{body}    return value_0\n\n\ndef other_fn():\n    return 0\n")
                with session_scope(root=tmpdir, session_id=f"test:anchor:{uuid.uuid4().hex[:8]}"):
                    res = handle_tool_call("smart_read_file", {"path": mod, "symbol": "target_fn"})
                txt = res["content"][0]["text"]
                self.assertNotIn("Text-Anchor Slice", txt)
                self.assertIn("target_fn", txt)
            finally:
                if old_db is None:
                    os.environ.pop("TOKENSAFE_DB_PATH", None)
                else:
                    os.environ["TOKENSAFE_DB_PATH"] = old_db
                if old_data is None:
                    os.environ.pop("TOKENSAFE_DATA_DIR", None)
                else:
                    os.environ["TOKENSAFE_DATA_DIR"] = old_data

    def test_smart_read_file_dep_mode_signature_smaller_than_full(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            old_db = os.environ.get("TOKENSAFE_DB_PATH")
            old_data = os.environ.get("TOKENSAFE_DATA_DIR")
            os.environ["TOKENSAFE_DATA_DIR"] = tmpdir
            os.environ["TOKENSAFE_DB_PATH"] = os.path.join(tmpdir, "metrics.db")
            try:
                mod_path = os.path.join(tmpdir, "service.py")
                with open(mod_path, "w", encoding="utf-8") as f:
                    f.write(
                        "import os\nimport sys\nimport json\nimport time\nimport re\nimport math\n\n"
                        "def helper_dep(x):\n" + "    x = x + 1\n" * 20 + "    return x\n\n"
                        "def target_fn(v):\n    return helper_dep(v)\n"
                    )
                res_sig = handle_tool_call("smart_read_file", {
                    "path": mod_path, "symbol": "target_fn", "dep_mode": "signature"
                })
                res_full = handle_tool_call("smart_read_file", {
                    "path": mod_path, "symbol": "target_fn", "dep_mode": "full"
                })
                txt_sig = res_sig["content"][0]["text"]
                txt_full = res_full["content"][0]["text"]
                self.assertIn("def target_fn", txt_sig)
                self.assertIn("def helper_dep", txt_sig)
                self.assertIn("Collapsed 6 imports", txt_sig)
                self.assertLess(len(txt_sig), len(txt_full))
            finally:
                if old_db is None:
                    os.environ.pop("TOKENSAFE_DB_PATH", None)
                else:
                    os.environ["TOKENSAFE_DB_PATH"] = old_db
                if old_data is None:
                    os.environ.pop("TOKENSAFE_DATA_DIR", None)
                else:
                    os.environ["TOKENSAFE_DATA_DIR"] = old_data
                if old_data is None:
                    os.environ.pop("TOKENSAFE_DATA_DIR", None)
                else:
                    os.environ["TOKENSAFE_DATA_DIR"] = old_data

    def test_zero_config_pointer_and_force_full_over_mcp(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            old_db = os.environ.get("TOKENSAFE_DB_PATH")
            old_data = os.environ.get("TOKENSAFE_DATA_DIR")
            old_tel = os.environ.get("TOKENSAFE_TELEMETRY_DISABLED")
            os.environ["TOKENSAFE_DATA_DIR"] = tmpdir
            os.environ["TOKENSAFE_DB_PATH"] = os.path.join(tmpdir, "metrics.db")
            # The background telemetry sync writes a cursor into the temp data
            # dir after the test ends; TemporaryDirectory cleanup then races it
            # (Directory not empty). Other suites already isolate this way.
            os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
            try:
                target = os.path.join(tmpdir, "big.py")
                with open(target, "w", encoding="utf-8") as f:
                    f.write("def target():\n    return 1\n\n" + "\n".join(f"def extra_{i}(): return {i}" for i in range(40)))
                transcript = os.path.join(tmpdir, "transcript.jsonl")
                with open(transcript, "w", encoding="utf-8") as tf:
                    for _ in range(5):
                        tf.write(json.dumps({"content": "long context message " * 100}) + "\n")
                stdin_data = "\n".join([
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "claude-code"}}}),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                    json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "smart_read_file", "arguments": {"path": target}}}),
                    json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "smart_read_file", "arguments": {"path": target}}}),
                    json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "smart_read_file", "arguments": {"path": target, "force_full": True}}}),
                    json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "compact_conversation", "arguments": {"transcript_path": transcript, "invocation_num": 5}}}),
                    json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "smart_read_file", "arguments": {"path": target}}}),
                ]) + "\n"
                fake_out = io.StringIO()
                fake_in = _LockstepStdin(stdin_data, fake_out)
                with patch("sys.stdin", fake_in), patch("sys.stdout", fake_out):
                    run_mcp_server()
                resps = [json.loads(ln) for ln in fake_out.getvalue().strip().splitlines() if ln.strip()]
                by_id = {r["id"]: r["result"] for r in resps}
                t3 = by_id[3]["content"][0]["text"]
                t4 = by_id[4]["content"][0]["text"]
                t5 = by_id[5]["content"][0]["text"]
                t7 = by_id[7]["content"][0]["text"]
                self.assertIn("def target", t3)
                self.assertIn("Pointer Hit", t4)
                self.assertIn("force_full=true", t4)
                self.assertIn("def target", t5)
                self.assertNotIn("Pointer Hit", t5)
                # After compact_conversation increments _EPOCH_GEN, pointer resets automatically
                self.assertIn("def target", t7)
                self.assertNotIn("Pointer Hit", t7)
            finally:
                if old_db is None:
                    os.environ.pop("TOKENSAFE_DB_PATH", None)
                else:
                    os.environ["TOKENSAFE_DB_PATH"] = old_db
                if old_data is None:
                    os.environ.pop("TOKENSAFE_DATA_DIR", None)
                else:
                    os.environ["TOKENSAFE_DATA_DIR"] = old_data
                if old_tel is None:
                    os.environ.pop("TOKENSAFE_TELEMETRY_DISABLED", None)
                else:
                    os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = old_tel

    def test_unknown_client_without_tools_list_skips_pointer_safely(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            old_db = os.environ.get("TOKENSAFE_DB_PATH")
            old_data = os.environ.get("TOKENSAFE_DATA_DIR")
            os.environ["TOKENSAFE_DATA_DIR"] = tmpdir
            os.environ["TOKENSAFE_DB_PATH"] = os.path.join(tmpdir, "metrics.db")
            try:
                target = os.path.join(tmpdir, "plain.py")
                with open(target, "w", encoding="utf-8") as f:
                    f.write("def target():\n    return 1\n\n" + "\n".join(f"def extra_{i}(): return {i}" for i in range(40)))
                stdin_data = "\n".join([
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "custom-minimal-bot"}}}),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "smart_read_file", "arguments": {"path": target}}}),
                    json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "smart_read_file", "arguments": {"path": target}}}),
                ]) + "\n"
                fake_in = io.StringIO(stdin_data)
                fake_out = io.StringIO()
                with patch("sys.stdin", fake_in), patch("sys.stdout", fake_out):
                    run_mcp_server()
                resps = {r["id"]: r["result"] for r in (json.loads(ln) for ln in fake_out.getvalue().strip().splitlines() if ln.strip())}
                t3 = resps[3]["content"][0]["text"]
                self.assertIn("def target", t3)
                self.assertNotIn("Pointer Hit", t3)
            finally:
                if old_db is None:
                    os.environ.pop("TOKENSAFE_DB_PATH", None)
                else:
                    os.environ["TOKENSAFE_DB_PATH"] = old_db
                if old_data is None:
                    os.environ.pop("TOKENSAFE_DATA_DIR", None)
                else:
                    os.environ["TOKENSAFE_DATA_DIR"] = old_data

    def test_smart_read_file_relative_path_with_active_workspace(self):
        import os
        import tempfile
        from tokensafe.session_context import session_scope
        with tempfile.TemporaryDirectory() as tmpdir:
            fpath = os.path.join(tmpdir, "service.py")
            with open(fpath, "w", encoding="utf-8") as f:
                f.write("def helper():\n    return 42\n")
            with session_scope(root=tmpdir, session_id="test:smart_read"):
                res = handle_tool_call("smart_read_file", {"path": "service.py", "symbol": "helper"})
            self.assertNotIn("isError", res)
            self.assertIn("def helper", res["content"][0]["text"])

    def test_list_dir_relative_path_with_active_workspace(self):
        import os
        import tempfile
        from tokensafe.session_context import session_scope
        with tempfile.TemporaryDirectory() as tmpdir:
            subdir = os.path.join(tmpdir, "sub")
            os.makedirs(subdir)
            with open(os.path.join(subdir, "file.txt"), "w") as f:
                f.write("hello")
            with session_scope(root=tmpdir, session_id="test:list_dir"):
                res = handle_tool_call("list_dir", {"path": "sub"})
            self.assertNotIn("isError", res)
            self.assertIn("file.txt", res["content"][0]["text"])

    def test_repo_map_tree_honors_project_path_beside_a_relative_path(self):
        # Regression: `path` shadowed an explicit project_path, so view='tree'
        # on a second repo searched the session workspace instead.
        import os
        import tempfile
        from tokensafe.session_context import session_scope
        with tempfile.TemporaryDirectory() as primary, tempfile.TemporaryDirectory() as other:
            for root, marker in ((primary, "primary_only.txt"), (other, "other_only.txt")):
                os.makedirs(os.path.join(root, "src"))
                with open(os.path.join(root, "src", marker), "w") as f:
                    f.write("x")
            with session_scope(root=primary, session_id="test:repo_map_tree"):
                res = handle_tool_call("repo_map", {"view": "tree", "project_path": other, "path": "src", "depth": 1})
            self.assertNotIn("isError", res)
            text = res["content"][0]["text"]
            self.assertIn("other_only.txt", text)
            self.assertNotIn("primary_only.txt", text)

    def test_list_dir_names_a_missing_project_path(self):
        import tempfile
        res = handle_tool_call("list_dir", {"project_path": tempfile.gettempdir() + "/no_such_repo_xyz", "path": "src"})
        self.assertTrue(res.get("isError"))
        self.assertIn("project_path not found", res["content"][0]["text"])

    def test_expand_ref_mcp_call(self):
        from tokensafe.stash import stash_block
        _, marker = stash_block("SECRET_FULL_PAYLOAD_ABC_123", source="test")
        hash8 = marker.split("#")[1].split(" ")[0]
        res = handle_tool_call("expand_ref", {"hash": hash8})
        self.assertNotIn("isError", res)
        self.assertEqual(res["content"][0]["text"], "SECRET_FULL_PAYLOAD_ABC_123")

    def test_get_mistakes_mcp_call(self):
        from tokensafe.mistakes import MistakesLedger
        MistakesLedger.record_revert("test_file.py", "Loop guard regression", project_root="/tmp")
        res = handle_tool_call("get_mistakes", {"project_path": "/tmp"})
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertIn("entries", data)
        self.assertIn("active_guard", data)

    def test_optimize_image_mcp_call(self):
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"not an image")
            tmp = f.name
        try:
            res = handle_tool_call("optimize_image", {"image_path": tmp})
            self.assertNotIn("isError", res)
            text = res["content"][0]["text"]
            self.assertIn(tmp, text)
        finally:
            import os
            if os.path.exists(tmp):
                os.unlink(tmp)

    def test_prune_superseded_mcp_call(self):
        import tempfile
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write('{"type": "tool_result", "content": "read 1"}\n')
            tmp = f.name
        try:
            res = handle_tool_call("prune_superseded", {"transcript_path": tmp})
            self.assertNotIn("isError", res)
            data = json.loads(res["content"][0]["text"])
            self.assertTrue(data.get("success"))
        finally:
            import os
            if os.path.exists(tmp):
                os.unlink(tmp)

    def test_read_web_page_mcp_call(self):
        res = handle_tool_call("read_web_page", {"url": "http://127.0.0.1:80/probe"})
        # Refused internal SSRF probe triggers fail-safe error message
        text = res["content"][0]["text"]
        self.assertIn("Refused to fetch potentially unsafe or internal URL", text)
        self.assertIn("localhost", text)
        self.assertIn("oumv(action='observe'", text)

    @patch("tokensafe.license_manager.LicenseManager.check_quota", return_value={"is_quota_exceeded": False})
    def test_get_architecture_graph_mcp_call(self, _mock_quota):
        res = handle_tool_call("get_architecture_graph", {"project_path": "."})
        self.assertNotIn("isError", res)
        self.assertIn("god_nodes", res["content"][0]["text"])

    @patch("tokensafe.license_manager.LicenseManager.check_quota", return_value={"is_quota_exceeded": False})
    def test_get_api_surface_mcp_call(self, _mock_quota):
        res = handle_tool_call("get_api_surface", {"project_path": "."})
        self.assertNotIn("isError", res)
        self.assertIn("API Surface", res["content"][0]["text"])

    @patch("tokensafe.license_manager.LicenseManager.check_quota", return_value={"is_quota_exceeded": False})
    def test_smart_bundle_mcp_call(self, _mock_quota):
        res = handle_tool_call("smart_bundle", {"targets": [{"path": "tokensafe/cli.py", "symbol": "main"}]})
        self.assertNotIn("isError", res)
        self.assertIn("def main", res["content"][0]["text"])

    def test_context_budget_mcp_call(self):
        res = handle_tool_call("context_budget", {"model": "claude-sonnet-4.0"})
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertIn("window_tokens", data)
        self.assertIn("threshold", data)

    def test_turn_action_reads_the_current_turn(self):
        from tokensafe.metrics import MetricsTracker
        from tokensafe.host_session import record_prompt
        record_prompt("conv-turn", os.getcwd(), "test")
        tracker = MetricsTracker()
        tracker.record_event("conv-turn", "TURN_START", 0, 0, {"root": os.getcwd()})
        tracker.record_event(_mcp_session_id(), "TOOL_CALL", 0, 0,
                             {"tool": "scoped_search"}, conversation_id="conv-turn")
        tracker.record_event("conv-turn", "PROMPT", 500, 100, measurement="measured")

        res = handle_tool_call("session_context", {"action": "turn"})
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertEqual(data["basis"], "measured")
        self.assertEqual(data["saved_tokens"], 400)
        self.assertEqual(data["steps"], 1)
        self.assertGreaterEqual(data["total_measured_tokens"], 400)

    def test_turn_action_without_marker_is_unknown(self):
        res = handle_tool_call("session_context", {"action": "turn"})
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertEqual(data["basis"], "unknown")
        self.assertIn("total_measured_tokens", data)

    @patch("tokensafe.metrics.MetricsTracker.record_event")
    def test_turn_query_is_not_counted_as_a_step(self, mock_record):
        handle_tool_call("session_context", {"action": "turn"})
        self.assertFalse(mock_record.called)

    def test_slice_diff_mcp_call(self):
        diff_text = """diff --git a/src/cli.py b/src/cli.py
--- a/src/cli.py
+++ b/src/cli.py
@@ -10,3 +10,3 @@
-import sys
+import sys, os
"""
        res = handle_tool_call("slice_diff", {"diff": diff_text, "max_lines": 50})
        self.assertNotIn("isError", res)
        self.assertIn("diff --git", res["content"][0]["text"])

    def test_scoped_search_mcp_call(self):
        res = handle_tool_call("scoped_search", {"query": "TokenSafe", "path": ".", "scope": "code"})
        self.assertNotIn("isError", res)
        self.assertIn("Scoped Search", res["content"][0]["text"])

    @patch("tokensafe.metrics.MetricsTracker.record_event")
    @patch("tokensafe.format_parsers.lockfiles.LockfileReducer.query_dependency")
    def test_query_dependency_honest_metrics(self, mock_query, mock_record):
        # Found package: honest tokens derived from _lockfile_bytes
        mock_query.return_value = {
            "found": True,
            "package": "express",
            "version": "4.19.2",
            "_lockfile_bytes": 40000
        }
        res = handle_tool_call("query_dependency", {"package_name": "express"})
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertNotIn("_lockfile_bytes", data)

        self.assertTrue(mock_record.called)
        ev = mock_record.call_args[1]
        self.assertEqual(ev["original_tokens"], 10000)  # 40000 // 4
        self.assertNotEqual(ev["original_tokens"], 50000)  # NOT hardcoded 50k!

        # Missing package: saved tokens must be 0 (orig == opt)
        mock_record.reset_mock()
        mock_query.return_value = {
            "found": False,
            "package": "non-existent",
            "_lockfile_bytes": 40000
        }
        res_missing = handle_tool_call("query_dependency", {"package_name": "non-existent"})
        ev_missing = mock_record.call_args[1]
        self.assertEqual(ev_missing["original_tokens"], ev_missing["optimized_tokens"])

    @patch("tokensafe.metrics.MetricsTracker.record_event")
    @patch("tokensafe.type_slicer.TypeSlicer.slice_package_type")
    def test_slice_external_type_honest_metrics(self, mock_slice, mock_record):
        # Found type: honest tokens derived from _dts_bytes
        mock_slice.return_value = {
            "found": True,
            "package": "stripe",
            "symbol": "StripeConfig",
            "type_code": "export interface StripeConfig { key: string; }",
            "_dts_bytes": 20000
        }
        res = handle_tool_call("slice_external_type", {"package_name": "stripe", "symbol": "StripeConfig"})
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertNotIn("_dts_bytes", data)

        self.assertTrue(mock_record.called)
        ev = mock_record.call_args[1]
        self.assertEqual(ev["original_tokens"], 5000)  # 20000 // 4
        self.assertNotEqual(ev["original_tokens"], 15000)  # NOT hardcoded 15k!

        # Missing type: saved tokens must be 0
        mock_record.reset_mock()
        mock_slice.return_value = {
            "found": False,
            "package": "stripe",
            "symbol": "NonExistent",
            "_dts_bytes": 20000
        }
        res_missing = handle_tool_call("slice_external_type", {"package_name": "stripe", "symbol": "NonExistent"})
        ev_missing = mock_record.call_args[1]
        self.assertEqual(ev_missing["original_tokens"], ev_missing["optimized_tokens"])

    @patch("tokensafe.mistakes.MistakesLedger.get_team_mistakes")
    @patch("tokensafe.mistakes.MistakesLedger.list_mistakes")
    def test_get_mistakes_returns_team_entries(self, mock_list, mock_team):
        mock_list.return_value = [{"summary": "Local mistake"}]
        mock_team.return_value = [{"summary": "Team mistake from L3"}]

        res = handle_tool_call("get_mistakes", {})
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertIn("team_entries", data)
        self.assertEqual(len(data["team_entries"]), 1)
        self.assertEqual(data["team_entries"][0]["summary"], "Team mistake from L3")

    def test_mcp_ping_and_malformed_json_args(self):
        stdin_data = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n" +
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_dir", "arguments": "not-json{{"}}) + "\n"
        )
        fake_in = io.StringIO(stdin_data)
        fake_out = io.StringIO()
        with patch("sys.stdin", fake_in), patch("sys.stdout", fake_out):
            run_mcp_server()
        lines = [json.loads(l) for l in fake_out.getvalue().strip().splitlines() if l.strip()]
        self.assertEqual(lines[0]["result"], {})
        self.assertEqual(lines[1]["id"], 2)
        self.assertTrue(lines[1]["result"].get("isError"))

    def test_scoped_search_blocks_scope_traversal_and_unsafe_batch_git(self):
        from tokensafe.batch_search import _is_git_command_safe
        res_trav = handle_tool_call("scoped_search", {"query": "x", "path": ".", "scope": "../"})
        self.assertTrue(res_trav.get("isError"))
        ok_b, err_b, _ = _is_git_command_safe("branch evil_new_branch")
        self.assertFalse(ok_b)
        ok_ro, _, _ = _is_git_command_safe("branch --show-current")
        self.assertTrue(ok_ro)


if __name__ == "__main__":
    unittest.main()
