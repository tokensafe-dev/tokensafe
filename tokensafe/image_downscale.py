"""
TokenSafe Vision Image Downscaler & Optimizer (v3.3.0).

Optimizes oversized screenshots and UI diagrams before LLM vision ingestion.
Downscales images exceeding max_edge (default: 1024px) while preserving aspect ratio,
text crispness, and leaving the original image file intact on disk.

Engines:
1. Pillow (PIL) - high-quality Lanczos resampling
2. macOS sips - zero-dependency built-in OS tool
3. ImageMagick (convert/magick) - headless Linux fallback
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import shutil
import hashlib
import subprocess
from typing import Dict, Any, Tuple, Optional
from tokensafe.paths import resolve_data_dir

from tokensafe.binary_files import (
    IMAGE_EXTENSIONS,
    IMAGE_MIME,
    OPTIONAL_IMAGE_MIME,
    VISION_MIME,
    image_mime_for,
    is_vision_mime,
)


# Container extensions that carry an image Pillow can read but no vision API
# accepts inline: the cache/delivery copy is written as PNG instead.
CONVERT_ON_DELIVERY = frozenset({".tif", ".tiff", ".heic", ".avif", ".bmp", ".ico"})

_PLUGINS_REGISTERED = False


def register_optional_decoders() -> None:
    """Register HEIF/AVIF decoders when pillow-heif is installed (once)."""
    global _PLUGINS_REGISTERED
    if _PLUGINS_REGISTERED:
        return
    _PLUGINS_REGISTERED = True
    try:
        import pillow_heif  # type: ignore
        pillow_heif.register_heif_opener()
    except Exception as _ts_exc:
        _ts_record_swallowed('image_downscale', _ts_exc)


def pillow_can_decode_ext(ext: str) -> bool:
    """True when the installed Pillow registers a decoder for `ext`."""
    try:
        register_optional_decoders()
        from PIL import Image
        Image.init()
        wanted = str(ext or "").lower().lstrip(".")
        registered = {str(e).lower().lstrip(".") for e in Image.OPEN}
        return wanted in registered
    except Exception:
        return False


def optional_decoder_available(ext: str) -> bool:
    """Decoder check for OPTIONAL_IMAGE_MIME formats (Pillow plugin or sips)."""
    ext = str(ext or "").lower()
    if pillow_can_decode_ext(ext):
        return True
    if ext == ".heic" and shutil.which("sips"):
        return True
    return False


def missing_decoder_hint(ext: str) -> str:
    """Actionable message for an image format this machine cannot decode."""
    ext = str(ext or "").lower()
    if ext in (".heic", ".heif", ".avif"):
        plugin = "pip install pillow-heif"
    elif ext in (".tif", ".tiff"):
        plugin = "pip install pillow"
    else:
        plugin = "pip install pillow"
    return (
        f"{ext} image cannot be decoded on this machine: install the decoder "
        f"({plugin}) or convert the file to PNG."
    )


def estimate_vision_tokens(width: int, height: int) -> int:
    """
    Estimates LLM vision token cost based on standard tile-based pricing
    (Anthropic Claude 3.5 Sonnet / OpenAI GPT-4o tile calculation).
    """
    if width <= 0 or height <= 0:
        return 0
    # Base tile calculation: 512x512 grid
    tiles_w = (width + 511) // 512
    tiles_h = (height + 511) // 512
    total_tiles = max(1, tiles_w * tiles_h)
    # 85 base tokens + 170 tokens per tile
    return 85 + (total_tiles * 170)


def _normalize_image_mode(img):
    """Normalize high-bit signed/float pixel modes to 8-bit without PIL.ImageMath.

    Guards against crafted mode-I TIFFs (e.g. INT32_MIN values; see
    CVE-2026-137940 / GHSA-rr9w-vmjp-9cg9). Never imports PIL.ImageMath.
    """
    if img.mode in ("I", "I;16", "I;16L", "I;16B", "F"):
        try:
            extrema = img.getextrema()
            if isinstance(extrema, tuple) and len(extrema) == 2:
                lo, hi = float(extrema[0]), float(extrema[1])
            else:
                lo, hi = 0.0, 255.0
            if hi > lo:
                scale = 255.0 / (hi - lo)
                img = img.point(lambda p, _lo=lo, _s=scale: max(0, min(255, int((float(p) - _lo) * _s))))
            else:
                img = img.point(lambda _p: 0)
            return img.convert("L")
        except Exception:
            return img.convert("RGB")
    return img


def _get_cache_dir() -> str:
    cache_dir = os.path.join(resolve_data_dir(), "cache", "images")
    os.makedirs(cache_dir, exist_ok=True)
    return cache_dir


def _read_dimensions_pillow(path: str) -> Optional[Tuple[int, int]]:
    try:
        from PIL import Image
        with Image.open(path) as img:
            return img.size  # (width, height)
    except Exception:
        return None


def _read_dimensions_sips(path: str) -> Optional[Tuple[int, int]]:
    try:
        res = subprocess.run(
            ["/usr/bin/sips", "-g", "pixelWidth", "-g", "pixelHeight", path],
            capture_output=True, text=True, timeout=5
        )
        if res.returncode == 0:
            w, h = 0, 0
            for line in res.stdout.splitlines():
                if "pixelWidth:" in line:
                    w = int(line.split(":")[-1].strip())
                elif "pixelHeight:" in line:
                    h = int(line.split(":")[-1].strip())
            if w > 0 and h > 0:
                return (w, h)
    except Exception as _ts_exc:
        _ts_record_swallowed('image_downscale', _ts_exc)
    return None


def _read_dimensions_imagemagick(path: str) -> Optional[Tuple[int, int]]:
    cmd = shutil.which("magick") or shutil.which("identify")
    if not cmd:
        return None
    try:
        args = [cmd, "identify"] if os.path.basename(cmd).startswith("magick") else [cmd]
        res = subprocess.run(
            [*args, "-format", "%w %h", path],
            capture_output=True, text=True, timeout=5
        )
        if res.returncode == 0:
            parts = res.stdout.strip().split()
            if len(parts) >= 2:
                w, h = int(parts[0]), int(parts[1])
                if w > 0 and h > 0:
                    return (w, h)
    except Exception as _ts_exc:
        _ts_record_swallowed('image_downscale', _ts_exc)
    return None


def get_image_dimensions(path: str) -> Optional[Tuple[int, int]]:
    dims = _read_dimensions_pillow(path)
    if dims:
        return dims
    if shutil.which("sips"):
        dims = _read_dimensions_sips(path)
        if dims:
            return dims
    dims = _read_dimensions_imagemagick(path)
    if dims:
        return dims
    return None


class ImageDownscaler:
    """Downscales images to save vision tokens without mutating original files."""

    @classmethod
    def optimize(
        cls,
        image_path: str,
        max_edge: int = 1024,
        cache_dir: Optional[str] = None,
        convert_large_png_to_jpeg: bool = True,
        region: Optional[Tuple[int, int, int, int]] = None,
    ) -> Dict[str, Any]:
        """
        Downscales an image if max(width, height) > max_edge.
        Returns metadata with optimized_path, saved_tokens, etc.
        """
        if not os.path.exists(image_path):
            return {
                "success": False,
                "error": f"Image file not found: {image_path}",
                "was_downscaled": False
            }

        ext = os.path.splitext(image_path)[1].lower()
        if ext not in IMAGE_EXTENSIONS:
            return {
                "success": False,
                "error": f"Unsupported image format: {ext}",
                "was_downscaled": False
            }

        if ext in OPTIONAL_IMAGE_MIME and not optional_decoder_available(ext):
            return {
                "success": False,
                "error": missing_decoder_hint(ext),
                "was_downscaled": False
            }

        dims = get_image_dimensions(image_path)
        if not dims:
            return {
                "success": True,
                "was_downscaled": False,
                "optimized_path": image_path,
                "note": "Could not inspect dimensions; using original file"
            }

        w, h = dims
        orig_bytes = os.path.getsize(image_path)

        # Explicit crop: (x, y, w, h) is applied before the edge limit, so a
        # dashboard corner costs the tokens of the corner, not of the page.
        region_box = None
        if region:
            try:
                rx, ry, rw, rh = (int(v) for v in region)
            except (TypeError, ValueError):
                rx = ry = rw = rh = 0
            if rw > 0 and rh > 0:
                rx = max(0, min(rx, max(0, w - 1)))
                ry = max(0, min(ry, max(0, h - 1)))
                rw = min(rw, w - rx)
                rh = min(rh, h - ry)
                if rw > 0 and rh > 0:
                    region_box = (rx, ry, rx + rw, ry + rh)
                    w, h = rw, rh

        orig_tokens = estimate_vision_tokens(w, h)
        orig_tokens = estimate_vision_tokens(w, h)

        # Formats a vision provider rejects inline (tiff/heic/avif/bmp) always
        # need a delivery copy in a supported MIME, even without a resize.
        needs_format_convert = ext in CONVERT_ON_DELIVERY

        if max(w, h) <= max_edge and not region_box and not needs_format_convert:
            return {
                "success": True,
                "was_downscaled": False,
                "converted": False,
                "original_path": image_path,
                "optimized_path": image_path,
                "dimensions": (w, h),
                "bytes": orig_bytes,
                "estimated_tokens": orig_tokens,
                "saved_tokens": 0
            }
        # Compute new dimensions maintaining aspect ratio (a crop that already
        # fits max_edge keeps its size but still needs its own output file).
        if max(w, h) <= max_edge:
            new_w, new_h = w, h
        elif w >= h:
            new_w = max_edge
            new_h = max(1, int(round(h * (max_edge / float(w)))))
        else:
            new_h = max_edge
            new_w = max(1, int(round(w * (max_edge / float(h)))))

        # Compute output cache path based on content hash and max_edge
        target_dir = cache_dir or _get_cache_dir()
        hasher = hashlib.sha256()
        with open(image_path, "rb") as f:
            while chunk := f.read(65536):
                hasher.update(chunk)
        hasher.update(str(max_edge).encode("utf-8"))
        if region_box:
            hasher.update(repr(region_box).encode("utf-8"))
        if ext in CONVERT_ON_DELIVERY:
            hasher.update(b"png")
        cache_key = hasher.hexdigest()[:16]
        out_ext = ".png" if ext in CONVERT_ON_DELIVERY else ext
        optimized_path = os.path.join(target_dir, f"{cache_key}{out_ext}")

        engine_used = None

        # 1. Try Pillow
        try:
            register_optional_decoders()
            from PIL import Image
            with Image.open(image_path) as img:
                if region_box:
                    img = img.crop(region_box)
                img = _normalize_image_mode(img)
                resample_filter = getattr(Image.Resampling, "LANCZOS", Image.LANCZOS if hasattr(Image, "LANCZOS") else 1)
                resized = img.resize((new_w, new_h), resample=resample_filter)
                opaque_large_png = (
                    convert_large_png_to_jpeg
                    and ext == ".png"
                    and orig_bytes > 250 * 1024
                    and resized.mode not in ("RGBA", "LA", "PA")
                    and "transparency" not in (img.info or {})
                )
                if opaque_large_png:
                    optimized_path = os.path.join(target_dir, f"{cache_key}.jpg")
                    if resized.mode != "RGB":
                        resized = resized.convert("RGB")
                    resized.save(optimized_path, format="JPEG", quality=80, optimize=True)
                else:
                    if ext in (".jpg", ".jpeg", ".bmp") and resized.mode in ("RGBA", "LA", "P"):
                        resized = resized.convert("RGB")
                    resized.save(optimized_path)
                engine_used = "pillow"
        except Exception:
            engine_used = None
        # 2. Try macOS sips if Pillow failed or was unavailable
        if not engine_used and not region_box and shutil.which("sips"):
            try:
                res = subprocess.run(
                    ["/usr/bin/sips", "-Z", str(max_edge), image_path, "--out", optimized_path],
                    capture_output=True, timeout=10
                )
                if res.returncode == 0 and os.path.exists(optimized_path):
                    engine_used = "sips"
            except Exception:
                engine_used = None

        # 3. Try ImageMagick
        if not engine_used and not region_box:
            magick_cmd = shutil.which("magick") or shutil.which("convert")
            if magick_cmd:
                try:
                    res = subprocess.run(
                        [magick_cmd, image_path, "-resize", f"{max_edge}x{max_edge}>", optimized_path],
                        capture_output=True, timeout=10
                    )
                    if res.returncode == 0 and os.path.exists(optimized_path):
                        engine_used = "imagemagick"
                except Exception:
                    engine_used = None

        if not engine_used or not os.path.exists(optimized_path):
            # Graceful fallback: return original image
            return {
                "success": True,
                "was_downscaled": False,
                "converted": False,
                "original_path": image_path,
                "original_path": image_path,
                "optimized_path": image_path,
                "dimensions": (w, h),
                "bytes": orig_bytes,
                "estimated_tokens": orig_tokens,
                "saved_tokens": 0,
                "note": "Downscaling engines unavailable; using original file"
            }

        new_bytes = os.path.getsize(optimized_path)
        new_tokens = estimate_vision_tokens(new_w, new_h)
        saved_tokens = max(0, orig_tokens - new_tokens)

        return {
            "success": True,
            "was_downscaled": new_w != w or new_h != h,
            "converted": ext in CONVERT_ON_DELIVERY,
            "cropped": bool(region_box),
            "engine": engine_used,
            "original_path": image_path,
            "optimized_path": optimized_path,
            "orig_dimensions": (w, h),
            "new_dimensions": (new_w, new_h),
            "orig_bytes": orig_bytes,
            "new_bytes": new_bytes,
            "orig_tokens": orig_tokens,
            "new_tokens": new_tokens,
            "saved_tokens": saved_tokens,
        }


def optimize_bytes(
    data: bytes,
    max_edge: int = 1024,
    mime: str = "",
    convert_large_png_to_jpeg: bool = True,
    region: Optional[Tuple[int, int, int, int]] = None,
) -> Dict[str, Any]:
    """Downscale (and optionally crop) an in-memory image (a proxied request's image block).

    Pillow only: the proxy must not spawn sips/magick per request. Fail-open:
    when Pillow is missing or the bytes cannot be decoded the original data is
    returned with ``was_downscaled: False``.
    """
    if not data:
        return {"success": False, "was_downscaled": False, "converted": False, "data": data, "mime": mime}
    try:
        import io
        from PIL import Image
    except Exception:
        return {"success": True, "was_downscaled": False, "converted": False, "data": data, "mime": mime, "note": "Pillow unavailable"}
    try:
        register_optional_decoders()
        with Image.open(io.BytesIO(data)) as img:
            orig_w, orig_h = img.size
            box = None
            if region:
                try:
                    rx, ry, rw, rh = (int(v) for v in region)
                except (TypeError, ValueError):
                    rx = ry = rw = rh = 0
                rx = max(0, min(rx, max(0, orig_w - 1)))
                ry = max(0, min(ry, max(0, orig_h - 1)))
                rw = min(rw, orig_w - rx)
                rh = min(rh, orig_h - ry)
                if rw > 0 and rh > 0:
                    box = (rx, ry, rx + rw, ry + rh)
            work = img.crop(box) if box else img
            w, h = work.size
            orig_tokens = estimate_vision_tokens(w, h)
            needs_resize = max(w, h) > max_edge
            detected = str(img.format or "").upper()
            src_mime = (mime or "").lower() or str(Image.MIME.get(detected, "")).lower()
            needs_convert = bool(src_mime) and not is_vision_mime(src_mime)
            if not needs_resize and not box and not needs_convert:
                return {"success": True, "was_downscaled": False, "converted": False, "data": data, "mime": mime,
                        "dimensions": (w, h), "orig_tokens": orig_tokens,
                        "new_tokens": orig_tokens, "saved_tokens": 0}
            if needs_resize and w >= h:
                new_w, new_h = max_edge, max(1, int(round(h * (max_edge / float(w)))))
            elif needs_resize:
                new_h, new_w = max_edge, max(1, int(round(w * (max_edge / float(h)))))
            else:
                new_w, new_h = w, h
            resample = getattr(Image.Resampling, "LANCZOS", Image.LANCZOS if hasattr(Image, "LANCZOS") else 1)
            resized = work.resize((new_w, new_h), resample=resample) if (new_w, new_h) != (w, h) else work
            src_mime = (mime or "").lower()
            if not src_mime:
                src_mime = detected.lower()
            fmt, out_mime = "PNG", "image/png"
            if src_mime in ("image/jpeg", "image/jpg"):
                fmt, out_mime = "JPEG", "image/jpeg"
                if resized.mode not in ("RGB", "L"):
                    resized = resized.convert("RGB")
            elif src_mime == "image/webp":
                fmt, out_mime = "WEBP", "image/webp"
            elif (src_mime == "image/png" and convert_large_png_to_jpeg
                  and len(data) > 250 * 1024
                  and resized.mode not in ("RGBA", "LA", "PA")
                  and "transparency" not in (img.info or {})):
                fmt, out_mime = "JPEG", "image/jpeg"
                if resized.mode != "RGB":
                    resized = resized.convert("RGB")
            buf = io.BytesIO()
            try:
                if fmt == "JPEG":
                    resized.save(buf, format=fmt, quality=80, optimize=True)
                else:
                    resized.save(buf, format=fmt)
            except Exception:
                if fmt == "PNG":
                    raise
                buf = io.BytesIO()
                resized.save(buf, format="PNG")
                fmt, out_mime = "PNG", "image/png"
            out = buf.getvalue()
            if not out or (len(out) >= len(data) and not box and not needs_convert):
                # Never hand back a "downscale" larger than the original.
                return {"success": True, "was_downscaled": False, "converted": False, "data": data, "mime": mime,
                        "dimensions": (w, h), "orig_tokens": orig_tokens,
                        "new_tokens": orig_tokens, "saved_tokens": 0}
            new_tokens = estimate_vision_tokens(new_w, new_h)
            return {
                "success": True, "was_downscaled": (new_w, new_h) != (w, h), "engine": "pillow",
                "converted": needs_convert, "orig_mime": src_mime,
                "cropped": bool(box), "data": out, "mime": out_mime,
                "orig_dimensions": (w, h), "dimensions": (new_w, new_h),
                "orig_tokens": orig_tokens, "new_tokens": new_tokens,
                "saved_tokens": max(0, orig_tokens - new_tokens),
                "orig_bytes": len(data), "new_bytes": len(out),
            }
    except Exception as exc:
        return {"success": True, "was_downscaled": False, "converted": False, "data": data, "mime": mime,
                "note": f"decode failed: {exc}"}


DELTA_TILE = 64
_SIG_SIDE = 8


def tile_signatures(data: bytes, tile: int = DELTA_TILE) -> Optional[Dict[str, Any]]:
    """Per-tile pixel signature of an in-memory image (Pillow only).

    Each tile is reduced to an 8x8 grayscale raster and hashed, so a tile
    counts as changed only when its visual content changed, not when the PNG
    encoder re-compressed the same pixels.
    """
    try:
        import io
        from PIL import Image
    except Exception:
        return None
    try:
        with Image.open(io.BytesIO(data)) as img:
            gray = img.convert("L")
            w, h = gray.size
            cols, rows = (w + tile - 1) // tile, (h + tile - 1) // tile
            sigs = []
            for row in range(rows):
                for col in range(cols):
                    box = (col * tile, row * tile, min(w, (col + 1) * tile), min(h, (row + 1) * tile))
                    cell = gray.crop(box).resize((_SIG_SIDE, _SIG_SIDE), Image.BILINEAR)
                    sigs.append(hashlib.sha1(cell.tobytes()).hexdigest()[:12])
            return {"width": w, "height": h, "tile": tile,
                    "cols": cols, "rows": rows, "sigs": sigs}
    except Exception:
        return None


def delta_bbox(
    prev: Optional[Dict[str, Any]],
    new: Optional[Dict[str, Any]],
    min_unchanged: float = 0.8,
) -> Dict[str, Any]:
    """Compare two tile_signatures() results and return the changed-tile bbox.

    A delta is offered only when the frames share dimensions and at least
    ``min_unchanged`` of the tiles are identical; otherwise the caller sends
    the whole frame.
    """
    if not prev or not new:
        return {"usable": False, "reason": "no signature"}
    same_shape = (
        prev.get("width"), prev.get("height"), prev.get("cols"), prev.get("rows"),
    ) == (new.get("width"), new.get("height"), new.get("cols"), new.get("rows"))
    if not same_shape:
        return {"usable": False, "reason": "dimensions changed"}
    a, b = prev.get("sigs") or [], new.get("sigs") or []
    total = len(a)
    if not total or total != len(b):
        return {"usable": False, "reason": "tile count mismatch"}
    changed = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
    if not changed:
        return {"usable": True, "changed_tiles": 0, "total_tiles": total,
                "unchanged_pct": 100.0, "bbox": None}
    unchanged_pct = 100.0 * (total - len(changed)) / total
    if unchanged_pct < min_unchanged * 100.0:
        return {"usable": False, "reason": "too many tiles changed",
                "changed_tiles": len(changed), "total_tiles": total,
                "unchanged_pct": unchanged_pct}
    cols, tile = int(new["cols"]), int(new["tile"])
    width, height = int(new["width"]), int(new["height"])
    xs = [i % cols for i in changed]
    ys = [i // cols for i in changed]
    x0, x1 = min(xs) * tile, min(width, (max(xs) + 1) * tile)
    y0, y1 = min(ys) * tile, min(height, (max(ys) + 1) * tile)
    return {
        "usable": True,
        "changed_tiles": len(changed),
        "total_tiles": total,
        "unchanged_pct": unchanged_pct,
        "bbox": (x0, y0, x1 - x0, y1 - y0),
    }
