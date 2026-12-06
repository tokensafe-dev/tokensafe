"""Gateway-owned OUMV state that lives outside the target repository.

Everything here is keyed by the same workspace id as the global runtime
descriptor (``sha256(realpath(workspace))[:16]``) and lives under
``TOKENSAFE_HOME`` (default ``~/.tokensafe``), so an agent editing the repo
cannot rewrite it:

- ``policy/<ws_id>.json``   authoritative OUMV policy (deny wins over the repo copy)
- ``backups/<ws_id>/``      pre-write backups of offline mutations
- ``tokens/<ws_id>.json``   session tokens of runtimes TokenSafe launched
- ``locks/<hash>.lock``     per-file advisory write locks
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

POLICY_REPO_REL = os.path.join(".tokensafe", "oumv.json")
DENIED_CODE = "[OUMV PERMISSION_DENIED: -32007]"


def tokensafe_home() -> str:
    return os.environ.get("TOKENSAFE_HOME") or os.path.expanduser("~/.tokensafe")


def ws_id(workspace_dir: str) -> str:
    """Same hashing as ``OUMVGateway.global_runtime_file``."""
    canonical = os.path.realpath(os.path.abspath(workspace_dir))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def policy_file(workspace_dir: str) -> str:
    return os.path.join(tokensafe_home(), "policy", f"{ws_id(workspace_dir)}.json")


def backup_dir(workspace_dir: str) -> str:
    return os.path.join(tokensafe_home(), "backups", ws_id(workspace_dir))


def session_token_file(workspace_dir: str) -> str:
    return os.path.join(tokensafe_home(), "tokens", f"{ws_id(workspace_dir)}.json")


# --------------------------------------------------------------------------- #
# Session tokens of runtimes TokenSafe launched
# --------------------------------------------------------------------------- #

def _read_json(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("root is not an object")
    return data


def record_session_token(workspace_dir: str, kind: str, token: str) -> str:
    """Stores the token TokenSafe handed a runtime it spawned (mode 0600).

    Some adapters (PHP, Node with an env token) never put the token in their
    descriptor; this file is how the gateway learns what to send.
    """
    path = session_token_file(workspace_dir)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    try:
        data = _read_json(path)
    except (OSError, ValueError):
        data = {}
    data[kind] = token
    data["workspaceRoot"] = os.path.realpath(os.path.abspath(workspace_dir))
    data["updatedAt"] = time.time()
    from tokensafe.atomic_io import write_atomic
    write_atomic(path, json.dumps(data), mode=0o600)
    return path


def read_session_token(workspace_dir: Optional[str], kind: str) -> Optional[str]:
    if not workspace_dir:
        return None
    try:
        value = _read_json(session_token_file(workspace_dir)).get(kind)
    except (OSError, ValueError):
        return None
    return value.strip() if isinstance(value, str) and value.strip() else None


# --------------------------------------------------------------------------- #
# Policy: repo copy + authoritative out-of-repo copy, deny wins
# --------------------------------------------------------------------------- #

def is_policy_config_path(path: str) -> bool:
    """True for any ``.tokensafe/oumv.json`` (symlinks and case folded)."""
    try:
        real = os.path.realpath(os.path.abspath(path))
    except (OSError, ValueError):
        return False
    candidates = {os.path.normcase(os.path.abspath(path)), os.path.normcase(real)}
    for candidate in candidates:
        if (os.path.basename(candidate).lower() == "oumv.json"
                and os.path.basename(os.path.dirname(candidate)).lower() == ".tokensafe"):
            return True
    return False


def policy_edit_refusal(path: str) -> str:
    """Refusal for an agent write aimed at the in-repo policy file."""
    workspace = os.path.dirname(os.path.dirname(os.path.realpath(os.path.abspath(path))))
    return (
        f"{DENIED_CODE} {POLICY_REPO_REL} is OUMV policy and is not editable through TokenSafe "
        f"writes. The authoritative policy for this workspace is {policy_file(workspace)} "
        "(outside the repo; deny wins across both files) — ask the user to change either file."
    )


def _policy_sources(workspace_dir: str) -> List[Tuple[str, Optional[Dict[str, Any]], bool]]:
    """[(path, data-or-None, authoritative)] for every policy file that exists."""
    out: List[Tuple[str, Optional[Dict[str, Any]], bool]] = []
    for path, authoritative in (
        (os.path.join(workspace_dir, POLICY_REPO_REL), False),
        (policy_file(workspace_dir), True),
    ):
        if not os.path.isfile(path):
            continue
        try:
            out.append((path, _read_json(path), authoritative))
        except (OSError, ValueError):
            out.append((path, None, authoritative))
    return out


def _deep_merge(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
    """Overlay wins per key; nested tables merge instead of replacing."""
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def read_policy(workspace_dir: str) -> Dict[str, Any]:
    """Merged `.tokensafe/oumv.json` view (repo copy first, authoritative last).

    The authoritative out-of-repo file wins per key; nested tables merge, so a
    repo can declare `commands.build` while the authoritative copy keeps its
    `permissions`. An unreadable authoritative file yields an empty view: a
    corrupt policy must not silently fall back to what the repo says.
    """
    merged: Dict[str, Any] = {}
    for _path, data, authoritative in _policy_sources(workspace_dir):
        if data is None:
            if authoritative:
                return {}
            continue
        merged = _deep_merge(merged, data)
    return merged


def permission_denial(workspace_dir: Optional[str], action: str) -> Optional[str]:
    """Error text when either policy file sets ``permissions.<action>=false``.

    The repo copy keeps its old leniency (an unreadable file is ignored); the
    out-of-repo copy fails closed, because a corrupt authoritative policy must
    not silently re-enable what it was written to forbid.
    """
    if not workspace_dir:
        return None
    for path, data, authoritative in _policy_sources(workspace_dir):
        if data is None:
            if authoritative:
                return (
                    f"{DENIED_CODE} the authoritative OUMV policy {path} is unreadable; "
                    f"'{action}' is refused until it is fixed."
                )
            continue
        perms = data.get("permissions")
        if isinstance(perms, dict) and perms.get(action) is False:
            label = path if authoritative else POLICY_REPO_REL
            return (
                f"{DENIED_CODE} Workspace policy explicitly prohibits {action} "
                f"({label}: permissions.{action}=false)."
            )
    return None


# --------------------------------------------------------------------------- #
# Per-file advisory write lock
# --------------------------------------------------------------------------- #

def lock_path_for(path: str) -> str:
    canonical = os.path.realpath(os.path.abspath(path))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return os.path.join(tokensafe_home(), "locks", f"{digest}.lock")


def _try_lock(fd: int) -> None:
    try:
        import fcntl
    except ImportError:  # Windows
        try:
            import msvcrt
        except ImportError:
            return  # no locking primitive: no-op
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fd: int) -> None:
    try:
        import fcntl
    except ImportError:
        try:
            import msvcrt
        except ImportError:
            return
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def file_write_lock(path: str, timeout: float = 10.0) -> Iterator[Optional[str]]:
    """Exclusive advisory lock serializing TokenSafe's own writers of `path`.

    Held across read -> OCC check -> write by ``OUMVGateway.mutate`` and the
    ``apply_edits`` write path, so two TokenSafe writers (two agents, or one
    agent with parallel calls) cannot interleave between the version check and
    ``os.replace``. The lock is advisory: external editors, IDEs, formatters
    and dev servers do not take it, which is why callers keep their final
    re-hash right before the rename.

    POSIX uses ``fcntl.flock``; Windows ``msvcrt.locking``; elsewhere it is a
    no-op. When the lock directory cannot be created (read-only home) the
    write proceeds unlocked rather than failing. Yields the lock-file path,
    or None when unlocked.
    """
    lock_file = lock_path_for(path)
    try:
        os.makedirs(os.path.dirname(lock_file), mode=0o700, exist_ok=True)
        fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        yield None
        return
    acquired = False
    try:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                _try_lock(fd)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"another TokenSafe writer holds the lock for {path} "
                        f"(waited {timeout:g}s); nothing was written"
                    )
                time.sleep(0.02)
        yield lock_file
    finally:
        if acquired:
            _unlock(fd)
        os.close(fd)


@contextmanager
def file_write_locks(paths: List[str], timeout: float = 10.0) -> Iterator[None]:
    """Locks several files in a canonical order (no lock-order deadlock)."""
    from contextlib import ExitStack
    ordered = sorted({lock_path_for(p): p for p in paths}.items())
    with ExitStack() as stack:
        for _lock, original in ordered:
            stack.enter_context(file_write_lock(original, timeout=timeout))
        yield
