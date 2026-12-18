"""Delta screenshots and region crop in smart_read_file (stage 2.2).

Pillow draws the fixture frames: a re-read of a screenshot after a small edit
must send only the bounding box of the changed tiles (IMAGE_DELTA), a large
change must fall back to the full frame, and `region="x,y,w,h"` must crop
before the edge limit. Skips cleanly when Pillow is unavailable.
"""

import base64
import io
import json
import os
import sqlite3
import tempfile
import unittest

from tokensafe import image_delta
from tokensafe.mcp import read_tools
from tokensafe.mcp_server import handle_tool_call

try:
    from PIL import Image, ImageDraw
except Exception:  # pragma: no cover - skip path
    Image = None


def _frame(path, box=None, seed=0):
    """1024x1024 frame with a deterministic checker so tiles are distinguishable."""
    img = Image.new("RGB", (1024, 1024), "white")
    draw = ImageDraw.Draw(img)
    for i in range(0, 1024, 64):
        if (i // 64 + seed) % 2 == 0:
            draw.line([(0, i), (1024, i)], fill=(220, 220, 220), width=1)
    if box:
        draw.rectangle(box, fill="black")
    img.save(path, format="PNG")


class TestRegionHelpers(unittest.TestCase):
    def test_parse_region_accepts_string_and_list(self):
        self.assertEqual(read_tools._parse_region("0,0,400,300"), (0, 0, 400, 300))
        self.assertEqual(read_tools._parse_region([10, 20, 30, 40]), (10, 20, 30, 40))
        self.assertIsNone(read_tools._parse_region(""))
        self.assertIsNone(read_tools._parse_region("1,2,3"))
        self.assertIsNone(read_tools._parse_region("0,0,0,10"))
        self.assertIsNone(read_tools._parse_region("a,b,c,d"))

    @unittest.skipIf(Image is None, "Pillow unavailable")
    def test_optimize_bytes_crops_even_when_the_region_fits(self):
        from tokensafe.image_downscale import optimize_bytes

        buf = io.BytesIO()
        Image.new("RGB", (400, 300), "white").save(buf, format="PNG")
        result = optimize_bytes(buf.getvalue(), max_edge=1024, mime="image/png", region=(0, 0, 120, 80))
        self.assertTrue(result["success"])
        self.assertTrue(result.get("cropped"))
        self.assertEqual(tuple(result["dimensions"]), (120, 80))


@unittest.skipIf(Image is None, "Pillow unavailable")
class TestImageDeltaIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = os.path.join(self.tmp.name, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        os.environ["TOKENSAFE_DATA_DIR"] = self.data_dir
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.data_dir, "metrics.db")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        from tokensafe import mcp_server
        self.mcp_server = mcp_server
        mcp_server._IMAGE_DELIVERED.clear()
        self.addCleanup(mcp_server._IMAGE_DELIVERED.clear)
        self.image = os.path.join(self.tmp.name, "shot.png")
        _frame(self.image)

    def _read(self, **extra):
        args = {"path": self.image, "include_image": True}
        args.update(extra)
        return handle_tool_call("smart_read_file", args)

    def _events(self, event_type):
        con = sqlite3.connect(os.environ["TOKENSAFE_DB_PATH"])
        con.row_factory = sqlite3.Row
        try:
            return con.execute(
                "SELECT measurement, original_tokens, optimized_tokens FROM events WHERE event_type = ?",
                (event_type,),
            ).fetchall()
        finally:
            con.close()

    def test_edited_image_returns_only_the_changed_region(self):
        first = self._read()
        self.assertEqual(len(first["content"]), 2)
        _frame(self.image, box=(960, 960, 1024, 1024))  # 1 of 256 tiles changes
        second = self._read()
        self.assertEqual(len(second["content"]), 2, second)
        text = second["content"][0]["text"]
        self.assertIn("[TS image delta]", text)
        self.assertIn("% unchanged", text)
        import re
        match = re.search(r"region (\d+),(\d+),(\d+),(\d+) of 1024x1024", text)
        self.assertIsNotNone(match, text)
        bbox = tuple(int(match.group(i)) for i in (3, 4))
        rows = self._events("IMAGE_DELTA")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["measurement"], "estimated")
        self.assertLess(rows[0]["optimized_tokens"], rows[0]["original_tokens"])
        raw = base64.b64decode(second["content"][1]["data"])
        with Image.open(io.BytesIO(raw)) as cropped:
            self.assertEqual(cropped.size, bbox)

    def test_large_change_falls_back_to_the_full_frame(self):
        self._read()
        img = Image.new("RGB", (1024, 1024), "white")
        ImageDraw.Draw(img).rectangle((0, 0, 512, 300), fill="black")
        img.save(self.image, format="PNG")
        second = self._read()
        text = second["content"][0]["text"]
        self.assertIn("[TS image]", text)
        self.assertNotIn("[TS image delta]", text)
        self.assertEqual(self._events("IMAGE_DELTA"), [])

    def test_force_full_skips_the_delta(self):
        self._read()
        _frame(self.image, box=(960, 960, 1024, 1024))
        second = self._read(force_full=True)
        self.assertIn("[TS image]", second["content"][0]["text"])
        self.assertNotIn("[TS image delta]", second["content"][0]["text"])
        self.assertEqual(len(second["content"]), 2)

    def test_visually_identical_recompression_sends_no_image(self):
        self._read()
        with Image.open(self.image) as img:
            img.save(self.image, format="PNG", compress_level=1)
        second = self._read()
        self.assertEqual(len(second["content"]), 1)
        self.assertIn("visually unchanged", second["content"][0]["text"])

    def test_region_argument_crops_before_delivery(self):
        result = self._read(region="0,0,200,100")
        self.assertNotIn("isError", result)
        self.assertEqual(len(result["content"]), 2)
        self.assertIn("200x100", result["content"][0]["text"])
        raw = base64.b64decode(result["content"][1]["data"])
        with Image.open(io.BytesIO(raw)) as cropped:
            self.assertEqual(cropped.size, (200, 100))

    def test_delta_state_is_scoped_to_region(self):
        self._read()
        _frame(self.image, box=(960, 960, 1024, 1024))
        # A different region has no previous frame of its own: full crop, no delta.
        other = self._read(region="0,0,200,100")
        self.assertIn("[TS image]", other["content"][0]["text"])
        self.assertNotIn("[TS image delta]", other["content"][0]["text"])

    def test_frame_key_tracks_session_path_and_region(self):
        key = image_delta.frame_key("s1", self.image, "0,0,10,10")
        self.assertIn("s1|", key)
        self.assertTrue(key.endswith("|0,0,10,10"))
        self.assertEqual(image_delta.min_unchanged(), 0.8)


if __name__ == "__main__":
    unittest.main()
