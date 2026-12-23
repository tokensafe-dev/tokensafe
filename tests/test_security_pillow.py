"""Security regression tests for Pillow usage (CVE-2026-137940 / GHSA-rr9w-vmjp-9cg9)."""

from __future__ import annotations

import ast
import os
import shutil
import tempfile
import unittest
from pathlib import Path

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    Image = None
    HAS_PIL = False

from tokensafe.image_downscale import ImageDownscaler

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestPillowSecurityBoundary(unittest.TestCase):
    def test_no_imagemath_import_or_reference(self):
        """CVE-2026-137940 is strictly in PIL.ImageMath DIV_I/MOD_I; keep it unreachable."""
        offenders = []
        for sub in ("tokensafe", "hooks"):
            root = REPO_ROOT / sub
            if not root.is_dir():
                continue
            for py_file in root.rglob("*.py"):
                src = py_file.read_text(encoding="utf-8", errors="ignore")
                if "ImageMath" not in src:
                    continue
                tree = ast.parse(src, filename=str(py_file))
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.module and "ImageMath" in node.module:
                        offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}")
                    elif isinstance(node, ast.Import) and any("ImageMath" in a.name for a in node.names):
                        offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}")
                    elif isinstance(node, ast.Name) and node.id == "ImageMath":
                        offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}")
                    elif isinstance(node, ast.Attribute) and node.attr == "ImageMath":
                        offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}")
        self.assertEqual(offenders, [], f"Forbidden PIL.ImageMath usage found: {offenders}")

    @unittest.skipUnless(HAS_PIL, "Pillow is not installed in environment")
    def test_mode_i_int32_min_tiff_normalizes_safely(self):
        """Synthetic mode-I TIFF carrying INT32_MIN converts safely to PNG without crashing."""
        tmp = tempfile.mkdtemp(prefix="tokensafe_sec_pil_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        tif_path = os.path.join(tmp, "int32_min.tiff")
        img = Image.new("I", (16, 16))
        img.putpixel((0, 0), -2147483648)  # INT32_MIN
        img.putpixel((1, 0), -1)
        img.putpixel((2, 0), 2147483647)
        img.save(tif_path, format="TIFF")

        out_dir = os.path.join(tmp, "cache")
        os.makedirs(out_dir, exist_ok=True)
        res = ImageDownscaler.optimize(tif_path, max_edge=64, cache_dir=out_dir)
        self.assertTrue(res["success"], res)
        self.assertTrue(res["optimized_path"].endswith(".png"), res)
        self.assertTrue(os.path.isfile(res["optimized_path"]))
        with Image.open(res["optimized_path"]) as check:
            self.assertEqual(check.format, "PNG")
            self.assertIn(check.mode, ("L", "RGB"))


if __name__ == "__main__":
    unittest.main()
