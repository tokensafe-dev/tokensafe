"""Regression tests for graph_engine parsing, import resolution and rescans.

Covers: atomic rescans vs. concurrent readers, Python `from . import mod` and
`src/` layout resolution, TS/JS path aliases and `.js` -> `.ts` specifiers,
imports climbing above the repo root, stable glob-asset change detection,
decorator-inclusive symbol ranges, and per-file parse failures.
"""

import os
import shutil
import tempfile
import threading
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from tokensafe.graph_engine import CodeGraph
from tokensafe.treesitter_backend import TreeSitterBackend


BACKENDS = ("default", "stdlib")


@contextmanager
def _backend(name):
    if name == "stdlib":
        with patch.object(TreeSitterBackend, "is_available", return_value=False):
            yield
    else:
        yield


class _RepoCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tokensafe_graph_regress_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def write(self, rel, text, mode="w"):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, mode, **({} if "b" in mode else {"encoding": "utf-8"})) as fh:
            fh.write(text)
        return path

    def bump(self, rel, text):
        """Rewrites a file and moves its mtime forward so the scan sees the change."""
        path = self.write(rel, text)
        st = os.stat(path)
        os.utime(path, (st.st_atime + 5, st.st_mtime + 5))

    def graph(self):
        g = CodeGraph(self.root, use_disk_cache=False)
        g.scan()
        return g

    def deps(self, g, rel):
        return {t[5:] for t in g.edges.get(f"file:{rel}", set()) if t.startswith("file:")}


class AtomicRescanTest(_RepoCase):
    def setUp(self):
        super().setUp()
        self.write("b.py", "def helper():\n    return 1\n")
        self.write("a.py", "from b import helper\n\ndef run():\n    return helper()\n")

    def test_readers_see_the_old_graph_while_a_rescan_is_in_progress(self):
        g = self.graph()
        self.assertIn("b.py", self.deps(g, "a.py"))
        self.bump("a.py", "from b import helper\n\ndef run():\n    return helper() + 1\n")

        started, release = threading.Event(), threading.Event()
        original = CodeGraph._extract_api_routes_and_calls

        # Pause the rescan after a.py was purged and re-parsed, before its
        # imports are resolved again: the window readers used to see empty deps in.
        def slow_extract(graph_self, content, rel_path):
            started.set()
            release.wait(10)
            return original(graph_self, content, rel_path)

        with patch.object(CodeGraph, "_extract_api_routes_and_calls", slow_extract):
            worker = threading.Thread(target=g.scan)
            worker.start()
            try:
                self.assertTrue(started.wait(10))
                # Mid-rescan: dependencies and symbols of the old version are intact.
                self.assertIn("b.py", self.deps(g, "a.py"))
                self.assertIn("a.py::run", g.symbols)
                self.assertIn("b.py::helper", g.symbols)
            finally:
                release.set()
                worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertIn("b.py", self.deps(g, "a.py"))
        self.assertIn("a.py::run", g.symbols)

    def test_iteration_started_before_a_rescan_never_sees_the_dict_change_size(self):
        g = self.graph()
        edges_iter = iter(g.edges.items())
        symbols_iter = iter(g.symbols.items())
        next(edges_iter)
        next(symbols_iter)
        for i in range(5):
            self.write(f"new_{i}.py", f"import b\n\ndef fn_{i}():\n    return b.helper()\n")
        self.assertEqual(g.scan(), 5)
        # The old containers were not mutated: finishing the iteration is safe.
        list(edges_iter)
        list(symbols_iter)
        self.assertIn("new_3.py::fn_3", g.symbols)
        self.assertIn("b.py", self.deps(g, "new_3.py"))

    def test_concurrent_scans_and_readers_do_not_raise(self):
        g = self.graph()
        errors = []
        stop = threading.Event()

        def reader():
            try:
                while not stop.is_set():
                    for _k, targets in g.edges.items():
                        len(targets)
                    for _k, sym in g.symbols.items():
                        sym.name
            except Exception as exc:  # pragma: no cover - the regression itself
                errors.append(exc)

        readers = [threading.Thread(target=reader) for _ in range(3)]
        for t in readers:
            t.start()
        try:
            for i in range(15):
                self.write(f"churn_{i}.py", f"import b\n\ndef c_{i}():\n    return {i}\n")
                g.scan()
        finally:
            stop.set()
            for t in readers:
                t.join(10)
        self.assertEqual(errors, [])


