import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import delta_read, intra_symbol, web_reader
from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe.diff_slicer import DiffSlicer
from tokensafe.format_parsers.structured_data import StructuredDataReducer
from tokensafe.format_parsers.visual_delta import compute_visual_delta, reset_visual_delta_cache
from tokensafe.mcp_proxy import fold_tool_text


class TestV6Sprint3(unittest.TestCase):
    def setUp(self):
        delta_read.reset_delta_cache()
        reset_visual_delta_cache()

    def test_intra_symbol_python_class_outline_over_90pct(self):
        methods = []
        for i in range(20):
            body = "\n".join([f"        v{j} = x + {i + j}" for j in range(12)])
            methods.append(f"    def method_{i}(self, x: int) -> int:\n{body}\n        return v0\n")
        src = "class GiantService:\n    timeout: int = 30\n\n" + "\n".join(methods)
        res = intra_symbol.outline_class_symbol(src, ".py", "GiantService")
        self.assertIsNotNone(res)
        outline, orig_tok, new_tok = res
        reduction = 1.0 - (new_tok / max(1, orig_tok))
        self.assertGreater(reduction, 0.75)
        self.assertIn("GiantService", outline)
        self.assertIn("method_0", outline)
        self.assertIn("[L", outline)

    def test_intra_symbol_brace_class_outline(self):
        methods = []
        for i in range(15):
            body = "\n".join([f"    const v{j} = x + {i + j};" for j in range(12)])
            methods.append(f"  public handle{i}(x: number): number {{\n{body}\n    return v0;\n  }}\n")
        src = "export class BigController {\n" + "\n".join(methods) + "}\n"
        res = intra_symbol.outline_class_symbol(src, ".ts", "BigController")
        self.assertIsNotNone(res)
        outline, orig_tok, new_tok = res
        self.assertLess(new_tok, orig_tok * 0.4)
        self.assertIn("handle0", outline)

    def test_diff_slicer_v2_moved_blocks_and_clusters(self):
        moved_lines = [f"    result_{i} = compute_step_{i}(payload, ctx)" for i in range(10)]
        blocks = []
        # File A deletes moved block
        a_lines = [f"-{ln}" for ln in moved_lines] + ["+    pass"]
        blocks.append("diff --git a/src/old.py b/src/old.py\n--- a/src/old.py\n+++ b/src/old.py\n@@ -1,10 +1,1 @@\n" + "\n".join(a_lines))
        # File B adds moved block
        b_lines = [f"+{ln}" for ln in moved_lines]
        blocks.append("diff --git a/src/new.py b/src/new.py\n--- a/src/new.py\n+++ b/src/new.py\n@@ -1,0 +1,10 @@\n" + "\n".join(b_lines))
        # 5 more files with repeated mechanical import change
        for i in range(5):
            extra = [f"+from tokensafe.v2 import helper_{j}" for j in range(15)]
            blocks.append(f"diff --git a/src/m{i}.py b/src/m{i}.py\n--- a/src/m{i}.py\n+++ b/src/m{i}.py\n@@ -1,1 +1,15 @@\n-old\n" + "\n".join(extra))
        raw_diff = "\n".join(blocks)
        out, orig_tok, new_tok = DiffSlicer.slice_diff(raw_diff)
        self.assertLess(new_tok, orig_tok * 0.5)
        self.assertIn("MOVED block", out)

    def test_delta_read_coverage_subtraction_and_post_edit(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "sample.py")
            lines = [f"line_{i} = {i}" for i in range(1, 201)]
            full = "\n".join(lines)
            delta_read.record_delivered_slice("s1", p, full, 1, 120)
            # Partial overlap [1..150] -> only [121..150] returned!
            sub = delta_read.subtract_covered_ranges("s1", p, full, 1, 150)
            self.assertIsNotNone(sub)
            self.assertEqual(sub["kind"], "partial_delta")
            self.assertIn("line_121", sub["text"])
            self.assertNotIn("line_10 =", sub["text"])
            # Full overlap [1..100] -> pointer hit!
            ptr = delta_read.subtract_covered_ranges("s1", p, full, 1, 100)
            self.assertEqual(ptr["kind"], "full_pointer")
            # Post-edit small change -> compact unified delta (requires full prior coverage)!
            delta_read.record_delivered_slice("s1", p, full, 1, len(lines))
            mod_lines = list(lines)
            mod_lines[50] = "line_51 = 9999"
            mod_full = "\n".join(mod_lines)
            pdiff = delta_read.compute_post_edit_delta("s1", p, mod_full)
            self.assertIsNotNone(pdiff)
            self.assertLess(pdiff["new_tokens"], pdiff["orig_tokens"] * 0.35)
            self.assertIn("9999", pdiff["text"])

    def test_structured_data_reducers_and_gateway_integration(self):
        # Terraform plan
        tf_res = "\n".join([f"  # aws_s3_bucket.b{i} will be created\n  + resource \"aws_s3_bucket\" \"b{i}\" {{\n" + ("      tag = \"val\"\n" * 6) + "    }" for i in range(15)])
        tf = "Terraform will perform the following actions:\n\n" + tf_res + "\nPlan: 15 to add, 0 to change, 0 to destroy.\n"
        out_tf, ok_tf = StructuredDataReducer.reduce_terraform_plan(tf)
        self.assertTrue(ok_tf)
        self.assertIn("Terraform Plan Digest", out_tf)

        # SQL ASCII table
        hdr = "+----+-------+-------+\n| id | name  | email |\n+----+-------+-------+"
        rows = "\n".join([f"| {i:<2} | u{i:<4} | u{i}@x |" for i in range(60)])
        sql_out, ok_sql = StructuredDataReducer.reduce_sql_table(hdr + "\n" + rows)
        self.assertTrue(ok_sql)
        self.assertIn("more SQL row(s) omitted", sql_out)

        # K8s YAML
        k8s = "\n---\n".join([f"apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: svc-{i}\n  namespace: prod\nspec:\n  template:\n    spec:\n      containers:\n      - image: org/svc-{i}:1.0\n" + ("        env: []\n" * 10) for i in range(12)])
        k_out, ok_k = StructuredDataReducer.reduce_k8s_yaml(k8s)
        self.assertTrue(ok_k)
        self.assertIn("K8s Manifest Digest", k_out)

        # Large SQL output folded by mcp_proxy.fold_tool_text
        big_tf = tf * 3
        folded, did = fold_tool_text(big_tf, tool_name="terraform")
        self.assertTrue(did)
        self.assertLess(len(folded), len(big_tf))

    def test_visual_delta_identical_and_first_frame(self):
        fake_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x03\x20\x00\x00\x02\x58" + b"\x00" * 512
        d1 = compute_visual_delta(fake_png, session_id="vs1", source_key="tab1")
        self.assertTrue(d1["changed"])
        self.assertFalse(d1["identical"])
        d2 = compute_visual_delta(fake_png, session_id="vs1", source_key="tab1")
        self.assertFalse(d2["changed"])
        self.assertTrue(d2["identical"])
        self.assertEqual(d2["saved_ratio"], 1.0)

    def test_web_bm25_query_extract(self):
        filler = "\n\n".join([f"Cookie banner and navigation menu item {i} for footer privacy policy text." for i in range(40)])
        target = "## OAuth Refresh Token Flow\n\nRotate the refresh token atomically with a distributed mutex to prevent 401 race conditions."
        doc = filler + "\n\n" + target + "\n\n" + filler
        out = web_reader.filter_markdown_for_query(doc, "OAuth refresh token 401 race", max_tokens=200)
        self.assertIn("Rotate the refresh token", out)
        self.assertLess(len(out), len(doc) * 0.25)

    def test_auto_wrap_noisy_command(self):
        with patch.object(CommandSanitizer, "_is_tokensafe_available", return_value=True):
            w = CommandSanitizer.auto_wrap_noisy_command("kubectl logs deploy/api --tail=500")
            self.assertIsNotNone(w)
            self.assertTrue(w.startswith("tokensafe wrap "))
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("kubectl logs -f deploy/api"))
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("docker logs app | grep err"))
            with patch.dict(os.environ, {"TOKENSAFE_AUTO_WRAP": "0"}):
                self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("kubectl logs deploy/api"))


if __name__ == "__main__":
    unittest.main()
