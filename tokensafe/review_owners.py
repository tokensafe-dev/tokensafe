"""CODEOWNERS parsing and reviewer choice for the Review Gatekeeper.

GitHub semantics: the last matching pattern wins, `!` negation is not allowed,
and a pattern without a slash matches a basename at any depth. Team owners are
kept as ``@org/team`` and resolved by the platform client; the pure matcher is
shared with the Go hosted path through the same fixtures.
"""

from __future__ import annotations

import fnmatch
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

CODEOWNERS_CANDIDATES = (
    ".github/CODEOWNERS",
    "CODEOWNERS",
    "docs/CODEOWNERS",
)

_BOT_RE = re.compile(r"(\[bot\]$|^dependabot|^renovate|^github-actions)", re.IGNORECASE)


def find_codeowners_file(workspace: str) -> str:
    for rel in CODEOWNERS_CANDIDATES:
        path = os.path.join(workspace, rel)
        if os.path.isfile(path):
            return path
    return ""


def parse_codeowners(text: str) -> List[Tuple[str, List[str]]]:
    """Return [(pattern, owners)] in file order (later entries win)."""
    entries: List[Tuple[str, List[str]]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        pattern = parts[0]
        owners: List[str] = []
        for token in parts[1:]:
            token = token.strip()
            if not token.startswith("@"):
                continue
            owner = token[1:]
            if owner and owner not in owners:
                owners.append(owner)
        if owners:
            entries.append((pattern, owners))
    return entries


def _normalize_path(rel: str) -> str:
    path = str(rel or "").replace("\\", "/").strip()
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def _glob_to_regex(pattern: str) -> str:
    """Translate a CODEOWNERS glob to a regex (gitignore-like, ** supported)."""
    out: List[str] = []
    idx = 0
    while idx < len(pattern):
        char = pattern[idx]
        if char == "*":
            if idx + 1 < len(pattern) and pattern[idx + 1] == "*":
                idx += 2
                if idx < len(pattern) and pattern[idx] == "/":
                    idx += 1
                    out.append("(?:.*/)?")
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(char))
        idx += 1
    return "".join(out)


def pattern_matches(pattern: str, rel: str) -> bool:
    path = _normalize_path(rel)
    if not path:
        return False
    pat = str(pattern or "").strip()
    if not pat:
        return False
    anchored = pat.startswith("/")
    directory = pat.endswith("/")
    body = pat.strip("/")
    if not body:
        return False
    if "/" not in body and not anchored:
        # Basename match at any depth, unless the pattern has a trailing slash
        # (directory) in which case still match any segment.
        parts = path.split("/")
        return any(fnmatch.fnmatch(part, body) for part in parts[:-1] if directory) or fnmatch.fnmatch(
            path.rsplit("/", 1)[-1], body
        )
    regex = _glob_to_regex(body)
    target = path if anchored or "/" in body else path.rsplit("/", 1)[-1]
    if directory:
        return re.fullmatch(regex + r"(?:/.*)?", target) is not None
    return re.fullmatch(regex, target) is not None


def codeowners_for(entries: Sequence[Tuple[str, List[str]]], changed_files: Iterable[str]) -> Dict[str, List[str]]:
    """Map every changed file to its effective owners (last match wins)."""
    result: Dict[str, List[str]] = {}
    for rel in changed_files:
        owners: List[str] = []
        for pattern, pattern_owners in entries:
            if pattern_matches(pattern, rel):
                owners = list(pattern_owners)
        if owners:
            result[_normalize_path(rel)] = owners
    return result


def all_owners(entries: Sequence[Tuple[str, List[str]]], changed_files: Iterable[str]) -> Set[str]:
    owners: Set[str] = set()
    for values in codeowners_for(entries, changed_files).values():
        owners.update(values)
    return owners


def is_bot(login: str) -> bool:
    return bool(_BOT_RE.search(str(login or "").strip()))


def approver_allowed(
    *,
    approver: str,
    author: str,
    owners: Set[str],
    require_codeowner: bool = True,
    known_team_members: Optional[Set[str]] = None,
) -> Tuple[bool, str]:
    """Approval policy: never the author/bot; CODEOWNER when available.

    Returns (allowed, source) where source is ``codeowner``, ``any_approver``
    (no CODEOWNERS entry for the changed files) or ``rejected``.
    """
    login = str(approver or "").strip()
    if not login or is_bot(login):
        return False, "rejected"
    if login.lower() == str(author or "").strip().lower():
        return False, "rejected"
    if not require_codeowner:
        return True, "any_approver"
    if not owners:
        return True, "any_approver"
    lowered = {o.lower() for o in owners}
    if login.lower() in lowered:
        return True, "codeowner"
    if known_team_members and login.lower() in {m.lower() for m in known_team_members}:
        return True, "codeowner"
    return False, "rejected"
