"""Detached dev-server supervision shared by the panel and `tokensafe dev`.

The panel historically owned this logic in ``tokensafe.panel.jobs``; agents
calling `tokensafe dev` from a Bash tool need the same supervisor without
importing the panel. State stays in the panel's discovery store so both
surfaces see one running server.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional

_URL = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\]):(\d+)")
_SPAWN_LOCK = threading.Lock()
DEFAULT_AUTO_IDLE_SEC = 25 * 60
_BOOT_COOLDOWN_SEC = 30.0
_FAILED_BOOTS: Dict[str, float] = {}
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


def _proc_start(pid: int) -> str:
    """When the OS says ``pid`` started; "" when unknown (gone, no ``ps``, Windows)."""
    if pid <= 0 or os.name != "posix":
        return ""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=2, check=False, env=dict(os.environ, LC_ALL="C"))
        return " ".join(out.stdout.split())
    except Exception:
        return ""


def _server_alive(state: Dict[str, Any]) -> bool:
    """True while the recorded dev server itself runs.

    The OS hands a dead server's pid to another process sooner or later; without
    the start time ``stop`` and the idle reaper would kill that process's group.
    """
    pid = int(state.get("pid") or 0)
    if not _pid_alive(pid):
        return False
    recorded = str(state.get("procStart") or "")
    return not recorded or _proc_start(pid) in ("", recorded)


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
    except Exception as exc:
        try:
            from tokensafe.error_telemetry import record_swallowed
            record_swallowed("dev_supervisor.live_ports", exc)
        except Exception as _ts_exc:
            _ts_record_swallowed('dev_supervisor', _ts_exc)
        return []

def status(project: str) -> Dict[str, Any]:
    project = os.path.realpath(os.path.abspath(project))
    state = _discovery().get_dev_state(project) or {}
    pid = int(state.get("pid") or 0)
    alive = _server_alive(state)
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
        "origin": state.get("origin") or "manual",
        "lastUsedAt": state.get("lastUsedAt"),
    }


def start(project: str, extra_args: Optional[List[str]] = None,
          interpreter: Optional[str] = None, origin: str = "manual",
          argv_override: Optional[List[str]] = None) -> Dict[str, Any]:
    project = os.path.realpath(os.path.abspath(project))
    current = status(project)
    if current.get("running"):
        touch(project)
        return current
    path = _log_path(project)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "wb").close()
    except OSError:
        pass
    if argv_override:
        argv = [str(a) for a in argv_override]
    else:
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
        "procStart": _proc_start(proc.pid),
        "log": path,
        "project": project,
        "origin": str(origin or "manual"),
        "lastUsedAt": time.time(),
        "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    return status(project)


def wait_live(project: str, timeout: float = 20.0) -> Dict[str, Any]:
    """Poll until the bridge handshake is visible (or the timeout expires)."""
    deadline = time.time() + max(0.5, float(timeout))
    last: Dict[str, Any] = status(project)
    while time.time() < deadline:
        last = status(project)
        if last.get("live"):
            return last
        if not last.get("running"):
            return last
        time.sleep(0.5)
    return last


def stop(project: str) -> Dict[str, Any]:
    project = os.path.realpath(os.path.abspath(project))
    state = _discovery().get_dev_state(project) or {}
    pid = int(state.get("pid") or 0)
    if pid and _server_alive(state):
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


def _recipes_path(project: str) -> str:
    from tokensafe.oumv_home import tokensafe_home, ws_id
    return os.path.join(tokensafe_home(), "runtimes", "recipes", f"{ws_id(project)}.json")


def _idle_ttl_sec() -> float:
    try:
        raw = os.environ.get("TOKENSAFE_OUMV_AUTO_IDLE_SEC", "").strip()
        return max(60.0, float(raw)) if raw else float(DEFAULT_AUTO_IDLE_SEC)
    except (TypeError, ValueError):
        return float(DEFAULT_AUTO_IDLE_SEC)


def _is_port_busy(port: int, host: str = "127.0.0.1") -> bool:
    if not port or port <= 0 or port > 65535:
        return False
    try:
        with socket.create_connection((host, int(port)), timeout=0.25):
            return True
    except OSError:
        return False


def save_recipe(
    project: str,
    kind: str,
    command: str,
    port: Optional[int] = None,
    extra_args: Optional[List[str]] = None,
) -> None:
    """Persist a verified dev/backend launch command outside the repo."""
    if not project or not command or not os.path.isdir(project):
        return
    project = os.path.realpath(os.path.abspath(project))
    rpath = _recipes_path(project)
    try:
        os.makedirs(os.path.dirname(rpath), exist_ok=True)
        existing: Dict[str, Any] = {}
        if os.path.isfile(rpath):
            try:
                with open(rpath, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}
        entry: Dict[str, Any] = {
            "command": str(command).strip(),
            "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if port:
            entry["port"] = int(port)
        if extra_args:
            entry["extraArgs"] = [str(a) for a in extra_args]
        existing[str(kind)] = entry
        tmp = f"{rpath}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(existing, fh, indent=2)
        os.replace(tmp, rpath)
    except OSError:
        pass


def load_recipe(project: str, kind: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not project or not os.path.isdir(project):
        return None
    rpath = _recipes_path(os.path.realpath(os.path.abspath(project)))
    if not os.path.isfile(rpath):
        return None
    try:
        with open(rpath, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return None
        if kind:
            entry = data.get(kind)
            return entry if isinstance(entry, dict) else None
        return data
    except Exception:
        return None


def touch(project: str) -> None:
    """Refresh last-used timestamp so idle reaper keeps active auto servers alive."""
    try:
        project = os.path.realpath(os.path.abspath(project))
        state = _discovery().get_dev_state(project) or {}
        if state.get("pid"):
            state = dict(state, lastUsedAt=time.time())
            _discovery().set_dev_state(project, state)
    except Exception as exc:
        try:
            from tokensafe.error_telemetry import record_swallowed
            record_swallowed("dev_supervisor.touch", exc)
        except Exception as _ts_exc:
            _ts_record_swallowed('dev_supervisor', _ts_exc)

def reap_idle(project: str) -> bool:
    """Stop an auto-started dev server that exceeded the idle TTL. Manual servers stay."""
    project = os.path.realpath(os.path.abspath(project))
    state = _discovery().get_dev_state(project) or {}
    if state.get("origin") != "auto":
        return False
    last_used = float(state.get("lastUsedAt") or 0.0)
    if last_used and (time.time() - last_used) > _idle_ttl_sec():
        stop(project)
        return True
    return False


def _vite_auto_launchable(project: str, pkg: Optional[Dict[str, Any]] = None) -> bool:
    if pkg and pkg.get("role") == "frontend" and pkg.get("vite") and pkg.get("oumvSupported"):
        pkg_rel = str(pkg.get("path") or ".").strip()
        pkg_dir = project if pkg_rel in ("", ".") else os.path.join(project, pkg_rel)
        if os.path.isdir(os.path.join(pkg_dir, "node_modules")) or os.path.isdir(os.path.join(project, "node_modules")):
            return True
    try:
        from tokensafe.retrofit import detect_project_stack_cached
        stack = detect_project_stack_cached(project)
        fe = stack.get("frontend") or {}
        if not (fe.get("vite") and fe.get("oumv_supported")):
            return False
        fe_rel = str(fe.get("root") or ".").strip()
        fe_dir = project if fe_rel in ("", ".") else os.path.join(project, fe_rel)
        return os.path.isdir(os.path.join(fe_dir, "node_modules")) or os.path.isdir(os.path.join(project, "node_modules"))
    except Exception:
        return False


def _recipe_port(entry: Optional[Dict[str, Any]], default_port: int = 0) -> int:
    if isinstance(entry, dict) and entry.get("port"):
        try:
            return int(entry["port"])
        except (TypeError, ValueError):
            pass
    cmd = str((entry or {}).get("command") or "")
    m = re.search(r"--port[= ](\d{2,5})", cmd)
    if m:
        return int(m.group(1))
    return int(default_port or 0)


def ensure_live_runtime(
    project: str,
    mode: Optional[str] = None,
    wait_sec: float = 0.0,
    pkg: Optional[Dict[str, Any]] = None,
    target_role: Optional[str] = None,
) -> Dict[str, Any]:
    """Return live OUMV runtime state, auto-starting only safe zero-footprint bridges.

    Safe auto-start rules:
    * Respects ``auto_live_mode`` (``auto`` | ``attach`` | ``off``).
    * Never spawns when a target port is already held by another process.
    * Only spawns zero-footprint Vite frontends or previously recorded backend recipes.
    * Marks spawned servers with ``origin='auto'`` so idle TTL never kills user servers.
    """
    if not project or not os.path.isdir(project):
        return {"state": "offline", "reason": "no_project"}
    project = os.path.realpath(os.path.abspath(project))
    from tokensafe.oumv_router import auto_live_mode
    eff_mode = (mode or auto_live_mode(project)).strip().lower()

    ports = _live_ports(project)
    if ports:
        _FAILED_BOOTS.pop(project, None)
        touch(project)
        return {"state": "live", "ports": ports, "origin": "existing"}

    if eff_mode != "auto":
        return {"state": "offline", "reason": f"auto_live={eff_mode}"}

    last_fail = _FAILED_BOOTS.get(project, 0.0)
    if last_fail and (time.time() - last_fail) < _BOOT_COOLDOWN_SEC:
        return {"state": "offline", "reason": "boot_cooldown"}

    with _SPAWN_LOCK:
        ports = _live_ports(project)
        if ports:
            touch(project)
            return {"state": "live", "ports": ports, "origin": "existing"}

        reap_idle(project)
        current = status(project)
        if current.get("running"):
            touch(project)
            if wait_sec > 0:
                waited = wait_live(project, timeout=wait_sec)
                if waited.get("live"):
                    return {"state": "live", "ports": waited.get("live_ports", []), "origin": current.get("origin") or "auto"}
            return {"state": "starting", "pid": current.get("pid"), "origin": current.get("origin") or "auto"}

        role = target_role or (pkg.get("role") if isinstance(pkg, dict) else None)
        recipes = load_recipe(project) or {}

        if role != "backend" and _vite_auto_launchable(project, pkg=pkg):
            fe_recipe = recipes.get("frontend") if isinstance(recipes.get("frontend"), dict) else None
            port = _recipe_port(fe_recipe, default_port=5173)
            if _is_port_busy(port):
                return {"state": "offline", "reason": "port_busy", "port": port}
            extra_args = list(fe_recipe.get("extraArgs") or []) if fe_recipe else []
            started = start(project, extra_args=extra_args or None, origin="auto")
            if wait_sec > 0 and started.get("running"):
                waited = wait_live(project, timeout=wait_sec)
                if waited.get("live"):
                    _FAILED_BOOTS.pop(project, None)
                    return {"state": "live", "ports": waited.get("live_ports", []), "origin": "auto"}
                _FAILED_BOOTS[project] = time.time()
            elif not started.get("running"):
                _FAILED_BOOTS[project] = time.time()
            return {
                "state": "starting" if started.get("running") else "offline",
                "pid": started.get("pid", 0),
                "origin": "auto",
                "reason": "started_vite",
            }

        be_recipe = recipes.get("backend") if isinstance(recipes.get("backend"), dict) else None
        if be_recipe and be_recipe.get("command"):
            port = _recipe_port(be_recipe, default_port=0)
            if port and _is_port_busy(port):
                return {"state": "offline", "reason": "port_busy", "port": port}
            try:
                argv = shlex.split(str(be_recipe["command"]))
            except ValueError:
                return {"state": "offline", "reason": "invalid_recipe"}
            if not argv:
                return {"state": "offline", "reason": "invalid_recipe"}
            started = start(project, origin="auto", argv_override=argv)
            if wait_sec > 0 and started.get("running"):
                waited = wait_live(project, timeout=wait_sec)
                if waited.get("live"):
                    return {"state": "live", "ports": waited.get("live_ports", []), "origin": "auto"}
            return {
                "state": "starting" if started.get("running") else "offline",
                "pid": started.get("pid", 0),
                "origin": "auto",
                "reason": "started_backend_recipe",
            }

        return {"state": "offline", "reason": "no_recipe"}
