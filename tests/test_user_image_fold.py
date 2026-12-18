"""User-attached images age out of the recent window into text anchors."""

import base64
import io
import os
import struct
import sys
import unittest
import zlib
from unittest.mock import patch

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:  # pragma: no cover
    Image = None
    HAS_PIL = False

from tokensafe.result_ledger import FOLD_MARKER, fold_user_images


def _minimal_png(w: int, h: int, rgb=(10, 20, 30)) -> bytes:
    """A valid solid-colour PNG built with stdlib only (no Pillow needed)."""
    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xffffffff))
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def _anthropic_image(w: int = 64, h: int = 64) -> dict:
    data = base64.b64encode(_minimal_png(w, h)).decode("ascii")
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}


def _openai_image(w: int = 64, h: int = 64) -> dict:
    block = _anthropic_image(w, h)
    url = f"data:image/png;base64,{block['source']['data']}"
    return {"type": "image_url", "image_url": {"url": url}}


def _messages(old_block, tail=6):
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": [
            {"type": "text", "text": "look at this screenshot"},
            old_block,
        ]},
        {"role": "assistant", "content": "I see it"},
    ]
    for i in range(tail):
        msgs.append({"role": "user", "content": f"follow-up {i}"})
    return msgs


class FoldUserImagesTest(unittest.TestCase):
    def test_aged_anthropic_image_is_folded_to_anchor(self):
        msgs = _messages(_anthropic_image())
        out, stats = fold_user_images(msgs, record_metrics=False, force_fold=True)
        self.assertEqual(stats["folded"], 1)
        self.assertGreater(stats["saved_tokens"], 0)
        blocks = out[1]["content"]
        self.assertEqual(blocks[0]["type"], "text")
        self.assertEqual(blocks[0]["text"], "look at this screenshot")
        anchor = blocks[1]["text"]
        self.assertTrue(anchor.startswith(FOLD_MARKER))
        self.assertIn("image", anchor)
        self.assertIn("64x64", anchor)
        self.assertIn("re-attach to view", anchor)
        self.assertNotIn("source", blocks[1])

    def test_aged_openai_image_is_folded(self):
        msgs = _messages(_openai_image())
        out, stats = fold_user_images(msgs, record_metrics=False, force_fold=True)
        self.assertEqual(stats["folded"], 1)
        self.assertTrue(out[1]["content"][1]["text"].startswith(FOLD_MARKER))

    def test_recent_image_is_not_folded(self):
        msgs = [
            {"role": "user", "content": [_anthropic_image()]},
            {"role": "assistant", "content": "ok"},
        ]
        out, stats = fold_user_images(msgs, keep_recent=6, record_metrics=False, force_fold=True)
        self.assertEqual(stats["folded"], 0)
        self.assertIs(out[0]["content"][0]["type"], "image")

    def test_idempotent_on_second_pass(self):
        msgs = _messages(_anthropic_image())
        out, stats = fold_user_images(msgs, record_metrics=False, force_fold=True)
        self.assertEqual(stats["folded"], 1)
        again, stats2 = fold_user_images(out, record_metrics=False, force_fold=True)
        self.assertEqual(stats2["folded"], 0)
        self.assertEqual(len(again[1]["content"]), 2)

    def test_off_switch_leaves_images(self):
        msgs = _messages(_anthropic_image())
        with patch.dict(os.environ, {"TOKENSAFE_FOLD_USER_IMAGES": "0"}):
            out, stats = fold_user_images(msgs, record_metrics=False, force_fold=True)
        self.assertEqual(stats["folded"], 0)
        self.assertEqual(out[1]["content"][1]["type"], "image")

    def test_frozen_prefix_is_not_touched(self):
        msgs = _messages(_anthropic_image())
        out, stats = fold_user_images(msgs, record_metrics=False, force_fold=True, frozen_from=2)
        self.assertEqual(stats["folded"], 0)
        self.assertEqual(out[1]["content"][1]["type"], "image")

    def test_assistant_images_are_not_folded(self):
        msgs = [
            {"role": "assistant", "content": [_anthropic_image()]},
            {"role": "user", "content": "x"},
        ] * 4
        out, stats = fold_user_images(msgs, keep_recent=2, record_metrics=False, force_fold=True)
        self.assertEqual(stats["folded"], 0)

    def test_roi_gate_defers_warm_prefix_rewrite(self):
        # A very large suffix + warm cache makes the cache break costlier than
        # the saving, so the fold is deferred rather than paid for.
        image = _anthropic_image()
        msgs = [{"role": "user", "content": [image]}]
        for i in range(40):
            msgs.append({"role": "user", "content": "the cached conversation " * 400})
        out, stats = fold_user_images(
            msgs, keep_recent=2, model="claude-sonnet-4", cache_warm=True,
            record_metrics=False, remaining_turns=2,
        )
        self.assertEqual(stats["folded"], 0)
        self.assertTrue(stats["deferred_roi"])

    def test_dims_are_read_without_pillow(self):
        # The anchor must still carry 64x64 on installs without Pillow
        # (the CI 3.10 job has none).
        data = _anthropic_image()["source"]["data"]
        from tokensafe.result_ledger import _user_image_dims
        with patch.dict(sys.modules, {"PIL": None, "PIL.Image": None}):
            self.assertEqual(_user_image_dims("data:image/png;base64," + data), "64x64")


if __name__ == "__main__":
    unittest.main()
