"""TokenSafe Semantic Delta & Line-Coverage Subtraction for File Re-Reads.

1. Coverage subtraction: if `start_line..end_line` partially overlaps ranges
   already delivered in this session (same file SHA), return ONLY the unread
   gap lines + a 1-line pointer to the previously delivered range.
2. Post-edit semantic delta: if a file was previously seen and edited slightly
   (<30% changed and <60 changed lines), return a compact unified diff against
   the prior seen snapshot instead of resending 1,000 unchanged lines.

Pure Python stdlib. Kill switch: `TOKENSAFE_DELTA_READ=0`.
"""
from __future__ import annotations

import difflib
import hashlib
import os
import threading
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.repo_layout import split_lines
from tokensafe.stash import stash_block
from tokensafe.tokenizer import count_tokens

_MAX_SNAPSHOTS = 128
_MAX_SNAPSHOT_BYTES = 256 * 1024
_LOCK = threading.Lock()
_SNAPSHOTS: "OrderedDict[Tuple[str, str], Tuple[str, str, List[Tuple[int, int]]]]" = OrderedDict()


def delta_read_enabled() -> bool:
    return os.environ.get("TOKENSAFE_DELTA_READ", "1").strip().lower() not in ("0", "false", "no", "off")


def reset_delta_cache(session_id: str = "") -> None:
    with _LOCK:
        if not session_id:
            _SNAPSHOTS.clear()
        else:
            for k in [k for k in _SNAPSHOTS if k[0] == session_id]:
                _SNAPSHOTS.pop(k, None)


def record_delivered_slice(
    session_id: str,
    abs_path: str,
    full_text: str,
    start_line: int,
    end_line: int,
) -> None:
    if not abs_path or not full_text or len(full_text.encode("utf-8", errors="ignore")) > _MAX_SNAPSHOT_BYTES:
        return
    sha = hashlib.sha256(full_text.encode("utf-8", errors="replace")).hexdigest()
    key = (str(session_id or "default"), os.path.normcase(os.path.realpath(abs_path)))
    lo, hi = max(1, int(start_line)), max(1, int(end_line))
    if hi < lo:
        return
    with _LOCK:
        prev = _SNAPSHOTS.get(key)
        if prev and prev[0] == sha:
            ranges = list(prev[2]) + [(lo, hi)]
        else:
            ranges = [(lo, hi)]
        _SNAPSHOTS[key] = (sha, full_text, _merge_ranges(ranges))
        _SNAPSHOTS.move_to_end(key)
        while len(_SNAPSHOTS) > _MAX_SNAPSHOTS:
            _SNAPSHOTS.popitem(last=False)


def _merge_ranges(ranges: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    if not ranges:
        return []
    ordered = sorted(ranges)
    merged = [ordered[0]]
    for lo, hi in ordered[1:]:
        plo, phi = merged[-1]
        if lo <= phi + 1:
            merged[-1] = (plo, max(phi, hi))
        else:
            merged.append((lo, hi))
    return merged[-16:]


def subtract_covered_ranges(
    session_id: str,
    abs_path: str,
    full_text: str,
    start_line: int,
    end_line: int,
) -> Optional[Dict[str, Any]]:
    """Return unread sub-ranges if requested span overlaps already-delivered lines."""
    if not delta_read_enabled() or not abs_path or not full_text:
        return None
    sha = hashlib.sha256(full_text.encode("utf-8", errors="replace")).hexdigest()
    key = (str(session_id or "default"), os.path.normcase(os.path.realpath(abs_path)))
    with _LOCK:
        prev = _SNAPSHOTS.get(key)
    if not prev or prev[0] != sha:
        return None
    lines = split_lines(full_text)
    if not lines:
        return None
    covered = prev[2]
    req_lo = max(1, min(len(lines), int(start_line)))
    req_hi = max(1, min(len(lines), int(end_line)))
    if req_hi < req_lo:
        return None
    unread: List[Tuple[int, int]] = []
    cur = req_lo
    for clo, chi in covered:
        if chi < cur:
            continue
        if clo > req_hi:
            break
        if clo > cur:
            unread.append((cur, min(req_hi, clo - 1)))
        cur = max(cur, chi + 1)
        if cur > req_hi:
            break
    if cur <= req_hi:
        unread.append((cur, req_hi))
    total_req = req_hi - req_lo + 1
    total_unread = sum(b - a + 1 for a, b in unread)
    if total_unread >= total_req:
        return None
    name = os.path.basename(abs_path)
    if not unread:
        return {
            "kind": "full_pointer",
            "saved_lines": total_req,
            "text": f"// [TokenSafe: {name} L{req_lo}-L{req_hi} unchanged in session context; pass force_full=true to re-read]",
        }
    parts = [f"// [TokenSafe Coverage Subtraction: {name} — omitted {total_req - total_unread} already-read line(s); unread slice(s) below]"]
    for lo, hi in unread:
        parts.append(f"// --- L{lo}-L{hi} ---")
        parts.extend(lines[lo - 1 : hi])
    return {
        "kind": "partial_delta",
        "saved_lines": total_req - total_unread,
        "unread_ranges": unread,
        "text": "\n".join(parts),
    }


def compute_post_edit_delta(
    session_id: str,
    abs_path: str,
    new_text: str,
    *,
    max_changed_ratio: float = 0.30,
    max_changed_lines: int = 60,
) -> Optional[Dict[str, Any]]:
    """Return compact unified diff against last-read snapshot if edit was small."""
    if not delta_read_enabled() or not abs_path or not new_text:
        return None
    if len(new_text.encode("utf-8", errors="ignore")) > _MAX_SNAPSHOT_BYTES:
        return None
    new_sha = hashlib.sha256(new_text.encode("utf-8", errors="replace")).hexdigest()
    key = (str(session_id or "default"), os.path.normcase(os.path.realpath(abs_path)))
    with _LOCK:
        prev = _SNAPSHOTS.get(key)
    if not prev or prev[0] == new_sha:
        return None
    old_lines = split_lines(prev[1])
    # Require full-file prior coverage before computing a post-edit whole-file delta.
    _cov = prev[2] or []
    if not _cov or _cov[0][0] > 1 or _cov[-1][1] < len(old_lines):
        return None
    new_lines = split_lines(new_text)
    if len(new_lines) < 40:
        return None
    diff_lines = list(difflib.unified_diff(
        old_lines, new_lines,
        fromfile=f"prev/{os.path.basename(abs_path)}",
        tofile=f"curr/{os.path.basename(abs_path)}",
        n=2, lineterm="",
    ))
    adds = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    dels = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    changed = adds + dels
    if changed == 0 or changed > max_changed_lines or (changed / float(max(1, len(new_lines)))) > max_changed_ratio:
        return None
    orig_tok = count_tokens(new_text)
    header = f"// [TokenSafe Post-Edit Delta: +{adds}/-{dels} lines in {os.path.basename(abs_path)} vs last read; force_full=true for full file]"
    preview_body = "\n".join([header] + diff_lines)
    if count_tokens(preview_body) + 32 >= orig_tok * 0.70:
        return None
    _, marker = stash_block(new_text, source=f"delta:{os.path.basename(abs_path)}")
    body = preview_body + "\n" + marker
    new_tok = count_tokens(body)
    if new_tok >= orig_tok * 0.70:
        return None
    return {
        "adds": adds,
        "dels": dels,
        "orig_tokens": orig_tok,
        "new_tokens": new_tok,
        "text": body,
    }
