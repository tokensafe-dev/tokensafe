"""The stdlib fallback must carry the product when tree-sitter is absent.

tree-sitter ships in requirements.txt, so CI normally never exercises the
fallback path. These tests force it off and assert the skeleton/graph engines
still produce honest output instead of crashing or silently returning nothing.
"""

import ast
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.graph_engine import CodeGraph
from tokensafe.skeletonizer import Skeletonizer
from tokensafe.treesitter_backend import TreeSitterBackend


def _module() -> str:
    lines = []
    for index in range(30):
        lines.append(f"def handler_{index}(value):")
        lines.append(f"    return value + {index}")
    lines.extend(["# padding"] * 320)
    return "\n".join(lines) + "\n"


class TreeSitterFallbackTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tokensafe_fallback_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = os.path.join(self.dir, "module.py")
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(_module())

    def test_the_skeleton_still_parses_without_tree_sitter(self):
        with patch.object(TreeSitterBackend, "is_available", return_value=False):
            skeleton_path, original, skeleton = Skeletonizer.get_skeleton_file(self.path)
        self.assertIsNotNone(skeleton_path)
        with open(skeleton_path, encoding="utf-8") as handle:
            text = handle.read()
        ast.parse(text)
        self.assertLessEqual(skeleton, original)
        self.assertIn("handler_0", text)

    def test_the_graph_still_indexes_signatures_without_tree_sitter(self):
        with patch.object(TreeSitterBackend, "is_available", return_value=False):
            graph = CodeGraph(self.dir)
            graph.scan()
        names = {symbol.name for symbol in graph.symbols.values()} if isinstance(graph.symbols, dict) else {
            symbol.name for symbol in graph.symbols
        }
        self.assertIn("handler_0", names)
        self.assertIn("handler_29", names)


if __name__ == "__main__":
    unittest.main()
