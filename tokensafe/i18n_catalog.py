"""
Deterministic string-catalog audits: lint, coverage, show, apply.

The point of this module is to turn "read 18 files per locale and judge every
sentence" into "list the 40 keys that are actually wrong". Every check is
deterministic — no model, no network, no guessing — so the same input always
produces the same punch list and the cost of a review pass stops scaling with
the size of the catalog.

Writing back is byte-preserving: the parser records each string's character
span, and a patch is spliced into the original text from the end backwards.
Prettier wrapping, comments, key order and trailing commas survive untouched.
"""

from __future__ import annotations

import difflib
import json
import os
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from tokensafe.format_parsers.i18n_strings import (
    CatalogEntry,
    StringCatalogReducer,
    locale_namespace_from_path,
    placeholders,
    try_parse,
)

CATALOG_EXTS = (".ts", ".js", ".mjs", ".cjs", ".cts", ".json")
CONFIG_NAMES = ("messages", "locales", "locale", "i18n", "lang", "langs", "translations")

# Brand terms that stay in Latin script in every locale.
GLOSSARY_TERMS = ("TokenSafe", "OUMV", "Sextant", "MCP", "OCC")

# English function words. Kept weak on purpose: a single hit never fires.
ENGLISH_STOPWORDS = frozenset({
    "the", "and", "of", "to", "you", "your", "with", "for", "this", "that",
    "from", "will", "not", "are", "was", "were", "have", "has", "can", "but",
    "all", "more", "than", "when", "what", "how", "about", "into", "does",
    "done", "run", "use", "it", "is", "be", "by", "on", "in", "at", "as",
})
STRONG_ENGLISH = frozenset({
    "the", "and", "of", "to", "your", "you", "with", "this", "that", "from",
})

# Literal-translation smells, per locale. Advisory only.
CALQUE_PATTERNS: Dict[str, Tuple[str, ...]] = {
    # Deliberately narrow: "данные" is data, "является" is the translationese tell.
    "ru": (r"\bявляется\b", r"\bосуществля\w+", r"\bпроизводится\b", r"\bв целях\b"),
    "uk": (r"\bздійсню\w+", r"\bв цілях\b"),
    "de": (r"\bwerden\b.*\b(?:von|durch)\b", r"\bist es\b", r"\bes ist\b"),
    "fr": (r"\bil est (?:important|nécessaire) de\b", r"\bse réalise\b"),
    "es": (r"\bse realiza\b", r"\bes necesario\b", r"\bse está\b"),
    "tr": (r"\bgerçekleştiril\w+", r"\bsöz konusu\b"),
    "pl": (r"\bjest (?:to|wykonywane)\b", r"\bw celu\b"),
    "pt": (r"\bé realizado\b", r"\bé necessário\b"),
    "kk": (r"\bболып табылады\b", r"\bжүзеге асырыл\w+"),
    "ja": (r"することができます", r"を行う"),
    "ko": (r"수 있습니다", r"를 수행"),
}

# Length corridors against English; CJK legitimately runs shorter.
LENGTH_BOUNDS: Dict[str, Tuple[float, float]] = {
    "ja": (0.25, 1.6), "ko": (0.25, 1.6), "kk": (0.5, 2.0),
}
DEFAULT_LENGTH_BOUNDS = (0.5, 2.0)

SEVERITY_ORDER = {"high": 0, "low": 1}
MAX_VALUE_PREVIEW = 240


@dataclass
class LocaleCatalog:
    """All string leaves of one locale, plus the source text per file."""

    messages_dir: str
    locale: str
    texts: Dict[str, str] = field(default_factory=dict)        # relpath -> text
    entries: Dict[str, CatalogEntry] = field(default_factory=dict)  # path -> entry
    owners: Dict[str, str] = field(default_factory=dict)       # path -> relpath
    unparsed: Dict[str, str] = field(default_factory=dict)     # relpath -> parse error


