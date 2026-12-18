"""Regression tests for the multi-root path resolver (MCP tools)."""
import os
import shutil
import tempfile
import unittest

from tokensafe.workspace_roots import (
    rebase_edits,
    reset_roots,
    resolve_input_path,
)


class TestWorkspaceRoots(unittest.TestCase):
    def setUp(self):
        self.r1 = tempfile.mkdtemp(prefix="ts_root_a_")
        self.r2 = tempfile.mkdtemp(prefix="ts_root_b_")
        self.addCleanup(shutil.rmtree, self.r1, ignore_errors=True)
        self.addCleanup(shutil.rmtree, self.r2, ignore_errors=True)
        for root in (self.r1, self.r2):
            os.makedirs(os.path.join(root, "src"), exist_ok=True)
        with open(os.path.join(self.r1, "unique.ts"), "w", encoding="utf-8") as f:
            f.write("export const a = 1;\n")
        for root in (self.r1, self.r2):
            with open(os.path.join(root, "src", "app.ts"), "w", encoding="utf-8") as f:
                f.write("export const a = 1;\n")
        reset_roots([self.r1, self.r2])
        self.addCleanup(reset_roots, [])
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.r1, "metrics.db")

    def test_unique_relative_path_resolves_from_a_registered_root(self):
        resolved, meta, err = resolve_input_path("unique.ts")
        self.assertIsNone(err)
        self.assertEqual(resolved, os.path.join(os.path.realpath(self.r1), "unique.ts"))
        self.assertEqual(meta["resolvedAgainst"], os.path.realpath(self.r1))

    def test_ambiguous_relative_path_is_an_error(self):
        resolved, _meta, err = resolve_input_path("src/app.ts")
        self.assertIsNone(resolved)
        self.assertIn("ambiguous", err or "")

    def test_write_outside_known_roots_is_refused(self):
        outside = os.path.join(tempfile.gettempdir(), "tokensafe_outside_probe.txt")
        resolved, _meta, err = resolve_input_path(outside, mode="write")
        self.assertIsNone(resolved)
        self.assertIn("outside every known workspace root", err or "")

    def test_absolute_path_inside_a_root_is_accepted(self):
        target = os.path.join(self.r1, "src", "app.ts")
        resolved, meta, err = resolve_input_path(target, mode="write")
        self.assertIsNone(err)
        self.assertEqual(resolved, os.path.abspath(target))
        self.assertEqual(meta["root"], os.path.realpath(self.r1))

    def test_rebase_edits_turns_absolute_into_repo_relative(self):
        target = os.path.join(self.r1, "src", "app.ts")
        edits, base, err = rebase_edits([{"path": target, "hunks": []}])
        self.assertIsNone(err)
        self.assertEqual(base, os.path.realpath(self.r1))
        self.assertEqual(edits[0]["path"], "src/app.ts")

    def test_rebase_edits_refuses_paths_spanning_two_roots(self):
        edits, base, err = rebase_edits([
            {"path": os.path.join(self.r1, "src", "app.ts"), "hunks": []},
            {"path": os.path.join(self.r2, "src", "app.ts"), "hunks": []},
        ])
        self.assertIsNone(base)
        self.assertIn("span no single known root", err or "")

    def test_antigravity_app_dir_is_never_a_workspace_root(self):
        from tokensafe.paths import is_plugin_or_system_dir
        for path in (
            "/Users/me/.gemini/antigravity",
            "/Users/me/.antigravity",
            "C:/Users/me/AppData/Roaming/Antigravity",
            "/Users/me/Library/Application Support/Antigravity",
        ):
            self.assertTrue(is_plugin_or_system_dir(path), path)
        # A real directory under the host's state tree is still rejected by _clean.
        from tokensafe.workspace_roots import _clean
        fake_app = os.path.join(self.r1, ".gemini", "antigravity")
        os.makedirs(fake_app, exist_ok=True)
        self.assertIsNone(_clean(fake_app))

    def test_not_found_relative_path_explains_the_resolution_bases(self):
        resolved, _meta, err = resolve_input_path("missing_file.py", base=self.r1)
        self.assertIsNone(resolved)
        self.assertIn("is a relative path", err or "")
        self.assertIn("known roots", err or "")

    def test_apply_edits_accepts_an_absolute_path_inside_a_root(self):
        from tokensafe import mcp_server
        target = os.path.join(self.r1, "src", "app.ts")
        res = mcp_server.handle_tool_call("apply_edits", {
            "edits": [{
                "path": target,
                "hunks": [{"target": "export const a = 1;", "replacement": ["export const a = 2;"]}],
            }],
        })
        self.assertFalse(res.get("isError"))
        with open(target, "r", encoding="utf-8") as f:
            self.assertIn("export const a = 2;", f.read())


    def test_missing_path_suggests_the_nearest_existing_sibling(self):
        resolved, _m, err = resolve_input_path("uniq.ts")
        self.assertIsNone(resolved)
        self.assertIn("did you mean", err or "")
        self.assertIn("unique.ts", err or "")

    def test_missing_path_suggests_a_corrected_directory_component(self):
        resolved, _m, err = resolve_input_path("scr/app.ts")
        self.assertIsNone(resolved)
        self.assertIn("did you mean", err or "")
        self.assertIn("app.ts", err or "")

    def test_sticky_last_root_resolves_a_followup_relative_path(self):
        from tokensafe.workspace_roots import last_root, note_last_root

        # A call resolved against an explicit base that is not a registered root
        # (a session root passed as 'root'), then a bare relative path follows.
        extra = tempfile.mkdtemp(prefix="ts_sticky_root_")
        self.addCleanup(shutil.rmtree, extra, ignore_errors=True)
        os.makedirs(os.path.join(extra, "pkg"), exist_ok=True)
        with open(os.path.join(extra, "pkg", "mod.py"), "w", encoding="utf-8") as f:
            f.write("x = 1\n")
        self.addCleanup(reset_roots, [])
        reset_roots([])
        first, _m, err = resolve_input_path("pkg/mod.py", base=extra)
        self.assertIsNone(err)
        self.assertTrue(first.endswith(os.path.join("pkg", "mod.py")))
        self.assertEqual(last_root(), os.path.realpath(extra))
        second, _m2, err2 = resolve_input_path("pkg/mod.py")
        self.assertIsNone(err2)
        self.assertEqual(os.path.realpath(second), os.path.realpath(first))
        # A reset (tests, host re-sends workspacePaths) clears the sticky root.
        reset_roots([])
        self.assertIsNone(last_root())


if __name__ == "__main__":
    unittest.main()
