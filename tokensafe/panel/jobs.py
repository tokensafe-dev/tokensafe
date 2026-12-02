"""Allowlisted command runs and long-lived dev-server supervision.

The panel never accepts a shell string. Every runnable action is a fixed entry
in ``COMMANDS`` below, spawned as ``<python> -m tokensafe.cli <argv...>``. The
only substituted values are a known project root and a locale tag that is
validated against ``^[A-Za-z][A-Za-z0-9_-]{0,15}$``.
"""

from __future__ import annotations

import glob
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional

from tokensafe.oumv_home import tokensafe_home, ws_id

from . import discovery

MAX_OUTPUT = 512 * 1024
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_URL = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\]):(\d+)")
_LOCALE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,15}$")


def _package_root() -> str:
    """Directory that contains the ``tokensafe`` package (repo root or site-packages)."""
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def python_executable() -> str:
    """The interpreter that runs TokenSafe, including the managed runtime.

    A machine may have no system Python at all: the npm launcher provisions
    ``~/.tokensafe/venv`` and ``~/.tokensafe/runtime/<python>-<release>/python``
    and runs the CLI with one of them. ``sys.executable`` is normally that
    interpreter; the fallbacks cover a panel started from a stale shim, a
    deleted venv or an embedded host.
    """
    candidates: List[str] = []
    override = os.environ.get("TOKENSAFE_PYTHON", "").strip()
    if override:
        candidates.append(override)
    if sys.executable:
        candidates.append(sys.executable)

    home = tokensafe_home()
    candidates += [
        os.path.join(home, "venv", "bin", "python3"),
        os.path.join(home, "venv", "bin", "python"),
        os.path.join(home, "venv", "Scripts", "python.exe"),
    ]
    layouts = (
        ("python", "bin", "python3"),
        ("python", "bin", "python"),
        ("python", "python.exe"),
        ("bin", "python3"),
        ("python3",),
    )
    for runtime_dir in sorted(glob.glob(os.path.join(home, "runtime", "*")), reverse=True):
        for parts in layouts:
            candidates.append(os.path.join(runtime_dir, *parts))

    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError("no Python interpreter found for TokenSafe (managed runtime missing)")


def _job_env() -> Dict[str, str]:
    env = dict(os.environ)
    env.update({"PYTHONUNBUFFERED": "1", "TOKENSAFE_PANEL_JOB": "1", "FORCE_COLOR": "0", "COLUMNS": "120"})
    root = _package_root()
    existing = env.get("PYTHONPATH", "")
    parts = [root] + [part for part in existing.split(os.pathsep) if part]
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


COMMANDS: Dict[str, Dict[str, Any]] = {
    "status": {
        "label": "Status",
        "group": "engine",
        "description": "One-screen health check: hooks, savings, tier, sync",
        "argv": ["status"],
    },
    "savings": {
        "label": "Savings (JSON)",
        "group": "engine",
        "description": "Canonical measured/estimated totals",
        "argv": ["savings", "--json"],
    },
    "budget": {
        "label": "Context budget",
        "group": "engine",
        "description": "Window budget and Context Quality Score",
        "argv": ["budget"],
    },
    "doctor": {
        "label": "Doctor",
        "group": "engine",
        "description": "Audit MCP/skill overhead and rule configs",
        "argv": ["doctor"],
        "slow": True,
    },
    "adapters": {
        "label": "Adapter catalog",
        "group": "engine",
        "description": "Frontend/backend OUMV runtime adapters",
        "argv": ["adapters"],
    },
    "check-update": {
        "label": "Check update",
        "group": "engine",
        "description": "Ask the release channel for a newer version",
        "argv": ["check-update"],
    },
    "prune": {
        "label": "Prune metrics",
        "group": "engine",
        "description": "Roll old events out of the metrics database",
        "argv": ["prune"],
        "destructive": True,
    },
    "vacuum": {
        "label": "Vacuum database",
        "group": "engine",
        "description": "Reclaim SQLite disk space",
        "argv": ["vacuum"],
    },
    "tests": {
        "label": "Run test suite",
        "group": "engine",
        "description": "Engine unit tests (compact report)",
        "argv": ["tests"],
        "slow": True,
    },
    "oumv-doctor": {
        "label": "OUMV doctor",
        "group": "project",
        "description": "Readiness, runtimes, permissions, adapter evidence",
        "argv": ["oumv", "doctor", "--workspace_dir", "{project}"],
    },
    "oumv-status": {
        "label": "OUMV runtime status",
        "group": "project",
        "description": "Live frontend/backend runtime handshake",
        "argv": ["oumv", "status", "--workspace_dir", "{project}"],
    },
    "review-gate": {
        "label": "Review Gatekeeper",
        "group": "project",
        "description": "Risk Router + 1-screen Reviewer Brief",
        "argv": ["review", "--project", "{project}"],
    },
    "review-status": {
        "label": "Review ROI status",
        "group": "project",
        "description": "Dry-run / Enforce stats and hours saved",
        "argv": ["review", "status", "--project", "{project}"],
    },
    "inject-status": {
        "label": "Inject plan",
        "group": "project",
        "description": "What auto-wiring would touch, without writing",
        "argv": ["inject", "--status"],
    },
    "inject-dry-run": {
        "label": "Inject dry-run",
        "group": "project",
        "description": "Preview the adapter apply",
        "argv": ["inject", "--dry-run"],
    },
    "integrate-dry-run": {
        "label": "Integrate dry-run",
        "group": "project",
        "description": "Preview a retrofit of the project config",
        "argv": ["integrate", "--dry-run"],
    },
    "dict-lint": {
        "label": "i18n lint",
        "group": "project",
        "description": "Suspect string-catalog keys only",
        "argv": ["dict", "lint", "--locale", "{locale}", "--base", "en", "--root", "{project}"],
        "params": {"locale": {"required": True, "default": "en"}},
    },
}


