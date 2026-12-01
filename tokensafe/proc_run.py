"""Cancellable subprocess runs.

``subprocess.run(timeout=...)`` blocks the calling thread until the child exits
or the timeout fires, and on timeout it kills only the direct child: a test
runner's workers (pytest-xdist, npm -> node, go test binaries) survive it. A
write handler that runs such a command (the ``apply_edits`` verify) holds its
workspace write lock the whole time, so a cancelled call kept every other write
to that project waiting for up to the full timeout.

``run_cancellable`` starts the command in its own process group / session,
polls the calling thread's tools/call context (``call_context``: cancelled flag
and deadline) together with its own timeout, and on either stops the whole
group: SIGTERM, then SIGKILL after a short grace (Windows: CTRL_BREAK_EVENT,
then ``kill``).
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from typing import Dict, List, Optional, Sequence

from tokensafe import call_context

__all__ = ["ProcResult", "run_cancellable", "stop_group", "TERM_GRACE_SEC"]

TERM_GRACE_SEC = 2.0
_POLL_SEC = 0.1


class ProcResult:
    """Outcome of ``run_cancellable``.

    ``status`` is "exited", "timeout" or "cancelled". ``returncode`` is the
    child's exit code ("exited") or None. ``stdout``/``stderr`` hold whatever
    the child wrote before it ended or was stopped.
    """

    __slots__ = ("status", "returncode", "stdout", "stderr", "duration", "pid")

    def __init__(self, status: str, returncode: Optional[int], stdout, stderr, duration: float, pid: int):
        self.status = status
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.duration = duration
        self.pid = pid


def _popen_group_kwargs() -> Dict[str, object]:
    if os.name == "posix":
        return {"start_new_session": True}
    return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}


def stop_group(proc: subprocess.Popen, grace: float = TERM_GRACE_SEC) -> None:
    """Terminates the child's whole process group: polite first, then forced."""
    if os.name == "posix":
        try:
            pgid = os.getpgid(proc.pid)
        except (ProcessLookupError, OSError):
            pgid = None
        if pgid is not None and pgid != os.getpgid(0):
            try:
                os.killpg(pgid, signal.SIGTERM)
            except (ProcessLookupError, OSError):
                pass
            try:
                proc.wait(timeout=max(0.0, grace))
            except subprocess.TimeoutExpired:
                pass
            # SIGKILL the group even when the leader exited: its workers may not have.
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
        else:
            try:
                proc.terminate()
                proc.wait(timeout=max(0.0, grace))
            except Exception:
                pass
            try:
                proc.kill()
            except Exception:
                pass
    else:
        try:
            proc.send_signal(getattr(signal, "CTRL_BREAK_EVENT"))
        except Exception:
            pass
        try:
            proc.wait(timeout=max(0.0, grace))
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.kill()
        except Exception:
            pass


def run_cancellable(
    argv: Sequence[str],
    *,
    cwd: Optional[str] = None,
    timeout: float,
    env: Optional[Dict[str, str]] = None,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text: bool = True,
    grace: float = TERM_GRACE_SEC,
) -> ProcResult:
    """Runs ``argv`` (no shell) bounded by ``timeout`` and the caller's call context.

    Raises what ``Popen`` raises when the command cannot start (FileNotFoundError,
    PermissionError, ...). Never raises ``CallCancelled``: a cancelled run is
    reported as ``status="cancelled"`` so the caller can still describe what it
    already did (e.g. edits that are on disk).
    """
    started = time.monotonic()
    proc = subprocess.Popen(
        list(argv), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
        text=text, **_popen_group_kwargs(),
    )
    deadline = started + max(0.0, float(timeout))
    status = "exited"
    out = err = None
    out_parts: List = []
    err_parts: List = []
    while True:
        try:
            out, err = proc.communicate(timeout=_POLL_SEC)
            break
        except subprocess.TimeoutExpired:
            pass
        if call_context.is_cancelled():
            status = "cancelled"
        elif time.monotonic() >= deadline:
            status = "timeout"
        else:
            continue
        stop_group(proc, grace)
        try:
            out, err = proc.communicate(timeout=grace)
        except Exception:
            out = err = None
        break
    if out is not None:
        out_parts.append(out)
    if err is not None:
        err_parts.append(err)
    empty = "" if text else b""
    return ProcResult(
        status,
        proc.returncode if status == "exited" else None,
        empty.join(out_parts) if out_parts else empty,
        empty.join(err_parts) if err_parts else empty,
        time.monotonic() - started,
        proc.pid,
    )
