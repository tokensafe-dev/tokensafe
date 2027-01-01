"""Proxy stage 1.4: downscale oversized images in the user's own messages.

A screenshot is resent verbatim every turn, so a 4K image costs its vision
tokens once per request for as long as the conversation lives. The proxy
rewrites the image block in place (both dialects) so the client sees nothing
but a cheaper request. Fail-open: anything unexpected leaves the payload as it
was.

Only the user's own blocks are touched; tool-result media is handled by the
Tool Result Ledger, and assistant output never contains input images.
"""

import base64
import copy
import hashlib
import json
import os
import re
import threading
from collections import OrderedDict
from typing import Any, Dict, Optional

from tokensafe.binary_files import is_vision_mime
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
from tokensafe.image_downscale import estimate_vision_tokens, missing_decoder_hint, optimize_bytes


DEFAULT_MAX_EDGE = 1024

# Refuse to decode anything larger than this: a request image is a screenshot
# or a photo, and a multi-megabyte base64 block is either a pathological input
# or not worth the CPU in the request path.
MAX_BASE64_BYTES = 8 * 1024 * 1024

_OFF_VALUES = {"0", "off", "false", "no", "disabled", "none"}

_DATA_URI = re.compile(r"^data:([^;,]*);base64,(.*)$", re.DOTALL)


def max_edge_setting() -> int:
    """TOKENSAFE_PROXY_IMAGE_MAX_EDGE: pixels, or 0 when disabled."""
    raw = os.environ.get("TOKENSAFE_PROXY_IMAGE_MAX_EDGE")
    if raw is None:
        return DEFAULT_MAX_EDGE
    text = str(raw).strip().lower()
    if text in _OFF_VALUES:
        return 0
    try:
        value = int(text)
    except (TypeError, ValueError):
        return DEFAULT_MAX_EDGE
    return max(0, value)


def _shrink_data_uri(uri: str, max_edge: int) -> Optional[Dict[str, Any]]:
    """Downscale or convert a base64 data URI; None when it is left as it was.

    An image whose container no vision provider accepts (tiff/heic/avif) and
    that this machine cannot decode returns {"omitted": True}: the caller
    replaces the block with a text marker instead of forwarding a request the
    upstream rejects, or dropping the picture silently.
    """
    match = _DATA_URI.match(uri or "")
    if not match:
        return None
    mime = (match.group(1) or "image/png").strip().lower()
    encoded = match.group(2)
    if not encoded or len(encoded) > MAX_BASE64_BYTES:
        return None
    try:
        raw = base64.b64decode(encoded)
    except Exception:
        return None
    if not raw:
        return None
    # Note: do NOT run stateful visual_delta across replayed history messages here —
    # mutating prior turns' images poisons cross-session caches, drops bbox notes,
    # and breaks KV-cache prefixes.
    res = optimize_bytes(raw, max_edge=max_edge, mime=mime)
    if not (res.get("was_downscaled") or res.get("converted")):
        if not is_vision_mime(mime):
            return {"omitted": True, "mime": mime}
        return None
    new_b64 = base64.b64encode(res["data"]).decode("ascii")
    out_mime = res.get("mime") or mime
    return {
        "url": f"data:{out_mime};base64,{new_b64}",
        "mime": out_mime,
        "orig_mime": mime,
        "orig_tokens": int(res.get("orig_tokens") or estimate_vision_tokens(*(res.get("orig_dimensions") or (0, 0)))),
        "new_tokens": int(res.get("new_tokens") or 0),
        "orig_bytes": len(raw),
        "new_bytes": len(res["data"]),
    }


def _omitted_image_note(mime: str) -> str:
    """Text standing in for an image block the upstream cannot receive."""
    ext = "." + mime.split("/", 1)[1] if "/" in mime else mime
    return (
        f"[1 image block omitted: {mime} is not a format vision providers accept and "
        f"could not be converted here ({missing_decoder_hint(ext)}). "
        "You did not see this content.]"
    )


