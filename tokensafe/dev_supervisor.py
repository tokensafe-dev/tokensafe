"""Detached dev-server supervision shared by the panel and `tokensafe dev`.

The panel historically owned this logic in ``tokensafe.panel.jobs``; agents
calling `tokensafe dev` from a Bash tool need the same supervisor without
importing the panel. State stays in the panel's discovery store so both
surfaces see one running server.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

_URL = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\]):(\d+)")


def _discovery():
    from tokensafe.panel import discovery
    return discovery


def _log_path(project: str) -> str:
    from tokensafe.oumv_home import ws_id
    return os.path.join(_discovery().panel_dir(), f"dev-{ws_id(project)}.log")


def _job_env() -> Dict[str, str]:
    env = dict(os.environ)
    env.update({
        "PYTHONUNBUFFERED": "1",
        "TOKENSAFE_PANEL_JOB": "1",
        "FORCE_COLOR": "0",
        "COLUMNS": "120",
    })
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    existing = env.get("PYTHONPATH", "")
    parts = [root] + [part for part in existing.split(os.pathsep) if part]
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _kill_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, check=False)
        except OSError:
            pass
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if not _pid_alive(pid):
            return
        time.sleep(0.1)
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except OSError:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _log_url(path: str) -> str:
    try:
        if not os.path.isfile(path):
            return ""
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 8192))
            tail = handle.read().decode("utf-8", "replace")
        match = _URL.search(tail)
        return match.group(0) if match else ""
    except OSError:
        return ""


def _live_ports(project: str) -> List[int]:
    try:
        from tokensafe.oumv_gateway import OUMVGateway
        return list(OUMVGateway.get_live_ports(project) or [])
    except Exception:
        return []


def status(project: str) -> Dict[str, Any]:
    project = os.path.realpath(os.path.abspath(project))
    state = _discovery().get_dev_state(project) or {}
    pid = int(state.get("pid") or 0)
    alive = _pid_alive(pid)
    path = str(state.get("log") or _log_path(project))
    ports = _live_ports(project) if alive else []
    return {
        "running": bool(alive),
        "pid": pid if alive else 0,
        "url": _log_url(path),
        "live_ports": ports,
        "live": bool(ports),
        "log": path,
        "startedAt": state.get("startedAt"),
    }


def start(project: str, extra_args: Optional[List[str]] = None,
          interpreter: Optional[str] = None) -> Dict[str, Any]:
    project = os.path.realpath(os.path.abspath(project))
    current = status(project)
    if current.get("running"):
        return current
    path = _log_path(project)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "wb").close()
    except OSError:
        pass
    python = (interpreter or os.environ.get("TOKENSAFE_PYTHON") or sys.executable or "python3")
    argv = [python, "-m", "tokensafe.cli", "dev"] + [str(a) for a in (extra_args or [])]
    kwargs: Dict[str, Any] = {}
    if os.name == "posix":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    with open(path, "ab") as log:
        proc = subprocess.Popen(
            argv,
            cwd=project,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=_job_env(),
            **kwargs,
        )
    _discovery().set_dev_state(project, {
        "pid": int(proc.pid),
        "log": path,
        "project": project,
        "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    return status(project)


def wait_live(project: str, timeout: float = 20.0) -> Dict[str, Any]:
    """Poll until the bridge handshake is visible (or the timeout expires)."""
    deadline = time.time() + max(0.5, float(timeout))
    last: Dict[str, Any] = status(project)
    while time.time() < deadline:
        last = status(project)
        if last.get("live") or last.get("url"):
            return last
        if not last.get("running"):
            return last
        time.sleep(0.5)
    return last


def stop(project: str) -> Dict[str, Any]:
    project = os.path.realpath(os.path.abspath(project))
    state = _discovery().get_dev_state(project) or {}
    pid = int(state.get("pid") or 0)
    if pid:
        _kill_tree(pid)
    _discovery().set_dev_state(project, None)
    return status(project)


def log(project: str, max_bytes: int = 24000) -> Dict[str, Any]:
    project = os.path.realpath(os.path.abspath(project))
    path = _log_path(project)
    text = ""
    try:
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - int(max_bytes)))
                text = handle.read().decode("utf-8", "replace")
    except OSError:
        pass
    return {"path": path, "text": text}