def catalog() -> List[Dict[str, Any]]:
    out = []
    for command_id, entry in COMMANDS.items():
        item = {
            "id": command_id,
            "label": entry["label"],
            "group": entry["group"],
            "description": entry.get("description", ""),
            "slow": bool(entry.get("slow")),
            "destructive": bool(entry.get("destructive")),
            "params": entry.get("params") or {},
        }
        out.append(item)
    return out


class _Job:
    __slots__ = ("id", "command_id", "label", "argv", "cwd", "proc", "text", "status",
                 "exit_code", "started_at", "ended_at", "lock")

    def __init__(self, command_id: str, label: str, argv: List[str], cwd: str) -> None:
        self.id = secrets.token_hex(6)
        self.command_id = command_id
        self.label = label
        self.argv = argv
        self.cwd = cwd
        self.proc: Optional[subprocess.Popen] = None
        self.text = ""
        self.status = "queued"
        self.exit_code: Optional[int] = None
        self.started_at = time.time()
        self.ended_at: Optional[float] = None
        self.lock = threading.Lock()


_JOBS: Dict[str, _Job] = {}
_JOBS_LOCK = threading.Lock()
_MAX_JOBS = 24


def _append(job: _Job, chunk: str) -> None:
    if not chunk:
        return
    clean = _ANSI.sub("", chunk)
    with job.lock:
        room = MAX_OUTPUT - len(job.text)
        if room <= 0:
            return
        if len(clean) > room:
            clean = clean[:room] + "\n… output truncated (512 KB cap)\n"
        job.text += clean


def _reader(job: _Job, proc: subprocess.Popen) -> None:
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            _append(job, line)
    except (OSError, ValueError):
        pass
    code = proc.wait()
    with job.lock:
        job.exit_code = int(code)
        job.status = "done" if code == 0 else ("cancelled" if job.status == "cancelling" else "failed")
        job.ended_at = time.time()


def _prune_jobs() -> None:
    finished = [job for job in _JOBS.values() if job.status in ("done", "failed", "cancelled")]
    finished.sort(key=lambda job: job.ended_at or job.started_at)
    while len(_JOBS) >= _MAX_JOBS and finished:
        victim = finished.pop(0)
        _JOBS.pop(victim.id, None)


def _resolve_project(project: Optional[str]) -> Optional[str]:
    if not project:
        return None
    ref = discovery.find_by_path(project) or discovery.find_by_id(str(project))
    if not ref:
        raise ValueError("unknown project")
    return ref["path"]


