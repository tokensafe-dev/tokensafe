"""Live registry of running TokenSafe MCP servers.

Each server writes ``<data>/mcp/<pid>.json`` at startup and touches it on
dispatch, so ``tokensafe doctor`` can prove that the process a host is talking
to is the engine that is installed, and ``tokensafe repair --restart-mcp`` can
stop the exact stale processes instead of guessing.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

_TOUCH_INTERVAL_SECONDS = 60.0
_last_touch = 0.0


def _dir() -> str:
    from tokensafe.paths import resolve_data_dir

    return os.path.join(resolve_data_dir(), "mcp")


def _record_path(pid: Optional[int] = None) -> str:
    return os.path.join(_dir(), f"{pid or os.getpid()}.json")


def serving_version() -> str:
    """Version recorded by THIS process at startup, else "".

    `version_checker.CURRENT_VERSION` is whatever the importing module sees on
    disk, which is not necessarily the engine the running server loaded: a host
    that started before an update keeps answering with the old one (2026-12-11
    audit: the footer said 5.14.0 while the runtime file was 5.14.1).
    """
    try:
        with open(_record_path(), "r", encoding="utf-8") as handle:
            record = json.load(handle)
        return str(record.get("version") or "")
    except (OSError, ValueError):
        return ""


def _process_created_at(pid: int) -> Optional[float]:
    """Best-effort OS process start time as Unix epoch seconds (detects PID reuse)."""
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class _FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return None
            try:
                ct, et, kt, ut = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
                if not kernel32.GetProcessTimes(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                    return None
                ticks = (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
                return (ticks - 116444736000000000) / 10_000_000.0
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    try:
        result = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "etimes="],
            capture_output=True, text=True, timeout=2,
        )
        if result.returncode == 0:
            raw = result.stdout.strip()
            if raw.isdigit():
                return time.time() - float(int(raw))
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp_status', _ts_exc)
    return None


def _process_cmdline(pid: int) -> str:
    """Best-effort command line for one PID (used to guard against PID reuse)."""
    if pid <= 0:
        return ""
    if os.name == "nt":
        try:
            script = f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=5,
            )
            return result.stdout.strip() if result.returncode == 0 else ""
        except Exception:
            return ""
    try:
        result = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "command="],
            capture_output=True, text=True, timeout=2,
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except Exception:
        return ""


def _matches_record(record: Dict[str, Any]) -> bool:
    """True only when `pid` is still the same TokenSafe MCP process recorded."""
    try:
        pid = int(record.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    if not is_alive(pid):
        return False
    recorded_ct = record.get("process_created_at")
    if recorded_ct is not None:
        actual_ct = _process_created_at(pid)
        if actual_ct is not None:
            try:
                if abs(actual_ct - float(recorded_ct)) > 5.0:
                    return False
            except (TypeError, ValueError):
                pass
    else:
        # Legacy record without process_created_at: guard against PID reuse
        # by ensuring started_at is not earlier than the live process start time.
        started_at = record.get("started_at")
        if started_at is not None:
            actual_ct = _process_created_at(pid)
            if actual_ct is not None:
                try:
                    if actual_ct > float(started_at) + 5.0:
                        return False
                except (TypeError, ValueError):
                    pass
    cmd = _process_cmdline(pid)
    if cmd and not _is_mcp_command(cmd):
        return False
    return True


def register(version: str, package_root: str) -> None:
    """Records this process as a live MCP server (best effort, never raises)."""
    try:
        os.makedirs(_dir(), exist_ok=True)
        now = time.time()
        record = {
            "pid": os.getpid(),
            "version": str(version or ""),
            "package_root": os.path.abspath(package_root or ""),
            "started_at": now,
            "process_created_at": _process_created_at(os.getpid()),
            "last_seen": now,
            "argv": list(sys.argv[:6]),
            "platform": sys.platform,
        }
        path = _record_path()
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        os.replace(tmp, path)
    except OSError:
        pass


def touch(force: bool = False) -> None:
    """Heartbeat: mtime is enough and costs one utime call per interval."""
    global _last_touch
    now = time.time()
    if not force and now - _last_touch < _TOUCH_INTERVAL_SECONDS:
        return
    _last_touch = now
    try:
        os.utime(_record_path(), None)
    except OSError:
        pass


def unregister() -> None:
    try:
        os.unlink(_record_path())
    except OSError:
        pass


def is_alive(pid: int) -> bool:
    """Cross-platform liveness check that never signals the process."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            process_query_limited_information = 0x1000
            still_active = 259
            handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == still_active
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def list_servers(include_dead: bool = False) -> List[Dict[str, Any]]:
    """Records of running servers; dead records are pruned."""
    records: List[Dict[str, Any]] = []
    try:
        names = os.listdir(_dir())
    except OSError:
        return records
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(_dir(), name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                record = json.load(handle)
            if not isinstance(record, dict):
                continue
            pid = int(record.get("pid") or 0)
        except (OSError, ValueError):
            continue
        alive = _matches_record(record)
        try:
            record["last_seen"] = max(float(record.get("last_seen") or 0), os.path.getmtime(path))
        except OSError:
            pass
        record["alive"] = alive
        if alive or include_dead:
            records.append(record)
        else:
            try:
                os.unlink(path)
            except OSError:
                pass
    records.sort(key=lambda item: float(item.get("last_seen") or 0), reverse=True)
    return records


def _is_mcp_command(command: str) -> bool:
    """True for a Python command line that runs TokenSafe's MCP server."""
    lowered = (command or "").replace("\\", "/").lower()
    if "mcp_server.py" not in lowered and "tokensafe" not in lowered:
        return False
    if "mcp_server.py" in lowered:
        return "tokensafe" in lowered or "agy-token-optimizer" in lowered or "/src/" in lowered
    return "tokensafe" in lowered and (" mcp" in lowered or "/mcp" in lowered)


def _scan_processes() -> List[Tuple[int, str]]:
    """(pid, command line) for Python/TokenSafe processes, best effort."""
    found: List[Tuple[int, str]] = []
    if os.name == "nt":
        script = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -match 'tokensafe' -and $_.CommandLine -match 'mcp' } | "
            "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
        )
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode == 0 and result.stdout.strip():
                payload = json.loads(result.stdout)
                rows = payload if isinstance(payload, list) else [payload]
                for row in rows:
                    if isinstance(row, dict):
                        found.append((int(row.get("ProcessId") or 0), str(row.get("CommandLine") or "")))
        except Exception:
            return found
        return found
    try:
        result = subprocess.run(
            ["ps", "-ax", "-o", "pid=,command="],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) == 2:
                    try:
                        found.append((int(parts[0]), parts[1]))
                    except ValueError:
                        continue
    except Exception:
        return found
    return found


