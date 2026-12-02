"""Zero-Spill cap must not eat the payload a caller explicitly asked for."""
import os
import shutil
import tempfile
import unittest

from tokensafe.mcp_server import (
    _cap_mcp_output_size,
    _drop_slice_prelude,
    _shape_result,
)
from tokensafe.stash import stash_block


BIG = "x" * 20000


class OutputCapExpandTest(unittest.TestCase):
    def setUp(self):
        self._orig_home = os.environ.get("TOKENSAFE_HOME")
        self._orig_data = os.environ.get("TOKENSAFE_DATA_DIR")
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_cap_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.environ["TOKENSAFE_HOME"] = self.tmp
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self.tmp, "data")

    def tearDown(self):
        for name, old in (("TOKENSAFE_HOME", self._orig_home), ("TOKENSAFE_DATA_DIR", self._orig_data)):
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old

    def test_expand_ref_is_exempt_from_the_cap(self):
        raw = {"content": [{"type": "text", "text": BIG}]}
        self.assertEqual(_shape_result("expand_ref", raw)["content"][0]["text"], BIG)

    def test_run_helper_expand_is_exempt_but_other_actions_are_capped(self):
        raw = {"content": [{"type": "text", "text": BIG}]}
        self.assertEqual(
            _shape_result("run_helper", raw, {"action": "expand"})["content"][0]["text"], BIG
        )
        capped = _shape_result("run_helper", raw, {"action": "lint"})["content"][0]["text"]
        self.assertLess(len(capped), len(BIG))

    def test_folding_a_slice_drops_dependency_bodies_before_the_target(self):
        deps = "\n".join(f"#   - dep.py (L{i}): def helper_{i}(): DEP_BODY_MARKER_{i} " + "y" * 120 for i in range(40))
        text = (
            "// [TokenSafe Graph-Guided Skeleton for 'target_fn' | Full body + 1-hop signature deps]\n"
            "// 1-hop external dependencies (signatures):\n"
            f"{deps}\n"
            "\n"
            "// [TOCP Raw Slice: lines 400-460 of impl.py]\n"
            "def target_fn():\n"
            "    TARGET_BODY_MARKER = 1  # the declaration the caller asked for\n"
            + "\n".join(f"    step_{i}()" for i in range(300))
            + "\n"
        )
        self.assertGreater(len(text), 8800)
        capped = _cap_mcp_output_size(
            {"content": [{"type": "text", "text": text}]}, tool_name="smart_read_file"
        )["content"][0]["text"]
        self.assertIn("TARGET_BODY_MARKER", capped)
        self.assertNotIn("DEP_BODY_MARKER_0", capped)
        self.assertLess(len(capped), len(text))

    def test_fold_keeps_the_requested_symbol_when_it_sits_mid_file(self):
        """dep_mode='full' renders in source order; the fold must not drop the target."""
        path = os.path.join(self.tmp, "midfile_target.py")
        body = ["def target_fn(value):", "    TARGET_BODY_MARKER = value  # the declaration the caller asked for"]
        body += [f"    step_{i}()" for i in range(120)]
        body += ["    return TARGET_BODY_MARKER"]
        source = ["import os"] + [f"PRELUDE_{i} = 'prelude marker padding padding padding {i}'" for i in range(200)] + body
        source += [f"TAIL_{i} = 'tail marker padding padding padding {i}'" for i in range(200)]
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(source) + "\n")

        rendered = (
            "// [TokenSafe Graph-Guided Skeleton for 'target_fn' | Full body + 1-hop dependencies]\n"
            + "\n".join(source)
            + "\n"
        )
        self.assertGreater(len(rendered), 8800)
        capped = _cap_mcp_output_size(
            {"content": [{"type": "text", "text": rendered}]},
            tool_name="smart_read_file",
            tool_args={"path": path, "symbol": "target_fn"},
        )["content"][0]["text"]
        self.assertIn("TARGET_BODY_MARKER", capped)
        self.assertIn("requested symbol kept", capped)
        self.assertLessEqual(len(capped.encode("utf-8")), 8800)

    def test_drop_slice_prelude_keeps_the_header_and_the_body(self):
        text = (
            "// [TokenSafe Graph-Guided Skeleton for 'fn']\n"
            "// 1-hop external dependencies (signatures):\n"
            "//   - a.py (L1): def helper()\n"
            "//   - b.py (L2): def other()\n"
            "\n"
            "def fn():\n"
            "    pass\n"
        )
        trimmed = _drop_slice_prelude(text)
        self.assertIn("Skeleton for 'fn'", trimmed)
        self.assertIn("def fn():", trimmed)
        self.assertNotIn("a.py (L1)", trimmed)

    def test_fold_marker_names_the_real_tool(self):
        _hash, marker = stash_block("folded payload " * 200, source="test")
        self.assertIn('run_helper(action="expand"', marker)
        self.assertNotIn("tokensafe:expand_ref", marker)


if __name__ == "__main__":
    unittest.main()
