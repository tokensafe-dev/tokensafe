"""
Unit tests for TokenSafe Image Downscaler & Vision Token Optimizer.
"""

import unittest
import os
import shutil
import tempfile
try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    Image = None
    HAS_PIL = False
from tokensafe.image_downscale import ImageDownscaler, estimate_vision_tokens


class TestImageDownscaler(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="tokensafe_img_")

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_vision_token_estimation(self):
        # 512x512 = 1 tile = 85 + 170 = 255 tokens
        self.assertEqual(estimate_vision_tokens(512, 512), 255)
        # 1024x1024 = 4 tiles = 85 + 4*170 = 765 tokens
        self.assertEqual(estimate_vision_tokens(1024, 1024), 765)
        # 0x0
        self.assertEqual(estimate_vision_tokens(0, 0), 0)

    @unittest.skipUnless(HAS_PIL, "Pillow is not installed in environment")
    def test_downscale_oversized_image(self):
        # Create a mock 4K screenshot (3840x2160)
        img_path = os.path.join(self.tmp_dir, "screenshot.png")
        img = Image.new("RGB", (3840, 2160), color="white")
        img.save(img_path)

        res = ImageDownscaler.optimize(img_path, max_edge=1024, cache_dir=self.tmp_dir)

        self.assertTrue(res["success"])
        self.assertTrue(res["was_downscaled"])
        self.assertEqual(res["orig_dimensions"], (3840, 2160))
        self.assertEqual(res["new_dimensions"], (1024, 576))
        self.assertGreater(res["saved_tokens"], 1000)
        self.assertTrue(os.path.exists(res["optimized_path"]))

        # Verify original file was not mutated
        with Image.open(img_path) as orig_check:
            self.assertEqual(orig_check.size, (3840, 2160))

    @unittest.skipUnless(HAS_PIL, "Pillow is not installed in environment")
    def test_no_downscale_for_small_image(self):
        img_path = os.path.join(self.tmp_dir, "small.png")
        img = Image.new("RGB", (400, 300), color="red")
        img.save(img_path)

        res = ImageDownscaler.optimize(img_path, max_edge=1024, cache_dir=self.tmp_dir)

        self.assertTrue(res["success"])
        self.assertFalse(res["was_downscaled"])
        self.assertEqual(res["saved_tokens"], 0)
        self.assertEqual(res["optimized_path"], img_path)


class TestOptimizeBytes(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="tokensafe_img_opt_")
        self.addCleanup(shutil.rmtree, self.tmp_dir, ignore_errors=True)

    def _png(self, w, h, color=(200, 30, 30)):
        import io
        buf = io.BytesIO()
        Image.new("RGB", (w, h), color=color).save(buf, format="PNG")
        return buf.getvalue()

    @unittest.skipUnless(HAS_PIL, "Pillow is not installed in environment")
    def test_large_png_is_downscaled(self):
        from tokensafe.image_downscale import optimize_bytes
        res = optimize_bytes(self._png(2048, 1024), max_edge=1024, mime="image/png")
        self.assertTrue(res["was_downscaled"])
        self.assertEqual(res["dimensions"], (1024, 512))
        self.assertGreater(res["saved_tokens"], 0)
        self.assertLess(len(res["data"]), len(self._png(2048, 1024)))

    @unittest.skipUnless(HAS_PIL, "Pillow is not installed in environment")
    def test_small_image_passes_through_untouched(self):
        from tokensafe.image_downscale import optimize_bytes
        original = self._png(320, 200)
        res = optimize_bytes(original, max_edge=1024, mime="image/png")
        self.assertFalse(res["was_downscaled"])
        self.assertIs(res["data"], original)
        self.assertEqual(res["saved_tokens"], 0)

    def test_garbage_bytes_fail_open(self):
        from tokensafe.image_downscale import optimize_bytes
        res = optimize_bytes(b"not an image at all", max_edge=1024, mime="image/png")
        self.assertFalse(res["was_downscaled"])
        self.assertEqual(res["data"], b"not an image at all")

    @unittest.skipUnless(HAS_PIL, "Pillow is not installed in environment")
    def test_region_crop_limits_tokens(self):
        img_path = os.path.join(self.tmp_dir, "page.png")
        Image.new("RGB", (1600, 1200), color="white").save(img_path)
        out = os.path.join(self.tmp_dir, "cache")
        res = ImageDownscaler.optimize(img_path, max_edge=1024, cache_dir=out,
                                       region=(0, 0, 400, 300))
        self.assertTrue(res["success"])
        self.assertFalse(res["was_downscaled"])
        self.assertLess(res["estimated_tokens"], estimate_vision_tokens(1600, 1200))

    def test_optional_format_without_decoder_is_actionable(self):
        from tokensafe.image_downscale import missing_decoder_hint
        hint = missing_decoder_hint(".heic")
        self.assertIn("pillow-heif", hint)
        self.assertIn(".heic", hint)

    def test_binary_files_mime_table_covers_tiff_and_heic(self):
        from tokensafe.binary_files import IMAGE_EXTENSIONS, image_mime_for
        self.assertEqual(image_mime_for("a.tiff"), "image/tiff")
        self.assertEqual(image_mime_for("a.heic"), "image/heic")
        self.assertEqual(image_mime_for("a.txt"), "application/octet-stream")
        self.assertTrue({".tif", ".tiff", ".heic", ".avif"} <= set(IMAGE_EXTENSIONS))


class TestImageDelta(unittest.TestCase):
    @unittest.skipUnless(HAS_PIL, "Pillow is not installed in environment")
    def test_unchanged_corner_yields_bbox(self):
        import io
        from tokensafe.image_downscale import tile_signatures, delta_bbox

        def frame(changed):
            img = Image.new("RGB", (256, 256), color="white")
            if changed:
                for x in range(0, 64):
                    for y in range(0, 64):
                        img.putpixel((x, y), (0, 0, 0))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()

        prev = tile_signatures(frame(False))
        new = tile_signatures(frame(True))
        delta = delta_bbox(prev, new)
        self.assertTrue(delta["usable"])
        self.assertEqual(delta["changed_tiles"], 1)
        self.assertEqual(delta["bbox"], (0, 0, 64, 64))
        self.assertGreater(delta["unchanged_pct"], 90.0)

    def test_dimension_change_is_not_a_delta(self):
        from tokensafe.image_downscale import delta_bbox
        prev = {"width": 128, "height": 128, "cols": 2, "rows": 2, "tile": 64, "sigs": ["a"] * 4}
        new = {"width": 256, "height": 128, "cols": 4, "rows": 2, "tile": 64, "sigs": ["a"] * 8}
        self.assertFalse(delta_bbox(prev, new)["usable"])

    @unittest.skipUnless(HAS_PIL, "Pillow is not installed in environment")
    def test_all_tiles_changed_falls_back_to_full(self):
        import io
        from tokensafe.image_downscale import tile_signatures, delta_bbox

        def frame(base):
            img = Image.new("RGB", (128, 128), color=(base, base, base))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()

        delta = delta_bbox(tile_signatures(frame(0)), tile_signatures(frame(255)))
        self.assertFalse(delta["usable"])


if __name__ == "__main__":
    unittest.main()
