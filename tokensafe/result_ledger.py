"""
TokenSafe Tool Result Ledger (proxy-stage, v3.0.0).

After an LLM has CONSUMED a tool result, that result keeps burning input tokens
on every subsequent request — in long sessions old tool results are 50-70% of
the messages mass. The Ledger replaces aged, oversized tool results with a
compact summary + a deterministic re-hydration anchor, and archives the
original to disk so nothing is lost.

Design invariants:
- Stateless across requests: a folded result is recognized by its marker, so
  the fold is idempotent and survives proxy restarts without session state.
- Cache-aware: an anchor is byte-deterministic (no timestamps/counters), so a
  folded prefix stays KV-cache stable; each result is folded exactly once.
- Quality-safe: only results older than the recent tail and above a token
  floor are folded; originals are archived locally; anchors point back to the
  exact re-run / re-read command.

Applies to the OpenAI chat shape (role:"tool" messages paired with
assistant.tool_calls) — the only shape the proxy ingests on
/v1/chat/completions. Runs BEFORE ContextGovernor so the governor sees the
already-lightened mass.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import hashlib
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.atomic_io import write_text_atomic
from tokensafe.tokenizer import count_tokens

# Deterministic marker used both for idempotence detection and as the model-
# visible anchor header. No timestamps, no hit counters (KV-cache stability).
FOLD_MARKER = "[TokenSafe Ledger:"
ARCHIVE_DIRNAME = "tool_ledger"
MAX_ARCHIVE_CHARS = 5 * 1024 * 1024  # a larger result is not archived, and so not folded
HEAD_LINES = 12
TAIL_LINES = 12

# Tool classification reused from the history compactor (same vocabulary the
# whole product uses for read/edit/command tools).
from tokensafe.history_compactor import _COMMAND_TOOLS, _READ_TOOLS  # noqa: E402
from tokensafe.history_compactor import _arg_value, _COMMAND_KEYS, _PATH_KEYS  # noqa: E402

_LANG_EXT_MAP = {
    "py": ".py", "python": ".py", "ts": ".ts", "tsx": ".tsx", "js": ".js",
    "jsx": ".jsx", "go": ".go", "java": ".java", "rs": ".rs", "c": ".c",
    "cpp": ".cpp", "cs": ".cs", "kt": ".kt", "swift": ".swift", "php": ".php",
    "rb": ".rb", "css": ".css", "scss": ".scss",
}


def _env_flag(name: str, default: str = "1") -> bool:
    raw = os.environ.get(name, default)
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _archive_result(text: str, sha: str) -> Optional[str]:
    """Archives the original result under data/tool_ledger/<sha>.json.
    Returns the archive path, or None when oversized/refused."""
    if len(text) > MAX_ARCHIVE_CHARS:
        return None
    try:
        from tokensafe.paths import resolve_data_dir
        archive_dir = os.path.join(resolve_data_dir(), ARCHIVE_DIRNAME)
        os.makedirs(archive_dir, exist_ok=True)
        path = os.path.join(archive_dir, f"{sha[:16]}.json")
        if not os.path.exists(path):
            write_text_atomic(
                path, json.dumps({"sha256": sha, "chars": len(text), "content": text}, ensure_ascii=False),
                fsync=False,
            )
        return path
    except Exception:
        return None


def prune_archives(max_files: int = 2000, max_age_days: float = 30.0) -> int:
    """Bounds ``data/tool_ledger`` archives and returns the removed count.

    Archived tool results had no cleanup path at all; the ledger only ever
    grew. Called by ``tokensafe oumv doctor --prune``.
    """
    import time

    try:
        from tokensafe.paths import resolve_data_dir

        archive_dir = os.path.join(resolve_data_dir(), ARCHIVE_DIRNAME)
        names = os.listdir(archive_dir)
    except OSError:
        return 0
    now = time.time()
    entries = []
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(archive_dir, name)
        try:
            entries.append((os.stat(path).st_mtime, path))
        except OSError:
            continue
    entries.sort(reverse=True)
    removed = 0
    for idx, (mtime, path) in enumerate(entries):
        too_old = (now - mtime) > max_age_days * 86400
        over_cap = idx >= max_files
        if not (too_old or over_cap):
            continue
        try:
            os.remove(path)
            removed += 1
        except OSError:
            pass
    return removed


def _head_tail(text: str, head: int = HEAD_LINES, tail: int = TAIL_LINES) -> str:
    lines = text.splitlines()
    if len(lines) <= head + tail + 2:
        return text
    return "\n".join(lines[:head] + [f"... [{len(lines) - head - tail} lines omitted] ..."] + lines[-tail:])


def _compact_read_result(text: str, path: str) -> Optional[str]:
    """AST skeleton for source reads; lockfile reduction for lockfiles; head/tail fallback for unknown types.
    Produces candidates when possible and returns the shortest — the
    skeleton only wins when it actually compresses substantially."""
    try:
        from tokensafe.format_parsers.lockfiles import LockfileReducer
        if LockfileReducer.is_lockfile(path):
            compacted_l, was_l = LockfileReducer.reduce(text, path)
            if was_l:
                return compacted_l
    except Exception as _ts_exc:
        _ts_record_swallowed('result_ledger', _ts_exc)

    try:
        from tokensafe.format_parsers.i18n_strings import StringCatalogReducer
        if StringCatalogReducer.is_string_catalog(path):
            compacted_c, was_c = StringCatalogReducer.reduce(text, path)
            if was_c:
                return compacted_c
    except Exception as _ts_exc:
        _ts_record_swallowed('result_ledger', _ts_exc)

    ext = os.path.splitext(path or "")[1].lower() or None
    candidates: List[str] = []
    lines = text.splitlines()
    if ext and ext in list(_LANG_EXT_MAP.values()) and len(lines) >= 25:
        try:
            from tokensafe.skeletonizer import Skeletonizer
            skel = Skeletonizer.skeletonize_code(text, ext)
            if skel and count_tokens(skel) < count_tokens(text) * 0.6:
                candidates.append(
                    f"[folded AST skeleton of {len(lines)} lines]\n"
                    + skel
                    + f"\n[... {len(lines)} lines total; full source archived]"
                )
        except Exception as _ts_exc:
            _ts_record_swallowed('result_ledger', _ts_exc)
    folded = _head_tail(text)
    if folded != text:
        candidates.append(folded)
    if not candidates:
        return None
    return min(candidates, key=count_tokens)


def _message_text(msg: Dict[str, Any]) -> str:
    """Text of a tool message, whether content is a string or a block list."""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block.get("text", "") for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        return "\n".join(p for p in parts if p)
    return ""


def fold_catalog_results(
    messages: List[Dict[str, Any]],
    session_id: str = "proxy_session",
    record_metrics: bool = True,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Replaces i18n catalog tool results with a digest, regardless of age.

    `fold_tool_results` protects the recent tail and results under the token
    floor because a fresh read may still be needed verbatim. A string catalog
    is the opposite case: once the model has looked at it, no later turn needs
    it verbatim, and holding 18 of them per locale is what turns one review
    pass into millions of input tokens. This stage is therefore age-blind,
    path-aware when the host passes a path, and idempotent by marker.
    """
    from tokensafe.format_parsers.i18n_strings import StringCatalogReducer, sniff

    stats: Dict[str, Any] = {"folded": 0, "orig_tokens": 0, "new_tokens": 0, "saved_tokens": 0}
    if not messages or not _env_flag("TOKENSAFE_TOOL_LEDGER"):
        return messages, stats
    if not _env_flag("TOKENSAFE_CATALOG_FOLD"):
        return messages, stats

    call_paths: Dict[str, str] = {}
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            for call_id, _name, args in _assistant_tool_calls(msg):
                for key in _PATH_KEYS:
                    value = args.get(key)
                    if isinstance(value, str) and value:
                        call_paths[call_id] = value
                        break

    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            continue
        text = _message_text(msg)
        if not text or FOLD_MARKER in text or "[TokenSafe Catalog Digest" in text:
            continue
        if len(text) < 500:
            continue
        path = call_paths.get(str(msg.get("tool_call_id") or msg.get("id") or ""), "")
        if not (path and StringCatalogReducer.is_string_catalog(path)):
            if not sniff(text):
                continue
        reduced, was_reduced = StringCatalogReducer.reduce(text, path or "catalog.ts")
        if not was_reduced:
            continue
        orig_tokens = count_tokens(text)
        new_tokens = count_tokens(reduced)
        if new_tokens >= orig_tokens:
            continue
        _set_result_text(msg, reduced)
        stats["folded"] += 1
        stats["orig_tokens"] += orig_tokens
        stats["new_tokens"] += new_tokens
        stats["saved_tokens"] += max(0, orig_tokens - new_tokens)

    if stats["folded"] and record_metrics:
        try:
            from tokensafe.metrics import MetricsTracker
            MetricsTracker().record_event(
                session_id=session_id,
                event_type="CATALOG_FOLD",
                original_tokens=stats["orig_tokens"],
                optimized_tokens=stats["new_tokens"],
                details={"folded": stats["folded"]},
                measurement="measured",
            )
        except Exception as _ts_exc:
            _ts_record_swallowed('result_ledger', _ts_exc)
    return messages, stats


