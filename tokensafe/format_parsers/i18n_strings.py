"""
String-catalog (i18n) parser and reducer.

A localization catalog is the one file type where TokenSafe's normal edge —
AST folding — does not apply: 100% of the payload is prose. A single
``messages/<locale>/<ns>.ts`` file holds 100-500 string leaves, and a review
pass over 12 locales means 12 x 19 files x ~1.4k keys of raw context.

This module gives the read path a real slice instead:

* ``parse()`` walks the TypeScript object literal and returns every string
  leaf with its exact character span (needed for byte-preserving write-back).
* ``reduce()`` returns a digest — group prefixes with key counts and length
  ranges, array shapes, and a reversible stash anchor — instead of the file.

It is deliberately a tokenizer, not a regex: Prettier wraps values onto the
next line, comments sit between keys, and values may contain the other quote
character.
"""

from __future__ import annotations

import bisect
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.stash import stash_block

# Directories that conventionally hold message catalogs.
_CATALOG_DIR_RE = re.compile(
    r"(?:^|[\\/])(messages|locales|locale|i18n|lang|langs|translations)(?:[\\/]|$)",
    re.IGNORECASE,
)
_CATALOG_EXTS = (".ts", ".js", ".mjs", ".cjs", ".cts", ".json")

# Rich-text markers used by the site's fill() helper: they are markup, not data.
RICH_MARKERS = frozenset({"em", "/em", "b", "/b", "c", "/c"})

# A key followed by a quoted value — inline (`k: 'v'`) or after `{`/`,`.
_SNIFF_KEY_RE = re.compile(r"(?:^|[{,]\s*)[A-Za-z_$][\w$]*\s*:\s*[\"']", re.MULTILINE)
# Code constructs that mean "this is a module, not a catalog".
_SNIFF_CODE_RE = re.compile(
    r"^\s*(?:import\s|export\s+(?:function|class|const\s+\w+\s*=\s*(?:\(|async))|function\s|=>)",
    re.MULTILINE,
)

MAX_DIGEST_GROUPS = 40
MIN_ENTRIES = 15
MIN_LINES = 40
_TYPE_ASSERTION_RE = re.compile(r"\b(?:as|satisfies)\b")


@dataclass(frozen=True)
class CatalogEntry:
    """One string leaf of a catalog."""

    path: str          # "landing.hero.title1", "landing.painLedger.rows[0].body"
    value: str         # decoded value
    value_start: int   # index of the opening quote in the source text
    value_end: int     # index just past the closing quote
    quote: str         # "'" or '"'
    line: int          # 1-based line of the opening quote


class CatalogParseError(ValueError):
    """Raised when the text is not a parsable catalog literal."""


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def _decode_escapes(raw: str) -> str:
    if "\\" not in raw:
        return raw
    out: List[str] = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch != "\\" or i + 1 >= len(raw):
            out.append(ch)
            i += 1
            continue
        nxt = raw[i + 1]
        if nxt == "n":
            out.append("\n")
            i += 2
        elif nxt == "t":
            out.append("\t")
            i += 2
        elif nxt == "r":
            out.append("\r")
            i += 2
        elif nxt in ("'", '"', "\\", "/"):
            out.append(nxt)
            i += 2
        elif nxt == "u" and i + 5 < len(raw):
            try:
                out.append(chr(int(raw[i + 2:i + 6], 16)))
                i += 6
            except ValueError:
                out.append(ch)
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