class PythonImportResolutionTest(_RepoCase):
    def setUp(self):
        super().setUp()
        self.write("pkg/__init__.py", "VERSION = 1\n")
        self.write("pkg/utils.py", "def util():\n    return 1\n")
        self.write("pkg/helpers/__init__.py", "def h():\n    return 2\n")
        self.write("pkg/sub/__init__.py", "")
        self.write("pkg/sub/mod.py", "def m():\n    return 3\n")
        self.write(
            "pkg/main.py",
            "from . import utils, VERSION\nfrom . import helpers as hp\nfrom .sub import mod\n\n"
            "def main():\n    return utils.util()\n",
        )
        self.write("src/mypkg/__init__.py", "")
        self.write("src/mypkg/x.py", "def x():\n    return 1\n")
        self.write("src/mypkg/y.py", "def y():\n    return 1\n")
        self.write("app.py", "import mypkg.x\nfrom mypkg import y\n\ndef run():\n    return mypkg.x.x()\n")
        self.write("top.py", "from .. import utils\n\ndef t():\n    return 1\n")
        self.write("utils.py", "def root_util():\n    return 1\n")

    def test_from_package_import_submodule_links_the_submodule(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), _backend(backend):
                deps = self.deps(self.graph(), "pkg/main.py")
                self.assertIn("pkg/utils.py", deps)
                self.assertIn("pkg/helpers/__init__.py", deps)
                self.assertIn("pkg/sub/mod.py", deps)
                self.assertIn("pkg/__init__.py", deps)  # `from . import VERSION`

    def test_src_layout_absolute_imports_resolve(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), _backend(backend):
                deps = self.deps(self.graph(), "app.py")
                self.assertIn("src/mypkg/x.py", deps)
                self.assertIn("src/mypkg/y.py", deps)

    def test_relative_import_beyond_the_root_resolves_to_nothing(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), _backend(backend):
                self.assertEqual(self.deps(self.graph(), "top.py"), set())


class TsImportResolutionTest(_RepoCase):
    def _deps_all_backends(self, rel):
        out = {}
        for backend in BACKENDS:
            with _backend(backend):
                out[backend] = self.deps(self.graph(), rel)
        return out

    def test_tsconfig_paths_with_comments_and_trailing_commas(self):
        self.write(
            "tsconfig.json",
            '{\n  // compiler options\n  "compilerOptions": {\n    "baseUrl": ".",\n'
            '    /* aliases */\n    "paths": {\n      "@app/*": ["src/app/*"],\n'
            '      "~lib": ["src/lib/index.ts"],\n    },\n  },\n}\n',
        )
        self.write("src/app/x.ts", "export const x = 1;\n")
        self.write("src/lib/index.ts", "export const lib = 1;\n")
        self.write("src/util.ts", "export const u = 1;\n")
        self.write(
            "src/main.ts",
            'import { x } from "@app/x";\nimport { lib } from "~lib";\nimport { u } from "src/util";\n'
            "export function main() { return x + lib + u; }\n",
        )
        for backend, deps in self._deps_all_backends("src/main.ts").items():
            with self.subTest(backend=backend):
                self.assertEqual(deps, {"src/app/x.ts", "src/lib/index.ts", "src/util.ts"})

    def test_nearest_config_extends_and_references(self):
        # Solution-style root config whose aliases live in a referenced file.
        self.write("tsconfig.json", '{"files": [], "references": [{"path": "./tsconfig.app.json"}]}')
        self.write("tsconfig.app.json", '{"extends": "./tsconfig.base", "include": ["src"]}')
        self.write("tsconfig.base.json", '{"compilerOptions": {"paths": {"#shared/*": ["./shared/*"]}}}')
        self.write("shared/fmt.ts", "export const fmt = 1;\n")
        self.write("src/a.ts", 'import { fmt } from "#shared/fmt";\nexport const a = fmt;\n')
        # A nested package with its own config: paths relative to that config.
        self.write("packages/web/tsconfig.json", '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}')
        self.write("packages/web/src/b.ts", "export const b = 1;\n")
        self.write("packages/web/src/a.ts", 'import { b } from "@/b";\nexport const a = b;\n')
        for backend in BACKENDS:
            with self.subTest(backend=backend), _backend(backend):
                g = self.graph()
                self.assertEqual(self.deps(g, "src/a.ts"), {"shared/fmt.ts"})
                self.assertEqual(self.deps(g, "packages/web/src/a.ts"), {"packages/web/src/b.ts"})

    def test_at_alias_falls_back_to_src_only_without_a_config(self):
        self.write("src/components/Button.tsx", "export const Button = () => null;\n")
        self.write("src/App.tsx", 'import { Button } from "@/components/Button";\nexport const App = Button;\n')
        for backend, deps in self._deps_all_backends("src/App.tsx").items():
            with self.subTest(backend=backend):
                self.assertEqual(deps, {"src/components/Button.tsx"})
        # A config without aliases disables the guess.
        self.write("tsconfig.json", '{"compilerOptions": {"strict": true}}')
        for backend, deps in self._deps_all_backends("src/App.tsx").items():
            with self.subTest(backend=backend, config=True):
                self.assertEqual(deps, set())

    def test_esm_js_specifiers_link_to_ts_sources(self):
        self.write("src/foo.ts", "export const foo = 1;\n")
        self.write("src/m.mts", "export const m = 1;\n")
        self.write("src/c.cts", "export const c = 1;\n")
        self.write(
            "src/main.ts",
            'import { foo } from "./foo.js";\nimport { m } from "./m.mjs";\nimport { c } from "./c.cjs";\n'
            "export const all = foo + m + c;\n",
        )
        for backend, deps in self._deps_all_backends("src/main.ts").items():
            with self.subTest(backend=backend):
                self.assertEqual(deps, {"src/foo.ts", "src/m.mts", "src/c.cts"})

    def test_relative_import_above_the_root_resolves_to_nothing(self):
        self.write("x.ts", "export const x = 1;\n")
        self.write("a.ts", 'import { x } from "../../x";\nexport const a = x;\n')
        self.write("sub/b.ts", 'import { x } from "../../x";\nexport const b = x;\n')
        self.write("sub/c.ts", 'import { x } from "../x";\nexport const c = x;\n')
        for backend in BACKENDS:
            with self.subTest(backend=backend), _backend(backend):
                g = self.graph()
                self.assertEqual(self.deps(g, "a.ts"), set())
                self.assertEqual(self.deps(g, "sub/b.ts"), set())
                self.assertEqual(self.deps(g, "sub/c.ts"), {"x.ts"})
                self.assertIsNone(g._resolve_relative_module("a.ts", "../../x"))