def _compact_command_result(text: str) -> Optional[str]:
    """Test failure clustering first, then summaries/build/lint/diff/docker/log compaction, head/tail otherwise."""
    try:
        from tokensafe.test_failure_compactor import compact_failing_test_output
        compacted_tf, meta_tf = compact_failing_test_output(text, enable_delta=False)
        if meta_tf.get("compacted") and compacted_tf and compacted_tf != text:
            return compacted_tf
    except Exception as _ts_exc:
        _ts_record_swallowed('result_ledger', _ts_exc)
    try:
        from tokensafe.test_parsers import TestOutputParser
        compacted, was_test = TestOutputParser.compact(text)
        if was_test:
            return compacted
    except Exception as _ts_exc:
        _ts_record_swallowed('result_ledger', _ts_exc)
    try:
        from tokensafe.format_parsers.compiler_errors import CompilerErrorCompactor
        if CompilerErrorCompactor.is_tsc_output(text):
            compacted_tsc, was_tsc = CompilerErrorCompactor.compact_tsc(text)
            if was_tsc:
                return compacted_tsc
        compacted_l, was_l = CompilerErrorCompactor.compact_linter_and_build(text)
        if was_l:
            return compacted_l
    except Exception as _ts_exc:
        _ts_record_swallowed('result_ledger', _ts_exc)
    if "diff --git " in text[:2000] or "@@ -" in text[:2000]:
        try:
            from tokensafe.diff_slicer import DiffSlicer
            compacted_diff, orig_d, new_d = DiffSlicer.slice_diff(text, max_context_lines=2)
            if compacted_diff != text and new_d < orig_d:
                return compacted_diff
        except Exception as _ts_exc:
            _ts_record_swallowed('result_ledger', _ts_exc)
    try:
        from tokensafe.build_parsers import BuildOutputParser
        compacted_b, was_b = BuildOutputParser.compact(text)
        if was_b:
            return compacted_b
    except Exception as _ts_exc:
        _ts_record_swallowed('result_ledger', _ts_exc)
    try:
        from tokensafe.format_parsers.docker_k8s import ContainerAndK8sReducer
        compacted_d, was_d = ContainerAndK8sReducer.reduce_docker_build(text)
        if was_d:
            return compacted_d
    except Exception as _ts_exc:
        _ts_record_swallowed('result_ledger', _ts_exc)
    try:
        from tokensafe.format_parsers.json_log import JSONLogReducer
        if JSONLogReducer.is_ndjson_log(text):
            compacted_j, was_j = JSONLogReducer.reduce(text)
            if was_j:
                return compacted_j
    except Exception as _ts_exc:
        _ts_record_swallowed('result_ledger', _ts_exc)
    try:
        from tokensafe.command_sanitizer import CommandSanitizer
        compacted = CommandSanitizer.compact_test_output(text, 0)
        if compacted is not text and len(compacted) < len(text) * 0.6:
            return _keep_failing_names(compacted, text) + "\n[... full output archived]"
    except Exception as _ts_exc:
        _ts_record_swallowed('result_ledger', _ts_exc)
    folded = _head_tail(text)
    return _keep_failing_names(folded, text) if folded != text else None


