"""Deterministic Ingress Tail Compaction for TokenSafe HTTP Proxy (Stage 1.35).

Compacts fresh, oversized ``role: "tool"`` results BEFORE they hit the LLM for
the first time — zero wasted cache-write and zero warm KV-cache breaks.

KV-cache invariant:
- Each ``sha256(tool_name + "\\0" + raw_text)`` maps deterministically to one
  compacted payload stored in a bounded LRU cache (optionally persisted to
  ``resolve_data_dir()/ingress_cache.json`` with 24h TTL so proxy restarts stay
  prefix-stable).
- On subsequent turns when the client replays the raw history, cache hits
  substitute the exact byte-identical compacted string.
- On cache misses, messages strictly inside the frozen warm prefix
  (``idx < frozen_from``) are NEVER mutated.

Kill switch: ``TOKENSAFE_PROXY_INGRESS_COMPACT=0`` (default ON).
"""
from __future__ import annotations

from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
from collections import OrderedDict
import hashlib
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.atomic_io import write_text_atomic
from tokensafe.history_compactor import _arg_value, _PATH_KEYS
from tokensafe.paths import resolve_data_dir
from tokensafe.stash import stash_block
from tokensafe.tokenizer import count_tokens

CACHE_FILENAME = "ingress_cache.json"
CACHE_MAX_ENTRIES = 1024
CACHE_TTL_S = 24 * 3600.0
DEFAULT_MIN_CHARS = 1600
DEFAULT_MIN_SAVED_TOKENS = 200
DEFAULT_MAX_RATIO = 0.70
DEFAULT_NATIVE_READ_MIN_LINES = 500

_SKIP_MARKERS = (
    "[TokenSafe ",
    "[TokenSafe:",
    "// [TOCP",
    "// [OUMV",
    "// [TS:",
    "[Diff Slicer:",
)

_NATIVE_READ_TOOLS = frozenset({"Read", "read_file", "view_file", "cat"})
_RANGE_ARG_KEYS = ("offset", "limit", "start_line", "end_line", "StartLine", "EndLine")
_CODE_EXTS = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".go", ".java", ".rs", ".c", ".h", ".cpp", ".hpp", ".cc", ".cxx",
    ".cs", ".php", ".kt", ".kts", ".swift", ".gd",
})
_UNIFIED_DIFF_RE = re.compile(r"^diff --git\s+|^@@\s+-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@", re.MULTILINE)
_TEST_OUTPUT_RE = re.compile(
    r"(?:===+\s*FAILURES\s*===+|FAILED\s+\S+|---\s+FAIL:\s+\S+|"
    r"AssertionError|Traceback \(most recent call last\)|"
    r"FAIL\s+\S+\.(?:test|spec)\.|Test Files\s+\d+\s+failed|"
    r"test result:\s*FAILED)",
    re.IGNORECASE,
)

_CACHE_LOCK = threading.Lock()
_CACHE: "OrderedDict[str, Tuple[float, str]]" = OrderedDict()
_CACHE_LOADED_DIR: Optional[str] = None
_LAST_PERSIST_TS = 0.0


def _enabled() -> bool:
    raw = os.environ.get("TOKENSAFE_PROXY_INGRESS_COMPACT", "1")
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def _min_chars() -> int:
    try:
        return max(400, int(os.environ.get("TOKENSAFE_PROXY_INGRESS_MIN_CHARS", str(DEFAULT_MIN_CHARS))))
    except ValueError:
        return DEFAULT_MIN_CHARS


def _should_persist() -> bool:
    if os.environ.get("TOKENSAFE_TESTS") == "1" and not os.environ.get("TOKENSAFE_DATA_DIR"):
        return False
    return True


def _cache_path() -> str:
    return os.path.join(resolve_data_dir(), CACHE_FILENAME)


def _load_cache_locked() -> None:
    global _CACHE_LOADED_DIR
    if not _should_persist():
        return
    data_dir = resolve_data_dir()
    if _CACHE_LOADED_DIR == data_dir:
        return
    _CACHE_LOADED_DIR = data_dir
    _CACHE.clear()
    path = os.path.join(data_dir, CACHE_FILENAME)
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            return
        now = time.time()
        raw_entries = raw.get("entries")
        items: Dict[str, Any] = raw_entries if isinstance(raw_entries, dict) else raw
        for k, v in items.items():
            if not isinstance(k, str):
                continue
            if isinstance(v, list) and len(v) == 2 and isinstance(v[1], str):
                try:
                    ts = float(v[0] or 0)
                except (TypeError, ValueError):
                    continue
                if now - ts <= CACHE_TTL_S:
                    _CACHE[k] = (ts, v[1])
            elif isinstance(v, str):
                _CACHE[k] = (now, v)
        while len(_CACHE) > CACHE_MAX_ENTRIES:
            _CACHE.popitem(last=False)
    except Exception as exc:
        _ts_record_swallowed("proxy_pkg.ingress_compactor", exc)


