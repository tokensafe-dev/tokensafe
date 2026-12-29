"""Adaptive Visual Perceptual-Delta Compactor (stdlib-first, Pillow optional).

Compares consecutive screenshots in a session: when < 15% of the image area
changed, returns a cropped changed bounding box (+ margin) and a 1-line note
(`[Visual Delta: 6% screen changed at (x,y,w,h); unchanged regions omitted]`).
Pure Python stdlib supports uncompressed BMP/PPM and PNG signature/dimensions;
Pillow (optional accelerator) unlocks pixel-exact delta cropping for PNG/JPEG/WEBP.
Fail-open everywhere. Kill switch: `TOKENSAFE_VISUAL_DELTA=0`.
"""
from __future__ import annotations

import hashlib
import io
import os
import struct
import threading
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple

from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

_MAX_SESSION_IMAGES = 32
_MAX_CACHE_BYTES = 32 * 1024 * 1024
_DEFAULT_MAX_CHANGE_RATIO = 0.15
_DEFAULT_MARGIN_PX = 16
_LOCK = threading.Lock()
_PREV_IMAGES: "OrderedDict[Tuple[str, str], Tuple[str, bytes]]" = OrderedDict()


def visual_delta_enabled() -> bool:
    return os.environ.get("TOKENSAFE_VISUAL_DELTA", "1").strip().lower() not in ("0", "false", "no", "off")


def reset_visual_delta_cache(session_id: str = "") -> None:
    with _LOCK:
        if not session_id:
            _PREV_IMAGES.clear()
        else:
            for k in [k for k in _PREV_IMAGES if k[0] == session_id]:
                _PREV_IMAGES.pop(k, None)


def _image_dimensions_stdlib(data: bytes) -> Optional[Tuple[int, int]]:
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return (int(w), int(h)) if w > 0 and h > 0 else None
    if len(data) >= 26 and data[:2] == b"BM":
        w, h = struct.unpack("<ii", data[18:26])
        return (abs(int(w)), abs(int(h))) if w != 0 and h != 0 else None
    return None