def _keep_failing_names(compacted: str, text: str) -> str:
    """A failing test named only in the omitted middle stays named."""
    from tokensafe import test_failure_compactor

    keep = getattr(test_failure_compactor, "keep_failing_names", None)
    return keep(compacted, text) if keep else compacted


def _compact_generic_result(text: str) -> Optional[str]:
    stripped = text.lstrip()
    if stripped.startswith(("[", "{")):
        try:
            from tokensafe.format_parsers.json_tabular import JsonTabularReducer
            compacted_jt, was_jt = JsonTabularReducer.reduce(text, min_bytes=1200)
            if was_jt:
                return compacted_jt
        except Exception as _ts_exc:
            _ts_record_swallowed('result_ledger', _ts_exc)
    try:
        from tokensafe.format_parsers.dom_compactor import DomCompactor
        compacted_dom, was_dom = DomCompactor.reduce(text, min_bytes=1500)
        if was_dom:
            return compacted_dom
    except Exception as _ts_exc:
        _ts_record_swallowed('result_ledger', _ts_exc)
    if "diff --git " in text[:2000]:
        try:
            from tokensafe.diff_slicer import DiffSlicer
            compacted_diff, orig_d, new_d = DiffSlicer.slice_diff(text, max_context_lines=2)
            if compacted_diff != text and new_d < orig_d:
                return compacted_diff
        except Exception as _ts_exc:
            _ts_record_swallowed('result_ledger', _ts_exc)
    folded = _head_tail(text)
    return folded if folded != text else None


def _compact_result(tool_name: str, tool_args: Dict[str, Any], text: str) -> Optional[str]:
    """Returns the compact replacement content, or None when nothing shorter
    was produced (caller then leaves the result untouched)."""
    if tool_name in _COMMAND_TOOLS:
        # Command results: the mechanical PASS/head-tail fold is strictly
        # better than prose distillation (deterministic, zero latency).
        return _compact_command_result(text)
    if tool_name in _READ_TOOLS:
        path = _arg_value(tool_args, _PATH_KEYS)
        return _compact_read_result(text, path)
    # Mixed/prose results: head/tail fold (cloud distillation was retired).
    return _compact_generic_result(text)


