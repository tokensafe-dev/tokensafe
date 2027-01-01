"""Daily cleanup of per-user state that nothing else bounds.

``~/.tokensafe`` is keyed by workspace, so every temp project, worktree and test
run leaves files behind. Each rule below removes only what no reader can use:

- ``runtimes/*.json``   OUMV descriptors; readers ignore them after 12 hours
- ``locks/``            abandoned locks that name their owner (JSON metadata).
                        Empty ones stay: releases before 2026-12-20 and older
                        backend runtimes flock() a persistent empty file, and a
                        second writer would lock a new inode after an unlink
- ``inject/``, ``backups/``  folder trees without a single file (a tree with a
                        manifest or a backup is what revert/rollback needs)
- ``data/tool_ledger``  the archive's own limits (2,000 files, 30 days)

Runs in the detached SessionStart warm-up child, at most once a day.
"""

from __future__ import annotations

import os
import time
from typing import Dict, List

from tokensafe.error_telemetry import record_swallowed
from tokensafe.oumv_home import _read_lock_meta, _try_reclaim_stale_lock, tokensafe_home

MIN_AGE_SECONDS = 7 * 86400
INTERVAL_SECONDS = 86400
_MARKER = ".retention"


def _entries(path: str) -> List[os.DirEntry]:
    try:
        with os.scandir(path) as scan:
            return list(scan)
    except OSError:
        return []


def _old(entry: os.DirEntry, now: float) -> bool:
    try:
        return now - entry.stat(follow_symlinks=False).st_mtime > MIN_AGE_SECONDS
    except OSError:
        return False


def _prune_descriptors(home: str, now: float) -> int:
    removed = 0
    for entry in _entries(os.path.join(home, "runtimes")):
        if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False) and _old(entry, now):
            try:
                os.unlink(entry.path)
                removed += 1
            except OSError:
                pass
    return removed


def _prune_locks(home: str, now: float) -> int:
    removed = 0
    for entry in _entries(os.path.join(home, "locks")):
        if not _old(entry, now):
            continue
        if entry.name.endswith(".lock") and _read_lock_meta(entry.path) is not None:
            # The protocol's own takeover: it re-checks the owner under the
            # reclaim guard, so a lock another process holds is never removed.
            removed += _try_reclaim_stale_lock(entry.path, MIN_AGE_SECONDS)
    return removed


def _remove_empty_tree(path: str) -> bool:
    """Removes ``path`` when it holds folders only; ``rmdir`` refuses anything else."""
    for root, _dirs, files in os.walk(path):
        if files or any(os.path.islink(os.path.join(root, d)) for d in _dirs):
            return False
    try:
        for root, _dirs, _files in os.walk(path, topdown=False):
            os.rmdir(root)
    except OSError:
        return False
    return True


def prune_state(now: float | None = None) -> Dict[str, int]:
    """Applies every rule once and returns the removed counts."""
    now = time.time() if now is None else now
    home = tokensafe_home()
    removed = {"runtimes": _prune_descriptors(home, now), "locks": _prune_locks(home, now)}
    for name in ("inject", "backups"):
        removed[name] = sum(
            _remove_empty_tree(entry.path)
            for entry in _entries(os.path.join(home, name))
            if entry.is_dir(follow_symlinks=False) and _old(entry, now)
        )
    from tokensafe.result_ledger import prune_archives

    removed["tool_ledger"] = prune_archives()
    return removed


def prune_state_daily() -> Dict[str, int]:
    """``prune_state`` at most once a day; a failure never reaches the caller."""
    from tokensafe.paths import resolve_data_dir

    try:
        marker = os.path.join(resolve_data_dir(), _MARKER)
        try:
            if 0 <= time.time() - os.path.getmtime(marker) < INTERVAL_SECONDS:
                return {}
        except OSError:
            pass
        with open(marker, "w", encoding="utf-8"):
            pass
        return prune_state()
    except Exception as exc:
        record_swallowed("state_retention", exc)
        return {}