class GlobAssetStabilityTest(_RepoCase):
    def setUp(self):
        super().setUp()
        self.write("src/locales/en.json", '{"hi": "Hello"}\n')
        self.write("src/locales/de.json", '{"hi": "Hallo"}\n')
        self.write(
            "src/i18n.ts",
            "const msgs = import.meta.glob('./locales/*.json');\nexport function load() { return msgs; }\n",
        )

    def test_unchanged_assets_do_not_trigger_a_rebuild(self):
        g = self.graph()
        self.assertEqual(self.deps(g, "src/i18n.ts"), {"src/locales/en.json", "src/locales/de.json"})
        edges_before = g.edges
        with patch.object(CodeGraph, "_save_disk_cache") as save, \
                patch.object(CodeGraph, "_resolve_local_imports") as resolve:
            for _ in range(3):
                self.assertEqual(g.scan(), 0)
        save.assert_not_called()
        resolve.assert_not_called()
        self.assertIs(g.edges, edges_before)
        self.assertIn("src/locales/en.json", g.file_stats)

    def test_assets_follow_real_changes(self):
        g = self.graph()
        # A changed asset is picked up once, then the graph is stable again.
        self.bump("src/locales/en.json", '{"hi": "Hello!", "bye": "Bye"}\n')
        g.scan()
        self.assertIn("src/locales/en.json", self.deps(g, "src/i18n.ts"))
        with patch.object(CodeGraph, "_resolve_local_imports") as resolve:
            self.assertEqual(g.scan(), 0)
        resolve.assert_not_called()
        # Dropping the glob drops the registered assets.
        self.bump("src/i18n.ts", "export function load() { return {}; }\n")
        g.scan()
        self.assertEqual(self.deps(g, "src/i18n.ts"), set())
        self.assertNotIn("src/locales/en.json", g.file_stats)
        self.assertNotIn("src/locales/en.json", g.file_symbols)
        # A deleted asset is dropped too.
        self.bump("src/i18n.ts", "const m = import.meta.glob('./locales/*.json');\nexport const x = m;\n")
        g.scan()
        self.assertIn("src/locales/de.json", g.file_stats)
        os.remove(os.path.join(self.root, "src/locales/de.json"))
        g.scan()
        self.assertNotIn("src/locales/de.json", g.file_stats)
        self.assertEqual(self.deps(g, "src/i18n.ts"), {"src/locales/en.json"})


PY_DECORATED = '''from fastapi import FastAPI

app = FastAPI()


@app.get(
    "/items",
)
@cache  # memoise
def list_items():
    return []


class Svc:
    @staticmethod
    def make():
        return 1

    def plain(self):
        return 2
'''

TS_DECORATED = '''import { Component, Input, Get } from "@angular/core";

@Component({
  selector: "app-foo",
})
export class Foo {
  @Input() name: string;
  bar() { return 1; }

  @Get()
  find() { return 2; }
}
'''