def compute_visual_delta(
    image_bytes: bytes,
    *,
    session_id: str = "default",
    source_key: str = "screen",
    max_change_ratio: float = _DEFAULT_MAX_CHANGE_RATIO,
    margin_px: int = _DEFAULT_MARGIN_PX,
) -> Dict[str, Any]:
    """Compare `image_bytes` against prior frame in `(session_id, source_key)`.

    Returns dict `{changed: bool, identical: bool, cropped: bool, bytes: bytes,
    note: str, change_ratio: float, bbox: Optional[Tuple[int,int,int,int]],
    saved_ratio: float}`.
    """
    if not visual_delta_enabled() or not image_bytes:
        return {
            "changed": True, "identical": False, "cropped": False,
            "bytes": image_bytes, "note": "", "change_ratio": 1.0,
            "bbox": None, "saved_ratio": 0.0,
        }

    key = (str(session_id or "default"), str(source_key or "screen"))
    cur_sha = hashlib.sha256(image_bytes).hexdigest()
    with _LOCK:
        prev = _PREV_IMAGES.get(key)
        if len(image_bytes) <= _MAX_CACHE_BYTES:
            _PREV_IMAGES[key] = (cur_sha, image_bytes)
            _PREV_IMAGES.move_to_end(key)
            while len(_PREV_IMAGES) > _MAX_SESSION_IMAGES or sum(len(v[1]) for v in _PREV_IMAGES.values()) > _MAX_CACHE_BYTES:
                _PREV_IMAGES.popitem(last=False)

    if prev is None:
        return {
            "changed": True, "identical": False, "cropped": False,
            "bytes": image_bytes, "note": "", "change_ratio": 1.0,
            "bbox": None, "saved_ratio": 0.0,
        }

    prev_sha, prev_bytes = prev
    if cur_sha == prev_sha:
        return {
            "changed": False, "identical": True, "cropped": False,
            "bytes": b"", "change_ratio": 0.0, "bbox": None, "saved_ratio": 1.0,
            "note": f"[Visual Delta: identical to previous frame (sha256:{cur_sha[:8]}); image omitted]",
        }

    # Optional Pillow pixel-exact diff + bounding-box crop.
    try:
        from PIL import Image, ImageChops  # type: ignore[import-not-found]
        _prev_max_px = getattr(Image, "MAX_IMAGE_PIXELS", None)
        _safe_max_px = 40_000_000
        if _prev_max_px is None or _prev_max_px > _safe_max_px:
            Image.MAX_IMAGE_PIXELS = _safe_max_px
        try:
            with Image.open(io.BytesIO(prev_bytes)) as raw_prev, Image.open(io.BytesIO(image_bytes)) as raw_cur:
                if (
                    getattr(raw_prev, "n_frames", 1) > 1
                    or getattr(raw_cur, "n_frames", 1) > 1
                    or raw_prev.mode in ("RGBA", "LA", "PA")
                    or raw_cur.mode in ("RGBA", "LA", "PA")
                ):
                    raise ImportError("skip animated/alpha visual delta")
                im_prev = raw_prev.convert("RGB")
                im_cur = raw_cur.convert("RGB")
        finally:
            if _prev_max_px is None or _prev_max_px > _safe_max_px:
                Image.MAX_IMAGE_PIXELS = _prev_max_px
        if im_prev.size == im_cur.size and im_cur.size[0] > 0 and im_cur.size[1] > 0:
            diff = ImageChops.difference(im_prev, im_cur)
            # Check all RGB channels (luminance misses pure-blue edits).
            r_b, g_b, b_b = diff.split()
            ch_max = ImageChops.lighter(ImageChops.lighter(r_b, g_b), b_b)
            mask = ch_max.point(lambda v: 255 if v > 10 else 0)
            bbox = mask.getbbox()
            if bbox is None:
                return {
                    "changed": False, "identical": True, "cropped": False,
                    "bytes": b"", "change_ratio": 0.0, "bbox": None, "saved_ratio": 1.0,
                    "note": f"[Visual Delta: perceptually unchanged from previous frame (sha256:{cur_sha[:8]})]",
                }
            w, h = im_cur.size
            x0, y0, x1, y1 = bbox
            area_ratio = ((x1 - x0) * (y1 - y0)) / float(w * h)
            if area_ratio < max_change_ratio:
                cx0 = max(0, x0 - margin_px)
                cy0 = max(0, y0 - margin_px)
                cx1 = min(w, x1 + margin_px)
                cy1 = min(h, y1 + margin_px)
                cropped_im = im_cur.crop((cx0, cy0, cx1, cy1))
                buf = io.BytesIO()
                cropped_im.save(buf, format="PNG", optimize=True)
                out_bytes = buf.getvalue()
                pct = max(0.1, round(area_ratio * 100.0, 1))
                return {
                    "changed": True, "identical": False, "cropped": True,
                    "bytes": out_bytes, "change_ratio": round(area_ratio, 4),
                    "bbox": (cx0, cy0, cx1 - cx0, cy1 - cy0),
                    "saved_ratio": round(max(0.0, 1.0 - area_ratio), 4),
                    "note": f"[Visual Delta: {pct}% screen changed at ({cx0},{cy0},{cx1 - cx0},{cy1 - cy0}); unchanged regions omitted]",
                }
    except ImportError:
        pass
    except Exception as exc:
        _ts_record_swallowed("format_parsers.visual_delta", exc)

    # Pure-stdlib byte-band delta fallback (supports BMP/raw dimensions reporting).
    dims = _image_dimensions_stdlib(image_bytes)
    note = ""
    if dims and dims == _image_dimensions_stdlib(prev_bytes):
        min_len = min(len(prev_bytes), len(image_bytes))
        if min_len > 0:
            diff_bytes = sum(1 for a, b in zip(prev_bytes[:min_len], image_bytes[:min_len]) if a != b)
            ratio = diff_bytes / float(min_len)
            if ratio < 0.05:
                note = f"[Visual Delta: ~{ratio * 100:.1f}% bytes changed ({dims[0]}x{dims[1]})]"
    return {
        "changed": True, "identical": False, "cropped": False,
        "bytes": image_bytes, "note": note, "change_ratio": 1.0,
        "bbox": None, "saved_ratio": 0.0,
    }
