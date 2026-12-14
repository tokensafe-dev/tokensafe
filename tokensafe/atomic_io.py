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

import os
import stat
import tempfile
from typing import Optional, Union

__all__ = ["write_atomic", "write_text_atomic"]


def _fsync_directory(directory: str) -> None:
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
    from tokensafe.call_context import write_io
    with write_io():
        fd, tmp_path = tempfile.mkstemp(prefix=".tokensafe_atomic_", dir=directory)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                if fsync:
                    os.fsync(handle.fileno())
            os.chmod(tmp_path, mode if mode is not None else 0o600)
            os.replace(tmp_path, abs_path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        if fsync:
            _fsync_directory(directory)
    return abs_path


def write_text_atomic(path: str, text: str, *, mode: Optional[int] = None,
                      fsync: bool = True) -> str:
    """Write UTF-8 text atomically and durably via ``write_atomic``."""
    return write_atomic(path, text, mode=mode, fsync=fsync)
