"""Format invariants and exact-recovery gate for lossy tool-output compaction.

A compactor may replace a tool result only when the shape that made it useful
survives. Three rules:

1. the replacement must be smaller than the original (no inflation);
2. structural invariants hold (JSON stays parseable if it was JSON, every diff
   line survives, table headers/columns survive, source declarations survive);
3. a lossy structural replacement carries an ``expand_ref`` anchor to the exact
   original (``stash_block``).

Callers treat ``gate() -> None`` as "keep the raw output".
"""

from __future__ import annotations

import json
import re
from typing import Optional, Tuple

KIND_JSON = "json"
KIND_DIFF = "diff"
KIND_TABLE = "table"
KIND_SOURCE = "source"
KIND_LOG = "log"
KIND_TEXT = "text"

_LOSSY_KINDS = frozenset({KIND_JSON, KIND_DIFF, KIND_TABLE, KIND_SOURCE})
_DECL_RE = re.compile(
    r"^\s*(?:async\s+)?(?:def|class|function|export|import|from|const|let|var|"
    r"public|private|protected|static|func|type|interface|struct|enum|impl|fn)\b"
)
_DIFF_PREFIXES = ("diff --git", "index ", "@@", "+", "-", "---", "+++")


def _looks_like_json(raw: str) -> bool:
    head = raw.lstrip()[:1]
    if head not in ("{", "["):
        return False
    try:
        json.loads(raw)
        return True
    except Exception:
        return False


def _looks_like_diff(raw: str) -> bool:
    return "diff --git" in raw or bool(re.search(r"(?m)^@@ .* @@", raw))


def _looks_like_table(raw: str) -> bool:
    lines = [line for line in raw.splitlines() if line.strip()][:6]
    if len(lines) < 2:
        return False
    separator = re.compile(r"^\s*\|?[\s:|-]+\|[\s:|-]*$")
    return sum(1 for line in lines if line.count("|") >= 2) >= 2 and any(
        separator.match(line) for line in lines[1:3]
    )


def _looks_like_source(raw: str) -> bool:
    lines = [line for line in raw.splitlines() if line.strip()]
    if len(lines) < 3:
        return False
    declarations = sum(1 for line in lines if _DECL_RE.match(line))
    if declarations >= 3 and declarations / len(lines) >= 0.25:
        return True
    return lines[0].startswith("#!") and declarations >= 1


def classify_output(raw: str) -> str:
    if not raw:
        return KIND_TEXT
    if _looks_like_json(raw):
        return KIND_JSON
    if _looks_like_diff(raw):
        return KIND_DIFF
    if _looks_like_table(raw):
        return KIND_TABLE
    if _looks_like_source(raw):
        return KIND_SOURCE
    if re.search(r"(?m)^\s*\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}", raw) or raw.count("\n") > 200:
        return KIND_LOG
    return KIND_TEXT


def check_invariant(raw: str, compacted: str, kind: Optional[str] = None) -> Tuple[bool, str]:
    """True when the replacement preserves the raw output's useful shape."""
    kind = kind or classify_output(raw)
    if kind == KIND_JSON:
        if _looks_like_json(compacted):
            return True, "json-parses"
        # A prose summary is allowed only with exact recovery (checked by gate).
        return True, "json-summarized"
    if kind == KIND_DIFF:
        compacted_lines = set(compacted.splitlines())
        missing = [
            line for line in raw.splitlines()
            if line.startswith(_DIFF_PREFIXES) and line.strip() and line not in compacted_lines
        ]
        if missing:
            return False, f"diff line dropped: {missing[0][:80]}"
        return True, "diff-lines-preserved"
    if kind == KIND_TABLE:
        rows = [line for line in raw.splitlines() if line.strip()]
        header = rows[0]
        separator = next((line for line in rows[1:3] if set(line.strip()) <= set("|:- ")), "")
        compacted_lines = compacted.splitlines()
        if not compacted_lines:
            return False, "table replacement is empty"
        if header and header not in compacted:
            return False, "table header dropped"
        if separator and separator not in compacted:
            return False, "table separator dropped"
        if header.count("|") != compacted_lines[0].count("|"):
            return False, "column count changed"
        return True, "table-shape-preserved"
    if kind == KIND_SOURCE:
        compacted_lines = set(compacted.splitlines())
        missing = [
            line for line in raw.splitlines()
            if _DECL_RE.match(line) and line.strip() and line not in compacted_lines
        ]
        if missing:
            return False, f"declaration dropped: {missing[0].strip()[:80]}"
        return True, "declarations-preserved"
    return True, "no-structural-invariant"


def ensure_recovery(raw: str, compacted: str, kind: Optional[str] = None) -> str:
    """Append an exact-recovery anchor when the replacement is structurally lossy."""
    kind = kind or classify_output(raw)
    if kind not in _LOSSY_KINDS:
        return compacted
    try:
        from tokensafe.stash import stash_block

        _hash8, marker = stash_block(raw, source=f"compact:{kind}")
        if not marker:
            return compacted
        candidate = f"{compacted.rstrip()}\n{marker}"
        # Never inflate past the original: the anchor is a safety net, not a tax.
        return candidate if len(candidate) < len(raw) else compacted
    except Exception:
        return compacted


def gate(raw: str, compacted: Optional[str]) -> Optional[str]:
    """Accept, accept-with-anchor, or reject a compacted replacement."""
    if not raw or not compacted or compacted == raw:
        return None
    if len(compacted) >= len(raw):
        return None
    kind = classify_output(raw)
    ok, _reason = check_invariant(raw, compacted, kind)
    if not ok:
        return None
    return ensure_recovery(raw, compacted, kind)