def resolve_messages_dir(root: str) -> Optional[str]:
    """Finds the message-catalog directory under a project root."""
    root = os.path.abspath(root)
    if os.path.basename(root) in CONFIG_NAMES and _looks_like_catalog_dir(root):
        return root
    candidates = [
        os.path.join(root, "src", "i18n", "messages"),
        os.path.join(root, "src", "i18n", "locales"),
        os.path.join(root, "src", "messages"),
        os.path.join(root, "src", "locales"),
        os.path.join(root, "messages"),
        os.path.join(root, "locales"),
        os.path.join(root, "i18n", "messages"),
        os.path.join(root, "app", "locales"),
        os.path.join(root, "public", "locales"),
    ]
    for cand in candidates:
        if _looks_like_catalog_dir(cand):
            return cand
    # Bounded walk: depth 4, at most 400 directories, skipping vendor/cache trees.
    _skip = {"node_modules", ".git", "dist", "build", ".bun-cache", ".claude", "backups", "graphify-out", ".tokensafe"}
    seen = 0
    for dirpath, dirnames, _files in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _skip and not d.startswith(".git")]
        depth = dirpath[len(root):].count(os.sep)
        if depth >= 4:
            dirnames[:] = []
            continue
        for name in list(dirnames):
            if seen > 400:
                return None
            seen += 1
            if name in CONFIG_NAMES:
                cand = os.path.join(dirpath, name)
                if _looks_like_catalog_dir(cand):
                    return cand
    return None


_FLAT_LOCALE_STEM_RE = re.compile(r"^[a-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})?$")


def _flat_locale_stem(filename: str) -> Optional[str]:
    """Returns the locale stem for flat catalogs like `en.json` or `pt-BR.ts`."""
    lower = filename.lower()
    if not lower.endswith(CATALOG_EXTS):
        return None
    stem, _ext = os.path.splitext(filename)
    if _FLAT_LOCALE_STEM_RE.fullmatch(stem):
        return stem
    return None


def _looks_like_catalog_dir(path: str) -> bool:
    if not os.path.isdir(path):
        return False
    try:
        with os.scandir(path) as entries:
            items = list(entries)
    except OSError:
        return False
    for entry in items:
        if entry.is_file() and _flat_locale_stem(entry.name) is not None:
            return True
    for sub in (d for d in items if d.is_dir() and _FLAT_LOCALE_STEM_RE.fullmatch(d.name)):
        try:
            with os.scandir(sub.path) as files:
                for f in files:
                    if f.is_file() and f.name.lower().endswith(CATALOG_EXTS):
                        return True
        except OSError:
            continue
    return False


def list_locales(messages_dir: str) -> List[str]:
    found = set()
    try:
        with os.scandir(messages_dir) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                if entry.is_dir():
                    found.add(entry.name)
                elif entry.is_file():
                    stem = _flat_locale_stem(entry.name)
                    if stem is not None:
                        found.add(stem)
    except OSError:
        return []
    return sorted(found)


_LOCALE_CACHE: "OrderedDict[Tuple[str, str, Tuple], LocaleCatalog]" = OrderedDict()
_LOCALE_CACHE_MAX = 24
# A locale is one path component (pt-BR, zh-Hans). Anything with a separator
# or a dot would let `--locale ../../..` read and rewrite files outside the
# messages directory.
_LOCALE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


def _safe_locale(locale: str) -> str:
    value = (locale or "").strip()
    if not _LOCALE_PATTERN.fullmatch(value):
        raise ValueError(f"invalid locale: {locale!r}")
    return value


