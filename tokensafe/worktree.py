"""Git worktree awareness and borrowed-index detection.

When a linked git worktree is created inside a main checkout (for example
``.claude/worktrees/<name>/``), walking up parent directories for a project
root or index cache can silently resolve the main checkout's index instead of
the worktree being edited. This module detects that condition using
``git rev-parse --show-toplevel`` and ``--git-common-dir`` so callers can
isolate worktree roots and surface a clear notice.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

_CACHE_TTL_SEC = 10.0
_CACHE_MAX = 256
_GIT_TIMEOUT_SEC = 2.0

_LOCK = threading.Lock()
_CACHE: Dict[Tuple[str, str], Tuple[float, Optional[str]]] = {}


@dataclass(frozen=True)
class WorktreeMismatch:
    """Describes a linked worktree resolving against a sibling checkout's root."""

    worktree_root: str
    borrowed_root: str
    branch: str
    notice: str

    def to_dict(self) -> Dict[str, str]:
        return {
            "worktree_root": self.worktree_root,
            "borrowed_root": self.borrowed_root,
            "branch": self.branch,
            "notice": self.notice,
        }


def clear_cache() -> None:
    """Clear memoized git rev-parse lookups (used by tests)."""
    with _LOCK:
        _CACHE.clear()


def _realpath(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return os.path.abspath(path)


def _run_git(cwd: str, *args: str) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    return out or None


def _cached_git(cwd: str, kind: str, *args: str) -> Optional[str]:
    base = _realpath(cwd) if cwd else ""
    if not base or not os.path.isdir(base):
        base = os.path.dirname(base) if base else ""
    if not base or not os.path.isdir(base):
        return None
    key = (base, kind)
    now = time.monotonic()
    with _LOCK:
        entry = _CACHE.get(key)
        if entry is not None and (now - entry[0]) < _CACHE_TTL_SEC:
            return entry[1]
    val = _run_git(base, *args)
    with _LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            oldest_key = min(_CACHE, key=lambda k: _CACHE[k][0])
            _CACHE.pop(oldest_key, None)
        _CACHE[key] = (now, val)
    return val


def git_worktree_root(path: str) -> Optional[str]:
    """Return realpath of the per-worktree git toplevel, or None outside git."""
    raw = _cached_git(path, "toplevel", "rev-parse", "--show-toplevel")
    return _realpath(raw) if raw else None


def git_common_dir(path: str) -> Optional[str]:
    """Return realpath of the shared ``.git`` dir across linked worktrees."""
    raw = _cached_git(path, "common-dir", "rev-parse", "--git-common-dir")
    if not raw:
        return None
    base = _realpath(path)
    if not os.path.isdir(base):
        base = os.path.dirname(base)
    resolved = raw if os.path.isabs(raw) else os.path.join(base, raw)
    return _realpath(resolved)


def git_branch_name(path: str) -> str:
    """Return current branch name (or short HEAD sha) for ``path``."""
    raw = _cached_git(path, "branch", "rev-parse", "--abbrev-ref", "HEAD")
    if not raw or raw == "HEAD":
        sha = _cached_git(path, "head", "rev-parse", "--short", "HEAD")
        return sha or "HEAD"
    return raw


def has_git_marker(path: str) -> bool:
    """True if ``<path>/.git`` exists as either a directory or a worktree file."""
    if not path:
        return False
    marker = os.path.join(path, ".git")
    return os.path.isdir(marker) or os.path.isfile(marker)


def is_linked_worktree(path: str) -> bool:
    """True when ``path`` belongs to a linked git worktree (``.git`` is a file)."""
    top = git_worktree_root(path)
    if not top:
        return False
    marker = os.path.join(top, ".git")
    if os.path.isfile(marker):
        try:
            with open(marker, "r", encoding="utf-8", errors="ignore") as f:
                head = f.read(256)
            if "gitdir:" in head:
                return True
        except OSError:
            pass
    common = git_common_dir(top)
    return bool(common and common != _realpath(marker))


def find_nearest_worktree_root(start_path: str) -> Optional[str]:
    """Walk upward from ``start_path`` stopping at the first ``.git`` file or dir."""
    cur = _realpath(start_path)
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    while True:
        if has_git_marker(cur):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def detect_worktree_mismatch(cwd: str, resolved_root: str) -> Optional[WorktreeMismatch]:
    """Detect when ``cwd`` is inside a linked worktree but ``resolved_root`` points
    to the main checkout or another linked worktree of the same repository.

    Nested independent repositories and submodules report different
    ``--git-common-dir`` values and are intentionally NOT flagged.
    """
    if not cwd or not resolved_root:
        return None
    wt_cwd = git_worktree_root(cwd)
    wt_res = git_worktree_root(resolved_root)
    if not wt_cwd or not wt_res or wt_cwd == wt_res:
        return None
    common_cwd = git_common_dir(cwd)
    common_res = git_common_dir(resolved_root)
    if not common_cwd or not common_res or common_cwd != common_res:
        return None
    branch = git_branch_name(wt_cwd)
    notice = (
        f"⚠ Worktree mismatch: cwd is in worktree '{os.path.basename(wt_cwd)}' "
        f"(branch {branch}), but index resolved to '{wt_res}'. "
        f"Pass root='{wt_cwd}' so symbols reflect this worktree."
    )
    return WorktreeMismatch(
        worktree_root=wt_cwd,
        borrowed_root=wt_res,
        branch=branch,
        notice=notice,
    )
