"""JSON preview compaction and Zero-Spill wire-budget output guard for MCP responses."""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
from typing import Any, Dict, List, Optional


def _s(name: str, default: Any = None) -> Any:
    import tokensafe.mcp._shared as _sh
    return getattr(_sh, name, default)


_ENVELOPE_HEADROOM_BYTES: Any = None
_SLICE_TOOLS: Any = None
_drop_slice_prelude: Any = None
_fit_prefix: Any = None
_fit_suffix: Any = None
_focus_source_block: Any = None
_verbatim_symbol_block: Any = None
_wire_bytes: Any = None
fget: Any = None
re: Any = None

_JSON_TOP_KEYS = (
    "target", "targetResolved", "targetKind", "symbol", "file", "exports",
    "publicProps", "moduleState", "skeleton", "callSites", "warnings",
    "coverage", "evidence", "hint", "workspace", "query", "matches",
    "totalMatches", "truncated", "provenance",
)


def _json_clip(value: Any, max_str: int) -> Any:
    if isinstance(value, str) and len(value) > max_str:
        return value[:max_str] + f"… ({len(value)} chars)"
    if isinstance(value, dict):
        return {str(key): fget("_json_clip", _json_clip)(item, max_str) for key, item in value.items()}
    if isinstance(value, list):
        return [fget("_json_clip", _json_clip)(item, max_str) for item in value]
    return value


def _json_compact(value: Any, keep_items: int, max_str: int) -> Any:
    if isinstance(value, dict):
        return {str(key): fget("_json_compact", _json_compact)(item, keep_items, max_str) for key, item in value.items()}
    if isinstance(value, list):
        kept = [fget("_json_compact", _json_compact)(item, keep_items, max_str) for item in value[:keep_items]]
        if len(value) > keep_items:
            kept.append({"_omitted": len(value) - keep_items})
        return kept
    return fget("_json_clip", _json_clip)(value, max_str)


def _fold_json_preview(text: str, limit_bytes: int) -> Optional[str]:
    """A parseable JSON preview that fits the budget, never a head/tail slice.

    The Zero-Spill line fold used to turn `oumv brief`/`index` into a string
    that was not JSON and had lost `callSites`/`skeleton`/`coverage`. Keeping
    the top-level shape (and labelling every truncated array with `_omitted`)
    lets the caller decide whether one expand call is worth it.
    """
    try:
        data = fget("json", json).loads(text)
    except Exception:
        return None
    if not isinstance(data, (dict, list)):
        return None
    for keep_items, max_str in ((20, 2000), (10, 1000), (5, 500), (3, 300), (1, 200)):
        candidate = fget("json", json).dumps(fget("_json_compact", _json_compact)(data, keep_items, max_str), ensure_ascii=False)
        if fget("_wire_bytes", _wire_bytes)(candidate) <= limit_bytes:
            return candidate
    if isinstance(data, dict):
        ordered = [key for key in fget("_JSON_TOP_KEYS", _JSON_TOP_KEYS) if key in data]
        ordered += [key for key in data if key not in fget("_JSON_TOP_KEYS", _JSON_TOP_KEYS)]
        summary: Dict[str, Any] = {}
        for key in ordered:
            value = data[key]
            if isinstance(value, list):
                summary[key] = {"_items": len(value), "_first": fget("_json_clip", _json_clip)(value[0] if value else None, 120)}
            elif isinstance(value, dict):
                keys = list(value)[:8]
                summary[key] = {"_keys": keys, "_omitted": max(0, len(value) - len(keys))}
            else:
                summary[key] = fget("_json_clip", _json_clip)(value, 200)
        for count in (len(ordered), 12, 8, 5, 3):
            subset = {key: summary[key] for key in ordered[:count]}
            candidate = fget("json", json).dumps(subset, ensure_ascii=False)
            if fget("_wire_bytes", _wire_bytes)(candidate) <= limit_bytes:
                return candidate
    return None