def load_locale(messages_dir: str, locale: str) -> LocaleCatalog:
    """Parses every catalog file of a locale.

    Cached by each file's (name, mtime_ns, size). A directory mtime only
    changes when files are added or removed, so an edit made in place (an
    editor save, git checkout) kept serving the old text and `dict apply`
    wrote that stale text back over the fresh edit.
    """
    messages_dir = os.path.abspath(messages_dir)
    locale = _safe_locale(locale)
    locale_dir = os.path.join(messages_dir, locale)
    if os.path.isdir(locale_dir):
        real_locale_dir = os.path.realpath(locale_dir)
        try:
            names = sorted(
                (d for d in os.scandir(locale_dir)
                 if d.is_file() and d.name.lower().endswith(CATALOG_EXTS)
                 # A symlinked catalog would otherwise read/write outside the tree.
                 and os.path.dirname(os.path.realpath(d.path)) == real_locale_dir),
                key=lambda d: d.name,
            )
        except OSError:
            names = []
    else:
        real_messages_dir = os.path.realpath(messages_dir)
        try:
            names = sorted(
                (d for d in os.scandir(messages_dir)
                 if d.is_file() and _flat_locale_stem(d.name) == locale
                 and os.path.dirname(os.path.realpath(d.path)) == real_messages_dir),
                key=lambda d: d.name,
            )
        except OSError:
            names = []
    signature = []
    for dirent in names:
        try:
            st = dirent.stat()
        except OSError:
            continue
        signature.append((dirent.name, st.st_mtime_ns, st.st_size))
    key = (messages_dir, locale, tuple(signature))
    cached = _LOCALE_CACHE.get(key)
    if cached is not None:
        _LOCALE_CACHE.move_to_end(key)
        return cached

    catalog = LocaleCatalog(messages_dir=messages_dir, locale=locale)
    for dirent in names:
        try:
            # newline="" keeps CRLF catalogs CRLF when apply writes them back.
            with open(dirent.path, "r", encoding="utf-8", errors="replace", newline="") as handle:
                text = handle.read()
        except OSError:
            continue
        relpath = os.path.relpath(dirent.path, messages_dir)
        catalog.texts[relpath] = text
        entries, error = try_parse(text)
        if error:
            # A file that fails to parse used to vanish silently: coverage and
            # show then reported its keys as absent. Keep the failure visible.
            catalog.unparsed[relpath] = error
            continue
        for entry in entries:
            catalog.entries[entry.path] = entry
            catalog.owners[entry.path] = relpath

    _LOCALE_CACHE[key] = catalog
    if len(_LOCALE_CACHE) > _LOCALE_CACHE_MAX:
        _LOCALE_CACHE.popitem(last=False)
    return catalog


def clear_cache() -> None:
    _LOCALE_CACHE.clear()


# ---------------------------------------------------------------------------
# Heuristics
# ---------------------------------------------------------------------------

def _placeholder_only(value: str) -> bool:
    stripped = re.sub(r"\{[^}]+\}", "", value)
    return not stripped.strip(" \t.,:;!?()[]{}\"'`-–—·→✓%")


def _is_glossary_only(base: str) -> bool:
    rest = base
    for term in GLOSSARY_TERMS:
        rest = rest.replace(term, " ")
    return not re.search(r"[A-Za-z]{3,}", rest)


def _identical_code(base: str, target: str) -> bool:
    if base.strip() != target.strip():
        return False
    if len(base.strip()) < 12:
        return False
    if _is_glossary_only(base) or _placeholder_only(base):
        return False
    if "@" in base:
        return False
    if not re.search(r"[A-Za-z]{3,}", base):
        return False
    return True


def _identical_severity(base: str) -> str:
    """Brand names stay identical on purpose; untranslated prose does not.

    A hit is `high` only when the base reads like a sentence — at least four
    words and at least one English function word. "TokenSafe Community
    Edition" or "Cursor Pro / Claude Pro / Windsurf" fall to `low`.
    """
    words = re.findall(r"[A-Za-z']+", base.lower())
    if len(words) >= 4 and (set(words) & STRONG_ENGLISH):
        return "high"
    return "low"


def _glossary_severity(term: str) -> str:
    return "high" if term in ("TokenSafe", "OUMV", "Sextant") else "low"


def _english_leak(target: str) -> bool:
    words = re.findall(r"[A-Za-z']+", target.lower())
    if len(target) < 30 or len(words) < 4:
        return False
    hits = {w for w in words if w in ENGLISH_STOPWORDS}
    strong = hits & STRONG_ENGLISH
    return len(hits) >= 3 and bool(strong)


def _glossary_lost(base: str, target: str) -> Optional[str]:
    for term in GLOSSARY_TERMS:
        if term in base and term not in target:
            return term
    return None


def _length_outlier(locale: str, base: str, target: str) -> bool:
    if len(base) < 25 or len(target) < 3:
        return False
    lo, hi = LENGTH_BOUNDS.get(locale, DEFAULT_LENGTH_BOUNDS)
    ratio = len(target) / max(1, len(base))
    return ratio < lo or ratio > hi


