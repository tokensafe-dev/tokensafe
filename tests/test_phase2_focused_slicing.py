"""Phase 2 tests: focused class-member slicing, docstring stripping, Class.method targets, scoped api_surface."""
import os
import tempfile
import unittest

from tokensafe.benchmark_real import symbol_read_gates
from tokensafe.graph_engine import GraphEngine
from tokensafe.skeletonizer import Skeletonizer
from tokensafe.tokenizer import count_tokens


def _make_god_python_class(num_methods: int = 24) -> str:
    lines = ['"""Module docstring with lots of explanatory prose."""', "", "class BigService:"]
    lines.append('    """Huge service class docstring."""')
    lines.append("    def __init__(self, db):")
    lines.append("        self.db = db")
    for i in range(num_methods):
        lines.extend([
            f"    def method_{i}(self, x: int) -> int:",
            '        """',
            f"        Very detailed docstring for method_{i}.",
            "        Explains parameters, returns, edge cases, examples.",
            "        More padding lines that waste skeleton tokens.",
            '        """',
            f"        return self.helper_target(x) + {i}" if i == 5 else f"        val = x + {i}\n        return val * 2",
        ])
    lines.extend([
        "    def helper_target(self, x: int) -> int:",
        "        return x + 42",
        "",
        "def top_level_other(a: str) -> str:",
        '    """',
        "    Long top-level docstring that should be stripped in non-target skeleton.",
        "    Line 2 of docstring padding.",
        "    Line 3 of docstring padding.",
        '    """',
        "    return a.strip()",
    ])
    return "\n".join(lines)


class TestPhase2FocusedSlicing(unittest.TestCase):
    def test_python_focused_class_member_slicing_and_gates(self):
        src = _make_god_python_class(24)
        skel = Skeletonizer.skeletonize_code(src, ".py", keep_symbols={"BigService.method_5"})
        gates = symbol_read_gates(src, skel, "BigService.method_5", ext=".py")
        self.assertTrue(gates["valid_python"], f"Invalid python skeleton:\n{skel}")
        self.assertTrue(gates["all_top_level_defs_present"])
        self.assertTrue(gates["symbol_present"])
        # Full body of target method kept
        self.assertIn("return self.helper_target(x) + 5", skel)
        # 1-hop intra-class callee signature kept
        self.assertIn("def helper_target(", skel)
        # Unrelated methods collapsed
        self.assertIn("other methods on BigService", skel)
        self.assertNotIn("def method_12(", skel)
        # Non-target docstring stripped
        self.assertNotIn("Long top-level docstring", skel)
        # Massive reduction
        self.assertLess(count_tokens(skel), count_tokens(src) * 0.30)

    def test_ts_focused_class_member_slicing_and_doc_strip(self):
        lines = ["export class BigClient {"]
        lines.append("  constructor(private url: string) {}")
        for i in range(14):
            lines.extend([
                "  /**",
                f"   * Very long JSDoc block for operation {i}",
                "   * @param value input number",
                "   * @returns transformed value",
                "   */",
                f"  op{i}(value: number): number {{",
                f"    return this.opTarget(value) + {i};" if i == 3 else f"    const y = value + {i}; return y;",
                "  }",
            ])
        lines.extend([
            "  opTarget(value: number): number { return value * 2; }",
            "}",
        ])
        src = "\n".join(lines)
        skel = Skeletonizer.skeletonize_code(src, ".ts", keep_symbols={"BigClient.op3"})
        self.assertIn("return this.opTarget(value) + 3", skel)
        self.assertIn("opTarget(", skel)
        self.assertIn("other methods on BigClient", skel)
        self.assertLess(count_tokens(skel), count_tokens(src) * 0.45)

    def test_scoped_api_surface_query_and_summary(self):
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "auth"))
            os.makedirs(os.path.join(td, "billing"))
            with open(os.path.join(td, "auth", "login.py"), "w") as f:
                f.write("def login_user(name: str) -> bool:\n    return True\n")
            with open(os.path.join(td, "billing", "charge.py"), "w") as f:
                f.write("def charge_card(amount: int) -> bool:\n    return True\n")
            g = GraphEngine.get_instance(td)
            filtered = g.generate_api_surface(query="login")
            self.assertIn("login_user", filtered)
            self.assertNotIn("charge_card", filtered)
            summary = g.generate_api_surface(summary_only=True)
            self.assertIn("Module Index Summary (Level 0)", summary)
            self.assertIn("auth", summary)
            self.assertIn("billing", summary)


if __name__ == "__main__":
    unittest.main()
