"""Wave A of the 2026-12-11 MCP audit: the body a symbol read was asked for.

`smart_read_file(path, symbol)` stamped "Full body" on answers whose
declaration was missing or cut for 55 % of the symbols in the 40 largest engine
modules. Two causes, both pinned here:

1. `_focus_source_block` matched the RAW source's first/last line against text
   that `ast.unparse` had re-rendered (quotes, comments, wraps), returned None,
   and the head/tail fold then removed the requested function.
2. `Class.method` was not resolved as a declaration: the graph keys methods as
   `path::Class::method` while callers write `Class.method`, so the read fell
   through to a text probe that answered with another function's body.
"""

import ast
import os
import textwrap
import unittest

import tokensafe.mcp_server as mcp

ENGINE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(mcp.__file__))), "tokensafe"
)


def _normalize(text):
    return " ".join(text.replace('"', "'").split())


def _statement_probes(node):
    """Source lines of a declaration's own statements, from `ast.unparse`."""
    statements = list(getattr(node, "body", []))
    if statements and isinstance(statements[0], ast.Expr) and \
            isinstance(getattr(statements[0], "value", None), ast.Constant) and \
            isinstance(statements[0].value.value, str):
        statements = statements[1:]
    lines = []
    for statement in statements:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        lines.extend(ast.unparse(statement).splitlines())
    return [line.strip() for line in lines if line.strip()]


class _Module:
    """One engine module: its AST declarations plus the source text."""

    def __init__(self, name):
        self.path = os.path.join(ENGINE_DIR, name)
        with open(self.path, encoding="utf-8") as handle:
            self.source = handle.read()
        self.tree = ast.parse(self.source)
        self.decls = {}
        self._collect(self.tree, "")

    def _collect(self, node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                name = f"{prefix}.{child.name}" if prefix else child.name
                self.decls[name] = child
                self._collect(child, name)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}.{child.name}" if prefix else child.name
                self.decls[name] = child
                # one level of nesting only: methods live under their class


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.modules = {name: _Module(name) for name in
                       ("mcp/_shared.py", "mcp/protocol.py", "mcp/read_tools.py", "graph/slicer.py", "skeletonizer.py", "metrics.py")}

    def render(self, module, symbol):
        graph, rel_path = mcp._graph_for_read(module.path)
        skeleton = graph.graph_guided_skeletonize(
            module.path, target_symbol=symbol, include_deps=False,
            dep_mode="signature", collapse_imports=True,
        )
        return f"// header\n{skeleton}", graph, rel_path


class FocusTest(_Base):
    def test_a_declaration_is_located_in_rendered_text(self):
        """The old matcher returned None for these; the fold then dropped them."""
        cases = [
            ("mcp/_shared.py", "_delivered_key"),
            ("mcp/_shared.py", "_mcp_session_id"),
            ("mcp/protocol.py", "main"),
            ("graph/slicer.py", "graph_guided_skeletonize"),
        ]
        for module_name, symbol in cases:
            module = self.modules[module_name]
            rendered, _graph, _rel = self.render(module, symbol)
            focus = mcp._focus_source_block(rendered, {"path": module.path, "symbol": symbol})
            self.assertIsNotNone(focus, f"{module_name}::{symbol} was not located")
            body = rendered[focus[0]:focus[1]]
            self.assertIn(f"def {symbol}(", body, f"{module_name}::{symbol} lost its signature")

    def test_a_dotted_method_resolves_to_its_own_class(self):
        for module_name, symbol in (
            ("mcp/_shared.py", "_SafeTrackerProxy.__init__"),
            ("mcp/protocol.py", "_RWLock.__init__"),
        ):
            module = self.modules[module_name]
            declaration = mcp._symbol_declaration(
                mcp._graph_for_read(module.path)[0],
                mcp._graph_for_read(module.path)[1],
                symbol,
            )
            self.assertIsNotNone(declaration, symbol)
            rendered, _graph, _rel = self.render(module, symbol)
            owner = symbol.split(".", 1)[0]
            focus = mcp._find_rendered_declaration(rendered, "__init__", owner)
            self.assertIsNotNone(focus, symbol)
            owner_at = rendered.find(f"class {owner}")
            self.assertGreater(focus[0], owner_at, f"{symbol} anchored outside {owner}")

    def test_an_unknown_symbol_is_not_anchored(self):
        module = self.modules["graph/slicer.py"]
        self.assertIsNone(
            mcp._symbol_declaration(mcp._graph_for_read(module.path)[0],
                                    mcp._graph_for_read(module.path)[1],
                                    "no_such_symbol_anywhere")
        )


