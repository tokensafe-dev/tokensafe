"""Monorepo packages are classified by their OWN manifest, not by a guess.

tokensafe-frontend (2026-12-01): `oumv status` reported packages/mcp, observer,
oumv, core and tokensafe-ui as `framework: solid, role: frontend, status:
needs-vite`. None of mcp/observer/oumv/tokensafe-ui declares solid-js; they
depend on the internal `@tokensafe-ui/core`, which the detector treated as a
Solid marker. packages/core declares solid-js but is a publishable library
(exports/types, built with tsup, no index.html or vite config): there is no
page for OUMV to observe.

These tests need the retrofit.py change proposed alongside them (it adds
`_is_library_package`); until it lands they are skipped, not silently passing.
"""
import json
import os
import shutil
import tempfile
import unittest

from tokensafe import retrofit
from tokensafe.retrofit import detect_project_stack

_PATCHED = hasattr(retrofit, "_is_library_package")
_SKIP_REASON = "retrofit.py monorepo-classification patch not applied yet"

_LIB_FIELDS = {
    "main": "./dist/index.cjs",
    "module": "./dist/index.js",
    "types": "./dist/index.d.ts",
    "exports": {".": {"types": "./dist/index.d.ts", "import": "./dist/index.js"}},
}


@unittest.skipUnless(_PATCHED, _SKIP_REASON)
class MonorepoPackageClassificationTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_monorepo_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        # Workspace root: framework devDeps for the shared test runner, as in
        # tokensafe-frontend. Packages must not inherit any of it.
        self.pkg(
            ".",
            name="mono",
            private=True,
            devDependencies={"solid-js": "^1.9.0", "vite": "^6.0.0", "vite-plugin-solid": "^2.11.0"},
        )
        self.write("pnpm-workspace.yaml", "packages:\n  - 'packages/*'\n")
        self.write("src/main.tsx", "export {}\n")
        self.write("vite.config.ts", "export default {}\n")
        self.write("index.html", "<div id=app></div>\n")
        self.pkg("packages/core", name="@x/core", dependencies={"solid-js": "^1.9.0", "zod": "^3"},
                 devDependencies={"tsup": "^8", "typescript": "^5"}, **_LIB_FIELDS)
        self.pkg("packages/mcp", name="@x/mcp", bin={"x-mcp": "./dist/index.js"},
                 dependencies={"@babel/parser": "^7", "@modelcontextprotocol/sdk": "^1",
                               "@tokensafe-ui/core": "workspace:*", "typescript": "^5"}, **_LIB_FIELDS)
        self.pkg("packages/observer", name="@x/observer",
                 dependencies={"@babel/traverse": "^7", "@tokensafe-ui/core": "workspace:*"}, **_LIB_FIELDS)
        self.pkg("packages/vite", name="@x/vite",
                 dependencies={"@tokensafe-ui/core": "workspace:*"},
                 devDependencies={"vite": "^6"}, peerDependencies={"vite": ">=5"}, **_LIB_FIELDS)
        self.pkg("packages/widgets", name="@x/widgets",
                 peerDependencies={"react": ">=18"}, devDependencies={"react": "^18", "vitest": "^2"},
                 **_LIB_FIELDS)
        # A real app inside the monorepo keeps its frontend row.
        self.pkg("apps/web", name="web", private=True,
                 dependencies={"react": "^18", "react-dom": "^18"}, devDependencies={"vite": "^6"})
        self.write("apps/web/index.html", "<div id=root></div>\n")
        self.stack = detect_project_stack(self.ws)
        self.rows = {row["path"]: row for row in self.stack["packages"]}

    def write(self, rel, content):
        path = os.path.join(self.ws, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def pkg(self, rel_dir, **fields):
        return self.write(os.path.join(rel_dir, "package.json"), json.dumps(fields))

    def test_internal_core_dependency_is_not_a_solid_marker(self):
        for path in ("packages/mcp", "packages/observer", "packages/vite"):
            row = self.rows[path]
            self.assertEqual(row["role"], "package", path)
            self.assertEqual(row["framework"], "node", path)
            self.assertFalse(row["oumvSupported"], path)
            self.assertNotEqual(row["status"], "needs-vite", path)

    def test_library_with_a_ui_framework_dep_is_a_library_not_a_frontend(self):
        core = self.rows["packages/core"]
        self.assertEqual(core["role"], "library")
        self.assertEqual(core["framework"], "solid")
        self.assertFalse(core["oumvSupported"])
        self.assertEqual(core["status"], "library")
        self.assertIsNone(core["adapter"])

    def test_peer_dependencies_are_read_from_the_package_itself(self):
        widgets = self.rows["packages/widgets"]
        self.assertEqual(widgets["role"], "library")
        self.assertEqual(widgets["framework"], "react")

    def test_no_package_inherits_the_root_frontend(self):
        frontends = sorted(path for path, row in self.rows.items() if row["role"] == "frontend")
        self.assertEqual(frontends, [".", "apps/web"])
        self.assertEqual(self.rows["apps/web"]["framework"], "react")
        self.assertTrue(self.rows["apps/web"]["oumvSupported"])
        self.assertEqual(self.rows["apps/web"]["status"], "ready")
        # The top-level frontend slot is never taken by a library.
        self.assertEqual(self.stack["frontend"]["root"], ".")

    def test_library_files_get_no_frontend_routing(self):
        self.write("packages/core/src/signal.tsx", "export const s = 1;\n")
        self.write("packages/mcp/src/server.ts", "export const s = 1;\n")
        for rel in ("packages/core/src/signal.tsx", "packages/mcp/src/server.ts"):
            # The repo-root frontend must not claim files of a nested package.
            self.assertIsNone(
                retrofit.is_path_in_supported_oumv_scope(self.ws, os.path.join(self.ws, rel)),
                rel,
            )
        owner = retrofit.is_path_in_supported_oumv_scope(self.ws, os.path.join(self.ws, "src/main.tsx"))
        self.assertIsNotNone(owner)
        self.assertEqual(owner["path"], ".")


@unittest.skipUnless(_PATCHED, _SKIP_REASON)
class StandaloneAppsUnchangedTest(unittest.TestCase):
    """The library rule must not demote ordinary apps."""

    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_app_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)

    def _write_pkg(self, **fields):
        with open(os.path.join(self.ws, "package.json"), "w", encoding="utf-8") as handle:
            json.dump(fields, handle)

    def test_vite_solid_app_stays_ready(self):
        self._write_pkg(dependencies={"solid-js": "^1.9"}, devDependencies={"vite": "^6"})
        stack = detect_project_stack(self.ws)
        self.assertEqual(stack["frontend"]["framework"], "solid")
        self.assertEqual(stack["frontend"]["status"], "ready")

    def test_app_with_main_only_is_not_a_library(self):
        # Electron/Expo apps declare `main`; that alone must not make them libraries.
        self._write_pkg(main="electron/main.js", dependencies={"react": "^18"}, devDependencies={"vite": "^6"})
        stack = detect_project_stack(self.ws)
        self.assertEqual(stack["packages"][0]["role"], "frontend")

    def test_library_fields_with_an_app_entry_stay_a_frontend(self):
        self._write_pkg(types="./dist/index.d.ts", dependencies={"vue": "^3"}, devDependencies={"vite": "^6"})
        with open(os.path.join(self.ws, "vite.config.ts"), "w", encoding="utf-8") as handle:
            handle.write("export default {}\n")
        stack = detect_project_stack(self.ws)
        self.assertEqual(stack["frontend"]["framework"], "vue")
        self.assertEqual(stack["packages"][0]["role"], "frontend")


if __name__ == "__main__":
    unittest.main()
