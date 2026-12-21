"""Lossless ingress staging for long prompts.

A prompt over the threshold is stored verbatim (after secret redaction) in the
local stash, and the model receives a compact TOCP summary plus a section index
and a recovery handle. Sections are re-derived deterministically on retrieval,
so a later `ingress_show` returns exact source text rather than a summary.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

DEFAULT_THRESHOLD = 8000
MIN_THRESHOLD = 1000
MAX_INDEX_SECTIONS = 12
MAX_INDEX_CHARS = 4096
MAX_SECTION_TOKENS = 1200
DEFAULT_SHOW_TOKENS = 1500
MAX_SHOW_TOKENS = 6000

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*```")


@dataclass
class Section:
    index: int
    title: str
    start_line: int
    end_line: int
    text: str
    tokens: int

    def preview(self, limit: int = 100) -> str:
        first = " ".join(self.text.strip().splitlines()[:2]).strip()
        return first[: limit - 1] + "…" if len(first) > limit else first


def threshold() -> int:
    raw = os.environ.get("TOKENSAFE_INGRESS_THRESHOLD", "").strip()
    if not raw:
        return DEFAULT_THRESHOLD
    try:
        return max(MIN_THRESHOLD, int(raw))
    except ValueError:
        return DEFAULT_THRESHOLD


def _count(text: str) -> int:
    from tokensafe.tokenizer import count_tokens

    return count_tokens(text)


def _redact(text: str) -> str:
    try:
        from tokensafe.compactor import SecretRedactor

        result = SecretRedactor.redact_text(text)
        if isinstance(result, tuple):
            return str(result[0] or "")
        return str(result or "")
    except Exception:
        return text


def _split_long(lines: List[str], start_line: int, max_tokens: int) -> List[Section]:
    """Split an oversized block by lines, keeping a two-line overlap."""
    sections: List[Section] = []
    buffer: List[str] = []
    buffer_start = start_line

    def flush(end_line: int) -> None:
        nonlocal buffer, buffer_start
        if not buffer:
            return
        text = "\n".join(buffer)
        sections.append(Section(len(sections), "", buffer_start, end_line, text, _count(text)))
        buffer = []

    for offset, line in enumerate(lines):
        candidate = "\n".join(buffer + [line])
        if buffer and _count(candidate) > max_tokens:
            flush(start_line + offset - 1)
            buffer = buffer[-2:] if len(buffer) >= 2 else []
            buffer_start = start_line + offset - len(buffer)
        buffer.append(line)
    flush(start_line + len(lines) - 1)
    return sections


def split_sections(text: str, max_section_tokens: int = MAX_SECTION_TOKENS) -> List[Section]:
    """Deterministic markdown/code/paragraph split into retrievable sections."""
    if not text or not text.strip():
        return []
    lines = text.splitlines()
    blocks: List[tuple] = []  # (start_line, [lines])
    current: List[str] = []
    current_start = 1
    current_has_heading = False
    in_fence = False

    def flush(end_line: int) -> None:
        nonlocal current, current_start, current_has_heading
        if current:
            blocks.append((current_start, current))
            current = []
            current_has_heading = False

    for idx, line in enumerate(lines, 1):
        if _FENCE_RE.match(line):
            if not in_fence:
                if not current_has_heading:
                    flush(idx - 1)
                    current_start = idx
                in_fence = True
                current.append(line)
            else:
                current.append(line)
                flush(idx)
                in_fence = False
            continue
        if in_fence:
            current.append(line)
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            flush(idx - 1)
            current_start = idx
            current_has_heading = True
            current.append(line)
            continue
        if not line.strip():
            current.append(line)
            # A markdown section keeps its blank lines; plain text splits on paragraphs.
            if not current_has_heading:
                flush(idx)
            continue
        current.append(line)
    flush(len(lines))

    sections: List[Section] = []
    for start, block_lines in blocks:
        # Trim leading/trailing blank lines without losing interior text.
        while block_lines and not block_lines[0].strip():
            block_lines = block_lines[1:]
            start += 1
        while block_lines and not block_lines[-1].strip():
            block_lines = block_lines[:-1]
        if not block_lines:
            continue
        title = ""
        heading = _HEADING_RE.match(block_lines[0])
        if heading:
            title = heading.group(2).strip()
        text_block = "\n".join(block_lines)
        if _count(text_block) > max_section_tokens and len(block_lines) > 3:
            for part in _split_long(block_lines, start, max_section_tokens):
                part.index = len(sections)
                sections.append(part)
        else:
            sections.append(Section(len(sections), title, start, start + len(block_lines) - 1, text_block, _count(text_block)))
    return sections


def _handle_text(hash8: str, sections: List[Section]) -> str:
    lines = [
        f"[Ingress staged #{hash8} · {len(sections)} section(s)]",
    ]
    for section in sections[:MAX_INDEX_SECTIONS]:
        title = section.title or section.preview(60) or f"section {section.index}"
        lines.append(f"{section.index}. {title} (~{section.tokens} tok, L{section.start_line}-{section.end_line})")
    if len(sections) > MAX_INDEX_SECTIONS:
        lines.append(f"… {len(sections) - MAX_INDEX_SECTIONS} more sections")
    lines.append(
        f"Read one: session_context(action='ingress_show', hash='{hash8}', section=N); "
        f"or query: session_context(action='ingress_show', hash='{hash8}', query='...')"
    )
    text = "\n".join(lines)
    return text[:MAX_INDEX_CHARS]


def stage(prompt: str, agent: str = "", session_id: str = "",
          user_text: str = "") -> Optional[Dict[str, Any]]:
    """Stage a long prompt; returns handle/summary metadata or None below threshold.

    `user_text` is the user's own segment of a composite turn: the harness may
    glue `<system-reminder>` and TokenSafe hook blocks into the same message.
    The stash keeps the whole redacted prompt for exact retrieval, but sections
    and the TOCP summary are derived from `user_text` only, so harness frames do
    not become "intent" headers or section titles.
    """
    if not prompt or not prompt.strip():
        return None
    original_tokens = _count(prompt)
    clean = (user_text or "").strip()
    if not clean:
        # Defensive: direct callers may hand us the whole composite turn. Never
        # stage harness frames as if they were the user's intent.
        try:
            from tokensafe.injection_frame import extract_user_text

            clean = extract_user_text(prompt).strip()
        except Exception:
            clean = ""
    if not clean:
        return None
    source_text = clean
    source_tokens = _count(source_text)
    if source_tokens < threshold():
        return None
    redacted = _redact(prompt)
    redacted_source = _redact(source_text) if clean else redacted
    try:
        from tokensafe.stash import stash_block

        hash8, _marker = stash_block(redacted, source="ingress")
    except Exception:
        return None
    if not hash8:
        return None
    sections = split_sections(redacted_source)
    summary = ""
    try:
        from tokensafe.compactor import PromptCompactor

        compaction = PromptCompactor.compact(redacted_source, enable_distill=False)
        if compaction.get("saved_tokens", 0) >= 5:
            summary = f"[TOCP Compressed Intent]: {compaction['compact_text']}"
    except Exception:
        summary = ""
    handle = _handle_text(hash8, sections)
    context_text = f"{summary}\n{handle}" if summary else handle
    injected_tokens = _count(context_text)
    try:
        from tokensafe.metrics import MetricsTracker

        MetricsTracker().record_event(
            session_id=session_id or f"ingress:{agent or 'unknown'}",
            event_type="INGRESS_STAGE",
            original_tokens=original_tokens,
            optimized_tokens=injected_tokens,
            details={
                "agent": agent,
                "hash": hash8,
                "sections": len(sections),
                "redacted": redacted != prompt,
            },
        )
    except Exception as _ts_exc:
        _ts_record_swallowed('ingress_staging', _ts_exc)
    return {
        "hash": hash8,
        "sections": sections,
        "context_text": context_text,
        "handle_text": handle,
        "summary_text": summary,
        "original_tokens": original_tokens,
        "injected_tokens": injected_tokens,
        "saved_tokens": max(0, original_tokens - injected_tokens),
        "reduction_pct": round((1 - injected_tokens / original_tokens) * 100, 1) if original_tokens else 0.0,
    }


def append_handle(compacted_text: str, staged: Optional[Dict[str, Any]]) -> str:
    """Proxy helper: keep the recovery handle attached to an in-place replacement."""
    if not staged:
        return compacted_text
    return f"{compacted_text}\n{staged.get('handle_text') or ''}".strip()


def _rank_sections(query: str, sections: List[Section]) -> List[Section]:
    from tokensafe.transcript_recall import tokenize

    query_terms = set(tokenize(query))
    if not query_terms:
        return sections[:1]
    scored = []
    for section in sections:
        terms = set(tokenize(section.text))
        score = len(query_terms & terms)
        if score:
            scored.append((score, section.index, section))
    scored.sort(key=lambda item: (item[0], -item[1]), reverse=True)
    return [item[2] for item in scored[:2]]


def _truncate(text: str, max_tokens: int) -> tuple:
    tokens = _count(text)
    if tokens <= max_tokens:
        return text, tokens, False
    # Cut by characters in proportion, then verify; no tokenizer encode/decode needed.
    keep_chars = max(200, int(len(text) * (max_tokens / max(1, tokens)) * 0.95))
    trimmed = text[:keep_chars]
    while _count(trimmed) > max_tokens and len(trimmed) > 200:
        trimmed = trimmed[: int(len(trimmed) * 0.9)]
    return trimmed + f"\n… [section truncated: {max_tokens} of {tokens} tokens]", max_tokens, True


def show(
    hash_or_ref: str,
    section: Optional[int] = None,
    query: str = "",
    max_tokens: int = DEFAULT_SHOW_TOKENS,
    session_id: str = "",
) -> Dict[str, Any]:
    """Return a section (or the index) from a staged prompt."""
    from tokensafe.stash import retrieve_block

    content = retrieve_block(str(hash_or_ref or ""))
    if content is None:
        return {"ok": False, "reason": "ingress handle not found or expired (7-day retention)"}
    sections = split_sections(content)
    max_tokens = max(200, min(int(max_tokens or DEFAULT_SHOW_TOKENS), MAX_SHOW_TOKENS))
    selected: List[Section] = []
    if section is not None:
        try:
            wanted = int(section)
        except (TypeError, ValueError):
            wanted = -1
        selected = [s for s in sections if s.index == wanted]
    elif query:
        selected = _rank_sections(query, sections)
    if not selected:
        index = [
            {
                "index": s.index,
                "title": s.title or s.preview(60),
                "tokens": s.tokens,
                "lines": [s.start_line, s.end_line],
            }
            for s in sections
        ]
        payload = {
            "ok": True,
            "hash": str(hash_or_ref),
            "sections": index,
            "note": "pass `section` or `query` to retrieve exact text",
        }
        return payload
    parts = []
    total_tokens = 0
    truncated = False
    for item in selected:
        text, tokens, cut = _truncate(item.text, max_tokens)
        total_tokens += tokens
        truncated = truncated or cut
        parts.append(f"// [Ingress section {item.index} L{item.start_line}-L{item.end_line}]\n{text}")
    payload = {
        "ok": True,
        "hash": str(hash_or_ref),
        "sections": [{"index": s.index, "title": s.title, "lines": [s.start_line, s.end_line], "tokens": s.tokens} for s in selected],
        "text": "\n\n".join(parts),
        "tokens": total_tokens,
        "truncated": truncated,
    }
    try:
        from tokensafe.metrics import MetricsTracker

        MetricsTracker().record_event(
            session_id=session_id or "ingress",
            event_type="INGRESS_FETCH",
            original_tokens=0,
            optimized_tokens=total_tokens,
            details={"hash": str(hash_or_ref), "section": section, "query": bool(query), "truncated": truncated},
        )
    except Exception as _ts_exc:
        _ts_record_swallowed('ingress_staging', _ts_exc)
    return payload


def stats() -> Dict[str, Any]:
    """Distinct staged/fetched handles and the fetch rate."""
    staged: set = set()
    fetched: set = set()
    try:
        from tokensafe.metrics import MetricsTracker

        tracker = MetricsTracker()
        with tracker._get_connection() as conn:
            rows = conn.execute(
                "SELECT event_type, details FROM events "
                "WHERE event_type IN ('INGRESS_STAGE','INGRESS_FETCH')"
            ).fetchall()
        import json

        for row in rows:
            event_type = row["event_type"] if isinstance(row, dict) else row[0]
            raw = row["details"] if isinstance(row, dict) else row[1]
            try:
                details = json.loads(raw or "{}")
            except Exception as _ts_exc:
                _ts_record_swallowed('ingress_staging', _ts_exc)
                continue
            hash8 = str(details.get("hash") or "")
            if not hash8:
                continue
            (staged if event_type == "INGRESS_STAGE" else fetched).add(hash8)
    except Exception as _ts_exc:
        _ts_record_swallowed('ingress_staging', _ts_exc)
    return {
        "staged": len(staged),
        "fetched": len(fetched),
        "fetch_rate_pct": round(len(fetched & staged) / len(staged) * 100, 1) if staged else 0.0,
    }
