"""Image formats beyond png/jpeg/webp/gif, and honest markers (stage 2.3).

A TIFF/HEIC/AVIF attachment is an image Pillow may read but no vision provider
accepts inline (image/tiff, image/heic, image/avif). It is converted to PNG on
delivery; when this machine cannot decode it, the caller gets a marker saying
the image was NOT shown instead of a block the upstream rejects or a silent
drop. SVG stays a text asset. Skips cleanly when Pillow is unavailable.
"""

import base64
import io
import os
import tempfile
import unittest

from tokensafe.mcp_server import handle_tool_call
from tokensafe.proxy_pkg.image_shrink import shrink_request_images

try:
    from PIL import Image
except Exception:  # pragma: no cover - skip path
    Image = None


class TestVisionMimeTable(unittest.TestCase):
    def test_supported_and_unsupported_mimes(self):
        from tokensafe.binary_files import is_vision_mime

        for mime in ("image/png", "image/jpeg", "image/webp", "image/gif"):
            self.assertTrue(is_vision_mime(mime), mime)
        for mime in ("image/tiff", "image/heic", "image/avif", "image/bmp", ""):
            self.assertFalse(is_vision_mime(mime), mime)

    def test_svg_is_text_not_an_image(self):
        from tokensafe.binary_files import is_binary_file, is_image_file

        self.assertFalse(is_image_file("logo.svg"))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = os.path.join(tmp, "logo.svg")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("<svg xmlns='http://www.w3.org/2000/svg'><rect width='4' height='4'/></svg>")
            self.assertFalse(is_binary_file(path))
            result = handle_tool_call("smart_read_file", {"path": path})
            text = "\n".join(b.get("text", "") for b in result.get("content", []))
            self.assertIn("<svg", text)

    def test_missing_decoder_hint_names_the_format(self):
        from tokensafe.image_downscale import missing_decoder_hint

        self.assertIn("pillow-heif", missing_decoder_hint(".heic"))
        self.assertIn(".avif", missing_decoder_hint(".avif"))
        self.assertIn(".tiff", missing_decoder_hint(".tiff"))


@unittest.skipIf(Image is None, "Pillow unavailable")
class TestFormatConversion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)

    def _tiff(self, size=64):
        buf = io.BytesIO()
        Image.new("RGB", (size, size), color=(10, 120, 200)).save(buf, format="TIFF")
        return buf.getvalue()

    def test_small_tiff_is_converted_to_png_in_bytes(self):
        from tokensafe.image_downscale import optimize_bytes

        raw = self._tiff()
        res = optimize_bytes(raw, max_edge=1024, mime="image/tiff")
        self.assertTrue(res["success"])
        self.assertTrue(res.get("converted"))
        self.assertEqual(res["mime"], "image/png")
        with Image.open(io.BytesIO(res["data"])) as img:
            self.assertEqual(img.format, "PNG")
            self.assertEqual(img.size, (64, 64))

    def test_small_tiff_file_gets_a_png_delivery_copy(self):
        from tokensafe.image_downscale import ImageDownscaler

        path = os.path.join(self.tmp.name, "scan.tiff")
        with open(path, "wb") as fh:
            fh.write(self._tiff())
        res = ImageDownscaler.optimize(path, max_edge=1024, cache_dir=self.tmp.name)
        self.assertTrue(res["success"])
        self.assertTrue(res.get("converted"))
        self.assertTrue(res["optimized_path"].endswith(".png"), res["optimized_path"])
        with Image.open(res["optimized_path"]) as img:
            self.assertEqual(img.format, "PNG")
        # The original TIFF is left on disk untouched.
        with Image.open(path) as img:
            self.assertEqual(img.format, "TIFF")

    def test_smart_read_delivers_tiff_as_png_block(self):
        path = os.path.join(self.tmp.name, "scan.tiff")
        with open(path, "wb") as fh:
            fh.write(self._tiff())
        result = handle_tool_call("smart_read_file", {"path": path, "include_image": True, "force_full": True})
        blocks = result.get("content", [])
        images = [b for b in blocks if b.get("type") == "image"]
        self.assertEqual(len(images), 1, blocks)
        self.assertEqual(images[0]["mimeType"], "image/png")


@unittest.skipIf(Image is None, "Pillow unavailable")
class TestUndeliverableImageHonesty(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)

    def test_proxy_converts_tiff_block_to_png(self):
        raw = io.BytesIO()
        Image.new("RGB", (48, 48), color="white").save(raw, format="TIFF")
        payload = {"messages": [{"role": "user", "content": [{
            "type": "image",
            "source": {"type": "base64", "media_type": "image/tiff",
                       "data": base64.b64encode(raw.getvalue()).decode("ascii")},
        }]}]}
        stats = shrink_request_images(payload, max_edge=1024)
        self.assertTrue(stats["changed"])
        self.assertEqual(stats["images"], 1)
        source = payload["messages"][0]["content"][0]["source"]
        self.assertEqual(source["media_type"], "image/png")
        from PIL import Image as _I
        with _I.open(io.BytesIO(base64.b64decode(source["data"]))) as img:
            self.assertEqual(img.format, "PNG")

    def test_proxy_undecodable_heic_becomes_a_marker(self):
        payload = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "look at this photo"},
            {"type": "image_url", "image_url": {
                "url": "data:image/heic;base64," + base64.b64encode(b"not really heic").decode("ascii"),
            }},
        ]}]}
        stats = shrink_request_images(payload, max_edge=1024)
        self.assertTrue(stats["changed"])
        self.assertEqual(stats["omitted"], 1)
        blocks = payload["messages"][0]["content"]
        self.assertEqual(blocks[0]["type"], "text")
        marker = blocks[1]
        self.assertEqual(marker["type"], "text")
        self.assertIn("You did not see this content", marker["text"])
        self.assertIn("image/heic", marker["text"])

    def test_smart_read_does_not_claim_to_deliver_an_undecodable_image(self):
        path = os.path.join(self.tmp.name, "photo.heic")
        with open(path, "wb") as fh:
            fh.write(b"not really heic")
        result = handle_tool_call("smart_read_file", {"path": path, "include_image": True, "force_full": True})
        blocks = result.get("content", [])
        self.assertFalse([b for b in blocks if b.get("type") == "image"], blocks)
        text = "\n".join(b.get("text", "") for b in blocks)
        self.assertIn("NOT shown", text)


if __name__ == "__main__":
    unittest.main()