def _args_preview(tool_args: Dict[str, Any], tool_name: str) -> str:
    preview = _arg_value(tool_args, _PATH_KEYS) or _arg_value(tool_args, _COMMAND_KEYS)
    if not preview:
        try:
            preview = json.dumps(tool_args, ensure_ascii=False)
        except Exception:
            preview = ""
    preview = (preview or "").replace("\n", " ")
    return preview[:60] + ("..." if len(preview) > 60 else "")


def _fold_anchor(tool_name: str, preview: str, orig_tokens: int, new_tokens: int, sha: str, archive_path: Optional[str]) -> str:
    archive_note = f" Original archived at {archive_path}." if archive_path else " Original NOT archived (oversized)."
    return (
        f"{FOLD_MARKER} {tool_name} ({preview}) result consumed earlier — folded "
        f"~{orig_tokens}→{new_tokens} tokens (sha256:{sha[:8]}).{archive_note} "
        f"To re-inspect: call run_helper(action=\"expand\", hash=\"{sha[:8]}\"), re-run {tool_name}, "
        f"or use smart_read_file(force_full=true).]"
    )


def _result_text(content: Any) -> str:
    """Extracts the text mass of an OpenAI tool message content (str or blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and isinstance(b.get("text"), str):
                parts.append(b["text"])
        return "\n".join(parts)
    return ""


def _set_result_text(msg: Dict[str, Any], new_text: str) -> None:
    content = msg.get("content")
    if isinstance(content, list):
        # Keep block structure; replace the first text block, drop the rest.
        replaced = False
        kept = []
        for b in content:
            if not replaced and isinstance(b, dict) and isinstance(b.get("text"), str):
                kept.append(dict(b, text=new_text))
                replaced = True
            elif isinstance(b, dict) and isinstance(b.get("text"), str):
                continue  # redundant text blocks collapse into the fold
            else:
                kept.append(b)
        if not replaced:
            kept.insert(0, {"type": "text", "text": new_text})
        msg["content"] = kept
    else:
        msg["content"] = new_text


def _assistant_tool_calls(msg: Dict[str, Any]) -> List[Tuple[str, str, Dict[str, Any]]]:
    """Yields (call_id, tool_name, args) for OpenAI-style assistant tool_calls."""
    calls = []
    for tc in msg.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        call_id = str(tc.get("id") or "")
        name = str(fn.get("name") or "")
        raw_args = fn.get("arguments")
        args: Dict[str, Any] = {}
        if isinstance(raw_args, dict):
            args = raw_args
        elif isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
                if isinstance(parsed, dict):
                    args = parsed
            except Exception:
                args = {}
        if call_id and name:
            calls.append((call_id, name, args))
    return calls


def _image_block_info(block: Any) -> Optional[Tuple[str, int]]:
    """Return (media_type, estimated_tokens) when block is an image, else None."""
    if not isinstance(block, dict):
        return None
    btype = block.get("type")
    if btype == "image":
        src = block.get("source") if isinstance(block.get("source"), dict) else {}
        mt = str(src.get("media_type") or "image")
        data = str(src.get("data") or "")
        est = max(300, min(1600, len(data) // 100)) if data else 1000
        return mt, est
    if btype == "image_url":
        iu = block.get("image_url") if isinstance(block.get("image_url"), dict) else {}
        url = str(iu.get("url") or "")
        mt = "image"
        if url.startswith("data:") and ";" in url:
            mt = url[5:url.index(";")] or "image"
        est = max(300, min(1600, len(url) // 100)) if url.startswith("data:") else 1000
        return mt, est
    return None


def _extract_tool_images(msg: Dict[str, Any]) -> List[Tuple[str, int]]:
    """Collect (media_type, est_tokens) for image blocks on a tool message."""
    found: List[Tuple[str, int]] = []
    media = msg.get("_tokensafe_media")
    if isinstance(media, list):
        for blk in media:
            info = _image_block_info(blk)
            if info is not None:
                found.append(info)
    content = msg.get("content")
    if isinstance(content, list):
        for blk in content:
            info = _image_block_info(blk)
            if info is not None:
                found.append(info)
    return found


def _strip_tool_images_and_append_note(msg: Dict[str, Any], note: str) -> None:
    """Remove image blocks from _tokensafe_media/content and attach the fold anchor."""
    media = msg.get("_tokensafe_media")
    if isinstance(media, list):
        kept_media = [b for b in media if _image_block_info(b) is None]
        if kept_media:
            msg["_tokensafe_media"] = kept_media
        else:
            msg.pop("_tokensafe_media", None)
    content = msg.get("content")
    if isinstance(content, list):
        kept_blocks = [b for b in content if _image_block_info(b) is None]
        kept_blocks.append({"type": "text", "text": note})
        msg["content"] = kept_blocks
    elif isinstance(content, str) and content.strip():
        msg["content"] = f"{content}\n\n{note}"
    else:
        msg["content"] = note


def fold_tool_results(
    messages: List[Dict[str, Any]],
    session_id: str = "proxy_session",
    keep_recent: int = 6,
    min_tokens: int = 800,
    record_metrics: bool = True,
    model: str = "",
    provider: str = "",
    cache_warm: Optional[bool] = None,
    remaining_turns: int = 8,
    force_fold: bool = False,
    frozen_from: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Folds aged, oversized tool results (and aged screenshot/image blocks) into
    compact anchors (in-place on a shallow copy of the message list).
    Returns (messages, stats).

    Gates: TOKENSAFE_TOOL_LEDGER=0 disables; results inside the last
    `keep_recent` messages are never folded; results under `min_tokens` stay
    verbatim; already-folded results (marker present) are never re-folded.
    Cache-aware ROI gate: when the prefix is warm-cached, refuses to mutate
    history if suffix_tokens * (M_in - M_cache) >= expected_savings.
    `frozen_from` is the index where the cached prefix ends (the message count
    of the last warm request). Mutating on or after it costs no cache rebuild,
    so those folds stay allowed; only the frozen prefix itself is off limits.
    """
    stats: Dict[str, Any] = {
        "folded": 0,
        "media_folded": 0,
        "orig_tokens": 0,
        "new_tokens": 0,
        "saved_tokens": 0,
        "deferred_roi": False,
        "frozen_from": frozen_from,
    }
    if not messages or not _env_flag("TOKENSAFE_TOOL_LEDGER"):
        return messages, stats

    # Map call_id -> (tool_name, args) from ALL assistant turns.
    call_meta: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "assistant":
            for call_id, name, args in _assistant_tool_calls(m):
                call_meta[call_id] = (name, args)

    protected_from = max(0, len(messages) - keep_recent)
    pending: List[Tuple[int, Dict[str, Any], str, Dict[str, Any], str, int, int, str]] = []
    pending_media: List[Tuple[int, Dict[str, Any], str, Dict[str, Any], List[Tuple[str, int]], int, str, int]] = []
    for idx, msg in enumerate(messages):
        if idx >= protected_from or not isinstance(msg, dict) or msg.get("role") != "tool":
            continue
        if frozen_from is not None and idx < frozen_from:
            # Inside the warm-cached prefix: rewriting it would buy a full
            # cache rebuild, which is the cost `frozen_from` exists to avoid.
            continue
        call_id = str(msg.get("tool_call_id") or "")
        tool_name, tool_args = call_meta.get(call_id, ("unknown_tool", {}))

        # Aged image/screenshot blocks inside tool results (e.g. Read of PNGs):
        # once outside the recent window, replace with a deterministic anchor so
        # screenshots do not get re-sent for the rest of the session.
        imgs = _extract_tool_images(msg)
        if imgs:
            orig_img_tokens = sum(t for _, t in imgs)
            mt_counts: Dict[str, int] = {}
            for mt, _ in imgs:
                mt_counts[mt] = mt_counts.get(mt, 0) + 1
            mt_label = ", ".join(f"{mt}×{c}" if c > 1 else mt for mt, c in sorted(mt_counts.items()))
            preview = _args_preview(tool_args, tool_name)
            preview_part = f" ({preview})" if preview else ""
            note_stub = (
                f"{FOLD_MARKER} {tool_name}{preview_part} {len(imgs)} aged image(s) "
                f"({mt_label}) viewed earlier — folded to save context; re-read if needed.]"
            )
            new_img_tokens = count_tokens(note_stub)
            if orig_img_tokens > new_img_tokens:
                pending_media.append((idx, msg, tool_name, tool_args, imgs, orig_img_tokens, note_stub, new_img_tokens))

        text = _result_text(msg.get("content"))
        if not text or FOLD_MARKER in text:
            continue  # empty or already folded — idempotence marker
        orig_tokens = count_tokens(text)
        if orig_tokens < min_tokens:
            continue
        compacted = _compact_result(tool_name, tool_args, text)
        if not compacted or count_tokens(compacted) >= orig_tokens * 0.85:
            continue  # compaction must earn its cache-break
        new_tokens = count_tokens(compacted)
        pending.append((idx, msg, tool_name, tool_args, text, orig_tokens, new_tokens, compacted))

    if not pending and not pending_media:
        return messages, stats

    total_saved = (
        sum(max(0, orig_t - new_t) for _, _, _, _, _, orig_t, new_t, _ in pending)
        + sum(max(0, orig_t - new_t) for _, _, _, _, _, orig_t, _, new_t in pending_media)
    )
    earliest_candidates = []
    if pending:
        earliest_candidates.append(pending[0][0])
    if pending_media:
        earliest_candidates.append(pending_media[0][0])
    earliest_idx = min(earliest_candidates)
    # A fold that starts at or after the frozen boundary touches only the
    # uncached tail, so there is no cache break to pay for.
    tail_only = frozen_from is not None and earliest_idx >= frozen_from
    stats["cache_free_fold"] = tail_only
    from tokensafe.burn_monitor import evaluate_fold_roi
    roi = evaluate_fold_roi(
        messages,
        earliest_fold_idx=earliest_idx,
        saved_tokens=total_saved,
        model=model,
        provider=provider,
        cache_warm=False if tail_only else cache_warm,
        remaining_turns=remaining_turns,
        force_fold=force_fold,
    )
    stats["roi"] = roi
    if not roi["should_fold"]:
        stats["deferred_roi"] = True
        return messages, stats

    for _, msg, tool_name, tool_args, text, orig_tokens, new_tokens, compacted in pending:
        sha = _content_hash(text)
        archived = _archive_result(text, sha)
        if archived is None:
            continue  # nothing to restore it from
        anchor = _fold_anchor(tool_name, _args_preview(tool_args, tool_name), orig_tokens, new_tokens, sha, archived)
        final_text = f"{anchor}\n\n{compacted}" if not compacted.startswith(FOLD_MARKER) else compacted
        _set_result_text(msg, final_text)
        stats["folded"] += 1
        stats["orig_tokens"] += orig_tokens
        stats["new_tokens"] += new_tokens
        stats["saved_tokens"] += max(0, orig_tokens - new_tokens)

    for _, msg, _tool_name, _tool_args, imgs, orig_img_tokens, note_stub, new_img_tokens in pending_media:
        _strip_tool_images_and_append_note(msg, note_stub)
        stats["folded"] += 1
        stats["media_folded"] += len(imgs)
        stats["orig_tokens"] += orig_img_tokens
        stats["new_tokens"] += new_img_tokens
        stats["saved_tokens"] += max(0, orig_img_tokens - new_img_tokens)

    if stats["folded"] and record_metrics:
        try:
            from tokensafe.metrics import MetricsTracker
            MetricsTracker().record_event(
                session_id=session_id,
                event_type="TOOL_LEDGER",
                original_tokens=stats["orig_tokens"],
                optimized_tokens=stats["new_tokens"],
                details={"folded": stats["folded"], "media_folded": stats["media_folded"]},
                measurement="measured",
            )
        except Exception as _ts_exc:
            _ts_record_swallowed('result_ledger', _ts_exc)

    return messages, stats