def _calque(locale: str, target: str) -> Optional[str]:
    for pattern in CALQUE_PATTERNS.get(locale, ()):
        m = re.search(pattern, target, re.IGNORECASE)
        if m:
            return m.group(0)
    return None


def _unparsed_files(*catalogs: LocaleCatalog) -> List[Dict[str, str]]:
    """Catalog files skipped because their syntax did not parse."""
    out: List[Dict[str, str]] = []
    seen = set()
    for catalog in catalogs:
        for relpath, error in sorted(catalog.unparsed.items()):
            marker = (catalog.locale, relpath)
            if marker in seen:
                continue
            seen.add(marker)
            out.append({"locale": catalog.locale, "file": relpath, "error": error})
    return out


def lint(
    messages_dir: str,
    locale: str,
    base_locale: str = "en",
    severity: str = "all",
    limit: int = 0,
) -> Dict[str, Any]:
    """Compares one locale against the base and returns the suspect list."""
    target = load_locale(messages_dir, locale)
    base = load_locale(messages_dir, base_locale)
    if locale == base_locale:
        return {
            "locale": locale, "base": base_locale, "messages_dir": messages_dir,
            "stats": {"target_keys": len(target.entries), "suspects": 0, "by_reason": {}},
            "suspects": [], "note": "target equals base locale",
            "unparsed_files": _unparsed_files(target, base),
        }

    suspects: List[Dict[str, Any]] = []
    by_reason: Dict[str, int] = {}
    duplicate_seen: Dict[str, str] = {}

    for path in sorted(base.entries):
        base_value = base.entries[path].value
        entry = target.entries.get(path)
        if entry is None:
            reasons = []
            if locale == base_locale:
                continue
            by_reason["missing"] = by_reason.get("missing", 0) + 1
            suspects.append({
                "path": path, "reasons": ["missing"], "severity": "high",
                "base": base_value, "target": None,
            })
            continue

        value = entry.value
        reasons: List[str] = []
        if _identical_code(base_value, value):
            reasons.append("identical")
        if placeholders(base_value) != placeholders(value):
            reasons.append("placeholder_mismatch")
        if _english_leak(value):
            reasons.append("contains_english")
        term = _glossary_lost(base_value, value)
        if term:
            reasons.append(f"glossary:{term}")
        if _length_outlier(locale, base_value, value):
            reasons.append("length_ratio")
        calque = _calque(locale, value)
        if calque:
            reasons.append(f"calque:{calque}")
        if len(value) >= 20 and " " in value:
            first = duplicate_seen.get(value)
            if first and first != path:
                reasons.append(f"duplicate:{first}")
            else:
                duplicate_seen[value] = path

        if not reasons:
            continue
        high = "placeholder_mismatch" in reasons or "contains_english" in reasons
        if "identical" in reasons and _identical_severity(base_value) == "high":
            high = True
        for reason in reasons:
            if reason.startswith("glossary:") and _glossary_severity(reason.split(":", 1)[1]) == "high":
                high = True
        for reason in reasons:
            key = reason.split(":", 1)[0]
            by_reason[key] = by_reason.get(key, 0) + 1
        suspects.append({
            "path": path, "reasons": reasons, "severity": "high" if high else "low",
            "base": base_value, "target": value,
        })

    for path in sorted(set(target.entries) - set(base.entries)):
        by_reason["orphan"] = by_reason.get("orphan", 0) + 1
        suspects.append({
            "path": path, "reasons": ["orphan"], "severity": "high",
            "base": None, "target": target.entries[path].value,
        })

    total_all = len(suspects)
    if severity == "high":
        suspects = [s for s in suspects if s["severity"] == "high"]
    suspects.sort(key=lambda s: (SEVERITY_ORDER.get(s["severity"], 9), s["path"]))
    if limit and limit > 0:
        suspects = suspects[:limit]

    return {
        "locale": locale,
        "base": base_locale,
        "messages_dir": messages_dir,
        "stats": {
            "base_keys": len(base.entries),
            "target_keys": len(target.entries),
            "missing": by_reason.get("missing", 0),
            "orphan": by_reason.get("orphan", 0),
            "total_suspects": total_all,
            "suspects": len(suspects),
            "by_reason": dict(sorted(by_reason.items(), key=lambda kv: -kv[1])),
        },
        "suspects": suspects,
        "unparsed_files": _unparsed_files(target, base),
    }


