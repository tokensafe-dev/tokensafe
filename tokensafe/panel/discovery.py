"""Project discovery and panel-owned state.

The panel never asks the user to maintain a project list. Roots come from the
places TokenSafe already writes per-workspace state:

- ``<home>/inject/<ws16>/config.json`` — ``path`` points at the repo copy of
  ``.tokensafe/oumv.json``, so its grandparent is the project root
- ``<home>/runtimes/<ws16>.json`` — ``workspaceRoot`` of a live/stale runtime
- ``<home>/data/session_paths.json`` — ``cwd`` of recent agent sessions
- ``data/.active_workspace`` — the last root a CLI/MCP call touched

Manual additions live in ``<data_dir>/panel.json`` and are the only entries the
user can remove. Everything is keyed by ``oumv_home.ws_id`` (sha256 of the
realpath, first 16 hex chars), the same id the gateway uses.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import glob
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

from tokensafe.atomic_io import write_atomic
from tokensafe.oumv_home import tokensafe_home, ws_id
from tokensafe.paths import get_active_workspace, resolve_data_dir

STATE_NAME = "panel.json"
_SKIP_DIRS = {"node_modules", ".git", "dist", "build", "target", "vendor"}

_state_lock = threading.Lock()
_session_root: Optional[str] = None


def set_session_root(path: Optional[str]) -> None:
    """The directory the panel was launched from (always shown, never persisted)."""
    global _session_root
    _session_root = _clean_path(path) if path else None


def state_path() -> str:
    return os.path.join(resolve_data_dir(), STATE_NAME)


def panel_dir() -> str:
    path = os.path.join(resolve_data_dir(), "panel")
    os.makedirs(path, exist_ok=True)
    return path


def _clean_path(path: str) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(str(path or ""))))


def _read_json(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def read_state() -> Dict[str, Any]:
    data = _read_json(state_path()) or {}
    projects = data.get("projects")
    if not isinstance(projects, list):
        projects = []
    dev = data.get("dev")
    if not isinstance(dev, dict):
        dev = {}
    return {"version": 1, "projects": projects, "dev": dev}


def _write_state(state: Dict[str, Any]) -> None:
    payload = json.dumps(state, indent=2, sort_keys=False)
    write_atomic(state_path(), payload, mode=0o600)


def manual_projects() -> List[str]:
    out: List[str] = []
    for entry in read_state()["projects"]:
        path = entry.get("path") if isinstance(entry, dict) else entry
        if isinstance(path, str) and path.strip():
            out.append(path)
    return out


def add_project(path: str) -> Dict[str, Any]:
    """Persists a user-added root. Returns its card-ready reference."""
    clean = _clean_path(path)
    if not os.path.isdir(clean):
        raise ValueError(f"Not a directory: {path}")
    with _state_lock:
        state = read_state()
        known = {_clean_path(e.get("path") if isinstance(e, dict) else e)
                 for e in state["projects"]}
        if clean not in known:
            state["projects"].append({"path": clean, "addedAt": time.strftime("%Y-%m-%dT%H:%M:%S")})
            _write_state(state)
    return project_ref(clean, source="manual")


def remove_project(path: str) -> bool:
    clean = _clean_path(path)
    with _state_lock:
        state = read_state()
        before = len(state["projects"])
        state["projects"] = [
            entry for entry in state["projects"]
            if _clean_path(entry.get("path") if isinstance(entry, dict) else entry) != clean
        ]
        changed = len(state["projects"]) != before
        if changed:
            _write_state(state)
    return changed


def get_dev_state(project: str) -> Optional[Dict[str, Any]]:
    return read_state()["dev"].get(ws_id(project))


def set_dev_state(project: str, info: Optional[Dict[str, Any]]) -> None:
    with _state_lock:
        state = read_state()
        key = ws_id(project)
        if info is None:
            state["dev"].pop(key, None)
        else:
            state["dev"][key] = info
        _write_state(state)


def _auto_candidates() -> Dict[str, str]:
    """{realpath: source} harvested from TokenSafe's own state files."""
    found: Dict[str, str] = {}

    def remember(path: Any, source: str) -> None:
        if not isinstance(path, str) or not path.strip():
            return
        clean = _clean_path(path)
        if not clean or not os.path.isdir(clean) or clean in found:
            return
        if f"{os.sep}node_modules{os.sep}" in clean:
            # A session whose cwd was the installed package is not a project;
            # showing it in the panel only adds noise.
            return
        try:
            from tokensafe.paths import is_plugin_or_system_dir, is_transient_dir
            if is_transient_dir(clean) or is_plugin_or_system_dir(clean):
                return
        except Exception as _ts_exc:
            _ts_record_swallowed('panel.discovery', _ts_exc)
        found[clean] = source

    home = tokensafe_home()
    for conf in sorted(glob.glob(os.path.join(home, "inject", "*", "config.json"))):
        data = _read_json(conf) or {}
        config_path = data.get("path")
        if isinstance(config_path, str) and config_path:
            remember(os.path.dirname(os.path.dirname(_clean_path(config_path))), "inject")
    for descriptor in sorted(glob.glob(os.path.join(home, "runtimes", "*.json"))):
        data = _read_json(descriptor) or {}
        remember(data.get("workspaceRoot"), "runtime")
    remember(get_active_workspace(), "active")

    session_paths = _read_json(os.path.join(resolve_data_dir(), "session_paths.json")) or {}
    for entry in session_paths.values():
        if isinstance(entry, dict):
            remember(entry.get("cwd"), "session")
        elif isinstance(entry, str):
            remember(os.path.dirname(entry) or entry, "session")
    return found


def project_ref(path: str, source: str = "auto") -> Dict[str, Any]:
    clean = _clean_path(path)
    return {
        "id": ws_id(clean),
        "name": os.path.basename(clean.rstrip(os.sep)) or clean,
        "path": clean,
        "manual": source == "manual",
        "source": source,
        "exists": os.path.isdir(clean),
    }


def known_projects() -> List[Dict[str, Any]]:
    """Ordered, deduplicated project list: session root, manual, then auto."""
    ordered: List[Dict[str, Any]] = []
    seen: set[str] = set()

    def push(path: Optional[str], source: str) -> None:
        if not path:
            return
        clean = _clean_path(path)
        if clean in seen or not os.path.isdir(clean):
            return
        seen.add(clean)
        ordered.append(project_ref(clean, source=source))

    push(_session_root, "cwd")
    for entry in manual_projects():
        push(entry, "manual")
    auto = _auto_candidates()
    for clean in sorted(auto):
        push(clean, auto[clean])
    _attach_manual(ordered)
    return ordered


def _attach_manual(items: List[Dict[str, Any]]) -> None:
    manual = {_clean_path(p) for p in manual_projects()}
    for item in items:
        if item["path"] in manual:
            item["manual"] = True


def find_by_id(project_id: str) -> Optional[Dict[str, Any]]:
    for item in known_projects():
        if item["id"] == project_id:
            return item
    return None


def find_by_path(path: str) -> Optional[Dict[str, Any]]:
    clean = _clean_path(path)
    for item in known_projects():
        if item["path"] == clean:
            return item
    return None
