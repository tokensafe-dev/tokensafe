"""
Unit tests for TokenSafe Scoped Search Engine and MCP integration.
"""
import unittest
import os
import json
from tokensafe.scoped_search import ScopedSearch
from tokensafe.mcp_server import handle_tool_call


class TestScopedSearch(unittest.TestCase):

    def setUp(self):
        import shutil
        import tempfile
        from tokensafe.paths import save_active_workspace, get_active_workspace
        from tokensafe.mcp import protocol
        protocol._clear_query_delta_cache()
        self._orig_ws = get_active_workspace()
        self._orig_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_db_path = os.environ.get("TOKENSAFE_DB_PATH")
        self._tmp_data = tempfile.mkdtemp(prefix="tokensafe_ss_metrics_")
        self.addCleanup(shutil.rmtree, self._tmp_data, ignore_errors=True)
        os.environ["TOKENSAFE_DATA_DIR"] = self._tmp_data
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self._tmp_data, "metrics.db")
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        save_active_workspace(project_root)

    def tearDown(self):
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

    def test_pattern_alias_is_accepted(self):
        res = handle_tool_call("scoped_search", {
            "pattern": "def handle_tool_call", "scope": "code",
        })
        self.assertNotIn("isError", res, res)
        self.assertIn("handle_tool_call", res["content"][0]["text"])

    def test_scoped_search_basic(self):
        res = ScopedSearch.search("USD_PER_TOKEN", scope="code")
        self.assertTrue(res["success"])
        self.assertGreater(res["total_matches"], 0)
        self.assertTrue(any("tokensafe/metrics.py" in m["file"] for m in res["matches"]))
        self.assertIn("TokenSafe Scoped Search", res["markdown"])

    def test_scoped_search_empty_query(self):
        res = ScopedSearch.search("")
        self.assertFalse(res["success"])
        self.assertIn("error", res)

    def test_scoped_search_config_scope(self):
        res = ScopedSearch.search("tokensafe", scope="config")
        self.assertTrue(res["success"])
        # Should match package.json or pyproject.toml
        files = [m["file"] for m in res["matches"]]
        self.assertTrue(any("package.json" in f or "pyproject.toml" in f for f in files))

    def test_scoped_search_max_results_capping(self):
        res = ScopedSearch.search("import", scope="code", max_results=5)
        self.assertTrue(res["success"])
        self.assertLessEqual(len(res["matches"]), 5)

    def test_scoped_search_case_sensitive(self):
        needle = "usd" + "_per_token"
        res_lower = ScopedSearch.search(needle, scope="code", case_sensitive=True)
        self.assertEqual(res_lower["total_matches"], 0)

        res_upper = ScopedSearch.search("USD_PER_TOKEN", scope="code", case_sensitive=True)
        self.assertGreater(res_upper["total_matches"], 0)

    def test_mcp_scoped_search_integration(self):
        res = handle_tool_call("scoped_search", {"query": "USD_PER_TOKEN", "scope": "code"})
        self.assertNotIn("isError", res)
        self.assertIn("content", res)
        text = res["content"][0]["text"]
        self.assertIn("TokenSafe Scoped Search", text)
        self.assertIn("tokensafe/metrics.py", text)

    def test_scoped_search_path_alias(self):
        src_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "tokensafe"))
        res = handle_tool_call("scoped_search", {"query": "ScopedSearch", "path": src_dir, "scope": "code"})
        self.assertNotIn("isError", res)
        text = res["content"][0]["text"]
        self.assertIn("scoped_search.py", text)

    def test_scoped_search_rejects_system_root(self):
        res = ScopedSearch.search("anything", project_path="/")
        self.assertFalse(res["success"])
        self.assertIn("system root", res["markdown"])
        home_res = ScopedSearch.search("anything", project_path=os.path.expanduser("~"))
        self.assertFalse(home_res["success"])

    def test_scoped_search_extension_scope(self):
        res = ScopedSearch.search("class ScopedSearch", scope="py")
        self.assertTrue(res["success"])
        self.assertTrue(any("tokensafe/scoped_search.py" in m["file"] for m in res["matches"]))

    def test_mcp_scoped_search_subfolder_in_scope(self):
        # Testing agent passing subfolder in 'scope' (e.g. scope="tokensafe")
        res = handle_tool_call("scoped_search", {"query": "ScopedSearch", "scope": "tokensafe"})
        self.assertNotIn("isError", res)
        text = res["content"][0]["text"]
        self.assertIn("ScopedSearch", text)

    def test_file_type_and_glob_are_the_typed_form_of_an_open_scope(self):
        """`scope` is now an enum of code|config|all; the open forms move to
        explicit parameters, and must return the same hits as the old spelling.

        The schema used to advertise `code|config|all|ext|subfolder`, so an
        extension or a glob was a documented `scope` value (2026-12-11 audit).
        """
        by_scope = handle_tool_call("scoped_search", {"query": "class ScopedSearch", "scope": "py"})
        by_type = handle_tool_call("scoped_search", {"query": "class ScopedSearch", "file_type": "py"})
        self.assertNotIn("isError", by_scope, by_scope)
        self.assertNotIn("isError", by_type, by_type)
        self.assertIn("scoped_search.py", by_type["content"][0]["text"])

        # A glob is the other open form; dotted and bare extensions both work.
        dotted = handle_tool_call("scoped_search", {"query": "class ScopedSearch", "file_type": ".py"})
        self.assertIn("scoped_search.py", dotted["content"][0]["text"])
        globbed = handle_tool_call("scoped_search", {"query": "class ScopedSearch", "glob": "*.py"})
        self.assertIn("scoped_search.py", globbed["content"][0]["text"])

    def test_a_subdirectory_still_goes_through_path(self):
        res = handle_tool_call("scoped_search", {"query": "ScopedSearch", "path": "tokensafe"})
        self.assertNotIn("isError", res)
        self.assertIn("ScopedSearch", res["content"][0]["text"])

    def test_the_schema_types_scope_and_exposes_the_open_forms(self):
        from tokensafe.mcp_server import FULL_TOOLS, TOOLS

        for tools in (TOOLS, FULL_TOOLS):
            tool = next(item for item in tools if item["name"] == "scoped_search")
            props = tool["inputSchema"]["properties"]
            self.assertEqual(props["scope"].get("enum"), ["code", "config", "all"], tool.get("name"))
            # `subfolder` is NOT an enum value: the matcher has no such branch and
            # would return zero hits; a subdirectory is `path`.
            self.assertNotIn("subfolder", props["scope"]["enum"])
            for name in (("glob",) if tools is TOOLS else ("file_type", "glob")):
                self.assertIn(name, props)
                self.assertEqual(props[name]["type"], "string")

    def test_mcp_scoped_search_relative_path(self):
        # Testing agent passing relative path in 'path'
        res = handle_tool_call("scoped_search", {"query": "ScopedSearch", "path": "tokensafe"})
        self.assertNotIn("isError", res)
        text = res["content"][0]["text"]
        self.assertIn("ScopedSearch", text)

    def test_mcp_scoped_search_cwd_outside_session_workspace(self):
        # Agents editing an additional working directory pass cwd + a repo-relative
        # path; that used to be joined to the session workspace and fail.
        import shutil
        import tempfile
        repo = tempfile.mkdtemp(prefix="tokensafe_ss_cwd_")
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        os.makedirs(os.path.join(repo, "pkg"))
        with open(os.path.join(repo, "pkg", "mod.py"), "w") as f:
            f.write("def marker_cwd_probe():\n    return 1\n")
        res = handle_tool_call("scoped_search", {"query": "marker_cwd_probe", "cwd": repo, "path": "pkg"})
        self.assertNotIn("isError", res, res)
        self.assertIn("mod.py", res["content"][0]["text"])

    def test_mcp_scoped_search_missing_relative_path_names_the_resolution(self):
        import shutil
        import tempfile
        repo = tempfile.mkdtemp(prefix="tokensafe_ss_missing_")
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        res = handle_tool_call("scoped_search", {"query": "anything", "cwd": repo, "path": "no_such_dir_xyz"})
        self.assertTrue(res.get("isError"))
        text = res["content"][0]["text"]
        self.assertIn("does not exist", text)
        self.assertIn("no_such_dir_xyz", text)

    def test_regex_modes_tmp_project(self):
        import shutil
        import tempfile
        root = tempfile.mkdtemp(prefix="tokensafe_ss_regex_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        with open(os.path.join(root, "app.py"), "w", encoding="utf-8") as f:
            f.write("alpha_one = 1\nbeta_two = 2\nid_42 = 42\n")
        # Auto mode (use_regex omitted): alternation '|' enables regex
        res = ScopedSearch.search("alpha_one|beta_two", project_path=root)
        self.assertEqual(res["total_matches"], 2)
        self.assertIn("auto-regex", res["markdown"])
        # Auto mode: backslash character class enables regex
        res_cls = ScopedSearch.search(r"id_\d+", project_path=root)
        self.assertEqual(res_cls["total_matches"], 1)
        self.assertIn("auto-regex", res_cls["markdown"])
        # Explicit false forces literal: pipe string does not exist in code
        res_lit = ScopedSearch.search("alpha_one|beta_two", project_path=root, use_regex=False)
        self.assertEqual(res_lit["total_matches"], 0)
        self.assertNotIn("auto-regex", res_lit["markdown"])
        # Empty auto-regex result hints at literal escape hatch
        res_empty = ScopedSearch.search("gamma_nope|delta_nope", project_path=root)
        self.assertEqual(res_empty["total_matches"], 0)
        self.assertIn("force a literal search", res_empty["markdown"])
        # Explicit true still works
        res_re = ScopedSearch.search(r"alpha_\w+", project_path=root, use_regex=True)
        self.assertEqual(res_re["total_matches"], 1)
        # Malformed auto-detected regex degrades to literal instead of erroring
        res_bad = ScopedSearch.search("alpha_(|", project_path=root)
        self.assertTrue(res_bad["success"])

    def test_mcp_scoped_search_auto_regex_passthrough(self):
        # MCP layer must pass omitted use_regex as None (auto), not coerced False
        res = handle_tool_call("scoped_search", {"query": "USD_PER_TOKEN|reduction_pct", "scope": "code"})
        self.assertNotIn("isError", res)
        self.assertIn("auto-regex", res["content"][0]["text"])

    def test_per_file_cap_keeps_results_diverse_and_compact(self):
        import shutil
        import tempfile
        root = tempfile.mkdtemp(prefix="tokensafe_ss_cap_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        with open(os.path.join(root, "hot.py"), "w", encoding="utf-8") as f:
            f.write("".join(f"needle_{i} = 'needle'\n" for i in range(30)))
        with open(os.path.join(root, "cold.py"), "w", encoding="utf-8") as f:
            f.write("value = 'needle'\n")
        res = ScopedSearch.search("needle", project_path=root, scope="code", max_results=20, per_file=3)
        self.assertTrue(res["success"])
        self.assertEqual(res["per_file_cap"], 3)
        hot = [m for m in res["matches"] if m["file"] == "hot.py"]
        self.assertEqual(len(hot), 3)
        self.assertGreater(res["overflow_matches"], 0)
        self.assertIn("+", res["markdown"])
        self.assertIn("more in this file", res["markdown"])
        self.assertTrue(any(m["file"] == "cold.py" for m in res["matches"]))

    def test_render_groups_hits_per_file(self):
        import shutil
        import tempfile
        root = tempfile.mkdtemp(prefix="tokensafe_ss_group_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        for name in ("a.py", "b.py"):
            with open(os.path.join(root, name), "w", encoding="utf-8") as f:
                f.write("token = 1\ntoken = 2\n")
        res = ScopedSearch.search("token", project_path=root, scope="code")
        md = res["markdown"]
        self.assertIn("**a.py**", md)
        self.assertIn("**b.py**", md)
        self.assertIn("L1:", md)
        # the path is printed once per file, not on every hit line
        self.assertEqual(md.count("a.py"), 1)

    def test_scoped_search_fts_fast_path_renders_markdown(self):
        import shutil
        import tempfile
        from tokensafe.fts_index import CodeFTSIndex
        root = tempfile.mkdtemp(prefix="tokensafe_fts_md_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        with open(os.path.join(root, "mod.py"), "w", encoding="utf-8") as f:
            f.write("def uniqueFtsTargetSymbol():\n    return 'ok'\n")
        CodeFTSIndex(root).index_files()
        res = ScopedSearch.search("uniqueFtsTargetSymbol", project_path=root, scope="code")
        self.assertTrue(res["success"])
        self.assertGreater(res["total_matches"], 0)
        self.assertIn("uniqueFtsTargetSymbol", res["markdown"])
        self.assertIn("text", res["matches"][0])
        self.assertIn("scanned_files", res)
        self.assertFalse(ScopedSearch.is_match_file("a.py", "a.py", "unknown/scope"))


    def test_filename_query_returns_path_hits_not_line_noise(self):
        import shutil
        import tempfile
        from tokensafe.fts_index import CodeFTSIndex
        root = tempfile.mkdtemp(prefix="tokensafe_ss_path_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        os.makedirs(os.path.join(root, "php", "laravel"), exist_ok=True)
        os.makedirs(os.path.join(root, "scripts"), exist_ok=True)
        with open(os.path.join(root, "php", "laravel", "OumvSandbox.php"), "w", encoding="utf-8") as f:
            f.write("/**\n * In-process dry-run sandbox.\n *\n */\nclass OumvSandbox\n{\n    public function handle()\n    {\n        return 1;\n    }\n}\n")
        with open(os.path.join(root, "scripts", "selftest.sh"), "w", encoding="utf-8") as f:
            f.write("require laravel/OumvSandbox.php\n")
        CodeFTSIndex(root).index_files()

        res = ScopedSearch.search("OumvSandbox.php", project_path=root, scope="all")
        self.assertTrue(res["success"])
        self.assertEqual(res["source"], "fts_trigram")
        self.assertEqual(res["matches"][0]["file"], "php/laravel/OumvSandbox.php")
        self.assertTrue(res["matches"][0].get("path_match"))
        # The content mention in selftest.sh follows the path hit.
        files = [m["file"] for m in res["matches"]]
        self.assertIn("scripts/selftest.sh", files)
        self.assertLess(files.index("php/laravel/OumvSandbox.php"), files.index("scripts/selftest.sh"))
        # No junk docblock/brace lines from the file's own line rows.
        self.assertFalse(any(m.get("text") in ("*", "{", "}") for m in res["matches"]))
        md = res["markdown"]
        self.assertIn("php/laravel/OumvSandbox.php", md)
        self.assertIn("file path match", md)
        self.assertIn("smart_read_file", md)

        # Case-insensitive filename lookup hits the same path.
        res_ci = ScopedSearch.search("OUMVSANDBOX.PHP", project_path=root, scope="all")
        self.assertTrue(res_ci["matches"][0].get("path_match"))
        # Config scope excludes a .php path hit.
        res_cfg = ScopedSearch.search("OumvSandbox.php", project_path=root, scope="config")
        self.assertNotIn("php/laravel/OumvSandbox.php", [m["file"] for m in res_cfg["matches"]])

    def test_filename_query_without_index_uses_disk_path_hits(self):
        import shutil
        import tempfile
        root = tempfile.mkdtemp(prefix="tokensafe_ss_path_disk_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        os.makedirs(os.path.join(root, "pkg"), exist_ok=True)
        with open(os.path.join(root, "pkg", "runner.py"), "w", encoding="utf-8") as f:
            f.write("print('*')\n{ }\n")
        res = ScopedSearch.search("runner.py", project_path=root, scope="all")
        self.assertEqual(res["source"], "disk_scan")
        self.assertTrue(res["matches"])
        self.assertEqual(res["matches"][0]["file"], "pkg/runner.py")
        self.assertTrue(res["matches"][0].get("path_match"))
        self.assertIn("file path match", res["markdown"])

    def test_path_like_query_heuristics(self):
        for q in ("OumvSandbox.php", "php/laravel/OumvSandbox.php", "package.json",
                  "Dockerfile", "README.md", "vite.config.ts"):
            self.assertTrue(ScopedSearch._looks_like_path_query(q), q)
        for q in ("OumvSandbox", "config.get", "process charge", "e.g.", "a|b"):
            self.assertFalse(ScopedSearch._looks_like_path_query(q), q)

    def test_fts_per_file_cap_does_not_starve_other_files(self):
        import shutil
        import tempfile
        from tokensafe.fts_index import CodeFTSIndex
        root = tempfile.mkdtemp(prefix="tokensafe_ss_fts_diverse_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        with open(os.path.join(root, "hot.py"), "w", encoding="utf-8") as f:
            f.write("".join(f"needle_{i} = 'needle'\n" for i in range(30)))
        with open(os.path.join(root, "cold.py"), "w", encoding="utf-8") as f:
            f.write("value = 'needle'\n")
        CodeFTSIndex(root).index_files()
        res = ScopedSearch.search("needle", project_path=root, scope="code", max_results=10, per_file=2)
        self.assertEqual(res["source"], "fts_trigram")
        hot = [m for m in res["matches"] if m["file"] == "hot.py"]
        cold = [m for m in res["matches"] if m["file"] == "cold.py"]
        self.assertEqual(len(hot), 2)
        self.assertEqual(len(cold), 1)

    def test_non_filename_query_falls_back_to_path_hits_when_content_empty(self):
        import shutil
        import tempfile
        from tokensafe.fts_index import CodeFTSIndex
        root = tempfile.mkdtemp(prefix="tokensafe_ss_path_fallback_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        with open(os.path.join(root, "banana.py"), "w", encoding="utf-8") as f:
            f.write("x = 1\n")
        with open(os.path.join(root, "gateway.py"), "w", encoding="utf-8") as f:
            f.write("gateway handler = 1\n")
        CodeFTSIndex(root).index_files()
        # "banana" is not path-shaped; with zero content hits the path match rescues it.
        res = ScopedSearch.search("banana", project_path=root, scope="all")
        self.assertEqual(res["matches"][0]["file"], "banana.py")
        self.assertTrue(res["matches"][0].get("path_match"))
        # "gateway" has content hits and is not path-shaped -> no path hit injected.
        res2 = ScopedSearch.search("gateway", project_path=root, scope="all")
        self.assertEqual(res2["source"], "fts_trigram")
        self.assertFalse(any(m.get("path_match") for m in res2["matches"]))

    def test_fts_content_only_identifier_unchanged(self):
        import shutil
        import tempfile
        from tokensafe.fts_index import CodeFTSIndex
        root = tempfile.mkdtemp(prefix="tokensafe_ss_fts_id_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        with open(os.path.join(root, "mod.py"), "w", encoding="utf-8") as f:
            f.write("def uniqueSymbol():\n    return 'mod.py'\n")
        CodeFTSIndex(root).index_files()
        res = ScopedSearch.search("uniqueSymbol", project_path=root, scope="code")
        self.assertEqual(res["source"], "fts_trigram")
        self.assertEqual(res["matches"][0]["file"], "mod.py")
        self.assertFalse(res["matches"][0].get("path_match"))


if __name__ == "__main__":
    unittest.main()