def coverage(messages_dir: str, base_locale: str = "en") -> Dict[str, Any]:
    """Per-locale key coverage without the per-key suspect list."""
    base = load_locale(messages_dir, base_locale)
    locales: List[Dict[str, Any]] = []
    unparsed_all: List[Dict[str, str]] = []
    for locale in list_locales(messages_dir):
        catalog = load_locale(messages_dir, locale)
        unparsed_row = _unparsed_files(catalog)
        unparsed_all.extend(unparsed_row)
        if locale == base_locale:
            locales.append({
                "locale": locale,
                "files": len(catalog.texts),
                "keys": len(catalog.entries),
                "missing": 0,
                "orphan": 0,
                "identical_to_base": 0,
                "placeholder_mismatch": 0,
                "untranslated_pct": 0.0,
                "unparsed_files": unparsed_row,
            })
            continue
        identical = sum(
            1 for path, entry in catalog.entries.items()
            if path in base.entries and _identical_code(base.entries[path].value, entry.value)
        )
        placeholder_bad = sum(
            1 for path, entry in catalog.entries.items()
            if path in base.entries
            and placeholders(base.entries[path].value) != placeholders(entry.value)
        )
        locales.append({
            "locale": locale,
            "files": len(catalog.texts),
            "keys": len(catalog.entries),
            "missing": len(set(base.entries) - set(catalog.entries)),
            "orphan": len(set(catalog.entries) - set(base.entries)),
            "identical_to_base": identical,
            "placeholder_mismatch": placeholder_bad,
            "untranslated_pct": round(100.0 * identical / max(1, len(catalog.entries)), 2),
            "unparsed_files": unparsed_row,
        })
    return {
        "messages_dir": messages_dir,
        "base": base_locale,
        "base_keys": len(base.entries),
        "locales": locales,
        "unparsed_files": unparsed_all,
    }


def show(messages_dir: str, locale: str, paths: Sequence[str]) -> Dict[str, Any]:
    """Exact values for the requested paths (prefix match expands)."""
    catalog = load_locale(messages_dir, locale)
    out: Dict[str, Any] = {}
    hints: Dict[str, str] = {}
    for wanted in paths:
        if wanted in catalog.entries:
            out[wanted] = catalog.entries[wanted].value
            continue
        prefix = wanted.rstrip(".")
        matches = {
            path: entry.value for path, entry in catalog.entries.items()
            if path == prefix or path.startswith(prefix + ".") or path.startswith(prefix + "[")
        }
        if matches:
            out[wanted] = matches
        else:
            out[wanted] = None
            if catalog.unparsed:
                where = ", ".join(sorted(catalog.unparsed))
                hints[wanted] = (
                    f"null here does not mean the key is absent: {len(catalog.unparsed)} "
                    f"catalog file(s) failed to parse ({where}) and were skipped"
                )
    result: Dict[str, Any] = {"locale": locale, "values": out}
    if hints:
        result["hints"] = hints
    return result


# ---------------------------------------------------------------------------
# Write-back
# ---------------------------------------------------------------------------

def _quote_and_escape(value: str, preferred: str = "'") -> Tuple[str, str]:
    """Returns (literal_with_quotes, quote_char) preserving the original style."""
    quote = preferred if preferred in ("'", '"') else "'"
    if quote == "'" and "'" in value and '"' not in value:
        quote = '"'
    escaped = value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    if quote == "'":
        escaped = escaped.replace("'", "\\'")
    else:
        escaped = escaped.replace('"', '\\"')
    return f"{quote}{escaped}{quote}", quote


def _splice(text: str, replacements: List[Tuple[int, int, str]]) -> str:
    """Applies (start, end, literal) replacements from the end backwards."""
    out = text
    for start, end, literal in sorted(replacements, key=lambda r: r[0], reverse=True):
        out = out[:start] + literal + out[end:]
    return out


