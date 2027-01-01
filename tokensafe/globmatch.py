"""Brace-aware glob matching shared by search and graph import resolution.

`fnmatch` treats `{a,b}` literally, so `**/*{vip,Vip}*.test.*` silently matched
nothing and `import.meta.glob('./pages/*.{ts,tsx}')` never produced an edge.
This module expands brace groups into plain fnmatch patterns and reports
malformed patterns as errors instead of returning an empty result.
"""
from __future__ import annotations

import fnmatch
import os
from typing import List, Optional, Sequence, Tuple, Union

MAX_EXPANSIONS = 64


class GlobPatternError(ValueError):
    """Malformed glob pattern: callers must surface the error, not 0 matches."""


def _find_group(pattern: str) -> Optional[Tuple[int, int]]:
    start = pattern.find("{")
    if start == -1:
        return None
    depth = 0
    for i in range(start, len(pattern)):
        ch = pattern[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return start, i
    raise GlobPatternError(f"unbalanced '{{' in glob pattern: {pattern!r}")


def _split_alts(body: str) -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    depth = 0
    for ch in body:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


def expand_braces(pattern: str, max_expansions: int = MAX_EXPANSIONS) -> List[str]:
    """Expands every `{a,b}` group, including nested ones, into plain patterns."""
    pattern = str(pattern or "").strip()
    if not pattern:
        raise GlobPatternError("empty glob pattern")
    group = _find_group(pattern)
    if group is None:
        return [pattern]
    start, end = group
    prefix, body, suffix = pattern[:start], pattern[start + 1:end], pattern[end + 1:]
    expanded: List[str] = []
    for alt in _split_alts(body):
        for item in expand_braces(prefix + alt + suffix, max_expansions=max_expansions):
            if item not in expanded:
                expanded.append(item)
            if len(expanded) > max_expansions:
                raise GlobPatternError(
                    f"glob pattern expands to more than {max_expansions} alternatives: {pattern!r}"
                )
    return expanded


def validate(pattern: str) -> None:
    """Raises GlobPatternError on unbalanced braces/brackets."""
    expand_braces(pattern)
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "[":
            close = pattern.find("]", i + 1)
            if close == -1:
                raise GlobPatternError(f"unbalanced '[' in glob pattern: {pattern!r}")
            i = close
        i += 1


def compile_patterns(pattern: Union[str, Sequence[str]]) -> List[str]:
    """Validates and expands one pattern or a list into deduped plain patterns."""
    if isinstance(pattern, str):
        patterns = [pattern]
    else:
        patterns = [str(p) for p in pattern if str(p or "").strip()]
    if not patterns:
        raise GlobPatternError("empty glob pattern")
    out: List[str] = []
    for p in patterns:
        for expanded in expand_braces(p):
            if expanded not in out:
                out.append(expanded)
    return out


def split_negations(patterns: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Splits Vite-style `['./a/*', '!./a/skip*']` into positives and negatives."""
    positive: List[str] = []
    negative: List[str] = []
    for raw in patterns:
        p = str(raw or "").strip()
        if not p:
            continue
        if p.startswith("!"):
            negative.append(p[1:])
        else:
            positive.append(p)
    return positive, negative


def split_path_glob(path: str) -> Optional[Tuple[str, str]]:
    """Splits `src/**/*.ts` into (`src`, `**/*.ts`); None when it has no glob."""
    parts = str(path or "").replace("\\", "/").split("/")
    for i, part in enumerate(parts):
        if any(ch in part for ch in "*?[{"):
            head = "/".join(parts[:i])
            return (head or ("/" if i else ".")), "/".join(parts[i:])
    return None


def matches_any(patterns: Sequence[str], rel_path: str, basename: Optional[str] = None) -> bool:
    base = basename if basename is not None else os.path.basename(rel_path)
    # `**/` also stands for no directory at all: `src/**/*.py` covers `src/a.py`.
    return any(
        fnmatch.fnmatch(rel_path, p) or fnmatch.fnmatch(base, p)
        or ("**/" in p and fnmatch.fnmatch(rel_path, p.replace("**/", "")))
        for p in patterns
    )