def _shrink_openai_block(block: Any, max_edge: int) -> Optional[Dict[str, Any]]:
    if not isinstance(block, dict) or block.get("type") != "image_url":
        return None
    holder = block.get("image_url")
    url = ""
    if isinstance(holder, str):
        url = holder
    elif isinstance(holder, dict):
        url = str(holder.get("url") or "")
    else:
        return None
    shrunk = _shrink_data_uri(url, max_edge)
    if not shrunk:
        return None
    if shrunk.get("omitted"):
        return shrunk
    if isinstance(holder, str):
        block["image_url"] = shrunk["url"]
    else:
        holder["url"] = shrunk["url"]
    return shrunk


def _shrink_anthropic_block(block: Any, max_edge: int) -> Optional[Dict[str, Any]]:
    if not isinstance(block, dict) or block.get("type") != "image":
        return None
    source = block.get("source")
    if not isinstance(source, dict) or source.get("type") != "base64":
        return None
    mime = str(source.get("media_type") or "image/png")
    data = str(source.get("data") or "")
    shrunk = _shrink_data_uri(f"data:{mime};base64,{data}", max_edge)
    if not shrunk:
        return None
    if shrunk.get("omitted"):
        return shrunk
    source["data"] = shrunk["url"].split(";base64,", 1)[1]
    source["media_type"] = shrunk["mime"]
    return shrunk


_CLAIMED_LOCK = threading.Lock()
_CLAIMED: "OrderedDict[str, None]" = OrderedDict()
_CLAIMED_MAX = 4096


def _first_time(session_id: str, block: Any) -> bool:
    """False for an image this session already reported: the client resends it every turn."""
    if not session_id:
        return True
    raw = json.dumps(block, sort_keys=True, default=str)
    key = hashlib.sha256(f"{session_id}\x00{raw}".encode("utf-8", "replace")).hexdigest()
    with _CLAIMED_LOCK:
        if key in _CLAIMED:
            _CLAIMED.move_to_end(key)
            return False
        _CLAIMED[key] = None
        while len(_CLAIMED) > _CLAIMED_MAX:
            _CLAIMED.popitem(last=False)
    return True


def shrink_request_images(
    payload: Dict[str, Any],
    session_id: str = "",
    max_edge: Optional[int] = None,
) -> Dict[str, Any]:
    """Downscale oversized user image blocks in ``payload['messages']`` in place.

    Returns {changed, images, orig_tokens, new_tokens, saved_tokens, details};
    the counts cover the images this session had not sent before.
    """
    stats: Dict[str, Any] = {
        "changed": False,
        "images": 0,
        "omitted": 0,
        "orig_tokens": 0,
        "new_tokens": 0,
        "saved_tokens": 0,
        "details": [],
    }
    edge = max_edge_setting() if max_edge is None else int(max_edge)
    if edge <= 0 or not isinstance(payload, dict):
        return stats
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return stats
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for index, block in enumerate(content):
            before = copy.deepcopy(block)
            try:
                shrunk = _shrink_openai_block(block, edge) or _shrink_anthropic_block(block, edge)
            except Exception:
                shrunk = None
            if not shrunk:
                continue
            fresh = _first_time(session_id, before)
            if shrunk.get("omitted"):
                # The block cannot travel: say so where the model will read it.
                content[index] = {"type": "text", "text": _omitted_image_note(shrunk["mime"])}
                stats["changed"] = True
                if not fresh:
                    continue
                stats["omitted"] += 1
                stats["details"].append({"omitted": True, "mime": shrunk["mime"]})
                continue
            stats["changed"] = True
            if not fresh:
                continue
            stats["images"] += 1
            stats["orig_tokens"] += shrunk["orig_tokens"]
            stats["new_tokens"] += shrunk["new_tokens"]
            stats["saved_tokens"] += max(0, shrunk["orig_tokens"] - shrunk["new_tokens"])
            stats["details"].append({
                "orig_bytes": shrunk["orig_bytes"],
                "new_bytes": shrunk["new_bytes"],
                "orig_tokens": shrunk["orig_tokens"],
                "new_tokens": shrunk["new_tokens"],
            })
    return stats
