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
import secrets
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
    with file_write_lock(path):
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
# Cross-language per-file advisory write lock (O_EXCL + owner token + .reclaim)
# Identical protocol & lock path to @oumv/runtime-core file-lock.ts.
# --------------------------------------------------------------------------- #

_LOCK_STALE_SEC = 60.0
_RECLAIM_STALE_SEC = 5.0
_EMPTY_LOCK_GRACE_SEC = 2.0


def lock_path_for(path: str) -> str:
    canonical = os.path.realpath(os.path.abspath(path))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return os.path.join(tokensafe_home(), "locks", f"{digest}.lock")


def _is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name != "posix":
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_lock_meta(lock_file: str) -> Optional[Dict[str, Any]]:
    try:
        with open(lock_file, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _is_lock_stale(lock_file: str, stale_sec: float) -> bool:
    try:
        st = os.stat(lock_file)
    except OSError:
        return False
    info = _read_lock_meta(lock_file)
    if info is not None:
        raw_pid = info.get("pid")
        try:
            pid = int(raw_pid) if raw_pid is not None and not isinstance(raw_pid, bool) else 0
        except (TypeError, ValueError):
            pid = 0
        if pid > 0 and os.name == "posix" and not _is_pid_alive(pid):
            return True
        raw_started = info.get("startedAt")
        try:
            started_ms = float(raw_started) if raw_started is not None else 0.0
        except (TypeError, ValueError):
            started_ms = 0.0
        if started_ms > 0 and (time.time() - started_ms / 1000.0) > stale_sec:
            return True
        return False
    # Empty or partially written lock file: wait past grace window so a live creator is never evicted.
    # Its creator writes the owner right after creating the file; one still empty
    # after the grace was killed in between, and blocked every later write for stale_sec.
    return (time.time() - st.st_mtime) > _EMPTY_LOCK_GRACE_SEC


def _try_acquire_reclaim_guard(reclaim_path: str) -> Optional[int]:
    try:
        return os.open(reclaim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        try:
            if (time.time() - os.stat(reclaim_path).st_mtime) > _RECLAIM_STALE_SEC:
                os.unlink(reclaim_path)
                return os.open(reclaim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError:
            return None
        return None
    except OSError:
        return None


def _try_reclaim_stale_lock(lock_file: str, stale_sec: float) -> bool:
    if not _is_lock_stale(lock_file, stale_sec):
        return False
    reclaim_path = f"{lock_file}.reclaim"
    guard_fd = _try_acquire_reclaim_guard(reclaim_path)
    if guard_fd is None:
        return False
    try:
        if not os.path.exists(lock_file):
            return True
        if not _is_lock_stale(lock_file, stale_sec):
            return False
        os.unlink(lock_file)
        return True
    except OSError:
        return False
    finally:
        try:
            os.close(guard_fd)
        except OSError:
            pass
        try:
            os.unlink(reclaim_path)
        except OSError:
            pass


def _release_if_owner(lock_file: str, token: str) -> None:
    try:
        info = _read_lock_meta(lock_file)
        if info is not None and info.get("token") == token:
            os.unlink(lock_file)
    except OSError:
        pass


@contextmanager
def file_write_lock(path: str, timeout: float = 10.0, stale_sec: float = _LOCK_STALE_SEC) -> Iterator[Optional[str]]:
    """Exclusive cross-language advisory lock serializing TokenSafe and OUMV writers.

    Uses ``O_CREAT | O_EXCL`` with JSON metadata ``{pid, startedAt, token}`` and a
    ``.reclaim`` guard under ``$TOKENSAFE_HOME/locks/<sha256(realpath(abs))[:16]>.lock``
    so Python and Node/TS runtimes contend on the exact same lock file across POSIX
    and Windows without native bindings. When the lock directory cannot be created
    (read-only home) the write proceeds unlocked rather than failing.
    """
    lock_file = lock_path_for(path)
    try:
        os.makedirs(os.path.dirname(lock_file), mode=0o700, exist_ok=True)
    except OSError:
        yield None
        return
    token = secrets.token_hex(16)
    acquired = False
    try:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                if _try_reclaim_stale_lock(lock_file, stale_sec):
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"another TokenSafe writer holds the lock for {path} "
                        f"(waited {timeout:g}s); nothing was written"
                    )
                time.sleep(0.02)
                continue
            except OSError:
                yield None
                return
            try:
                meta = json.dumps({
                    "pid": os.getpid(),
                    "startedAt": int(time.time() * 1000),
                    "token": token,
                }).encode("utf-8")
                os.write(fd, meta)
            except OSError:
                pass
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
            acquired = True
            break
        yield lock_file
    finally:
        if acquired:
            _release_if_owner(lock_file, token)


@contextmanager
def file_write_locks(paths: List[str], timeout: float = 10.0) -> Iterator[None]:
    """Locks several files in a canonical order (no lock-order deadlock)."""
    from contextlib import ExitStack
    ordered = sorted({lock_path_for(p): p for p in paths}.items())
    with ExitStack() as stack:
        for _lock, original in ordered:
            stack.enter_context(file_write_lock(original, timeout=timeout))
        yield
