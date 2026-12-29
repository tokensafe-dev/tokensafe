"""Per-server workspace roots and one path resolver for every MCP tool.

Hosts that open several folders (ZCode sends ``workspacePaths``) previously had
that list consumed only by the routing brief: relative paths resolved against
the server's spawn cwd, ``apply_edits`` refused absolute paths outright, and the
error never said which root was tried. This module keeps the roots the host
declared and resolves every path through one function with one error shape
(``resolved against: ...`` + ``known roots: ...``).
"""
from __future__ import annotations

import os
import threading
from typing import Any, Dict, Iterable, List, Optional, Tuple

from tokensafe.paths import is_plugin_or_system_dir
from tokensafe.win_paths import is_within

_LOCK = threading.Lock()
_ROOTS: List[str] = []
# Sticky last repo root: the base a previous call of this server resolved
# against. A follow-up relative path (no 'root', spawn cwd elsewhere) tries
# it before giving up. One-element list guarded by _LOCK.
_LAST_ROOT: List[str] = []


def _clean(path: Any) -> Optional[str]:
    """Absolute, real, existing directory that may act as a workspace root."""
    try:
        p = os.path.realpath(os.path.abspath(os.path.expanduser(str(path))))
    except (OSError, ValueError, TypeError):
        return None
    if not p or not os.path.isdir(p) or is_plugin_or_system_dir(p):
        return None
    return p


def register_roots(paths: Iterable[Any]) -> List[str]:
    """Adds every usable root once; returns the roots added by this call."""
    added: List[str] = []
    with _LOCK:
        for raw in paths or ():
            p = _clean(raw)
            if p and p not in _ROOTS:
                _ROOTS.append(p)
                added.append(p)
    return added


def register_root(path: Any) -> Optional[str]:
    """Register a single workspace root if valid and not already present."""
    added = register_roots([path])
    return added[0] if added else None


def known_roots() -> List[str]:
    """Return a snapshot of all registered workspace roots."""
    with _LOCK:
        return list(_ROOTS)


def reset_roots(paths: Iterable[Any] = ()) -> List[str]:
    """Replaces the registry (tests and a host that re-sends workspacePaths)."""
    with _LOCK:
        _ROOTS.clear()
        _CLIENT_ROOTS.clear()
        _LAST_ROOT.clear()
    return register_roots(paths)


def note_last_root(path: Any) -> Optional[str]:
    """Remembers the repo root a call resolved against (sticky fallback base)."""
    p = _clean(path)
    if not p:
        return None
    with _LOCK:
        _LAST_ROOT[:] = [p]
    return p


def last_root() -> Optional[str]:
    """The last root a call resolved against, or None."""
    with _LOCK:
        return _LAST_ROOT[0] if _LAST_ROOT else None


# Roots the MCP client itself declared for THIS connection: the `roots/list`
# answer (MCP roots capability) or a multi-root initialize payload. They are
# per-connection truth, unlike the machine-wide `.active_workspace` marker,
# which the hooks of every concurrent session rewrite. A server launched by a
# GUI host with cwd `/` used to fall straight through to that marker and serve
# another session's project as its own root.
_CLIENT_ROOTS: List[str] = []


def _root_to_path(value: Any) -> Optional[str]:
    """A root entry (`{"uri": "file:///x"}`, a file:// URI or a plain path) as a path."""
    if isinstance(value, dict):
        value = value.get("uri") or value.get("path")
    text = str(value or "").strip()
    if not text:
        return None
    if text.lower().startswith("file://"):
        from urllib.parse import unquote, urlparse

        text = unquote(urlparse(text).path or "")
        # file:///C:/repo parses to /C:/repo on Windows.
        if os.name == "nt" and len(text) >= 3 and text[0] == "/" and text[2] == ":":
            text = text[1:]
    elif "://" in text:
        return None  # only file roots name a local workspace
    return text or None


