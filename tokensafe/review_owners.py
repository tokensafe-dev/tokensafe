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
import sqlite3
import subprocess
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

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
    owners_error: bool = False,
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
    if owners_error:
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


# ---------------------------------------------------------------------------
# Ownership routing (P1): CODEOWNERS first, git blame + login cache as the
# fallback, least-loaded reviewer first. No graph centrality is claimed here:
# the engine only routes to humans it can actually name.
# ---------------------------------------------------------------------------

LOGIN_CACHE_TTL_DAYS = 30

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+$")
_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def _review_data_dir(workspace: str) -> str:
    import hashlib

    base = os.path.realpath(
        os.path.abspath(
            os.environ.get("TOKENSAFE_REVIEW_DATA_DIR")
            or os.path.join(os.path.expanduser("~"), ".tokensafe", "review")
        )
    )
    ws_real = os.path.realpath(os.path.abspath(workspace or "."))
    name = re.sub(r"[^a-z0-9_-]+", "-", os.path.basename(ws_real).lower()).strip("-._") or "repo"
    digest = hashlib.sha256(ws_real.encode("utf-8")).hexdigest()[:8]
    slug = f"{name[:64]}-{digest}"
    target = os.path.realpath(os.path.join(base, slug))
    if target == base or not target.startswith(base + os.sep):
        raise ValueError(f"invalid review data dir for workspace {workspace!r}")
    return target


def _cache_path(workspace: str) -> str:
    return os.path.join(_review_data_dir(workspace), "owners_cache.db")


def _open_cache(workspace: str) -> Optional[sqlite3.Connection]:
    try:
        os.makedirs(_review_data_dir(workspace), exist_ok=True)
        conn = sqlite3.connect(_cache_path(workspace), timeout=5)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS owner_logins ("
            "email TEXT PRIMARY KEY, login TEXT NOT NULL, source TEXT NOT NULL DEFAULT '', resolved_at INTEGER NOT NULL);"
        )
        return conn
    except (OSError, sqlite3.Error):
        return None


def login_for_email(
    workspace: str,
    email: str,
    resolver: Optional[Callable[[str], str]] = None,
    *,
    now: Optional[float] = None,
    ttl_days: int = LOGIN_CACHE_TTL_DAYS,
) -> str:
    """Resolve a commit author email to a GitHub login, cached for 30 days.

    Without a resolver only a conservative local-part heuristic is used and the
    entry is stored with ``source='heuristic'`` so a later real resolution wins.
    """
    address = str(email or "").strip().lower().strip("<>")
    if not _EMAIL_RE.match(address):
        return ""
    ts = int(now if now is not None else time.time())
    ttl = max(1, int(ttl_days)) * 86400
    conn = _open_cache(workspace)
    if conn is not None:
        try:
            row = conn.execute(
                "SELECT login, source, resolved_at FROM owner_logins WHERE email = ?;", (address,)
            ).fetchone()
            if row and ts - int(row[2]) < ttl and (row[1] == "api" or resolver is None):
                return str(row[0] or "")
        except sqlite3.Error:
            pass
    login = ""
    source = ""
    if resolver is not None:
        try:
            login = str(resolver(address) or "").strip()
            source = "api"
        except Exception:
            login = ""
    if not login:
        local = address.split("@", 1)[0]
        if _LOGIN_RE.match(local) and not is_bot(local):
            login = local
            source = "heuristic"
    if conn is not None and login:
        try:
            conn.execute(
                "INSERT INTO owner_logins (email, login, source, resolved_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(email) DO UPDATE SET login=excluded.login, source=excluded.source, "
                "resolved_at=excluded.resolved_at WHERE excluded.source = 'api' OR owner_logins.source != 'api';",
                (address, login, source, ts),
            )
            conn.commit()
        except sqlite3.Error:
            pass
    if conn is not None:
        conn.close()
    return login


def changed_ranges_from_diff(raw_diff: str) -> Dict[str, List[Tuple[int, int]]]:
    """Map new-file line ranges from a unified diff (``@@ -a,b +c,d @@``)."""
    ranges: Dict[str, List[Tuple[int, int]]] = {}
    current = ""
    for line in str(raw_diff or "").splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target.startswith("b/"):
                target = target[2:]
            current = "" if target == "/dev/null" else _normalize_path(target)
            continue
        if not current:
            continue
        match = _HUNK_RE.match(line)
        if not match:
            continue
        start = int(match.group(1))
        count = int(match.group(2) or "1")
        if count <= 0:
            continue
        ranges.setdefault(current, []).append((start, start + count - 1))
    return ranges