class _Parser:
    """Recursive-descent parser for the catalog object-literal subset."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.entries: List[CatalogEntry] = []
        self._nl_offsets: Optional[List[int]] = None

    def _line(self, index: int) -> int:
        """Equals `_line_of(self.text, index)`, via one shared newline table."""
        offsets = self._nl_offsets
        if offsets is None:
            offsets = [m.start() for m in re.finditer("\n", self.text)]
            self._nl_offsets = offsets
        return bisect.bisect_left(offsets, index) + 1

    # -- trivia ---------------------------------------------------------
    def _skip_trivia(self) -> None:
        text, n = self.text, len(self.text)
        while self.pos < n:
            ch = text[self.pos]
            if ch in " \t\r\n":
                self.pos += 1
            elif text.startswith("//", self.pos):
                nl = text.find("\n", self.pos)
                self.pos = n if nl < 0 else nl + 1
            elif text.startswith("/*", self.pos):
                end = text.find("*/", self.pos + 2)
                self.pos = n if end < 0 else end + 2
            else:
                return

    def _peek(self) -> str:
        self._skip_trivia()
        return self.text[self.pos] if self.pos < len(self.text) else ""

    def _expect(self, ch: str) -> None:
        if self._peek() != ch:
            raise CatalogParseError(
                f"expected {ch!r} at offset {self.pos} (line {self._line(self.pos)})"
            )
        self.pos += 1

    # -- terminals ------------------------------------------------------
    def _parse_string(self) -> Tuple[str, int, int, str]:
        quote = self._peek()
        if quote not in ("'", '"'):
            raise CatalogParseError(
                f"expected string at offset {self.pos} (line {self._line(self.pos)})"
            )
        start = self.pos
        i = self.pos + 1
        n = len(self.text)
        while i < n:
            ch = self.text[i]
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                raw = self.text[start + 1:i]
                self.pos = i + 1
                return _decode_escapes(raw), start, i + 1, quote
            i += 1
        raise CatalogParseError(f"unterminated string at offset {start}")

    def _parse_identifier(self) -> str:
        self._skip_trivia()
        m = re.match(r"[A-Za-z_$][\w$]*", self.text[self.pos:])
        if not m:
            raise CatalogParseError(
                f"expected identifier at offset {self.pos} (line {self._line(self.pos)})"
            )
        self.pos += m.end()
        return m.group(0)

    # -- grammar --------------------------------------------------------
    def parse_root(self) -> List[CatalogEntry]:
        prefix = self._move_to_root()
        self._expect("{")
        self._parse_object_body(prefix)
        return self.entries

    def _move_to_root(self) -> str:
        """Positions the cursor on the root `{`; returns the namespace prefix.

        `export const landing = { ... }` -> "landing"; `export default { ... }` -> "".
        """
        brace = self.text.find("{")
        if brace < 0:
            raise CatalogParseError("no object literal found")
        head = self.text[:brace]
        m = re.search(r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)", head)
        self.pos = brace
        return m.group(1) if m else ""

    def _parse_object_body(self, prefix: str) -> None:
        while True:
            c = self._peek()
            if c == "}":
                self.pos += 1
                return
            if c == "":
                raise CatalogParseError("unterminated object literal")
            key = self._parse_key()
            c = self._peek()
            if c != ":":
                # Shorthand property (`{ common, nav }` in the index aggregator).
                if c == ",":
                    self.pos += 1
                    continue
                if c == "}":
                    self.pos += 1
                    return
                raise CatalogParseError(
                    f"expected ':' after key {key!r} at offset {self.pos} "
                    f"(line {self._line(self.pos)})"
                )
            self.pos += 1
            path = f"{prefix}.{key}" if prefix else key
            self._parse_value(path)
            c = self._peek()
            if c == ",":
                self.pos += 1
                continue
            if c == "}":
                self.pos += 1
                return
            raise CatalogParseError(
                f"expected ',' or '}}' at offset {self.pos} (line {self._line(self.pos)})"
            )

    def _parse_key(self) -> str:
        c = self._peek()
        if c in ("'", '"'):
            value, _start, _end, _q = self._parse_string()
            return value
        return self._parse_identifier()

    def _parse_value(self, path: str) -> None:
        c = self._peek()
        if c in ("'", '"'):
            value, start, end, quote = self._parse_string()
            self.entries.append(CatalogEntry(path, value, start, end, quote, self._line(start)))
        elif c == "{":
            self.pos += 1
            self._parse_object_body(path)
        elif c == "[":
            self.pos += 1
            self._parse_array_body(path)
        else:
            # Non-string scalars are not expected in a catalog; tolerate and skip.
            start = self.pos
            while self.pos < len(self.text) and self.text[self.pos] not in ",}]":
                self.pos += 1
            if self.pos == start:
                raise CatalogParseError(
                    f"unexpected {c!r} at offset {self.pos} (line {self._line(self.pos)})"
                )
        self._skip_type_assertion()

    def _skip_type_assertion(self) -> None:
        """Skips a trailing TypeScript assertion (`as const`, `as Type`, `satisfies Type`).

        Catalog files are TypeScript: `id: 'context' as const` is valid there,
        and without this the parser stopped at `as` and rejected the whole file.
        """
        while True:
            self._skip_trivia()
            if not _TYPE_ASSERTION_RE.match(self.text, self.pos):
                return
            self.pos = _TYPE_ASSERTION_RE.match(self.text, self.pos).end()
            self._skip_type_expression()

    def _skip_type_expression(self) -> None:
        depth = 0
        while self.pos < len(self.text):
            ch = self.text[self.pos]
            if ch == "=" and self.text[self.pos:self.pos + 2] == "=>":
                self.pos += 2
                continue
            if ch in "<({[":
                depth += 1
            elif ch in ">)}]":
                if depth == 0:
                    return
                depth -= 1
            elif ch in ",;" and depth == 0:
                return
            self.pos += 1

    def _parse_array_body(self, prefix: str) -> None:
        index = 0
        while True:
            c = self._peek()
            if c == "]":
                self.pos += 1
                return
            if c == "":
                raise CatalogParseError("unterminated array literal")
            self._parse_value(f"{prefix}[{index}]")
            index += 1
            c = self._peek()
            if c == ",":
                self.pos += 1
                continue
            if c == "]":
                self.pos += 1
                return
            raise CatalogParseError(
                f"expected ',' or ']' at offset {self.pos} (line {self._line(self.pos)})"
            )


def parse(text: str) -> List[CatalogEntry]:
    """Parses a catalog literal into string leaves. Raises CatalogParseError."""
    if not text or "{" not in text:
        raise CatalogParseError("no object literal found")
    return _Parser(text).parse_root()


def try_parse(text: str) -> Tuple[List[CatalogEntry], Optional[str]]:
    """Returns (entries, error). Never raises."""
    try:
        return parse(text), None
    except CatalogParseError as exc:
        return [], str(exc)
    except Exception as exc:  # pragma: no cover - defensive
        return [], f"{type(exc).__name__}: {exc}"


def placeholders(value: str) -> List[str]:
    """Sorted placeholder multiset, rich-text markup stripped."""
    found = [m for m in re.findall(r"\{([^}]+)\}", value) if m not in RICH_MARKERS]
    return sorted(found)


def placeholder_mismatch(base: str, target: str) -> bool:
    return placeholders(base) != placeholders(target)


def sniff(text: str, min_keys: int = 15) -> bool:
    """Content-based catalog detection, for tool results with no path."""
    if not text or len(text) < 200:
        return False
    keys = len(_SNIFF_KEY_RE.findall(text))
    if keys < min_keys:
        return False
    code = len(_SNIFF_CODE_RE.findall(text))
    return keys >= code * 4


def locale_namespace_from_path(path: str) -> Tuple[str, str]:
    """`.../messages/ru/dashboard.ts` -> ("ru", "dashboard")."""
    parts = re.split(r"[\\/]+", os.path.normpath(path))
    name = parts[-1] if parts else ""
    ns = os.path.splitext(name)[0]
    locale = parts[-2] if len(parts) >= 2 else ""
    return locale, ns


def _group_prefixes(entries: List[CatalogEntry]) -> Dict[str, List[CatalogEntry]]:
    """Buckets entries by a display prefix, drilling down past dominant groups."""
    def first_segment(path: str) -> str:
        return re.split(r"[.\[]", path, maxsplit=1)[0]

    groups: Dict[str, List[CatalogEntry]] = {}
    for entry in entries:
        groups.setdefault(first_segment(entry.path), []).append(entry)

    total = max(1, len(entries))
    refined: Dict[str, List[CatalogEntry]] = {}
    for segment, bucket in groups.items():
        if len(bucket) > total * 0.4 and len({e.path for e in bucket}) > 12:
            for entry in bucket:
                parts = re.split(r"(?=[.\[])", entry.path, maxsplit=2)
                key = "".join(parts[:2])
                refined.setdefault(key, []).append(entry)
        else:
            refined[segment] = bucket
    return refined


def render_digest(
    content: str,
    entries: List[CatalogEntry],
    filename: str = "",
) -> str:
    """Builds the digest text (without the stash marker)."""
    locale, namespace = locale_namespace_from_path(filename) if filename else ("", "")
    groups = _group_prefixes(entries)
    ordered = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:MAX_DIGEST_GROUPS]

    header_bits = [f"file={os.path.basename(filename) or 'catalog'}"]
    if locale:
        header_bits.append(f"locale={locale}")
    if namespace:
        header_bits.append(f"ns={namespace}")
    lines = [
        f"# [TokenSafe Catalog Digest: {' | '.join(header_bits)} | "
        f"{len(entries)} keys, {len(content.splitlines())} lines, {len(groups)} groups]",
        "# groups (prefix: key count, value length range):",
    ]
    for prefix, bucket in ordered:
        lengths = [len(e.value) for e in bucket]
        lines.append(f"{prefix}: {len(bucket)} keys ({min(lengths)}-{max(lengths)} chars)")

    arrays = _array_shapes(entries)
    if arrays:
        lines.append("# arrays: " + "; ".join(arrays[:8]))

    lines.append(
        '# values: smart_read_file(path, keys=["a.b","c.d"]) or '
        "run_helper(action='dict', command=\"show --locale <locale> --keys a.b[,c.d]\", "
        "root='<project>') or smart_read_file(start_line=..., end_line=...)"
    )
    return "\n".join(lines)


def _array_shapes(entries: List[CatalogEntry]) -> List[str]:
    """`rows (3 items x {kicker,title,body})` for arrays of flat objects."""
    shapes: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        m = re.match(r"^(.*)\[(\d+)\]\.(\w+)$", entry.path)
        if m:
            prefix, idx, key = m.group(1), int(m.group(2)), m.group(3)
            shape = shapes.setdefault(prefix, {"max": -1, "keys": set()})
            shape["max"] = max(shape["max"], idx)
            shape["keys"].add(key)
            continue
        m = re.match(r"^(.*)\[(\d+)\]$", entry.path)
        if m:
            prefix, idx = m.group(1), int(m.group(2))
            shape = shapes.setdefault(prefix, {"max": -1, "keys": set()})
            shape["max"] = max(shape["max"], idx)
    out = []
    for prefix, shape in sorted(shapes.items()):
        count = shape["max"] + 1
        keys = sorted(shape["keys"])
        if keys:
            out.append(f"{prefix} ({count} items x {{{','.join(keys)}}})")
        else:
            out.append(f"{prefix} ({count} items)")
    return out


class StringCatalogReducer:
    """Format-parser contract: (text, was_reduced)."""

    @classmethod
    def is_string_catalog(cls, filename_or_path: str) -> bool:
        if not filename_or_path:
            return False
        path = str(filename_or_path)
        if not path.lower().endswith(_CATALOG_EXTS):
            return False
        return bool(_CATALOG_DIR_RE.search(path))

    @classmethod
    def parse(cls, content: str) -> List[CatalogEntry]:
        return parse(content)

    @classmethod
    def reduce(cls, content: str, filename: str = "") -> Tuple[str, bool]:
        if not content or content.count("\n") + 1 < MIN_LINES:
            return content, False
        entries, error = try_parse(content)
        if error or len(entries) < MIN_ENTRIES:
            return content, False

        digest = render_digest(content, entries, filename)
        if len(digest) >= len(content):
            return content, False
        _hash8, marker = stash_block(content, source="catalog")
        return f"{digest}\n{marker}" if marker else digest, True

    @classmethod
    def select(cls, content: str, wanted: List[str], filename: str = "") -> Optional[str]:
        """Exact values for the keys the caller named, instead of the digest.

        A name matches one leaf (`v2.homeHero.title`) or a prefix
        (`v2.contextPage`, `landing.rows[0]`) and returns every leaf under it.
        The whole file is stashed so a full restore is still one expand away.
        """
        entries, error = try_parse(content)
        if error or not entries:
            return None
        normalized = [str(item).strip() for item in wanted or [] if str(item).strip()]
        if not normalized:
            return None
        selected: List[CatalogEntry] = []
        seen = set()
        missing: List[str] = []
        for want in normalized:
            hits = [
                entry for entry in entries
                if entry.path == want
                or entry.path.startswith(want + ".")
                or entry.path.startswith(want + "[")
            ]
            if not hits:
                missing.append(want)
            for entry in hits:
                if entry.path not in seen:
                    seen.add(entry.path)
                    selected.append(entry)
        _hash8, marker = stash_block(content, source="catalog")
        lines = [
            f"# [TokenSafe Catalog Selection: file={os.path.basename(filename) or 'catalog'} | "
            f"{len(selected)} of {len(entries)} keys | asked {len(normalized)}]"
        ]
        for entry in selected:
            lines.append(f"{entry.path} = {entry.value!r}  # line {entry.line}")
        if missing:
            lines.append("# not found: " + ", ".join(missing[:20]))
        if marker:
            lines.append(marker)
        return "\n".join(lines)