class FoldBudgetTest(_Base):
    def test_a_fold_keeps_the_requested_declaration(self):
        module = self.modules["mcp/_shared.py"]
        for symbol in ("_delivered_key", "_mcp_session_id", "_drop_slice_prelude"):
            rendered, _graph, _rel = self.render(module, symbol)
            if mcp._wire_bytes(rendered) <= mcp._RESPONSE_BUDGET_BYTES:
                rendered = rendered + "\n\n" + ("def _unrelated_pad():\n    return 0\n" * 350)
            self.assertGreater(mcp._wire_bytes(rendered), mcp._RESPONSE_BUDGET_BYTES)
            folded = mcp._fold_text_for_guard(
                rendered, mcp._RESPONSE_BUDGET_BYTES, "smart_read_file",
                {"path": module.path, "symbol": symbol},
            )
            self.assertIn(f"def {symbol}(", folded, f"{symbol} was folded away")
            self.assertLessEqual(mcp._wire_bytes(folded), mcp._RESPONSE_BUDGET_BYTES)

    def test_a_declaration_too_large_for_one_response_names_its_range(self):
        """A function larger than the response budget cannot fit; the answer must say so."""
        module = self.modules["mcp/read_tools.py"]
        # The smart_read_file handler is a thin wrapper around the core body,
        # which is the declaration too large for a single response.
        symbol = "_handle_smart_read_file_core"
        rendered, _graph, _rel = self.render(module, symbol)
        folded = mcp._fold_text_for_guard(
            rendered, mcp._RESPONSE_BUDGET_BYTES, "smart_read_file",
            {"path": module.path, "symbol": symbol},
        )
        self.assertIn(f"requested {symbol} spans lines", folded)
        self.assertIn("start_line/end_line", folded)
        self.assertLessEqual(mcp._wire_bytes(folded), mcp._RESPONSE_BUDGET_BYTES)
    def test_an_unanchorable_fold_returns_the_declaration_verbatim(self):
        module = self.modules["skeletonizer.py"]
        # A rendered text that cannot be anchored at all (no declaration in it).
        text = "// header\n" + ("    unrelated prelude line\n" * 600) + "[fold marker]\n"
        folded = mcp._fold_text_for_guard(
            text, mcp._RESPONSE_BUDGET_BYTES, "smart_read_file",
            {"path": module.path, "symbol": "_skeletonize_python"},
        )
        self.assertIn("def _skeletonize_python(", folded)
        self.assertIn("returned verbatim", folded)
        self.assertLessEqual(mcp._wire_bytes(folded), mcp._RESPONSE_BUDGET_BYTES)

    def test_the_header_stops_claiming_a_body_that_is_not_there(self):
        module = self.modules["graph/slicer.py"]
        broken = "def something_else():\n    ...\n"
        note = mcp._declaration_missing_note(module.path, "graph_guided_skeletonize", broken)
        self.assertIn("declaration folded", note)
        self.assertIn("lines", note)
        rendered, _graph, _rel = self.render(module, "graph_guided_skeletonize")
        self.assertEqual(mcp._declaration_missing_note(
            module.path, "graph_guided_skeletonize", rendered), "")


class FidelitySweepTest(_Base):
    """A miniature of the stand measurement, so this cannot regress silently."""

    def test_every_top_level_declaration_of_one_module_comes_back_intact(self):
        module = self.modules["skeletonizer.py"]
        checked = 0
        for name, node in module.decls.items():
            probes = _statement_probes(node)
            if not probes:
                continue
            rendered, _graph, _rel = self.render(module, name)
            focus = mcp._focus_source_block(rendered, {"path": module.path, "symbol": name})
            self.assertIsNotNone(focus, name)
            raw_slice = rendered[focus[0]:focus[1]]
            try:
                canon_slice = ast.unparse(ast.parse(textwrap.dedent(raw_slice)))
            except SyntaxError:
                canon_slice = raw_slice
            body = _normalize(canon_slice)
            for probe in probes[:3]:
                self.assertIn(_normalize(probe), body, f"{name} lost: {probe[:60]}")
            checked += 1
        self.assertGreaterEqual(checked, 5)


if __name__ == "__main__":
    unittest.main()