def _persist_cache_locked(force: bool = False) -> None:
    global _LAST_PERSIST_TS
    if not _should_persist():
        return
    now = time.time()
    if not force and (now - _LAST_PERSIST_TS) < 2.0:
        return
    try:
        path = _cache_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {"entries": {k: [ts, val] for k, (ts, val) in _CACHE.items()}}
        write_text_atomic(path, json.dumps(payload, ensure_ascii=False))
        _LAST_PERSIST_TS = now
    except Exception as exc:
        _ts_record_swallowed("proxy_pkg.ingress_compactor", exc)


def reset_ingress_cache() -> None:
    """Clear in-memory ingress compaction cache (primarily for tests)."""
    global _CACHE_LOADED_DIR
    with _CACHE_LOCK:
        _CACHE.clear()
        _CACHE_LOADED_DIR = None


def _cache_key(tool_name: str, raw_text: str) -> str:
    h = hashlib.sha256()
    h.update((tool_name or "").encode("utf-8", errors="replace"))
    h.update(b"\0")
    h.update(raw_text.encode("utf-8", errors="replace"))
    return h.hexdigest()


def _cache_get(key: str) -> Optional[str]:
    now = time.time()
    with _CACHE_LOCK:
        _load_cache_locked()
        entry = _CACHE.get(key)
        if entry is None:
            return None
        ts, val = entry
        if now - ts > CACHE_TTL_S:
            _CACHE.pop(key, None)
            return None
        _CACHE.move_to_end(key)
        return val


def _cache_put(key: str, val: str) -> None:
    now = time.time()
    with _CACHE_LOCK:
        _load_cache_locked()
        _CACHE[key] = (now, val)
        _CACHE.move_to_end(key)
        while len(_CACHE) > CACHE_MAX_ENTRIES:
            _CACHE.popitem(last=False)
        _persist_cache_locked()


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                parts.append(blk["text"])
            elif isinstance(blk, str):
                parts.append(blk)
        return "\n".join(parts)
    return ""


def _set_result_text(msg: Dict[str, Any], new_text: str) -> None:
    content = msg.get("content")
    if isinstance(content, list):
        # Preserve original order of non-text blocks (e.g. images).
        out: List[Any] = []
        replaced = False
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                if not replaced:
                    out.append({"type": "text", "text": new_text})
                    replaced = True
            else:
                out.append(b)
        if not replaced:
            out.append({"type": "text", "text": new_text})
        msg["content"] = out
    else:
        msg["content"] = new_text