def _line_indent(text: str, pos: int) -> str:
    start = text.rfind("\n", 0, pos) + 1
    line = text[start:pos]
    return line[: len(line) - len(line.lstrip())]


def _anchor_leaf(catalog: Dict[str, Any], anchor: str):
    """The leaf to insert after: the exact key, or the last leaf under a prefix."""
    entries = catalog.entries
    if anchor in entries:
        return anchor, entries[anchor]
    prefix = anchor.rstrip(".") + "."
    leaves = [(path, entry) for path, entry in entries.items() if path.startswith(prefix)]
    if not leaves:
        return None, None
    leaves.sort(key=lambda item: item[1].value_start)
    return leaves[-1]


def _plan_insert(catalog: Dict[str, Any], path: str, value: str, after: str,
                 per_file: Dict[str, List[Tuple[int, int, str]]],
                 changed: List[Dict[str, Any]]) -> str:
    """Queue a new leaf key after an anchor line; returns a refusal reason or ''."""
    if not after:
        return "path not found in locale (pass --add --after <key> to create it)"
    leaf = path.rsplit(".", 1)[-1]
    if not leaf or "." in leaf or "[" in leaf:
        return "add writes one flat key; nested objects are edited by hand"
    anchor_path, anchor = _anchor_leaf(catalog, after)
    if anchor is None:
        return f"anchor not found: {after}"
    parent = path.rsplit(".", 1)[0] if "." in path else ""
    anchor_parent = anchor_path.rsplit(".", 1)[0] if "." in anchor_path else ""
    if parent != anchor_parent:
        return "add writes one flat key next to the anchor; nested objects are edited by hand"
    relpath = catalog.owners.get(anchor_path)
    if not relpath:
        return "file not resolved"
    text = catalog.texts.get(relpath) or ""
    line_end = text.find("\n", anchor.value_end)
    if line_end == -1:
        line_end = len(text)
    tail = text[anchor.value_end:line_end]
    eol = "\r\n" if text[line_end - 1:line_end] == "\r" else "\n"
    indent = _line_indent(text, anchor.value_start)
    literal, _quote = _quote_and_escape(value, anchor.quote)
    key_text = leaf if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", leaf) else f'"{leaf}"'
    comma = "" if "," in tail else ","
    injected = f"{comma}{eol}{indent}{key_text}: {literal},"
    per_file.setdefault(relpath, []).append((line_end, line_end, injected))
    changed.append({
        "path": path, "file": relpath, "before": "(absent)", "after": value,
        "action": "add", "anchor": anchor_path,
    })
    return ""