def stale_servers(current_version: str, expected_root: str,
                  include_unregistered: bool = True) -> List[Dict[str, Any]]:
    """Running servers whose engine version or package path is not the installed one."""
    try:
        expected = os.path.normcase(os.path.realpath(expected_root)) if expected_root else ""
    except Exception:
        expected = os.path.normcase(os.path.abspath(expected_root or ""))
    stale: List[Dict[str, Any]] = []
    seen = set()
    for record in list_servers():
        pid = int(record.get("pid") or 0)
        version = str(record.get("version") or "")
        raw_root = str(record.get("package_root") or "")
        try:
            root = os.path.normcase(os.path.realpath(raw_root)) if raw_root else ""
        except Exception:
            root = os.path.normcase(os.path.abspath(raw_root))
        if pid > 0:
            seen.add(pid)
        if version and version == str(current_version) and (not expected or root == expected):
            continue
        record["reason"] = "version" if version and version != str(current_version) else "path"
        stale.append(record)
    # Servers started before this release have no record: discover them by
    # command line only when they are clearly TokenSafe MCP processes.
    if not include_unregistered:
        return stale
    for pid, command in _scan_processes():
        if pid in seen or pid <= 1 or pid in (os.getpid(), os.getppid()):
            continue
        if _is_mcp_command(command):
            stale.append({"pid": pid, "version": "", "package_root": "", "command": command, "reason": "unregistered"})
    return stale


def stop_all(include_unregistered: bool = True) -> int:
    """Stops every running TokenSafe MCP server (uninstall path)."""
    stopped = 0
    seen = set()
    for record in list_servers():
        pid = int(record.get("pid") or 0)
        if pid in (os.getpid(), os.getppid()):
            continue
        if terminate(pid, expected_record=record):
            stopped += 1
        seen.add(pid)
    if include_unregistered:
        for pid, command in _scan_processes():
            if pid in seen or pid <= 1 or pid in (os.getpid(), os.getppid()):
                continue
            if _is_mcp_command(command) and terminate(pid):
                stopped += 1
    return stopped


def terminate(pid: int, expected_record: Optional[Dict[str, Any]] = None) -> bool:
    """Terminates one TokenSafe MCP process (opt-in repair path only).

    Verifies the target PID is still the expected TokenSafe MCP process so
    OS PID reuse can never kill an unrelated app (e.g. a browser).
    """
    if pid <= 0 or pid in (os.getpid(), os.getppid()):
        return False
    if expected_record is not None:
        if not _matches_record(expected_record):
            return False
    else:
        cmd = _process_cmdline(pid)
        if cmd and not _is_mcp_command(cmd):
            return False
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, text=True, timeout=10,
            )
            return result.returncode == 0
        except Exception:
            return False
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    deadline = time.time() + 2.0
    while time.time() < deadline:
        if not is_alive(pid):
            return True
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True