def _strip_line_prefixes(text: str) -> str:
    """Strip common `  123→` / `123: ` read prefixes before AST skeletonizing."""
    lines = text.splitlines()
    if not lines:
        return text
    pat = re.compile(r"^\s*\d+(?:→|\t|:\s?|\|)")
    hits = sum(1 for ln in lines[:40] if pat.match(ln))
    if hits >= max(3, min(10, len(lines) // 2)):
        return "\n".join(pat.sub("", ln, count=1) for ln in lines)
    return text


def _has_range_args(tool_args: Dict[str, Any]) -> bool:
    if not isinstance(tool_args, dict):
        return False
    for k in _RANGE_ARG_KEYS:
        val = tool_args.get(k)
        if val is not None and val != "" and val is not False:
            return True
    return False


def _run_structural_cascade(tool_name: str, tool_args: Dict[str, Any], raw_text: str) -> Tuple[Optional[str], str]:
    """Run structural reducers in priority order; return (compacted_text_or_None, reducer_name)."""
    # 1. Failing test output clustering
    if _TEST_OUTPUT_RE.search(raw_text[:8000]):
        try:
            from tokensafe.test_failure_compactor import compact_failing_test_output
            out, meta = compact_failing_test_output(raw_text, enable_delta=False)
            if meta.get("compacted") and out and out != raw_text:
                return out, "test_failure"
        except Exception as exc:
            _ts_record_swallowed("proxy_pkg.ingress_compactor", exc)

    # 2. Compiler / linter / CI / build logs
    try:
        from tokensafe.format_parsers.compiler_errors import CompilerErrorCompactor
        if CompilerErrorCompactor.is_tsc_output(raw_text):
            out, ok = CompilerErrorCompactor.compact_tsc(raw_text)
            if ok and out and out != raw_text:
                return out, "tsc"
        out, ok = CompilerErrorCompactor.compact_linter_and_build(raw_text)
        if ok and out and out != raw_text:
            return out, "linter_build"
    except Exception as exc:
        _ts_record_swallowed("proxy_pkg.ingress_compactor", exc)

    # 3. Unified git diff (Two-Tier Semantic Diff for large diffs)
    if _UNIFIED_DIFF_RE.search(raw_text[:2000]):
        try:
            from tokensafe.diff_slicer import DiffSlicer
            out, orig_t, new_t = DiffSlicer.slice_diff(raw_text, max_context_lines=2)
            if out and out != raw_text and new_t < orig_t:
                return out, "diff_slicer"
        except Exception as exc:
            _ts_record_swallowed("proxy_pkg.ingress_compactor", exc)

    # 4. Homogeneous JSON arrays (GitHub/Linear/Supabase/Stripe MCP responses)
    stripped = raw_text.lstrip()
    if stripped.startswith(("[", "{")):
        try:
            from tokensafe.format_parsers.json_tabular import JsonTabularReducer
            out, ok = JsonTabularReducer.reduce(raw_text, min_bytes=1200)
            if ok and out and out != raw_text:
                return out, "json_tabular"
        except Exception as exc:
            _ts_record_swallowed("proxy_pkg.ingress_compactor", exc)

    # 5. Browser DOM / accessibility snapshots
    try:
        from tokensafe.format_parsers.dom_compactor import DomCompactor
        out, ok = DomCompactor.reduce(raw_text, min_bytes=1500)
        if ok and out and out != raw_text:
            return out, "dom_compactor"
    except Exception as exc:
        _ts_record_swallowed("proxy_pkg.ingress_compactor", exc)

    # 5.5 Structured non-code outputs (Terraform, SQL tables, K8s YAML, GraphQL SDL)
    try:
        from tokensafe.format_parsers.structured_data import StructuredDataReducer
        out, ok = StructuredDataReducer.reduce(raw_text)
        if ok and out and out != raw_text:
            return out, "structured_data"
    except Exception as exc:
        _ts_record_swallowed("proxy_pkg.ingress_compactor", exc)

    # 6. Native whole-file code reads (>=500 lines god-files without range/offset) -> AST skeleton
    # Calibrated from live DeepSeek A/B: 250-499 line files cost extra re-read/reasoning tokens when skeletonized.
    if tool_name in _NATIVE_READ_TOOLS and not _has_range_args(tool_args):
        path = _arg_value(tool_args or {}, _PATH_KEYS)
        ext = os.path.splitext(path)[1].lower() if path else ""
        try:
            min_lines = max(100, int(os.environ.get("TOKENSAFE_PROXY_INGRESS_READ_MIN_LINES", str(DEFAULT_NATIVE_READ_MIN_LINES))))
        except ValueError:
            min_lines = DEFAULT_NATIVE_READ_MIN_LINES
        if ext in _CODE_EXTS and raw_text.count("\n") >= min_lines:
            try:
                from tokensafe.skeletonizer import Skeletonizer
                clean_code = _strip_line_prefixes(raw_text)
                skel = Skeletonizer.skeletonize_code(clean_code, ext)
                if skel and skel != clean_code:
                    header = f"// [TokenSafe AST Skeleton (ingress): {os.path.basename(path)} ({raw_text.count(chr(10)) + 1} lines)]\n"
                    return header + skel, "ast_skeleton"
            except Exception as exc:
                _ts_record_swallowed("proxy_pkg.ingress_compactor", exc)

    return None, ""


def _ensure_ingress_anchor(compacted: str, raw_text: str, tool_name: str, saved_tokens: int) -> str:
    """Attach a reversible stash anchor unless the reducer already attached one."""
    if "run_helper(action=\"expand\"" in compacted or "[TokenSafe folded: #" in compacted:
        return compacted
    hash8, _marker = stash_block(raw_text, source=f"ingress:{tool_name or 'tool'}")
    anchor = (
        f'\n[TokenSafe ingress: #{hash8} | -{saved_tokens} tok | '
        f'run_helper(action="expand", hash="{hash8}")]'
    )
    return compacted + anchor


def _extract_assistant_tool_calls(msg: Dict[str, Any]) -> List[Tuple[str, str, Dict[str, Any]]]:
    from tokensafe.result_ledger import _assistant_tool_calls
    calls = list(_assistant_tool_calls(msg))
    content = msg.get("content")
    if isinstance(content, list):
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "tool_use":
                cid = str(blk.get("id") or "")
                name = str(blk.get("name") or "")
                raw_inp = blk.get("input")
                inp: Dict[str, Any] = raw_inp if isinstance(raw_inp, dict) else {}
                if cid and name:
                    calls.append((cid, name, inp))
    return calls


def _compact_raw_result(
    raw_text: str,
    tool_name: str,
    tool_args: Dict[str, Any],
    frozen_here: bool,
    min_c: int,
    stats: Dict[str, Any],
) -> Optional[str]:
    if not raw_text or len(raw_text) < min_c:
        return None
    if any(m in raw_text[:240] for m in _SKIP_MARKERS):
        return None
    ckey = _cache_key(tool_name, raw_text)
    cached = _cache_get(ckey)
    if cached is not None:
        stats["replayed"] += 1
        return cached
    if frozen_here:
        return None
    candidate, reducer = _run_structural_cascade(tool_name, tool_args, raw_text)
    if not candidate:
        return None
    orig_tok = count_tokens(raw_text)
    cand_tok = count_tokens(candidate)
    prelim_saved = orig_tok - cand_tok
    if prelim_saved < DEFAULT_MIN_SAVED_TOKENS or cand_tok > orig_tok * DEFAULT_MAX_RATIO:
        return None
    if (orig_tok - (cand_tok + 28)) < DEFAULT_MIN_SAVED_TOKENS or (cand_tok + 28) > orig_tok * DEFAULT_MAX_RATIO:
        return None
    final_text = _ensure_ingress_anchor(candidate, raw_text, tool_name, prelim_saved)
    final_tok = count_tokens(final_text)
    saved = orig_tok - final_tok
    if saved < DEFAULT_MIN_SAVED_TOKENS or final_tok > orig_tok * DEFAULT_MAX_RATIO:
        return None
    _cache_put(ckey, final_text)
    stats["compacted"] += 1
    stats["orig_tokens"] += orig_tok
    stats["new_tokens"] += final_tok
    stats["saved_tokens"] += saved
    stats["reducers"][reducer] = stats["reducers"].get(reducer, 0) + 1
    return final_text


def compact_ingress_tool_results(
    messages: List[Dict[str, Any]],
    session_id: str = "proxy_session",
    frozen_from: Optional[int] = None,
    record_metrics: bool = True,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Deterministically compact fresh oversized ``role: "tool"`` messages.

    Returns ``(messages, stats)`` where ``stats`` includes:
    - ``compacted``: number of NEWLY compacted tool results on this call
    - ``replayed``: number of cache-hit deterministic substitutions
    - ``orig_tokens``, ``new_tokens``, ``saved_tokens`` (for newly compacted items)
    - ``reducers``: dict mapping reducer name -> count
    """
    stats: Dict[str, Any] = {
        "compacted": 0,
        "replayed": 0,
        "orig_tokens": 0,
        "new_tokens": 0,
        "saved_tokens": 0,
        "reducers": {},
    }
    if not messages or not _enabled():
        return messages, stats

    min_c = _min_chars()
    call_map: Dict[str, Tuple[str, Dict[str, Any]]] = {}

    orig_messages = messages
    for idx, msg in enumerate(orig_messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        frozen_here = frozen_from is not None and idx < frozen_from
        if role == "assistant":
            for cid, tname, targs in _extract_assistant_tool_calls(msg):
                if cid:
                    call_map[cid] = (tname, targs)
            continue
        if role == "tool":
            raw_text = _result_text(msg.get("content"))
            call_id = str(msg.get("tool_call_id") or "")
            tool_name, tool_args = call_map.get(call_id, ("", {}))
            new_text = _compact_raw_result(raw_text, tool_name, tool_args, frozen_here, min_c, stats)
            if new_text is not None:
                msg_copy = dict(msg)
                _set_result_text(msg_copy, new_text)
                if messages is orig_messages:
                    messages = list(messages)
                messages[idx] = msg_copy
            continue
        if role == "user" and isinstance(msg.get("content"), list):
            content_list = msg["content"]
            new_blocks = None
            for bi, blk in enumerate(content_list):
                if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                    continue
                raw_text = _result_text(blk.get("content"))
                call_id = str(blk.get("tool_use_id") or "")
                tool_name, tool_args = call_map.get(call_id, ("", {}))
                new_text = _compact_raw_result(raw_text, tool_name, tool_args, frozen_here, min_c, stats)
                if new_text is not None:
                    if new_blocks is None:
                        new_blocks = list(content_list)
                    nb = dict(blk)
                    _set_result_text(nb, new_text)
                    new_blocks[bi] = nb
            if new_blocks is not None:
                msg_copy = dict(msg)
                msg_copy["content"] = new_blocks
                if messages is orig_messages:
                    messages = list(messages)
                messages[idx] = msg_copy

    if stats["compacted"] and record_metrics:
        try:
            from tokensafe.metrics import MetricsTracker
            MetricsTracker().record_event(
                session_id=session_id,
                event_type="PROXY_INGRESS_COMPACT",
                original_tokens=stats["orig_tokens"],
                optimized_tokens=stats["new_tokens"],
                details={
                    "compacted": stats["compacted"],
                    "replayed": stats["replayed"],
                    "reducers": stats["reducers"],
                },
                measurement="measured",
            )
        except Exception as exc:
            _ts_record_swallowed("proxy_pkg.ingress_compactor", exc)

    return messages, stats