def apply(
    messages_dir: str,
    locale: str,
    patch: Dict[str, str],
    base_locale: str = "en",
    dry_run: bool = False,
    add: bool = False,
    after: str = "",
) -> Dict[str, Any]:
    """Writes `{path: new_value}` into the locale, byte-preserving elsewhere."""
    from tokensafe.atomic_io import write_atomic
    from tokensafe.oumv_home import file_write_lock
    catalog = load_locale(messages_dir, locale)
    base = load_locale(messages_dir, base_locale) if locale != base_locale else catalog
    refused: Dict[str, str] = {}
    per_file: Dict[str, List[Tuple[int, int, str]]] = {}
    changed: List[Dict[str, Any]] = []

    for path, new_value in patch.items():
        if not isinstance(new_value, str):
            refused[path] = "value is not a string"
            continue
        entry = catalog.entries.get(path)
        if entry is None:
            if add:
                base_absent = base.entries.get(path)
                if base_absent is not None and placeholders(base_absent.value) != placeholders(new_value):
                    refused[path] = (
                        f"placeholder mismatch: base={placeholders(base_absent.value)} "
                        f"new={placeholders(new_value)}"
                    )
                    continue
                refusal = _plan_insert(catalog, path, new_value, after, per_file, changed)
                if refusal:
                    refused[path] = refusal
                continue
            refused[path] = "path not found in locale (pass --add --after <key> to create it)"
            continue
        base_entry = base.entries.get(path)
        if base_entry is not None and placeholders(base_entry.value) != placeholders(new_value):
            refused[path] = (
                f"placeholder mismatch: base={placeholders(base_entry.value)} "
                f"new={placeholders(new_value)}"
            )
            continue
        relpath = catalog.owners.get(path)
        if not relpath:
            refused[path] = "file not resolved"
            continue
        literal, _quote = _quote_and_escape(new_value, entry.quote)
        per_file.setdefault(relpath, []).append((entry.value_start, entry.value_end, literal))
        changed.append({
            "path": path, "file": relpath,
            "before": entry.value, "after": new_value,
        })

    diffs: List[str] = []
    written: List[str] = []
    for relpath, replacements in sorted(per_file.items()):
        text = catalog.texts[relpath]
        new_text = _splice(text, replacements)
        entries_after, error = try_parse(new_text)
        if error:
            for path, _old in ((c["path"], c["before"]) for c in changed if c["file"] == relpath):
                refused[path] = f"refused: post-write parse failed ({error})"
            changed = [c for c in changed if c["file"] != relpath]
            continue
        after_map = {e.path: e.value for e in entries_after}
        broken = [
            c["path"] for c in changed
            if c["file"] == relpath and after_map.get(c["path"]) != c["after"]
        ]
        if not broken and any(
            c.get("action") == "add" and c["file"] == relpath for c in changed
        ):
            # An insertion must not disturb a single existing value.
            old_values = {
                p: e.value for p, e in catalog.entries.items()
                if catalog.owners.get(p) == relpath
            }
            regressed = sorted(p for p, v in old_values.items() if after_map.get(p) != v)
            if regressed:
                for path in regressed:
                    refused[path] = f"refused: existing key would change: {path}"
                broken = [c["path"] for c in changed if c["file"] == relpath]
        if broken:
            for path in broken:
                refused[path] = "refused: value did not round-trip"
            changed = [c for c in changed if not (c["file"] == relpath and c["path"] in broken)]
            continue
        diff = list(difflib.unified_diff(
            text.splitlines(), new_text.splitlines(),
            fromfile=relpath, tofile=relpath, lineterm="", n=1,
        ))
        diffs.extend(diff)
        if not dry_run:
            abspath = os.path.join(catalog.messages_dir, relpath)
            problem = ""
            with file_write_lock(abspath):
                try:
                    with open(abspath, "rb") as handle:
                        on_disk = handle.read().decode("utf-8")
                except OSError:
                    on_disk = None
                except UnicodeDecodeError as exc:
                    # Parsed with replacement characters: writing those back would
                    # destroy every such byte in the file.
                    problem = f"refused: file is not valid UTF-8 (byte {exc.start}); convert it first"
                if not problem and on_disk != text:
                    # Changed since it was parsed: writing would revert that edit.
                    problem = "refused: file changed on disk since it was read; re-run"
                if not problem:
                    write_atomic(os.path.realpath(abspath), new_text)
            if problem:
                for c in changed:
                    if c["file"] == relpath:
                        refused[c["path"]] = problem
                changed = [c for c in changed if c["file"] != relpath]
                del diffs[len(diffs) - len(diff):]
                continue
            written.append(relpath)

    if not dry_run and written:
        clear_cache()

    return {
        "locale": locale,
        "dry_run": dry_run,
        "changed": changed,
        "refused": refused,
        "written_files": written,
        "diff": "\n".join(diffs),
    }


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _clip(value: Optional[str]) -> str:
    if value is None:
        return "—"
    flat = value.replace("\n", "\\n")
    return flat if len(flat) <= MAX_VALUE_PREVIEW else flat[:MAX_VALUE_PREVIEW] + "…"