def blame_owners(
    workspace: str,
    changes: Dict[str, List[Tuple[int, int]]],
    *,
    resolver: Optional[Callable[[str], str]] = None,
    max_files: int = 10,
    max_ranges: int = 40,
    timeout: float = 15.0,
    now: Optional[float] = None,
    base_ref: str = "",
) -> List[str]:
    """Rank logins by how many changed lines they last touched (git blame)."""
    from tokensafe.review_safety import validate_git_ref

    counts: Dict[str, int] = {}
    safe_base_ref = ""
    if base_ref:
        try:
            safe_base_ref = validate_git_ref(base_ref)
        except ValueError:
            return []
    seen = 0
    for rel, ranges in changes.items():
        if seen >= max_files:
            break
        rel_str = str(rel or "").strip()
        if not rel_str or rel_str.startswith("-") or "\x00" in rel_str:
            continue
        seen += 1
        for start, end in ranges[:max_ranges]:
            cmd = ["git", "-C", os.path.abspath(workspace), "blame", "--porcelain", "-L", f"{int(start)},{int(end)}"]
            if safe_base_ref:
                cmd.append(safe_base_ref)
            cmd.extend(["--", rel_str])
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if proc.returncode != 0:
                continue
            email = ""
            for line in proc.stdout.splitlines():
                if line.startswith("author-mail "):
                    email = line[len("author-mail ") :].strip().strip("<>")
                elif line.startswith("\t") and email:
                    if email.lower() == "not.committed.yet":
                        email = ""
                        continue
                    login = login_for_email(workspace, email, resolver, now=now) if resolver else login_for_email(
                        workspace, email, None, now=now
                    )
                    if login and not is_bot(login):
                        counts[login] = counts.get(login, 0) + 1
                    email = ""
    return [login for login, _ in sorted(counts.items(), key=lambda item: (-item[1], item[0].lower()))]


def pick_reviewers(
    candidates: Iterable[str],
    *,
    author: str = "",
    max_reviewers: int = 2,
    open_counts: Optional[Dict[str, int]] = None,
    exclude_bots: bool = True,
) -> List[str]:
    """Least-loaded first; the author and bots are never requested."""
    author_low = str(author or "").strip().lower()
    counts = open_counts or {}
    unique: Dict[str, str] = {}
    for raw in candidates:
        name = str(raw or "").strip().lstrip("@")
        if not name or "/" in name:
            # Team handles need the separate team-reviewers API; keep them out
            # of the user request instead of sending an invalid payload.
            continue
        low = name.lower()
        if low == author_low or (exclude_bots and is_bot(name)):
            continue
        unique.setdefault(low, name)
    ranked = sorted(unique.values(), key=lambda name: (int(counts.get(name, 0)), name.lower()))
    return ranked[: max(1, int(max_reviewers or 1))]


def route_reviewers(
    workspace: str,
    changed_files: Iterable[str],
    *,
    changes: Optional[Dict[str, List[Tuple[int, int]]]] = None,
    author: str = "",
    max_reviewers: int = 2,
    open_counts: Optional[Dict[str, int]] = None,
    exclude_bots: bool = True,
    resolver: Optional[Callable[[str], str]] = None,
) -> Dict[str, Any]:
    """Choose reviewers: CODEOWNERS when the repo declares them, else blame."""
    files = [str(f) for f in changed_files or [] if str(f)]
    codeowners: List[str] = []
    source = "none"
    codeowners_error = ""
    path = find_codeowners_file(workspace)
    if path:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                entries = parse_codeowners(fh.read())
        except OSError as exc:
            entries = []
            codeowners_error = str(exc)
        codeowners = sorted(all_owners(entries, files))
        if codeowners:
            source = "codeowners"
    blame: List[str] = []
    if not codeowners and changes:
        blame = blame_owners(workspace, {k: v for k, v in changes.items() if k in set(files)}, resolver=resolver)
        if blame:
            source = "blame"
    candidates = codeowners or blame
    reviewers = pick_reviewers(
        candidates,
        author=author,
        max_reviewers=max_reviewers,
        open_counts=open_counts,
        exclude_bots=exclude_bots,
    )
    out: Dict[str, Any] = {
        "source": source,
        "candidates": candidates,
        "reviewers": reviewers,
        "teams": [c for c in codeowners if "/" in c],
    }
    if codeowners_error:
        out["codeowners_error"] = codeowners_error
    return out
