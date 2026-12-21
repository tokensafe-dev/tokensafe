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

Output capture is bounded by the *command*, not by its descendants. A command
that exits while something it spawned keeps the inherited stdout/stderr open
(``vite &``, a watcher, a forked worker) used to block the reader until the
agent host gave up on the whole tool call (25-60 s), because a pipe only reports
EOF when the last writer closes it. The child's output goes to a temporary file
instead, so the caller returns as soon as the command itself exits, keeps every
byte written so far, and ``ProcResult.orphaned`` says whether the process group
is still alive.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import locale
import os
import signal
import subprocess
import tempfile
import time
from typing import Dict, List, Optional, Sequence

from tokensafe import call_context

__all__ = [
    "ProcResult",
    "run_cancellable",
    "stop_group",
    "TERM_GRACE_SEC",
    "DEFAULT_PIPE_GRACE_SEC",
]

TERM_GRACE_SEC = 2.0
_POLL_TICK_SEC = 0.01
DEFAULT_PIPE_GRACE_SEC = 0.05


class ProcResult:
    """Outcome of ``run_cancellable``.

    ``status`` is "exited", "timeout" or "cancelled". ``returncode`` is the
    child's exit code ("exited") or None. ``stdout``/``stderr`` hold whatever
    the child wrote before it ended or was stopped.

    ``orphaned`` is True when the command exited but its process group still has
    live members (a dev server, a watcher, a forked worker). The call returns
    anyway with the output already written, so one background child cannot hang
    the whole tool call until the agent host times it out.
    """

    __slots__ = ("status", "returncode", "stdout", "stderr", "duration", "pid", "orphaned", "pgid")

    def __init__(
        self,
        status: str,
        returncode: Optional[int],
        stdout,
        stderr,
        duration: float,
        pid: int,
        orphaned: bool = False,
        pgid: Optional[int] = None,
    ):
        self.status = status
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.duration = duration
        self.pid = pid
        self.orphaned = orphaned
        self.pgid = pgid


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
            except Exception as _ts_exc:
                _ts_record_swallowed('proc_run', _ts_exc)
            try:
                proc.kill()
            except Exception as _ts_exc:
                _ts_record_swallowed('proc_run', _ts_exc)
    else:
        try:
            proc.send_signal(getattr(signal, "CTRL_BREAK_EVENT"))
        except Exception as _ts_exc:
            _ts_record_swallowed('proc_run', _ts_exc)
        try:
            proc.wait(timeout=max(0.0, grace))
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.kill()
        except Exception as _ts_exc:
            _ts_record_swallowed('proc_run', _ts_exc)


def _capture_file():
    """A temp file the child writes into directly (never a pipe: no EOF to wait for)."""
    return tempfile.TemporaryFile(mode="w+b")


def _read_capture(handle, text: bool):
    if handle is None:
        return "" if text else b""
    data = b""
    try:
        handle.flush()
        handle.seek(0)
        data = handle.read()
    except Exception:
        data = b""
    finally:
        try:
            handle.close()
        except Exception:
            pass
    if not text:
        return data
    return data.decode(locale.getpreferredencoding(False), errors="replace")


def _group_alive(pgid: Optional[int]) -> bool:
    """True when any process is still in the child's group (POSIX only)."""
    if pgid is None or os.name != "posix" or pgid == os.getpgid(0):
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def run_cancellable(
    argv: Sequence[str],
    *,
    cwd: Optional[str] = None,
    timeout: Optional[float] = None,
    env: Optional[Dict[str, str]] = None,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text: bool = True,
    grace: float = TERM_GRACE_SEC,
    shell: bool = False,
    pipe_grace: float = DEFAULT_PIPE_GRACE_SEC,
) -> ProcResult:
    """Runs ``argv`` (a shell string when ``shell=True``) and returns its output.

    Bounded twice: by ``timeout`` (``None`` or ``0`` disables it) and by the
    caller's tools/call context (``call_context``: cancelled flag and deadline).
    On either, the whole process group is stopped (SIGTERM, then SIGKILL after
    ``grace``), and whatever the command had written is still returned.

    Returns as soon as the command process itself exits. ``pipe_grace`` is a
    short settle window for that final read; a descendant that inherited the
    output keeps writing to the temp file and is reported through ``orphaned``.

    Raises what ``Popen`` raises when the command cannot start (FileNotFoundError,
    PermissionError, ...). Never raises ``CallCancelled``: a cancelled run is
    reported as ``status="cancelled"`` so the caller can still describe what it
    already did (e.g. edits that are on disk).
    """
    started = time.monotonic()
    command = argv if shell else list(argv)

    out_capture = err_capture = None
    spawn_stdout, spawn_stderr = stdout, stderr
    if stdout is subprocess.PIPE:
        out_capture = _capture_file()
        spawn_stdout = out_capture
    if stderr is subprocess.PIPE:
        err_capture = _capture_file()
        spawn_stderr = err_capture

    try:
        proc = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=spawn_stdout,
            stderr=spawn_stderr,
            shell=shell,
            **_popen_group_kwargs(),
        )
    except Exception:
        for handle in (out_capture, err_capture):
            if handle is not None:
                try:
                    handle.close()
                except Exception as _ts_exc:
                    _ts_record_swallowed('proc_run', _ts_exc)
        raise

    # Take the group id now: once the command is reaped, getpgid(pid) fails and
    # the orphan check would have nothing to look at.
    pgid: Optional[int] = None
    if os.name == "posix":
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = None

    hard_deadline = None if not timeout or float(timeout) <= 0 else started + float(timeout)
    status = "exited"
    while True:
        try:
            proc.wait(timeout=_POLL_TICK_SEC)
            break
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        if call_context.is_cancelled():
            status = "cancelled"
        elif hard_deadline is not None and now >= hard_deadline:
            status = "timeout"
        else:
            continue
        stop_group(proc, grace)
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
        break

    if pipe_grace > 0:
        time.sleep(pipe_grace)

    orphaned = status == "exited" and _group_alive(pgid)
    return ProcResult(
        status,
        proc.returncode if status == "exited" else None,
        _read_capture(out_capture, text),
        _read_capture(err_capture, text),
        time.monotonic() - started,
        proc.pid,
        orphaned=orphaned,
        pgid=pgid if orphaned else None,
    )
