"""Crash-safe file writes.

A process killed between ``open()`` and the final rename would leave a
truncated file, and a power loss after ``os.replace`` can lose the rename
unless the directory entry is fsynced. OUMV mutations and ``apply_edits`` are
the two places where a half-written source file is unacceptable, so both go
through this helper: same-directory temp file -> flush + fsync -> chmod ->
``os.replace`` -> directory fsync on POSIX. Windows has no directory fsync;
``os.replace`` there is still atomic against a process crash.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import time
import uuid
from typing import Iterable, List, Optional, Sequence, Tuple, Union

from tokensafe.call_context import write_io

__all__ = ["fsync_directory", "write_atomic", "write_text_atomic", "stage_write", "commit_staged", "discard_staged", "sweep_stale",
           "file_digest", "open_journal", "recover_journals"]

_TMP_PREFIX = ".tokensafe_atomic_"


def fsync_directory(directory: str) -> None:
    """Make a rename in ``directory`` durable; does nothing where the OS cannot."""
    if os.name != "posix" or not hasattr(os, "O_DIRECTORY"):
        return
    try:
        fd = os.open(directory, os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_atomic(path: str, data: Union[bytes, str], *, mode: Optional[int] = None,
                 fsync: bool = True) -> str:
    """Writes ``data`` to ``path`` atomically and durably.

    ``mode`` defaults to the target's current permission bits (a new file keeps
    the ``mkstemp`` 0600). Returns the path.
    """
    abs_path = os.path.abspath(path)
    directory = os.path.dirname(abs_path) or "."
    os.makedirs(directory, exist_ok=True)
    if mode is None and os.path.exists(abs_path):
        try:
            mode = stat.S_IMODE(os.stat(abs_path).st_mode)
        except OSError:
            mode = None

    payload = data.encode("utf-8") if isinstance(data, str) else data
    # The MCP server never exits, restarts or stops draining while a write/rename
    # is inside this section (see call_context.write_io).
    with write_io():
        commit_staged(stage_write(abs_path, payload, mode, fsync=fsync), abs_path, fsync=fsync)
    return abs_path


def stage_write(abs_path: str, payload: bytes, mode: Optional[int], *, fsync: bool = True) -> str:
    """Writes and flushes ``payload`` to a temp file beside ``abs_path``; returns it.

    The first half of ``write_atomic``, so a batch can have every body on disk
    before the first target is replaced by ``commit_staged``.
    """
    fd, tmp_path = tempfile.mkstemp(prefix=_TMP_PREFIX, dir=os.path.dirname(abs_path) or ".")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        os.chmod(tmp_path, mode if mode is not None else 0o600)
    except BaseException:
        discard_staged([tmp_path])
        raise
    return tmp_path


def commit_staged(tmp_path: str, abs_path: str, *, fsync: bool = True) -> None:
    """Renames a staged temp file over ``abs_path``."""
    with write_io():
        try:
            os.replace(tmp_path, abs_path)
        except BaseException:
            discard_staged([tmp_path])
            raise
        if fsync:
            fsync_directory(os.path.dirname(abs_path) or ".")


def discard_staged(tmp_paths: Iterable[str]) -> None:
    """Removes staged temp files that were not committed."""
    for tmp_path in tmp_paths:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def write_text_atomic(path: str, text: str, *, mode: Optional[int] = None,
                      fsync: bool = True) -> str:
    """Write UTF-8 text atomically and durably via ``write_atomic``."""
    return write_atomic(path, text, mode=mode, fsync=fsync)


def sweep_stale(directory: str, max_age_sec: float = 3600.0) -> None:
    """Removes temp files a killed process left in ``directory``."""
    try:
        with os.scandir(directory) as entries:
            stale = [e.path for e in entries
                     if e.name.startswith(_TMP_PREFIX) and time.time() - e.stat().st_mtime > max_age_sec]
    except OSError:
        return
    discard_staged(stale)


# --- Multi-file batches -------------------------------------------------------
# A kill between two renames would leave half a batch. Every new body is already
# staged beside its target, so a small journal of the pending renames is enough
# for the next TokenSafe process to finish the batch.

_JOURNAL_STALE_SEC = 600.0


def _journal_dir() -> str:
    from tokensafe.oumv_home import tokensafe_home
    return os.path.join(tokensafe_home(), "edit-journal")


def file_digest(path: str) -> str:
    """sha256 of the file's bytes; "" when it does not exist."""
    try:
        with open(path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return ""


def open_journal(renames: Sequence[Tuple[str, str]]) -> str:
    """Records the staged ``(temp, target)`` renames; "" when it cannot be written."""
    try:
        directory = _journal_dir()
        os.makedirs(directory, mode=0o700, exist_ok=True)
        path = os.path.join(directory, f"{uuid.uuid4().hex}.json")
        write_atomic(path, json.dumps({
            "pid": os.getpid(),
            "renames": [{"tmp": tmp, "path": target, "before": file_digest(target), "after": file_digest(tmp)}
                        for tmp, target in renames],
        }), mode=0o600)
        return path
    except OSError:
        return ""


def recover_journals() -> List[str]:
    """Finishes the renames of batches whose process died; returns those files.

    Only a batch that is half on disk is finished: one that never started, or was
    reverted since, is dropped. A target that no longer holds the bytes the batch
    started from was changed by someone else, and is left alone.
    """
    from tokensafe.oumv_home import _is_pid_alive, file_write_locks
    done: List[str] = []
    try:
        names = [n for n in os.listdir(_journal_dir()) if n.endswith(".json")]
    except OSError:
        return done
    for name in names:
        path = os.path.join(_journal_dir(), name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            age = time.time() - os.stat(path).st_mtime
            if _is_pid_alive(data["pid"]) and age < _JOURNAL_STALE_SEC:
                continue
            renames = [(str(r["tmp"]), str(r["path"]), str(r["before"]), str(r["after"]))
                       for r in data["renames"]]
            with file_write_locks([r[1] for r in renames]):
                half_done = any(not os.path.exists(tmp) and file_digest(target) == after
                                for tmp, target, _before, after in renames)
                for tmp, target, before, _after in renames:
                    if half_done and os.path.isfile(tmp) and file_digest(target) == before:
                        commit_staged(tmp, target)
                        done.append(target)
                discard_staged([r[0] for r in renames])
                discard_staged([path])
        except (KeyError, TypeError, ValueError):
            discard_staged([path])
        except OSError:
            continue
    return done