def _user_image_payload(block: Any) -> str:
    """Raw base64 (or data URI) carried by a user image block."""
    if block.get("type") == "image":
        src = block.get("source") if isinstance(block.get("source"), dict) else {}
        return str(src.get("data") or "")
    holder = block.get("image_url")
    if isinstance(holder, dict):
        return str(holder.get("url") or "")
    return str(holder or "")


def _image_dims_from_header(blob: bytes) -> str:
    """'<w>x<h>' read from the PNG/GIF/JPEG/WebP header, no Pillow needed."""
    try:
        if blob[:8] == b"\x89PNG\r\n\x1a\n" and len(blob) >= 24:
            w = int.from_bytes(blob[16:20], "big")
            h = int.from_bytes(blob[20:24], "big")
            return f"{w}x{h}"
        if blob[:6] in (b"GIF87a", b"GIF89a") and len(blob) >= 10:
            return f"{int.from_bytes(blob[6:8], 'little')}x{int.from_bytes(blob[8:10], 'little')}"
        if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP" and len(blob) >= 30:
            chunk = blob[12:16]
            if chunk == b"VP8X":
                return f"{1 + int.from_bytes(blob[24:27], 'little')}x{1 + int.from_bytes(blob[27:30], 'little')}"
            if chunk == b"VP8 ":
                return f"{int.from_bytes(blob[26:28], 'little') & 0x3fff}x{int.from_bytes(blob[28:30], 'little') & 0x3fff}"
            if chunk == b"VP8L" and len(blob) >= 25:
                bits = int.from_bytes(blob[21:25], 'little')
                return f"{(bits & 0x3fff) + 1}x{((bits >> 14) & 0x3fff) + 1}"
        if blob[:2] == b"\xff\xd8":
            pos = 2
            while pos + 9 < len(blob):
                if blob[pos] != 0xFF:
                    pos += 1
                    continue
                marker = blob[pos + 1]
                if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                    pos += 2
                    continue
                seg_len = int.from_bytes(blob[pos + 2:pos + 4], "big")
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h = int.from_bytes(blob[pos + 5:pos + 7], "big")
                    w = int.from_bytes(blob[pos + 7:pos + 9], "big")
                    if w and h:
                        return f"{w}x{h}"
                    return ""
                if seg_len < 2:
                    return ""
                pos += 2 + seg_len
    except Exception:
        return ""
    return ""