def render_lint(result: Dict[str, Any], show_values: bool = True) -> str:
    stats = result.get("stats") or {}
    total = stats.get("total_suspects", stats.get("suspects", 0))
    shown = stats.get("suspects", 0)
    count_label = f"{shown} of {total} suspects" if shown != total else f"{shown} suspects"
    lines = [
        f"# [TokenSafe Catalog Lint: {result.get('locale')} vs {result.get('base')} | "
        f"{stats.get('target_keys', 0)} keys | {count_label}]"
    ]
    reasons = stats.get("by_reason") or {}
    if reasons:
        lines.append("# " + " · ".join(f"{k}={v}" for k, v in reasons.items()))
    for item in result.get("unparsed_files") or []:
        lines.append(
            f"# WARNING: skipped unparsed {item['locale']}/{item['file']}: {item['error']}"
        )
    if not result.get("suspects"):
        lines.append("# nothing to fix")
        return "\n".join(lines)
    for item in result["suspects"]:
        lines.append(f"{item['severity'][0].upper()} {item['path']} [{' '.join(item['reasons'])}]")
        if show_values:
            if item.get("base") is not None:
                lines.append(f"    en: {_clip(item['base'])}")
            lines.append(f"    {result.get('locale')}: {_clip(item.get('target'))}")
    return "\n".join(lines)


def render_coverage(result: Dict[str, Any]) -> str:
    lines = [
        f"# [TokenSafe Catalog Coverage: {result.get('messages_dir')} | "
        f"base={result.get('base')} | {result.get('base_keys')} keys]",
        "locale files keys missing orphan identical placeholder_bad pct",
    ]
    for row in result.get("locales") or []:
        lines.append(
            f"{row['locale']:<6} {row['files']:>5} {row['keys']:>5} {row['missing']:>7} "
            f"{row['orphan']:>6} {row['identical_to_base']:>9} {row['placeholder_mismatch']:>13} "
            f"{row['untranslated_pct']:>5}"
        )
    for item in result.get("unparsed_files") or []:
        lines.append(
            f"# WARNING: skipped unparsed {item['locale']}/{item['file']}: {item['error']}"
        )
    return "\n".join(lines)


def render_apply(result: Dict[str, Any]) -> str:
    changed = result.get("changed") or []
    head = (
        f"# [TokenSafe Catalog Apply: {result.get('locale')} | "
        f"{'dry-run' if result.get('dry_run') else 'written'} | {len(changed)} keys]"
    )
    parts = [head]
    for item in changed:
        parts.append(f"{item['path']}: {_clip(item['before'])} -> {_clip(item['after'])}")
    for path, reason in (result.get("refused") or {}).items():
        parts.append(f"REFUSED {path}: {reason}")
    if result.get("diff") and result.get("dry_run"):
        parts.append("")
        parts.append(result["diff"])
    return "\n".join(parts)


def run_command(messages_dir: str, command: str, flags: Dict[str, str]) -> Tuple[str, Dict[str, Any]]:
    """CLI/MCP shared entry: `lint|coverage|show|apply` + flags -> (text, payload)."""
    locale = flags.get("locale") or flags.get("l") or ""
    base = flags.get("base") or "en"
    if command == "lint":
        if not locale:
            raise ValueError("lint requires --locale")
        payload = lint(messages_dir, locale, base,
                       severity=flags.get("severity", "all"),
                       limit=int(flags.get("limit", "0") or 0))
        return render_lint(payload), payload
    if command == "coverage":
        payload = coverage(messages_dir, base)
        return render_coverage(payload), payload
    if command == "show":
        if not locale:
            raise ValueError("show requires --locale")
        paths = [p for p in re.split(r"[,\s]+", flags.get("keys", "")) if p]
        if not paths:
            raise ValueError("show requires --keys <path[,path]>")
        payload = show(messages_dir, locale, paths)
        return json.dumps(payload, indent=2, ensure_ascii=False), payload
    if command == "apply":
        if not locale:
            raise ValueError("apply requires --locale")
        patch_raw = flags.get("patch") or ""
        if patch_raw.startswith("@"):
            with open(patch_raw[1:], "r", encoding="utf-8") as handle:
                patch = json.load(handle)
        else:
            patch = json.loads(patch_raw or "{}")
        if not isinstance(patch, dict) or not patch:
            raise ValueError("apply requires a JSON object of {path: value} via --patch")
        payload = apply(messages_dir, locale, patch, base,
                        dry_run=str(flags.get("dry_run", "")).lower() in ("1", "true", "yes"),
                        add=str(flags.get("add", "")).lower() in ("1", "true", "yes"),
                        after=str(flags.get("after", "") or ""))
        return render_apply(payload), payload
    raise ValueError(f"unknown dict command: {command}")
