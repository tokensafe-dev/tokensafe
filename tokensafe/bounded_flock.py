"""Advisory file locks with a deadline.

A blocking ``flock(LOCK_EX)`` on a lock file shared with hook processes waits
forever when one of them hangs, and the MCP handler waiting on it can never be
cancelled. These helpers poll a non-blocking lock until ``timeout`` and report
failure instead; callers decide whether to continue unlocked or skip.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import errno
import time
from typing import IO

__all__ = ["lock_file", "unlock_file"]


def lock_file(handle: IO, timeout: float) -> str:
    """Takes an exclusive lock on ``handle``. Returns "posix", "win" or "" (not locked)."""
    deadline = time.monotonic() + max(0.0, timeout)
    try:
        import fcntl
    except ImportError:
        fcntl = None  # type: ignore[assignment]
    if fcntl is not None:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return "posix"
            except (BlockingIOError, PermissionError):
                if time.monotonic() >= deadline:
                    return ""
                time.sleep(0.02)
            except OSError:
                return ""
    try:
        import msvcrt
    except ImportError:
        return ""
    _win_retry = {errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLK", errno.EACCES)}
    try:
        pos = handle.tell()
    except OSError:
        pos = None
    try:
        while True:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return "win"
            except OSError as exc:
                if exc.errno not in _win_retry:
                    return ""
                if time.monotonic() >= deadline:
                    return ""
                time.sleep(0.02)
    finally:
        if pos is not None:
            try:
                handle.seek(pos)
            except OSError:
                pass


def unlock_file(handle: IO, kind: str) -> None:
    try:
        if kind == "posix":
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        elif kind == "win":
            import msvcrt
            try:
                pos = handle.tell()
            except OSError:
                pos = None
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                if pos is not None:
                    try:
                        handle.seek(pos)
                    except OSError:
                        pass
    except Exception as _ts_exc:
        _ts_record_swallowed('bounded_flock', _ts_exc)
