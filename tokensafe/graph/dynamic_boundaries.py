"""Query-time dynamic-dispatch boundary detection.

When static flow traversal stops at ``unresolvedCalls`` or fails to connect two
requested symbols, the cause is usually a dynamic-dispatch site (computed member
call, ``getattr``, dynamic import, reflection, event bus). Rather than guessing
an unreliable edge, this scanner reports the exact line, form, snippet, and any
statically-visible dispatch key — and points to live OUMV when available.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

_JS_LANGS = frozenset({"typescript", "javascript", "tsx", "jsx", "vue", "svelte", "astro", "mjs", "cjs"})
_PY_LANGS = frozenset({"python", "py", "pyw"})
_RB_LANGS = frozenset({"ruby", "rb"})
_JVM_CS_GO_LANGS = frozenset({"java", "kotlin", "kt", "csharp", "cs", "go"})
_HASH_COMMENT_LANGS = _PY_LANGS | _RB_LANGS

_EXT_TO_LANG: Dict[str, str] = {
    ".py": "python",
    ".pyw": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".java": "java",
    ".kt": "kotlin",
    ".cs": "csharp",
    ".rb": "ruby",
    ".vue": "vue",
    ".svelte": "svelte",
}


@dataclass(frozen=True)
class BoundaryMatch:
    """One detected dynamic-dispatch site."""

    form: str
    label: str
    file: str
    line: int
    snippet: str
    key: Optional[str] = None
    key_is_type: bool = False
    more_sites: int = 0

    def to_dict(self) -> Dict[str, object]:
        out: Dict[str, object] = {
            "form": self.form,
            "label": self.label,
            "file": self.file,
            "line": self.line,
            "snippet": self.snippet,
        }
        if self.key:
            out["key"] = self.key
        if self.key_is_type:
            out["keyIsType"] = True
        if self.more_sites:
            out["moreSites"] = self.more_sites
        return out


@dataclass(frozen=True)
class _FormSpec:
    form: str
    label: str
    pattern: re.Pattern[str]
    langs: Optional[frozenset] = None
    key_group: Optional[int] = None
    key_is_type: bool = False
    trailing_literal: bool = False


_SINGLE_STR_RE = re.compile(r"""^[^'"`]*(['"`])([\w.:-]{2,64})\1[^'"`]*$""")
_TRAILING_STR_RE = re.compile(r"""^\s*(['"`])([\w.:-]{2,64})\1""")
_TRAILING_NEW_RE = re.compile(r"""^\s*new\s+([A-Z][\w]{1,63})\b""")


_FORMS: Tuple[_FormSpec, ...] = (
    _FormSpec(
        form="computed-call",
        label="computed member call",
        pattern=re.compile(r"[\w$)\]]\s*\[([^[\]\n]{1,80})\]\s*\("),
        key_group=1,
    ),
    _FormSpec(
        form="dynamic-import",
        label="dynamic import",
        pattern=re.compile(r"\b(?:import|require)\s*\(([^)\n]{1,80})\)"),
        langs=_JS_LANGS,
        key_group=1,
    ),
    _FormSpec(
        form="dynamic-import",
        label="dynamic import_module",
        pattern=re.compile(r"\bimportlib\.import_module\s*\(([^)\n]{1,80})\)"),
        langs=_PY_LANGS,
        key_group=1,
    ),
    _FormSpec(
        form="python-getattr",
        label="getattr / globals dynamic dispatch",
        pattern=re.compile(r"\bgetattr\s*\([^,\n]+,\s*([^,)\n]{1,60})"),
        langs=_PY_LANGS,
        key_group=1,
    ),
    _FormSpec(
        form="python-getattr",
        label="globals/locals table dispatch",
        pattern=re.compile(r"\b(?:globals|locals)\s*\(\s*\)\s*\[([^\]\n]{1,60})\]\s*\("),
        langs=_PY_LANGS,
        key_group=1,
    ),
    _FormSpec(
        form="reflection-invoke",
        label="reflection method lookup",
        pattern=re.compile(r"\.(?:getMethod|GetMethod|MethodByName)\s*\("),
        langs=_JVM_CS_GO_LANGS,
        trailing_literal=True,
    ),
    _FormSpec(
        form="event-bus-dispatch",
        label="event/command bus dispatch",
        pattern=re.compile(r"\.(?:emit|dispatch|send)\s*\("),
        trailing_literal=True,
    ),
    _FormSpec(
        form="ruby-send",
        label="dynamic send dispatch",
        pattern=re.compile(r"\.(?:public_send|__send__|send)\s*\("),
        langs=_RB_LANGS,
        trailing_literal=True,
    ),
)


def lang_from_path(file_path: str) -> str:
    idx = file_path.rfind(".")
    if idx == -1:
        return ""
    return _EXT_TO_LANG.get(file_path[idx:].lower(), "")


def blank_comments_and_strings(text: str, lang: str = "") -> str:
    """Replace comment and string-literal interiors with spaces, preserving offsets and newlines."""
    n = len(text)
    out = list(text)
    hash_comments = lang.lower() in _HASH_COMMENT_LANGS
    py_triple = lang.lower() in _PY_LANGS
    i = 0
    while i < n:
        ch = text[i]
        # Line comments
        if hash_comments and ch == "#":
            while i < n and text[i] != "\n":
                out[i] = " "
                i += 1
            continue
        if not hash_comments and ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                out[i] = " "
                i += 1
            continue
        # Block comments
        if not hash_comments and ch == "/" and i + 1 < n and text[i + 1] == "*":
            out[i] = " "
            out[i + 1] = " "
            i += 2
            while i < n:
                if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    out[i] = " "
                    out[i + 1] = " "
                    i += 2
                    break
                if text[i] != "\n":
                    out[i] = " "
                i += 1
            continue
        # Triple-quoted Python strings
        if py_triple and ch in ('"', "'") and text[i:i + 3] == ch * 3:
            quote = ch * 3
            i += 3
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    if text[i] != "\n":
                        out[i] = " "
                    if text[i + 1] != "\n":
                        out[i + 1] = " "
                    i += 2
                    continue
                if text[i:i + 3] == quote:
                    i += 3
                    break
                if text[i] != "\n":
                    out[i] = " "
                i += 1
            continue
        # Single / double / backtick strings (keep quotes, blank interior)
        if ch in ('"', "'", "`"):
            quote_ch = ch
            i += 1
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    if c != "\n":
                        out[i] = " "
                    if text[i + 1] != "\n":
                        out[i + 1] = " "
                    i += 2
                    continue
                if c == quote_ch:
                    i += 1
                    break
                if c != "\n":
                    out[i] = " "
                i += 1
            continue
        i += 1
    return "".join(out)


def _snippet_around(text: str, idx: int) -> str:
    line_start = text.rfind("\n", 0, idx) + 1
    line_end = text.find("\n", idx)
    if line_end == -1:
        line_end = len(text)
    line = text[line_start:line_end].strip()
    return (line[:117] + "...") if len(line) > 120 else line


def _extract_literal_key(orig: str, start: int, end: int, spec: _FormSpec, match: re.Match[str]) -> Tuple[Optional[str], bool]:
    if spec.key_group is not None:
        g_start, g_end = match.span(spec.key_group)
        raw_inner = orig[g_start:g_end]
        m = _SINGLE_STR_RE.match(raw_inner)
        if m:
            # Literal import("foo") is ordinary, not dynamic dispatch
            if spec.form == "dynamic-import":
                return ("__STATIC_LITERAL__", False)
            return (m.group(2), False)
        return (None, False)
    if spec.trailing_literal:
        nl = orig.find("\n", end)
        window = orig[end:min(end + 80, nl if nl != -1 else len(orig))]
        m_str = _TRAILING_STR_RE.match(window)
        if m_str:
            return (m_str.group(2), False)
        m_new = _TRAILING_NEW_RE.match(window)
        if m_new:
            return (m_new.group(1), True)
    return (None, False)


def scan_dynamic_dispatch(
    body_text: str,
    *,
    file_path: str,
    start_line: int = 1,
    lang: str = "",
    limit: int = 8,
) -> List[BoundaryMatch]:
    """Scan a symbol body for dynamic-dispatch sites.

    Matches run on comment/string-blanked text while snippets and static keys
    are sliced from the original ``body_text`` at identical offsets.
    """
    if not body_text or limit <= 0:
        return []
    eff_lang = (lang or lang_from_path(file_path)).lower()
    stripped = blank_comments_and_strings(body_text, eff_lang)
    dedupe: Dict[Tuple[str, Optional[str]], List[BoundaryMatch]] = {}
    order: List[Tuple[str, Optional[str]]] = []

    for spec in _FORMS:
        if spec.langs is not None and eff_lang and eff_lang not in spec.langs:
            continue
        if spec.langs is not None and not eff_lang:
            continue
        for m in spec.pattern.finditer(stripped):
            key, key_is_type = _extract_literal_key(body_text, m.start(), m.end(), spec, m)
            if key == "__STATIC_LITERAL__":
                continue
            line_no = start_line + body_text.count("\n", 0, m.start())
            snippet = _snippet_around(body_text, m.start())
            dkey = (spec.form, key)
            if dkey not in dedupe:
                dedupe[dkey] = []
                order.append(dkey)
            dedupe[dkey].append(
                BoundaryMatch(
                    form=spec.form,
                    label=spec.label,
                    file=file_path,
                    line=line_no,
                    snippet=snippet,
                    key=key,
                    key_is_type=key_is_type,
                )
            )

    results: List[BoundaryMatch] = []
    for dkey in order:
        items = dedupe[dkey]
        first = items[0]
        if len(items) > 1:
            first = BoundaryMatch(
                form=first.form,
                label=first.label,
                file=first.file,
                line=first.line,
                snippet=first.snippet,
                key=first.key,
                key_is_type=first.key_is_type,
                more_sites=len(items) - 1,
            )
        results.append(first)
        if len(results) >= limit:
            break
    return results
