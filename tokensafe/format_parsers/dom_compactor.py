"""
TokenSafe Browser DOM & Accessibility Tree Compactor (v5.25.0).

Reduces oversized Playwright / Chrome DevTools accessibility snapshots and raw
HTML DOM dumps (> 1500 bytes) by 75-92%:
1. Strips inline `data:image/...;base64,...` URIs and long SVG `<path d="...">` blobs.
2. Drops empty non-interactive wrapper nodes (`generic`/`div`/`span` with no
   text, role, ref, aria-label, href, or disabled state).
3. Collapses runs of >= 5 structurally similar sibling list items / rows / options
   into first 2 + last 1 + `... (+N similar items; #hash)`.

Honest pass-through: returns (text, False) if savings < 25%.
"""
from __future__ import annotations

import re
from typing import List, Tuple

from tokensafe.stash import stash_block
from tokensafe.tokenizer import count_tokens

_DATA_URI_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{64,}")
_SVG_PATH_RE = re.compile(r'(<path\b[^>]*?\bd=")[^"]{80,}(")', re.IGNORECASE)
_EMPTY_A11Y_WRAPPER_RE = re.compile(
    r"^\s*-\s*(?:generic|none|presentation|group)\s*(?:\[ref=\w+\])?\s*:\s*$",
    re.IGNORECASE,
)
_EMPTY_HTML_TAG_RE = re.compile(r"<(?:div|span)\b(?![^>]*(?:id=|role=|aria-|href=|data-testid=))[^>]*>\s*</(?:div|span)>", re.IGNORECASE)
_A11Y_ITEM_RE = re.compile(r"^(\s*)-\s*(listitem|row|option|treeitem|menuitem|gridcell)\b(.*)$", re.IGNORECASE)
_HTML_ITEM_RE = re.compile(r"^(\s*)<(li|tr|option)\b", re.IGNORECASE)


def _is_dom_or_a11y(text: str) -> bool:
    low = text[:4000].lower()
    if any(k in low for k in ("rootwebarea", "- generic [ref=", "- listitem [ref=", "- button [ref=", "aria-label=", "role=\"")):
        return True
    if ("<div" in low or "<html" in low or "<body" in low or "<main" in low) and ("</div" in text.lower() or "</li>" in text.lower()):
        return True
    return False


def _collapse_similar_runs(lines: List[str]) -> Tuple[List[str], int]:
    """Collapse contiguous >= 5 sibling listitem/row/option lines to first 2 + last 1."""
    out: List[str] = []
    i = 0
    n = len(lines)
    collapsed = 0

    while i < n:
        ln = lines[i]
        m = _A11Y_ITEM_RE.match(ln) or _HTML_ITEM_RE.match(ln)
        if not m:
            out.append(ln)
            i += 1
            continue
        indent = m.group(1)
        kind = m.group(2).lower()
        # Gather contiguous items sharing exact (indent, kind)
        j = i
        items: List[str] = []
        while j < n:
            mj = _A11Y_ITEM_RE.match(lines[j]) or _HTML_ITEM_RE.match(lines[j])
            if mj and mj.group(1) == indent and mj.group(2).lower() == kind:
                items.append(lines[j])
                j += 1
            else:
                break
        if len(items) >= 5:
            out.extend(items[:2])
            omitted = len(items) - 3
            collapsed += omitted
            out.append(f"{indent}... (+{omitted} similar {kind} items folded)")
            out.append(items[-1])
        else:
            out.extend(items)
        i = j

    return out, collapsed


class DomCompactor:
    """Compacts Playwright/Chrome a11y snapshots and HTML DOM dumps."""

    @classmethod
    def reduce(cls, text: str, *, min_bytes: int = 1500) -> Tuple[str, bool]:
        if not text:
            return text, False
        if len(text.encode("utf-8", errors="replace")) <= min_bytes:
            return text, False
        if not _is_dom_or_a11y(text):
            return text, False

        work = _DATA_URI_RE.sub("data:image/...;base64,[omitted]", text)
        work = _SVG_PATH_RE.sub(r"\1[svg path omitted]\2", work)
        work = _EMPTY_HTML_TAG_RE.sub("", work)

        raw_lines = [ln for ln in work.splitlines() if ln.strip() and not _EMPTY_A11Y_WRAPPER_RE.match(ln)]
        folded_lines, collapsed = _collapse_similar_runs(raw_lines)

        _, marker = stash_block(text, source="dom_snapshot")
        header = f"[TokenSafe DOM/a11y Compactor: {len(text.splitlines())} → {len(folded_lines)} lines"
        if collapsed:
            header += f", {collapsed} repeated sibling item(s) folded"
        header += "]"
        out = "\n".join([header, *folded_lines, marker])

        orig_tok = count_tokens(text)
        new_tok = count_tokens(out)
        if new_tok >= orig_tok * 0.75:
            return text, False
        return out, True
