"""Architecture invariants: modular facade sizes, clean package imports, and C901 <= 10."""

try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import ast
import importlib
import pathlib
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _mccabe_complexity(node: ast.AST) -> int:
    """Compute McCabe cyclomatic complexity for a Python AST function node."""
    complexity = 1
    for child in ast.walk(node):
        if isinstance(
            child,
            (ast.If, ast.While, ast.For, ast.AsyncFor, ast.ExceptHandler, ast.With, ast.AsyncWith, ast.IfExp),
        ):
            complexity += 1
        elif isinstance(child, ast.BoolOp):
            complexity += len(child.values) - 1
        elif isinstance(child, ast.comprehension):
            complexity += 1 + len(child.ifs)
    return complexity


class ModuleComplexityTest(unittest.TestCase):
    FACADES = {
        "tokensafe.cli": ("tokensafe/cli.py", ("main",)),
        "tokensafe.graph_engine": ("tokensafe/graph_engine.py", ("GraphEngine",)),
        "tokensafe.proxy": ("tokensafe/proxy.py", ("TokenSafeProxyHandler", "run_proxy", "main")),
        "tokensafe.installer": ("tokensafe/installer.py", ("AgentInstaller", "AGENTS_REGISTRY", "main")),
        "tokensafe.mcp_server": (
            "tokensafe/mcp_server.py",
            ("TOOLS", "FULL_TOOLS", "handle_tool_call", "run_mcp_server", "main"),
        ),
    }

    SUBPACKAGES = (
        "tokensafe.commands",
        "tokensafe.graph",
        "tokensafe.proxy_pkg",
        "tokensafe.install",
        "tokensafe.mcp",
    )

    SHARED_HELPERS = (
        "tokensafe/proxy_pkg/_shared.py",
        "tokensafe/install/_shared.py",
        "tokensafe/mcp/_shared.py",
    )

    SHARED_FN_NAMES = {"fget", "fset", "gset", "get_installer", "get_dispatch_fn"}

    def test_all_subpackages_and_facades_import_cleanly_with_exports(self):
        for pkg in self.SUBPACKAGES:
            mod = importlib.import_module(pkg)
            self.assertIsNotNone(mod)
        for mod_name, (rel_path, exports) in self.FACADES.items():
            mod = importlib.import_module(mod_name)
            for sym in exports:
                self.assertTrue(hasattr(mod, sym), f"{mod_name} missing expected export {sym}")
            loc = len((REPO_ROOT / rel_path).read_text(encoding="utf-8").splitlines())
            self.assertLess(loc, 350, f"Facade {rel_path} grew to {loc} LOC (>= 350)")

    def test_facades_and_shared_helpers_stay_within_mccabe_10(self):
        for _mod_name, (rel_path, _exports) in self.FACADES.items():
            path = REPO_ROOT / rel_path
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    score = _mccabe_complexity(node)
                    self.assertLessEqual(
                        score, 10, f"{rel_path}:{node.name} McCabe={score} exceeds 10"
                    )

        for rel_path in self.SHARED_HELPERS:
            path = REPO_ROOT / rel_path
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in self.SHARED_FN_NAMES:
                    score = _mccabe_complexity(node)
                    self.assertLessEqual(
                        score, 10, f"{rel_path}:{node.name} McCabe={score} exceeds 10"
                    )


if __name__ == "__main__":
    unittest.main()
