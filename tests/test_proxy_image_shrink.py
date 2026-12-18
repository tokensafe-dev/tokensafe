"""Proxy stage 1.4: user images are shrunk in place before dispatch."""

import base64
import io
import os
import unittest
from unittest.mock import patch

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:  # pragma: no cover
    Image = None
    HAS_PIL = False

from tokensafe.proxy_pkg.image_shrink import (
    MAX_BASE64_BYTES,
    max_edge_setting,
    shrink_request_images,
)


def _data_uri(w: int, h: int, fmt: str = "PNG") -> str:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color=(120, 40, 200)).save(buf, format=fmt)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    mime = "image/png" if fmt == "PNG" else "image/jpeg"
    return f"data:{mime};base64,{b64}"


def _openai_payload(uri: str):
    return {
        "model": "m",
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": [
                {"type": "text", "text": "look at this"},
                {"type": "image_url", "image_url": {"url": uri}},
                {"type": "text", "text": "and this"},
            ]},
        ],
    }


def _anthropic_payload(data: str, mime: str = "image/png"):
    return {
        "model": "m",
        "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "look at this"},
                {"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}},
            ]},
        ],
    }


class ImageShrinkSettingTest(unittest.TestCase):
    def test_default_is_1024(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TOKENSAFE_PROXY_IMAGE_MAX_EDGE", None)
            self.assertEqual(max_edge_setting(), 1024)

    def test_off_values_disable(self):
        for value in ("0", "off", "false", "OFF", "disabled"):
            with patch.dict(os.environ, {"TOKENSAFE_PROXY_IMAGE_MAX_EDGE": value}):
                self.assertEqual(max_edge_setting(), 0, value)

    def test_custom_edge(self):
        with patch.dict(os.environ, {"TOKENSAFE_PROXY_IMAGE_MAX_EDGE": "768"}):
            self.assertEqual(max_edge_setting(), 768)


@unittest.skipUnless(HAS_PIL, "Pillow is not installed in environment")
class ImageShrinkTest(unittest.TestCase):
    def test_openai_data_uri_is_downscaled_and_blocks_kept_in_order(self):
        payload = _openai_payload(_data_uri(2048, 1024))
        stats = shrink_request_images(payload, session_id="s1")
        self.assertTrue(stats["changed"])
        self.assertEqual(stats["images"], 1)
        self.assertGreater(stats["saved_tokens"], 0)
        blocks = payload["messages"][1]["content"]
        self.assertEqual([b["type"] for b in blocks], ["text", "image_url", "text"])
        self.assertEqual(blocks[0]["text"], "look at this")
        self.assertEqual(blocks[2]["text"], "and this")
        url = blocks[1]["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/"))
        raw = base64.b64decode(url.split(";base64,", 1)[1])
        with Image.open(io.BytesIO(raw)) as img:
            self.assertEqual(max(img.size), 1024)

    def test_anthropic_block_is_downscaled_in_place(self):
        uri = _data_uri(2048, 1024)
        payload = _anthropic_payload(uri.split(";base64,", 1)[1])
        stats = shrink_request_images(payload, session_id="s1")
        self.assertTrue(stats["changed"])
        source = payload["messages"][0]["content"][1]["source"]
        self.assertEqual(source["type"], "base64")
        raw = base64.b64decode(source["data"])
        with Image.open(io.BytesIO(raw)) as img:
            self.assertEqual(max(img.size), 1024)
        self.assertLess(len(source["data"]), len(uri.split(";base64,", 1)[1]))

    def test_small_image_is_left_untouched(self):
        uri = _data_uri(320, 200)
        payload = _openai_payload(uri)
        stats = shrink_request_images(payload, session_id="s1")
        self.assertFalse(stats["changed"])
        self.assertEqual(payload["messages"][1]["content"][1]["image_url"]["url"], uri)

    def test_off_switch_skips_everything(self):
        uri = _data_uri(2048, 1024)
        payload = _openai_payload(uri)
        with patch.dict(os.environ, {"TOKENSAFE_PROXY_IMAGE_MAX_EDGE": "0"}):
            stats = shrink_request_images(payload, session_id="s1")
        self.assertFalse(stats["changed"])
        self.assertEqual(payload["messages"][1]["content"][1]["image_url"]["url"], uri)

    def test_remote_url_and_assistant_blocks_are_ignored(self):
        payload = {
            "model": "m",
            "messages": [
                {"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}},
                ]},
                {"role": "assistant", "content": [
                    {"type": "image_url", "image_url": {"url": _data_uri(2048, 1024)}},
                ]},
            ],
        }
        stats = shrink_request_images(payload, session_id="s1")
        self.assertFalse(stats["changed"])
        self.assertEqual(payload["messages"][0]["content"][0]["image_url"]["url"],
                         "https://example.test/a.png")

    def test_string_content_is_ignored(self):
        payload = {"messages": [{"role": "user", "content": "just text"}]}
        self.assertFalse(shrink_request_images(payload)["changed"])

    def test_huge_base64_is_skipped(self):
        uri = "data:image/png;base64," + ("A" * (MAX_BASE64_BYTES + 4))
        payload = _openai_payload(uri)
        stats = shrink_request_images(payload, session_id="s1")
        self.assertFalse(stats["changed"])
        self.assertEqual(payload["messages"][1]["content"][1]["image_url"]["url"], uri)


if __name__ == "__main__":
    unittest.main()
