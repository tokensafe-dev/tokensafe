"""Per-call cooperative cancellation and write-phase bookkeeping.

Python cannot kill a thread, so a tool handler that outlives its timeout (or is
cancelled by the client) keeps running unless it stops itself. The MCP server
binds a ``CallContext`` to the runner thread of each tools/call; long loops call
``check_cancelled()``, which raises ``CallCancelled`` once the call is cancelled
or past its deadline. Outside a tools/call (CLI, hooks, background warmers) no
context is bound and ``check_cancelled()`` is a no-op.

``CallCancelled`` derives from ``BaseException`` on purpose: handlers are full of
``except Exception`` fallbacks, and a cancellation must unwind through them
instead of being turned into a "graceful" partial answer.

Never call ``check_cancelled()`` between a file write and its rename: an
interrupted multi-file write is worse than a late one. ``write_io()`` marks the
critical section of every atomic write (see ``atomic_io``); the server never
exits, restarts or drains past one that is in progress.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Iterator, List, Optional, Sequence

__all__ = [
    "CallCancelled",
    "CallContext",
    "bind",
    "current",
    "check_cancelled",
    "is_cancelled",
    "remaining",
    "mark_write_phase_done",
    "write_io",
    "write_io_count",
    "wait_write_io_idle",
]


class CallCancelled(BaseException):
    """Raised by ``check_cancelled()`` inside a cancelled or timed-out call."""


class CallContext:
    """Cancellation state of one tools/call, shared by supervisor and runner."""

    __slots__ = (
        "tool_name",
        "deadline",
        "reason",
        "write_phase_done",
        "write_phase_done_at",
        "written_paths",
        "host_conversation_id",
        "_cancelled",
    )

    def __init__(self, tool_name: str = "", deadline: Optional[float] = None):
        self.tool_name = tool_name
        self.deadline = deadline  # time.monotonic() value, or None
        self.reason = ""
        # Set by the tool-call worker once PreToolUse resolved the host session;
        # read on the transport thread to piggyback the turn footer.
        self.host_conversation_id = ""
        # Set once a write call's bytes are on disk (apply_edits before verify).
        self.write_phase_done = False
        # time.monotonic() of that moment: the EOF drain gives the reply this
        # long to reach the wire before it gives up on it.
        self.write_phase_done_at = None
        # What that phase left on disk, for the reply of a call cut later on.
        self.written_paths: List[str] = []
        self._cancelled = threading.Event()

    def cancel(self, reason: str = "cancelled") -> None:
        if not self._cancelled.is_set():
            self.reason = reason
            self._cancelled.set()

    @property
    def cancelled(self) -> bool:
        if self._cancelled.is_set():
            return True
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self.reason = self.reason or "deadline exceeded"
            self._cancelled.set()
            return True
        return False

    def remaining(self) -> Optional[float]:
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - time.monotonic())


_LOCAL = threading.local()


def current() -> Optional[CallContext]:
    return getattr(_LOCAL, "ctx", None)


@contextmanager
def bind(ctx: Optional[CallContext]) -> Iterator[Optional[CallContext]]:
    """Binds ``ctx`` to the calling thread for the duration of the block."""
    prev = getattr(_LOCAL, "ctx", None)
    _LOCAL.ctx = ctx
    try:
        yield ctx
    finally:
        _LOCAL.ctx = prev


def check_cancelled() -> None:
    """Raises ``CallCancelled`` when this thread's call was cancelled or timed out."""
    ctx = getattr(_LOCAL, "ctx", None)
    if ctx is not None and ctx.cancelled:
        raise CallCancelled(f"{ctx.tool_name or 'call'}: {ctx.reason or 'cancelled'}")


def is_cancelled() -> bool:
    ctx = getattr(_LOCAL, "ctx", None)
    return bool(ctx is not None and ctx.cancelled)


def remaining() -> Optional[float]:
    """Seconds left in this thread's call budget, or None outside a call."""
    ctx = getattr(_LOCAL, "ctx", None)
    return ctx.remaining() if ctx is not None else None


def mark_write_phase_done(paths: Sequence[str] = ()) -> None:
    """A write call says its bytes are on disk; what follows (verify) is a read."""
    ctx = getattr(_LOCAL, "ctx", None)
    if ctx is not None and not ctx.write_phase_done:
        ctx.written_paths = [p for p in paths if p]
        ctx.write_phase_done_at = time.monotonic()
        ctx.write_phase_done = True


# --------------------------------------------------------------------------- #
# Process-wide write I/O critical sections
# --------------------------------------------------------------------------- #
_IO_COND = threading.Condition()
_IO_ACTIVE = 0


@contextmanager
def write_io() -> Iterator[None]:
    """Marks a file write/rename in progress (process-wide counter)."""
    global _IO_ACTIVE
    with _IO_COND:
        _IO_ACTIVE += 1
    try:
        yield
    finally:
        with _IO_COND:
            _IO_ACTIVE -= 1
            _IO_COND.notify_all()


def write_io_count() -> int:
    with _IO_COND:
        return _IO_ACTIVE


def wait_write_io_idle(timeout: float) -> bool:
    """Waits until no write/rename is in progress. True when idle."""
    deadline = time.monotonic() + max(0.0, timeout)
    with _IO_COND:
        while _IO_ACTIVE:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            _IO_COND.wait(min(left, 0.1))
        return True