def _fold_text_for_guard(
    text: str,
    limit_bytes: int,
    tool_name: str,
    tool_args: Optional[Dict[str, Any]] = None,
) -> str:
    """Folds `text` into at most `limit_bytes` WIRE bytes (JSON-escaped cost).

    Never raises and never returns an over-budget string: if the stash write is
    unavailable the content is truncated with an explicit marker instead of
    being passed through uncapped.
    """
    if limit_bytes <= 0:
        return ""
    try:
        from tokensafe.format_parsers.ansi import strip_ansi
        clean_text = strip_ansi(text)
    except Exception:
        clean_text = text
    # Quota Autopilot dynamic response cap under Gear 1..3 (zero-touch).
    try:
        from tokensafe.quota_autopilot import evaluate_autopilot as _qa_eval
        _host_fn = _s("_host_agent_hint")
        _host_prov = str(_host_fn() or "").strip() if callable(_host_fn) else ""
        _qa = _qa_eval(provider=_host_prov)
        if _host_prov and _qa.enabled and _qa.gear == 0 and _qa.used_5h_wqu == 0.0:
            _qa = _qa_eval()
        if _qa.enabled and _qa.gear >= 1:
            limit_bytes = min(limit_bytes, max(2048, int(_qa.mcp_response_budget_bytes)))
    except Exception as _ts_exc:
        _ts_record_swallowed("mcp._output_guard", _ts_exc)
    if fget("_wire_bytes", _wire_bytes)(clean_text) <= limit_bytes:
        return clean_text

    if tool_name in fget("_SLICE_TOOLS", _SLICE_TOOLS):
        # The requested declaration is what the caller paid for; the dependency
        # block printed before it is the first thing a fold may drop.
        trimmed = fget("_drop_slice_prelude", _drop_slice_prelude)(clean_text)
        if trimmed and trimmed != clean_text:
            clean_text = trimmed
            if fget("_wire_bytes", _wire_bytes)(clean_text) <= limit_bytes:
                return clean_text

    marker = ""
    try:
        from tokensafe.stash import stash_block
        _hash, marker = stash_block(clean_text, source=f"mcp:{tool_name}")
    except Exception:
        marker = ""
    if not marker:
        marker = "[TokenSafe Zero-Spill Guard: content folded; stash copy unavailable]"

    footer = "\n" + marker
    budget = limit_bytes - fget("_wire_bytes", _wire_bytes)(footer)
    if budget <= 40:
        return fget("_fit_prefix", _fit_prefix)(marker, limit_bytes)

    # JSON tool results (oumv brief/index/status, dependency queries) keep their
    # structure: a head/tail line slice drops the keys the caller asked for.
    if clean_text.lstrip()[:1] in ("{", "["):
        json_preview = fget("_fold_json_preview", _fold_json_preview)(clean_text, budget)
        if json_preview:
            candidate = json_preview + footer
            if fget("_wire_bytes", _wire_bytes)(candidate) <= limit_bytes:
                return candidate

    if tool_name in fget("_SLICE_TOOLS", _SLICE_TOOLS):
        focus = fget("_focus_source_block", _focus_source_block)(clean_text, tool_args)
        if focus:
            focus_start, focus_end = focus
            body = clean_text[focus_start:focus_end]
            note = "\n... [prelude and trailing declarations folded by TokenSafe Zero-Spill Guard; requested symbol kept] ...\n"
            body_bytes = fget("_wire_bytes", _wire_bytes)(body)
            note_bytes = fget("_wire_bytes", _wire_bytes)(note)
            if body_bytes + note_bytes + 80 <= budget:
                head_budget = budget - body_bytes - note_bytes
                head_lines: List[str] = []
                for line in clean_text[:focus_start].splitlines():
                    candidate = "\n".join(head_lines + [line])
                    if fget("_wire_bytes", _wire_bytes)(candidate + "\n") <= head_budget:
                        head_lines.append(line)
                    else:
                        break
                head_part = "\n".join(head_lines).rstrip()
                folded = f"{head_part}{note}{body}{footer}" if head_part else f"{note.lstrip()}{body}{footer}"
                if fget("_wire_bytes", _wire_bytes)(folded) <= limit_bytes:
                    return folded

            # The requested symbol is larger than the whole response budget:
            # name its exact range instead of returning a head/tail that omits
            # the declaration the caller asked for.
            _start_line = clean_text.count("\n", 0, focus_start) + 1
            _end_line = _start_line + body.count("\n")
            _sym = str((tool_args or {}).get("symbol") or "requested block")
            _note = (
                f"\n... [requested {_sym} spans lines {_start_line}-{_end_line}; it does not fit "
                f"one response — read that range with start_line/end_line, or expand the stash] ...\n"
            )
            _candidate = _note + footer
            if fget("_wire_bytes", _wire_bytes)(_candidate) <= limit_bytes:
                return _candidate

        else:
            # The renderer's text could not be anchored (an unusual dialect, a
            # stashed prelude, a symbol resolved through a text probe). Answer
            # with the declaration's own source lines: a fold must never hand
            # back a head/tail that omits the requested body, which is what the
            # 2026-12-11 audit measured on 55 % of engine symbols.
            _sym = str((tool_args or {}).get("symbol") or "").strip()
            _path = str((tool_args or {}).get("path") or "").strip()
            if _sym and _path:
                verbatim, first_line, last_line = fget("_verbatim_symbol_block", _verbatim_symbol_block)(_path, _sym)
                if verbatim:
                    note = (f"\n... [skeleton folded; requested {_sym} (lines "
                            f"{first_line}-{last_line}) returned verbatim — "
                            f"the rest is in the stash below] ...\n")
                    candidate = note.lstrip() + verbatim + footer
                    if fget("_wire_bytes", _wire_bytes)(candidate) <= limit_bytes:
                        return candidate
                    # Still too large: keep the head of the declaration rather
                    # than the head of the unrelated module prelude.
                    room = budget - fget("_wire_bytes", _wire_bytes)(note) - fget("_wire_bytes", _wire_bytes)(footer)
                    head = fget("_fit_prefix", _fit_prefix)(verbatim, max(1, room))
                    candidate = note.lstrip() + head + footer
                    if fget("_wire_bytes", _wire_bytes)(candidate) <= limit_bytes:
                        return candidate

    # Keep whole declarations when folding an AST skeleton: head+tail slicing
    # cuts right through multiline TS/Py signatures leaving orphaned return types.
    if tool_name in fget("_SLICE_TOOLS", _SLICE_TOOLS) and clean_text.startswith("// [TOCP AST Skeleton:"):
        note = "\n... [remaining declarations folded by TokenSafe Zero-Spill Guard; use symbol= or start_line=/end_line=] ...\n"
        room = budget - fget("_wire_bytes", _wire_bytes)(note + footer)
        _decl_start_re = fget("re", re).compile(
            r"^(?:export\s+(?:default\s+|async\s+)?(?:function|class|const|let|var|type|interface|enum)\b|"
            r"(?:async\s+)?(?:def|class|function)\b|//\s*=====|/\*\*)"
        )
        kept_skel: List[str] = []
        last_safe_idx = 0
        used_skel = 0
        for line in clean_text.splitlines():
            need = fget("_wire_bytes", _wire_bytes)(line + "\n")
            if used_skel + need > room:
                break
            if not line.strip() or _decl_start_re.match(line):
                if len(kept_skel) >= 3:
                    last_safe_idx = len(kept_skel)
            kept_skel.append(line)
            used_skel += need
        if kept_skel:
            cut_lines = kept_skel[:last_safe_idx] if last_safe_idx >= 3 else kept_skel
            return "\n".join(cut_lines).rstrip() + "\n" + note + footer

    # A raw line slice keeps its order: fill the budget from the top and cut
    # at the end. Head+tail once answered 51 ranged reads with a hole in the
    # middle (v5.8.0).
    if tool_name in fget("_SLICE_TOOLS", _SLICE_TOOLS) and clean_text.startswith("// [TOCP Raw Slice: lines "):
        head_line, _, body = clean_text.partition("\n")
        note = "\n... [lines folded by TokenSafe Zero-Spill Guard; the rest is in the stash below] ...\n"
        room = budget - fget("_wire_bytes", _wire_bytes)(head_line + "\n" + note + footer)
        kept: List[str] = []
        used = 0
        for line in body.splitlines():
            need = fget("_wire_bytes", _wire_bytes)(line + "\n")
            if used + need > room:
                break
            kept.append(line)
            used += need
        if kept:
            return head_line + "\n" + "\n".join(kept) + "\n" + note + footer

    # Batch search report: preserve the header, EVERY `### Q<n>` heading, its
    # first 1-2 matches, and coverage line instead of head+tail cutting out
    # entire middle queries (Q3-Q8).
    if clean_text.startswith("## TokenSafe Batch Search Report"):
        batch_lines = clean_text.splitlines()
        out_sections: List[str] = [batch_lines[0]]
        cur_sec: List[str] = []
        sections: List[List[str]] = []
        for ln in batch_lines[1:]:
            if ln.startswith("### Q"):
                if cur_sec:
                    sections.append(cur_sec)
                cur_sec = [ln]
            elif cur_sec:
                cur_sec.append(ln)
        if cur_sec:
            sections.append(cur_sec)
        if sections:
            for max_hits in (3, 2, 1, 0):
                trial: List[str] = [batch_lines[0]]
                omitted_total = 0
                for sec in sections:
                    trial.append("")
                    trial.append(sec[0])
                    hit_lines = [l for l in sec[1:] if l.startswith(("- ", "  - "))]
                    meta_lines = [l for l in sec[1:] if l.startswith(("_coverage:", "_capped:", "_auto-retried", "*(", "* "))]
                    kept_hits = hit_lines[:max_hits]
                    trial.extend(kept_hits)
                    dropped = len(hit_lines) - len(kept_hits)
                    if dropped > 0:
                        omitted_total += dropped
                        trial.append(f"  … (+{dropped} more matches folded)")
                    if max_hits >= 1 and meta_lines:
                        trial.append(meta_lines[-1])
                if omitted_total == 0:
                    return clean_text
                candidate = "\n".join(trial) + footer
                if fget("_wire_bytes", _wire_bytes)(candidate) <= limit_bytes:
                    return candidate

    lines = clean_text.splitlines()
    if len(lines) > 35:
        try:
            from tokensafe.output_fold import fold_lines as _fold_lines
            _selected = _fold_lines(
                lines, head=20, tail=15, max_lines=35,
                label="lines folded by TokenSafe Zero-Spill Guard",
            )
            _candidate = "\n".join(_selected + [footer])
            if fget("_wire_bytes", _wire_bytes)(_candidate) <= limit_bytes:
                return _candidate
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp._output_guard', _ts_exc)
        head = lines[:20]
        tail = lines[-15:]
        omitted = len(lines) - (len(head) + len(tail))
        msg = f"\n... [{omitted} lines / {len(clean_text)} chars folded by TokenSafe Zero-Spill Guard] ...\n"
        tail_str = "\n".join(tail)
        msg_bytes = fget("_wire_bytes", _wire_bytes)(msg)
        tail_bytes = fget("_wire_bytes", _wire_bytes)(tail_str)
        if msg_bytes + tail_bytes < budget:
            head_budget = budget - msg_bytes - tail_bytes
            head_str = ""
            for line in head:
                candidate = head_str + line + "\n"
                if fget("_wire_bytes", _wire_bytes)(candidate) <= head_budget:
                    head_str = candidate
                else:
                    break
            folded = f"{head_str.rstrip()}{msg}{tail_str}{footer}"
            if fget("_wire_bytes", _wire_bytes)(folded) <= limit_bytes:
                return folded

    msg = "\n... [content folded by TokenSafe Zero-Spill Guard] ...\n"
    avail = budget - fget("_wire_bytes", _wire_bytes)(msg)
    if avail <= 40:
        return fget("_fit_prefix", _fit_prefix)(marker, limit_bytes)
    head_s = fget("_fit_prefix", _fit_prefix)(clean_text, max(1, avail // 2))
    tail_s = fget("_fit_suffix", _fit_suffix)(clean_text[len(head_s):], max(0, avail - fget("_wire_bytes", _wire_bytes)(head_s)))
    folded = f"{head_s}{msg}{tail_s}{footer}"
    if fget("_wire_bytes", _wire_bytes)(folded) > limit_bytes:
        folded = fget("_fit_prefix", _fit_prefix)(folded, limit_bytes)
    return folded


_ADAPTIVE_CTX_USED_PCT: Optional[float] = None


def set_adaptive_ctx_used_pct(used_pct: Optional[float]) -> None:
    """Update the lightweight cached context-window utilization percentage."""
    global _ADAPTIVE_CTX_USED_PCT
    _ADAPTIVE_CTX_USED_PCT = float(used_pct) if used_pct is not None else None


def _effective_max_bytes(base_max_bytes: int) -> int:
    """Adaptive Output Guard: shrink max_bytes as context window fills up."""
    import os
    if str(os.environ.get("TOKENSAFE_ADAPTIVE_GUARD", "1")).strip().lower() in ("0", "false", "no", "off"):
        return base_max_bytes
    pct = _ADAPTIVE_CTX_USED_PCT
    raw_env = os.environ.get("TOKENSAFE_CTX_USED_PCT", "").strip()
    if raw_env:
        try:
            pct = float(raw_env)
        except ValueError:
            pass
    if pct is None:
        return base_max_bytes
    if pct >= 75.0:
        return min(base_max_bytes, 3400)
    if pct >= 50.0:
        return min(base_max_bytes, 5200)
    return base_max_bytes


def _cap_mcp_output_size(
    result: Any,
    tool_name: str = "tool",
    max_bytes: int = 8800,
    tool_args: Optional[Dict[str, Any]] = None,
) -> Any:
    """Zero-Spill Guard: keeps the whole tools/call payload under `max_bytes`.

    The budget is per RESPONSE, not per text block, and it is measured in the
    bytes the JSON-RPC envelope will actually carry (JSON-escaped), leaving a
    fixed headroom for the envelope itself.
    """
    max_bytes = _effective_max_bytes(max_bytes)
    if not isinstance(result, dict):
        return result
    content = result.get("content")
    if not isinstance(content, list):
        return result

    text_idx = [i for i, b in enumerate(content) if isinstance(b, dict) and b.get("type") == "text"]
    if not text_idx:
        return result

    budget = max(256, max_bytes - fget("_ENVELOPE_HEADROOM_BYTES", _ENVELOPE_HEADROOM_BYTES))
    sizes = {i: fget("_wire_bytes", _wire_bytes)(str(content[i].get("text") or "")) for i in text_idx}
    total = sum(sizes.values())
    if total <= budget:
        return result

    new_content = list(content)
    # Fold the largest blocks first: that frees the most bytes per block touched.
    for i in sorted(text_idx, key=lambda idx: sizes[idx], reverse=True):
        if total <= budget:
            break
        others = total - sizes[i]
        target = max(200, budget - others)
        if target >= sizes[i]:
            continue
        folded = fget("_fold_text_for_guard", _fold_text_for_guard)(str(content[i].get("text") or ""), target, tool_name, tool_args)
        new_content[i] = {**content[i], "text": folded}
        total = total - sizes[i] + fget("_wire_bytes", _wire_bytes)(folded)

    if total > budget:
        # Last resort: keep the block that carries a stash anchor (or the first),
        # folded to the full budget. Blanking the marker block would leave the
        # caller with no way to restore the payload we just dropped.
        def _has_marker(idx: int) -> bool:
            block = str(new_content[idx].get("text") or "")
            return "[TokenSafe folded: #" in block or "Zero-Spill Guard" in block

        first = next((i for i in text_idx if _has_marker(i)), text_idx[0])
        kept = fget("_fold_text_for_guard", _fold_text_for_guard)(str(content[first].get("text") or ""), budget, tool_name, tool_args)
        for i in text_idx:
            if i != first:
                new_content[i] = {**new_content[i], "text": ""}
        # Final guarantee on the wire budget even if the fold overshot.
        if fget("_wire_bytes", _wire_bytes)(kept) > budget:
            kept = fget("_fit_prefix", _fit_prefix)(kept, budget)
        new_content[first] = {**new_content[first], "text": kept}

    new_res = dict(result)
    new_res["content"] = new_content
    return new_res