def _user_image_dims(payload: str) -> str:
    """'<w>x<h>' from a base64 image, else ''."""
    import base64 as _b64
    import io as _io
    data = payload
    if data.startswith("data:"):
        data = data.split(";base64,", 1)[1] if ";base64," in data else ""
    if not data:
        return ""
    try:
        blob = _b64.b64decode(data)
    except Exception:
        return ""
    sniffed = _image_dims_from_header(blob)
    if sniffed:
        return sniffed
    try:
        from PIL import Image
        with Image.open(_io.BytesIO(blob)) as img:
            return f"{img.size[0]}x{img.size[1]}"
    except Exception:
        return ""


def _user_image_note(block: Any, est_tokens: int) -> str:
    """Deterministic fold anchor for one user image block."""
    payload = _user_image_payload(block)
    sha = hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()[:12] if payload else "unknown"
    dims = _user_image_dims(payload)
    dims_part = f" {dims}" if dims else ""
    return (
        f"{FOLD_MARKER} image {sha}{dims_part} ~{est_tokens} tokens folded — "
        "re-attach to view]"
    )


def fold_user_images(
    messages: List[Dict[str, Any]],
    session_id: str = "proxy_session",
    keep_recent: int = 6,
    model: str = "",
    provider: str = "",
    cache_warm: Optional[bool] = None,
    remaining_turns: int = 8,
    force_fold: bool = False,
    frozen_from: Optional[int] = None,
    record_metrics: bool = True,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Fold aged user-attached images into deterministic text anchors.

    A screenshot attached on turn 1 is re-sent on every later turn; once it is
    outside the recent window it is replaced by `[TokenSafe Ledger: image
    <sha12> <dims> ~N tokens folded — re-attach to view]`. Same gates as
    fold_tool_results: TOKENSAFE_FOLD_USER_IMAGES=0 disables, the recent tail
    and the frozen (warm-cached) prefix are never touched, and
    evaluate_fold_roi decides whether the mutation beats the cache break.
    The base64 is not archived — the marker carries sha + dims only.
    """
    stats: Dict[str, Any] = {
        "folded": 0,
        "orig_tokens": 0,
        "new_tokens": 0,
        "saved_tokens": 0,
        "deferred_roi": False,
        "frozen_from": frozen_from,
    }
    if not messages or not _env_flag("TOKENSAFE_FOLD_USER_IMAGES"):
        return messages, stats

    protected_from = max(0, len(messages) - keep_recent)
    pending: List[Tuple[int, Dict[str, Any], List[Tuple[Any, int]], int, List[str], int]] = []
    for idx, msg in enumerate(messages):
        if idx >= protected_from or not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        if frozen_from is not None and idx < frozen_from:
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        if any(isinstance(b, dict) and b.get("type") == "text"
               and FOLD_MARKER in str(b.get("text") or "") for b in content):
            continue  # already folded — idempotence marker
        found: List[Tuple[Any, int]] = []
        for block in content:
            info = _image_block_info(block)
            if info is not None:
                found.append((block, info[1]))
        if not found:
            continue
        orig_tokens = sum(est for _, est in found)
        notes = [_user_image_note(block, est) for block, est in found]
        new_tokens = sum(count_tokens(n) for n in notes)
        if orig_tokens <= new_tokens:
            continue
        pending.append((idx, msg, found, orig_tokens, notes, new_tokens))

    if not pending:
        return messages, stats

    total_saved = sum(max(0, orig - new) for _, _, _, orig, _, new in pending)
    earliest_idx = pending[0][0]
    tail_only = frozen_from is not None and earliest_idx >= frozen_from
    stats["cache_free_fold"] = tail_only
    from tokensafe.burn_monitor import evaluate_fold_roi
    roi = evaluate_fold_roi(
        messages,
        earliest_fold_idx=earliest_idx,
        saved_tokens=total_saved,
        model=model,
        provider=provider,
        cache_warm=False if tail_only else cache_warm,
        remaining_turns=remaining_turns,
        force_fold=force_fold,
        frozen_from=frozen_from,
    )
    stats["roi"] = roi
    if not roi["should_fold"]:
        stats["deferred_roi"] = True
        return messages, stats

    for _, msg, found, orig_tokens, notes, new_tokens in pending:
        image_ids = {id(block) for block, _ in found}
        note_iter = iter(notes)
        rebuilt: List[Any] = []
        for block in msg["content"]:
            if id(block) in image_ids:
                rebuilt.append({"type": "text", "text": next(note_iter)})
            else:
                rebuilt.append(block)
        msg["content"] = rebuilt
        stats["folded"] += len(found)
        stats["orig_tokens"] += orig_tokens
        stats["new_tokens"] += new_tokens
        stats["saved_tokens"] += max(0, orig_tokens - new_tokens)

    if stats["folded"] and record_metrics:
        try:
            from tokensafe.metrics import MetricsTracker
            MetricsTracker().record_event(
                session_id=session_id,
                event_type="TOOL_LEDGER",
                original_tokens=stats["orig_tokens"],
                optimized_tokens=stats["new_tokens"],
                details={"folded": 0, "user_images_folded": stats["folded"]},
                measurement="measured",
            )
        except Exception as _ts_exc:
            _ts_record_swallowed('result_ledger', _ts_exc)

    return messages, stats


def _norm_superseded_path(raw: str) -> str:
    p = str(raw or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lower() if p else ""


def _edited_paths_from_args(tool_name: str, tool_args: Dict[str, Any]) -> List[str]:
    from tokensafe.history_compactor import _EDIT_TOOLS, _EDIT_LIST_KEYS
    if tool_name not in _EDIT_TOOLS or not isinstance(tool_args, dict):
        return []
    found: List[str] = []
    single = _arg_value(tool_args, _PATH_KEYS)
    if single:
        found.append(single)
    for lk in _EDIT_LIST_KEYS:
        items = tool_args.get(lk)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    p = _arg_value(item, _PATH_KEYS)
                    if p:
                        found.append(p)
    return [_norm_superseded_path(p) for p in found if _norm_superseded_path(p)]


def collapse_superseded_reads(
    messages: List[Dict[str, Any]],
    session_id: str = "proxy_session",
    frozen_from: Optional[int] = None,
    keep_recent: int = 4,
    min_tokens: int = 300,
    record_metrics: bool = True,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Collapse earlier read results for a path when a newer read or edit appears later."""
    stats: Dict[str, Any] = {
        "collapsed": 0,
        "orig_tokens": 0,
        "new_tokens": 0,
        "saved_tokens": 0,
    }
    if not messages or not _env_flag("TOKENSAFE_SUPERSEDED_READ_COLLAPSE", "1"):
        return messages, stats
    call_map: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    last_edit_by_path: Dict[str, int] = {}
    # What part of the file a read asked for. A later read of other lines, or a
    # short "unchanged" answer, does not replace the text an earlier one brought.
    read_scopes: Dict[int, str] = {}
    read_events: List[Tuple[int, str, str, str]] = []  # (idx, norm_path, display_path, raw_text)
    read_set = _READ_TOOLS | {"smart_read_file", "read_file", "view_file", "Read"}
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "assistant":
            for cid, tname, targs in _assistant_tool_calls(msg):
                if cid:
                    call_map[cid] = (tname, targs)
            continue
        if role != "tool":
            continue
        cid = str(msg.get("tool_call_id") or "")
        tname, targs = call_map.get(cid, ("", {}))
        raw_text = _result_text(msg.get("content"))
        if tname in read_set:
            p = _arg_value(targs, _PATH_KEYS)
            np = _norm_superseded_path(p)
            if np and "search" not in tname:
                read_scopes[idx] = json.dumps(
                    {k: v for k, v in targs.items() if k not in _PATH_KEYS and v not in (None, "", False)},
                    sort_keys=True, default=str,
                ).replace("{}", "")
                read_events.append((idx, np, p, raw_text))
        else:
            is_err = bool(msg.get("_tokensafe_is_error")) or raw_text.lstrip().startswith(("Error:", "✖", "Failed"))
            if not is_err:
                for np in _edited_paths_from_args(tname, targs):
                    last_edit_by_path[np] = idx

    protected_from = max(0, len(messages) - max(0, int(keep_recent)))
    for idx, np, display_path, raw_text in read_events:
        if idx >= protected_from:
            continue
        if frozen_from is not None and idx < frozen_from:
            continue
        if any(
            later > idx and path == np and len(text) * 2 >= len(raw_text)
            and (not scope or scope == read_scopes[idx])
            for later, path, _shown, text in read_events
            for scope in (read_scopes[later],)
        ):
            newer = "newer version"
        elif last_edit_by_path.get(np, -1) > idx:
            newer = "file edited"
        else:
            continue
        if not raw_text or f"{FOLD_MARKER} superseded read" in raw_text:
            continue
        orig_tok = count_tokens(raw_text)
        if orig_tok < min_tokens:
            continue
        sha = _content_hash(raw_text)
        if _archive_result(raw_text, sha) is None:
            continue
        stub = (
            f"{FOLD_MARKER} superseded read of {display_path} (~{orig_tok} tok) — "
            f"{newer} later in this conversation; this copy: "
            f"run_helper(action=\"expand\", hash=\"{sha[:8]}\")]"
        )
        new_tok = count_tokens(stub)
        if new_tok >= orig_tok:
            continue
        _set_result_text(messages[idx], stub)
        stats["collapsed"] += 1
        stats["orig_tokens"] += orig_tok
        stats["new_tokens"] += new_tok
        stats["saved_tokens"] += orig_tok - new_tok

    if stats["collapsed"] and record_metrics:
        try:
            from tokensafe.metrics import MetricsTracker
            MetricsTracker().record_event(
                session_id=session_id,
                event_type="TOOL_LEDGER",
                original_tokens=stats["orig_tokens"],
                optimized_tokens=stats["new_tokens"],
                details={"superseded_reads_collapsed": stats["collapsed"]},
                measurement="measured",
            )
        except Exception as _ts_exc:
            _ts_record_swallowed('result_ledger', _ts_exc)

    return messages, stats