def roots_from_list_result(result: Any) -> List[str]:
    """Paths from a `roots/list` result (`{"roots": [{"uri": ...}, ...]}`), in order."""
    entries = result.get("roots") if isinstance(result, dict) else None
    if not isinstance(entries, list):
        return []
    out: List[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue  # the spec's Root is an object with a `uri`
        path = _root_to_path(entry.get("uri"))
        if path and path not in out:
            out.append(path)
    return out


def set_client_roots(values: Iterable[Any]) -> List[str]:
    """Replaces the client-declared roots (a fresh `roots/list` answer or
    `notifications/roots/list_changed`) and puts them first in the registry.

    Returns the usable roots, primary first. An empty or unusable answer clears
    the client roots, so a stale list never outlives the client's own update."""
    cleaned: List[str] = []
    for value in values or ():
        path = _clean(_root_to_path(value))
        if path and path not in cleaned:
            cleaned.append(path)
    with _LOCK:
        _CLIENT_ROOTS[:] = cleaned
        for path in reversed(cleaned):
            if path in _ROOTS:
                _ROOTS.remove(path)
            _ROOTS.insert(0, path)
    return list(cleaned)


def client_roots() -> List[str]:
    """Return the roots explicitly declared by the connected MCP client."""
    with _LOCK:
        return list(_CLIENT_ROOTS)


def primary_client_root() -> Optional[str]:
    """The first client-declared root that still exists, else None."""
    for root in client_roots():
        if os.path.isdir(root):
            return root
    return None


def _within(root: str, path: str) -> bool:
    return is_within(root, path)


def _fmt_roots(roots: List[str]) -> str:
    return ", ".join(f"'{r}'" for r in roots) if roots else "none registered"


def _meta(resolved_against: Optional[str], root: Optional[str], raw: str, absolute: bool) -> Dict[str, Any]:
    return {
        "input": raw,
        "resolvedAgainst": resolved_against,
        "root": root,
        "absoluteInput": absolute,
    }


def _outside_write_error(raw: str, roots: List[str]) -> str:
    return (
        f"path '{raw}' is outside every known workspace root ({_fmt_roots(roots)}). "
        "Writes are confined to a registered root; pass 'root' (the repo root) plus a "
        "repo-relative path, or an absolute path inside 'root'."
    )


def _nearest_existing_suggestion(raw: str, tried: List[str], roots: List[str]) -> str:
    """' did you mean ...?' for a missing path: closest existing sibling, or a
    corrected directory component one level up (tokensafe/mpc/x.py → mcp)."""
    import difflib

    if not raw:
        return ""
    found: List[str] = []
    seen = set()
    for b in list(tried) + list(roots):
        if not b or b in seen:
            continue
        seen.add(b)
        cand = raw if os.path.isabs(raw) else os.path.join(b, raw)
        cand = os.path.abspath(cand)
        parent = os.path.dirname(cand)
        name = os.path.basename(cand)
        if not name:
            continue
        picks: List[str] = []
        if os.path.isdir(parent):
            try:
                raw_picks = difflib.get_close_matches(name, os.listdir(parent), n=4, cutoff=0.6)
                # Require stem similarity too so shared extensions like `.py`
                # never make `schemas.py` suggest `_shared.py`.
                name_stem, name_ext = os.path.splitext(name.lower())
                picks = []
                for p in raw_picks:
                    p_stem, p_ext = os.path.splitext(p.lower())
                    if name_ext and p_ext == name_ext:
                        if difflib.SequenceMatcher(None, name_stem, p_stem).ratio() < 0.65:
                            continue
                    picks.append(p)
                    if len(picks) >= 2:
                        break
            except OSError:
                picks = []
            for pick in picks:
                full = os.path.join(parent, pick)
                if os.path.exists(full) and full not in found:
                    found.append(full)
            continue
        # A wrong directory component: nearest existing ancestor, match the
        # first missing component there, keep the rest of the path.
        anc = parent
        missing: List[str] = []
        while anc and not os.path.isdir(anc) and anc != os.path.dirname(anc):
            missing.append(os.path.basename(anc))
            anc = os.path.dirname(anc)
        if not anc or not os.path.isdir(anc) or not missing:
            continue
        try:
            dir_picks = difflib.get_close_matches(missing[-1], os.listdir(anc), n=1, cutoff=0.6)
        except OSError:
            dir_picks = []
        if not dir_picks:
            continue
        fixed = os.path.join(anc, dir_picks[0], *reversed(missing[:-1]), name)
        if os.path.exists(fixed) and fixed not in found:
            found.append(fixed)
    if not found:
        return ""
    return " did you mean " + ", ".join(repr(p) for p in found[:3]) + "?"


def _not_found_error(raw: str, tried: List[str], roots: List[str]) -> str:
    tried_s = ", ".join(f"'{t}'" for t in tried) if tried else "none"
    relative_hint = ""
    if raw and not os.path.isabs(raw):
        relative_hint = (
            f" '{raw}' is a relative path: it was resolved only against the bases above "
            "(the server cwd / registered roots), which may differ from your workspace."
        )
    suggestion = _nearest_existing_suggestion(raw, tried, roots)
    return (
        f"path '{raw}' does not exist (resolved against: {tried_s}; known roots: {_fmt_roots(roots)})."
        f"{relative_hint} Pass 'root' (the repo root) plus a repo-relative path, or an absolute path."
        f"{suggestion}"
    )


def _is_fs_root(path: str) -> bool:
    """`/` (or a drive root): never a base for a relative path.

    An MCP server spawned by a GUI host often runs with cwd `/`, and an empty
    root normalizes to it too; joining a repo-relative path there produced
    `/tokensafe/batch_search.py` instead of the file under the explicit cwd.
    """
    try:
        p = os.path.abspath(path)
    except (TypeError, ValueError):
        return False
    return os.path.dirname(p) == p


def _ordered_bases(base: Any) -> List[str]:
    """Explicit base(s) in caller order: one value or a list (cwd/root first,
    then the session root). Empty values and filesystem roots are dropped."""
    raw_bases = base if isinstance(base, (list, tuple)) else [base]
    out: List[str] = []
    for item in raw_bases:
        text = str(item or "").strip()
        if not text:
            continue
        if text.lower().startswith("file://"):
            # Hosts report roots as file:// URIs; a bare join would treat the
            # scheme as a directory name.
            from urllib.parse import unquote, urlparse
            text = unquote(urlparse(text).path or "")
            if not text:
                continue
        b = os.path.abspath(os.path.expanduser(text))
        if _is_fs_root(b) or b in out:
            continue
        out.append(b)
    return out


def resolve_input_path(
    raw: Any,
    *,
    base: Optional[Any] = None,
    mode: str = "read",
    must_exist: bool = True,
    roots: Optional[List[str]] = None,
) -> Tuple[Optional[str], Dict[str, Any], Optional[str]]:
    """Resolves one caller-supplied path to an absolute path.

    Resolution order: explicit ``base`` (one path, or a list tried in order:
    the call's cwd/root, then the session root), the server's process cwd, then
    exactly one registered root. A filesystem root (``/``) or an empty value is
    never a base for a relative path. An absolute path is accepted only inside a registered
    root (or the explicit base) when ``mode='write'``. Ambiguity is an error,
    never a silent pick: a relative path that exists under two open folders
    cannot be guessed correctly.
    """
    raw_s = str(raw or "").strip()
    if not raw_s:
        return None, _meta(None, None, raw_s, False), "empty path"
    known = list(roots) if roots is not None else known_roots()
    absolute = os.path.isabs(raw_s)

    if absolute:
        # Keep the caller's logical path (do not collapse symlinks): the read
        # cache and the firewall key on the path the caller passed.
        real = os.path.abspath(raw_s)
        if mode == "write":
            root = None
            for explicit in _ordered_bases(base):
                b = _clean(explicit) or explicit
                if _within(b, real):
                    root = b
                    break
            if not root:
                root = next((r for r in sorted(known, key=len, reverse=True) if _within(r, real)), None)
            if not root:
                return None, _meta(None, None, raw_s, True), _outside_write_error(raw_s, known)
            return real, _meta(root, root, raw_s, True), None
        if must_exist and not os.path.exists(real):
            return None, _meta(real, None, raw_s, True), _not_found_error(raw_s, [real], known)
        root = next((r for r in known if _within(r, real)), None)
        if root:
            note_last_root(root)
        return real, _meta(real, root, raw_s, True), None

    tried: List[str] = []
    bases: List[str] = _ordered_bases(base)
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = ""
    if cwd and os.path.isdir(cwd) and not _is_fs_root(cwd):
        real_cwd = os.path.realpath(cwd)
        if real_cwd not in bases:
            bases.append(real_cwd)

    for b in bases:
        cand = os.path.abspath(os.path.join(b, raw_s))
        tried.append(b)
        exists = os.path.exists(cand) if must_exist else os.path.isdir(os.path.dirname(cand))
        if not exists:
            continue
        if mode == "write" and not (_within(b, cand) or any(_within(r, cand) for r in known)):
            continue
        note_last_root(b)
        return cand, _meta(b, b if _within(b, cand) else None, raw_s, False), None

    # Sticky last repo root: a previous call resolved against a base that is
    # not registered (an explicit cwd/root), so a follow-up relative path
    # without 'root' still finds its files instead of a bare "does not exist".
    sticky = last_root()
    if sticky and sticky not in tried and sticky not in known:
        tried.append(sticky)
        cand = os.path.abspath(os.path.join(sticky, raw_s))
        exists = os.path.exists(cand) if must_exist else os.path.isdir(os.path.dirname(cand))
        if exists and (mode != "write" or _within(sticky, cand)):
            return cand, _meta(sticky, sticky, raw_s, False), None

    matches: List[Tuple[str, str]] = []
    for r in known:
        cand = os.path.abspath(os.path.join(r, raw_s))
        tried.append(r)
        exists = os.path.exists(cand) if must_exist else os.path.isdir(os.path.dirname(cand))
        if exists and (mode != "write" or _within(r, cand)) and all(cand != seen for seen, _ in matches):
            matches.append((cand, r))

    if len(matches) == 1:
        cand, r = matches[0]
        note_last_root(r)
        return cand, _meta(r, r, raw_s, False), None
    if len(matches) > 1:
        return None, _meta(None, None, raw_s, False), (
            f"path '{raw_s}' is ambiguous: it exists under {len(matches)} known roots "
            f"({', '.join(repr(r) for _, r in matches)}). Pass 'root' or an absolute path inside one of them."
        )
    return None, _meta(None, None, raw_s, False), _not_found_error(raw_s, tried, known)


_REPO_MARKERS = (
    ".git", "pyproject.toml", "package.json", "go.mod", "Cargo.toml",
    "project.godot", "Makefile", "makefile", "composer.json", "pom.xml",
    "build.gradle", "build.gradle.kts", "CMakeLists.txt",
)


def _nearest_git_root(path: str) -> Optional[str]:
    cur = path if os.path.isdir(path) else os.path.dirname(path)
    home = os.path.realpath(os.path.expanduser("~"))
    while cur and cur != os.path.dirname(cur):
        if os.path.realpath(cur) == home or is_plugin_or_system_dir(cur):
            break
        if os.path.exists(os.path.join(cur, ".git")):
            return os.path.realpath(cur)
        cur = os.path.dirname(cur)
    return None


def _discover_repo_root(paths: List[str]) -> Optional[str]:
    """Walk up from commonpath(paths) to a single repo/project root, else None."""
    if not paths:
        return None
    try:
        common = os.path.commonpath([os.path.realpath(os.path.abspath(p)) for p in paths])
    except ValueError:
        return None
    cur = common if os.path.isdir(common) else os.path.dirname(common)
    home = os.path.realpath(os.path.expanduser("~"))
    git_roots = {_nearest_git_root(p) for p in paths}
    git_roots.discard(None)
    if len(git_roots) > 1:
        return None
    while cur and cur != os.path.dirname(cur):
        real_cur = os.path.realpath(cur)
        if real_cur == home or is_plugin_or_system_dir(real_cur):
            break
        if any(os.path.exists(os.path.join(real_cur, m)) for m in _REPO_MARKERS):
            if git_roots and real_cur not in git_roots:
                # Never climb past an inner .git boundary into a parent monorepo dir
                cur = os.path.dirname(cur)
                continue
            return real_cur
        cur = os.path.dirname(cur)
    return None


def rebase_edits(
    edits: Any,
    *,
    cwd: Optional[Any] = None,
    roots: Optional[List[str]] = None,
) -> Tuple[Any, Optional[str], Optional[str]]:
    """Normalizes absolute edit paths to repo-relative under one base.

    Returns ``(edits, base_dir, error)``. Absolute paths are accepted only when
    they all live inside one root: the explicit ``cwd`` (or the process cwd),
    else a single registered root. Mixed roots are a hard error — one call
    edits one tree, which keeps containment honest.
    """
    if not isinstance(edits, list):
        return edits, None, None
    known = list(roots) if roots is not None else known_roots()
    absolutes: List[str] = []
    for item in edits:
        if isinstance(item, dict):
            p = str(item.get("path") or "").strip()
            if p and os.path.isabs(p):
                absolutes.append(os.path.realpath(os.path.abspath(p)))
    if not absolutes:
        return edits, (_clean(cwd) if cwd else None), None

    base: Optional[str] = None
    if cwd:
        candidate = _clean(cwd) or os.path.realpath(os.path.abspath(os.path.expanduser(str(cwd))))
        outside = [p for p in absolutes if not _within(candidate, p)]
        if outside:
            return edits, None, (
                f"absolute edit path(s) are outside the requested cwd '{candidate}': "
                f"{', '.join(outside)}. Pass a repo-relative path under 'cwd', or set 'cwd' "
                f"to the root that contains them (known roots: {_fmt_roots(known)})."
            )
        base = candidate

    if not base:
        real_cwd = os.path.realpath(os.getcwd())
        if not is_plugin_or_system_dir(real_cwd) and all(_within(real_cwd, p) for p in absolutes):
            base = real_cwd

    if not base:
        candidates = [r for r in known if all(_within(r, p) for p in absolutes)]
        if candidates:
            base = sorted(candidates, key=len, reverse=True)[0]
        else:
            discovered = _discover_repo_root(absolutes)
            if discovered and all(_within(discovered, p) for p in absolutes):
                base = discovered
            else:
                return edits, None, (
                    "absolute edit path(s) span no single known root: "
                    f"{', '.join(absolutes)} (known roots: {_fmt_roots(known)}). "
                    "Pass 'cwd' (the repo root) plus repo-relative 'path' values; one call edits one root."
                )

    normalized: List[Any] = []
    for item in edits:
        if not isinstance(item, dict):
            normalized.append(item)
            continue
        copy = dict(item)
        p = str(copy.get("path") or "").strip()
        if p and os.path.isabs(p):
            copy["path"] = os.path.relpath(
                os.path.realpath(os.path.abspath(p)), base
            ).replace("\\", "/")
        normalized.append(copy)
    return normalized, base, None