def start(command_id: str, project: Optional[str] = None, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    entry = COMMANDS.get(str(command_id or ""))
    if not entry:
        raise ValueError(f"unknown command: {command_id}")
    values: Dict[str, str] = {}
    if entry["group"] == "project":
        root = _resolve_project(project)
        if not root:
            raise ValueError("this command needs a project")
        values["project"] = root
        cwd = root
    else:
        cwd = os.getcwd()

    for name, spec in (entry.get("params") or {}).items():
        raw = str((params or {}).get(name) or spec.get("default") or "").strip()
        if spec.get("required") and not raw:
            raise ValueError(f"missing parameter: {name}")
        if name == "locale" and not _LOCALE.match(raw):
            raise ValueError("invalid locale tag")
        values[name] = raw

    argv = [value.format(**values) for value in entry["argv"]]
    env = _job_env()
    job = _Job(command_id, entry["label"], argv, cwd)
    with _JOBS_LOCK:
        _prune_jobs()
        _JOBS[job.id] = job
    try:
        job.proc = subprocess.Popen(
            [python_executable(), "-m", "tokensafe.cli", *argv],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env=env,
            start_new_session=(os.name == "posix"),
        )
    except OSError as exc:
        job.status = "failed"
        job.exit_code = -1
        job.ended_at = time.time()
        _append(job, f"failed to start: {exc}\n")
        return view(job.id) or {}
    job.status = "running"
    threading.Thread(target=_reader, args=(job, job.proc), name=f"panel-job-{job.id}", daemon=True).start()
    return view(job.id) or {}


def view(job_id: str, since: int = 0) -> Optional[Dict[str, Any]]:
    job = _JOBS.get(str(job_id or ""))
    if not job:
        return None
    with job.lock:
        text = job.text
        snapshot = {
            "id": job.id,
            "command": job.command_id,
            "label": job.label,
            "status": job.status,
            "exit_code": job.exit_code,
            "cwd": job.cwd,
            "output": text[max(0, int(since)):],
            "offset": len(text),
            "started_at": job.started_at,
            "ended_at": job.ended_at,
        }
    return snapshot


def cancel(job_id: str) -> bool:
    job = _JOBS.get(str(job_id or ""))
    if not job or not job.proc or job.status not in ("running", "queued"):
        return False
    job.status = "cancelling"
    try:
        job.proc.terminate()
    except OSError:
        return False
    return True


# --------------------------------------------------------------------------- dev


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


def _dev_log_path(project: str) -> str:
    return os.path.join(discovery.panel_dir(), f"dev-{ws_id(project)}.log")


def dev_start(project: str, port: Optional[int] = None) -> Dict[str, Any]:
    project = os.path.realpath(os.path.abspath(project))
    existing = discovery.get_dev_state(project)
    if existing and _pid_alive(int(existing.get("pid") or 0)):
        return dev_status(project)

    log_path = _dev_log_path(project)
    try:
        with open(log_path, "wb"):
            pass
    except OSError:
        pass
    argv = [python_executable(), "-m", "tokensafe.cli", "dev"]
    if port:
        argv += ["--port", str(int(port))]
    env = _job_env()
    kwargs: Dict[str, Any] = {}
    if os.name == "posix":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    with open(log_path, "ab") as log:
        proc = subprocess.Popen(argv, cwd=project, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, env=env, **kwargs)
    discovery.set_dev_state(project, {
        "pid": int(proc.pid),
        "log": log_path,
        "project": project,
        "port": int(port) if port else None,
        "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    return dev_status(project)


def dev_status(project: str) -> Dict[str, Any]:
    project = os.path.realpath(os.path.abspath(project))
    state = discovery.get_dev_state(project) or {}
    pid = int(state.get("pid") or 0)
    alive = _pid_alive(pid)
    url = ""
    log_path = str(state.get("log") or _dev_log_path(project))
    try:
        if os.path.isfile(log_path):
            with open(log_path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 8192))
                tail = handle.read().decode("utf-8", "replace")
            match = _URL.search(tail)
            if match:
                url = match.group(0)
    except OSError:
        pass
    return {
        "running": alive,
        "pid": pid if alive else 0,
        "url": url,
        "log": log_path,
        "startedAt": state.get("startedAt"),
    }


def dev_stop(project: str) -> Dict[str, Any]:
    project = os.path.realpath(os.path.abspath(project))
    state = discovery.get_dev_state(project) or {}
    pid = int(state.get("pid") or 0)
    if pid:
        _kill_tree(pid)
    discovery.set_dev_state(project, None)
    return dev_status(project)


def dev_log(project: str, max_bytes: int = 24000) -> Dict[str, Any]:
    project = os.path.realpath(os.path.abspath(project))
    path = _dev_log_path(project)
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
    return {"log": text, "path": path}