class DecoratorRangeTest(_RepoCase):
    def _sym(self, g, key):
        self.assertIn(key, g.symbols)
        return g.symbols[key]

    def test_python_symbol_range_starts_at_its_first_decorator(self):
        self.write("api.py", PY_DECORATED)
        for backend in BACKENDS:
            with self.subTest(backend=backend), _backend(backend):
                g = self.graph()
                fn = self._sym(g, "api.py::list_items")
                self.assertEqual((fn.line_start, fn.line_end), (6, 11))
                self.assertTrue(fn.signature.startswith("def list_items"))
                self.assertEqual(self._sym(g, "api.py::Svc::make").line_start, 15)
                self.assertEqual(self._sym(g, "api.py::Svc::plain").line_start, 19)
                self.assertEqual(self._sym(g, "api.py::Svc").line_start, 14)

    def test_ts_symbol_range_includes_decorators_but_not_decorated_properties(self):
        self.write("foo.ts", TS_DECORATED)
        for backend in BACKENDS:
            with self.subTest(backend=backend), _backend(backend):
                g = self.graph()
                self.assertEqual(self._sym(g, "foo.ts::Foo").line_start, 3)
                self.assertEqual(self._sym(g, "foo.ts::Foo::bar").line_start, 8)
                self.assertEqual(self._sym(g, "foo.ts::Foo::find").line_start, 10)

    def test_symbol_replacement_does_not_duplicate_decorators(self):
        from tokensafe.oumv_gateway import OUMVGateway

        self.write("api.py", PY_DECORATED)
        start, end = OUMVGateway._resolve_symbol_range(self.root, "api.py", "list_items")
        self.assertEqual((start, end), (6, 11))
        replacement = '@app.get("/items")\ndef list_items():\n    return [1]\n'
        out = OUMVGateway._splice_range(PY_DECORATED, start, end, replacement)
        self.assertEqual(out.count("@app.get"), 1)
        self.assertNotIn("@cache", out)
        self.assertIn("class Svc:", out)
        compile(out, "api.py", "exec")


class ParseFailureIsolationTest(_RepoCase):
    def setUp(self):
        super().setUp()
        self.write("good.py", "def ok():\n    return 1\n")
        self.write("bad.py", b"x = 1\x00\ndef broken():\n    return 2\n", mode="wb")
        self.write("web.ts", "export function hello() { return 1; }\n")

    def test_nul_byte_file_does_not_abort_the_scan(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), _backend(backend):
                g = self.graph()
                self.assertIn("good.py::ok", g.symbols)
                self.assertIn("web.ts::hello", g.symbols)
                self.assertIn("bad.py", g.file_stats)

    def test_value_error_from_ast_parse_is_contained(self):
        import tokensafe.graph_engine as ge

        real_parse = ge.ast.parse

        def parse(code, *args, **kwargs):
            if "\x00" in code:
                raise ValueError("source code string cannot contain null bytes")
            return real_parse(code, *args, **kwargs)

        with _backend("stdlib"), patch.object(ge.ast, "parse", side_effect=parse):
            g = self.graph()
        self.assertIn("good.py::ok", g.symbols)
        self.assertEqual(g.file_symbols.get("bad.py"), [])

    def test_any_parser_exception_is_isolated_to_its_file(self):
        original = CodeGraph._extract_api_routes_and_calls

        def boom(graph_self, content, rel_path):
            if rel_path == "good.py":
                raise RuntimeError("parser bug")
            return original(graph_self, content, rel_path)

        with patch.object(CodeGraph, "_extract_api_routes_and_calls", boom):
            g = self.graph()
        self.assertIn("web.ts::hello", g.symbols)
        self.assertEqual(g.file_symbols.get("good.py"), [])
        self.assertNotIn("good.py::ok", g.symbols)
        self.assertIn("good.py", g.file_stats)  # not retried on every scan


class TestBriefExportedWithDecorators(unittest.TestCase):
    def test_decorated_export_is_still_exported(self):
        from types import SimpleNamespace
        from tokensafe.oumv_brief import _declaration_line
        lines = [
            "@Component({",
            "  selector: 'app-x',",
            "})",
            "export class Foo {",
            "}",
        ]
        sym = SimpleNamespace(name="Foo", line_start=1, line_end=5)
        self.assertEqual(_declaration_line(lines, sym), "export class Foo {")
        plain = SimpleNamespace(name="Bar", line_start=1, line_end=1)
        self.assertEqual(_declaration_line(["export function Bar() {}"], plain), "export function Bar() {}")


if __name__ == "__main__":
    unittest.main()
