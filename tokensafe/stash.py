"""
TokenSafe Reversible Hash Stash (v3.3.0).

Stores raw tool, command, MCP, and file content folded or truncated by TokenSafe.
Each folded block is tagged with an 8-character deterministic hex hash:
    [TokenSafe folded: #a1b2c3d4 (184 lines omitted) — call run_helper(action="expand", hash="a1b2c3d4") to restore raw content; a large block comes back paged — pass offset/limit]

Any agent or developer can immediately restore the exact original bytes via:
- MCP tool: run_helper(action="expand", hash="a1b2c3d4")
- CLI: tokensafe expand-ref a1b2c3d4
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
import json
import time
import hashlib
import threading
from typing import Tuple, Optional, Dict, Any

from tokensafe.paths import resolve_data_dir
from tokensafe.repo_layout import split_lines

STASH_DIRNAME = "stash"
MAX_STASH_CHARS = 5 * 1024 * 1024  # Cap single artifact at 5 MB
DEFAULT_MAX_AGE_DAYS = 7
DEFAULT_MAX_TOTAL_MB = 50
_HASH_PATTERN = re.compile(r"#?([0-9a-fA-F]{8,32})\b")
_LAST_CLEANUP_TS = 0.0


def get_stash_dir() -> str:
    """Returns absolute path to the active stash directory."""
    d = os.path.join(resolve_data_dir(), STASH_DIRNAME)
    os.makedirs(d, exist_ok=True)
    return d


def compute_hash(text: str) -> Tuple[str, str]:
    """Returns (hash8, sha256) for content."""
    sha = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
    return sha[:8], sha


def stash_block(content: str, source: str = "tool") -> Tuple[str, str]:
    """
    Saves raw content to the local stash directory and returns (hash8, fold_marker).
    """
    global _LAST_CLEANUP_TS
    if not content:
        return "", ""

    hash8, full_sha = compute_hash(content)
    lines_count = len(content.splitlines())
    chars_count = len(content)

    marker = (
        f"[TokenSafe folded: #{hash8} ({lines_count} lines / {chars_count} chars omitted) "
        f"— call run_helper(action=\"expand\", hash=\"{hash8}\") to restore raw content; a large block comes back paged — pass offset/limit]"
    )

    if chars_count > MAX_STASH_CHARS:
        # Don't exhaust local disk on massive blobs > 5MB — and don't advertise
        # a restore path that would dead-end: without the stored file,
        # expand_ref would return None ("not found or expired").
        honest_marker = (
            f"[TokenSafe folded: #{hash8} ({lines_count} lines / {chars_count} chars omitted) "
            f"— content exceeds the 5 MB stash cap and was not archived]"
        )
        return hash8, honest_marker

    try:
        stash_dir = get_stash_dir()
        hash_key = hash8
        path = os.path.join(stash_dir, f"{hash_key}.json")
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as ef:
                    existing = json.load(ef)
                if isinstance(existing, dict) and existing.get("sha256") and existing["sha256"] != full_sha:
                    hash_key = full_sha[:16]
                    path = os.path.join(stash_dir, f"{hash_key}.json")
            except Exception as _ts_exc:
                _ts_record_swallowed('stash', _ts_exc)

        if not os.path.exists(path):
            payload = {
                "hash": hash_key,
                "sha256": full_sha,
                "timestamp": int(time.time()),
                "source": source,
                "lines": lines_count,
                "chars": chars_count,
                "content": content,
            }
            tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
            _fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(_fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp_path, path)

        if hash_key != hash8:
            marker = (
                f"[TokenSafe folded: #{hash_key} ({lines_count} lines / {chars_count} chars omitted) "
                f"— call run_helper(action=\"expand\", hash=\"{hash_key}\") to restore raw content; a large block comes back paged — pass offset/limit]"
            )

        # Trigger passive cleanup once per hour
        now = time.time()
        if now - _LAST_CLEANUP_TS > 3600.0:
            _LAST_CLEANUP_TS = now
            cleanup_old_stashes()
        return hash_key, marker
    except Exception:
        err_marker = (
            f"[TokenSafe folded: #{hash8} ({lines_count} lines / {chars_count} chars omitted) "
            f"— stash write failed; raw content unavailable for restore]"
        )
        return hash8, err_marker


def retrieve_block(hash_or_marker: str) -> Optional[str]:
    """
    Retrieves full raw content by 8-character hex hash or by a fold marker string.
    Returns None if not found or corrupted.
    """
    if not hash_or_marker:
        return None

    clean_str = str(hash_or_marker).strip()
    match = _HASH_PATTERN.search(clean_str)
    if not match:
        return None

    hash8 = match.group(1).lower()
    stash_dir = get_stash_dir()
    path = os.path.join(stash_dir, f"{hash8}.json")

    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and "content" in data:
                return data["content"]
        except Exception as _ts_exc:
            _ts_record_swallowed('stash', _ts_exc)

    # Fallback to tool_ledger (legacy 16-char ledger files)
    try:
        ledger_dir = os.path.join(resolve_data_dir(), "tool_ledger")
        if os.path.isdir(ledger_dir):
            for fname in os.listdir(ledger_dir):
                if fname.startswith(hash8) and fname.endswith(".json"):
                    with open(os.path.join(ledger_dir, fname), "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict) and "content" in data:
                        return data["content"]
    except Exception as _ts_exc:
        _ts_record_swallowed('stash', _ts_exc)

    return None


def retrieve_block_page(
    hash_or_marker: str,
    offset: int = 0,
    limit: Optional[int] = None,
) -> Tuple[Optional[str], int, int]:
    """Returns ``(page, total_lines, total_chars)`` for a stashed block.

    ``offset`` is a 0-based line index and ``limit`` caps the returned lines.
    With no paging the exact original bytes come back (trailing newline
    preserved), so the plain restore path can never corrupt content.
    """
    content = retrieve_block(hash_or_marker)
    if content is None:
        return None, 0, 0
    lines = split_lines(content)
    total_lines = len(lines)
    total_chars = len(content)

    try:
        start = max(0, int(offset or 0))
    except (TypeError, ValueError):
        start = 0
    if limit is None and start == 0:
        return content, total_lines, total_chars
    if start >= total_lines:
        return "", total_lines, total_chars
    if limit is None:
        end = total_lines
    else:
        try:
            span = max(1, int(limit))
        except (TypeError, ValueError):
            span = total_lines - start
        end = min(total_lines, start + span)

    page = "\n".join(lines[start:end])
    if page and content.endswith("\n"):
        page += "\n"
    return page, total_lines, total_chars


# Alias for expand_ref
expand_ref = retrieve_block


def cleanup_old_stashes(
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    max_total_mb: int = DEFAULT_MAX_TOTAL_MB,
) -> int:
    """
    Prunes files older than max_age_days or when total stash size exceeds max_total_mb.
    Returns number of pruned files.
    """
    pruned = 0
    try:
        stash_dir = get_stash_dir()
        if not os.path.isdir(stash_dir):
            return 0

        now = time.time()
        max_age_seconds = max_age_days * 86400
        entries = []
        total_size = 0

        for fname in os.listdir(stash_dir):
            if ".tmp." in fname:
                fpath = os.path.join(stash_dir, fname)
                try:
                    if (now - os.path.getmtime(fpath)) > 300:
                        os.remove(fpath)
                        pruned += 1
                except OSError:
                    pass
                continue
            if not fname.endswith(".json"):
                continue
            fpath = os.path.join(stash_dir, fname)
            try:
                st = os.stat(fpath)
                entries.append((fpath, st.st_mtime, st.st_size))
                total_size += st.st_size
            except OSError:
                continue

        # 1. Prune by age
        remaining = []
        for fpath, mtime, size in entries:
            if (now - mtime) > max_age_seconds:
                try:
                    os.remove(fpath)
                    pruned += 1
                    total_size -= size
                except OSError:
                    remaining.append((fpath, mtime, size))
            else:
                remaining.append((fpath, mtime, size))

        # 2. Prune by total size if still over limit
        max_bytes = max_total_mb * 1024 * 1024
        if total_size > max_bytes:
            # Sort by mtime ascending (oldest first)
            remaining.sort(key=lambda x: x[1])
            for fpath, _, size in remaining:
                if total_size <= (max_bytes * 0.8):
                    break
                try:
                    os.remove(fpath)
                    pruned += 1
                    total_size -= size
                except OSError:
                    pass
    except Exception as _ts_exc:
        _ts_record_swallowed('stash', _ts_exc)

    return pruned
