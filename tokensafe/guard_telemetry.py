"""Scan/block counters for the PreToolUse shell guard.

A guard that blocks 2 of 18,525 `run_command` calls is indistinguishable from a
guard that never ran unless both numbers are recorded: without a scan count the
block count alone cannot tell "nothing to block" from "never invoked".
Every live shell scan bumps a counter in ``data/guard_scans.json``; `tokensafe
doctor` prints the ratio.

Fail-open on every path: telemetry must never block a tool call.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import time
from typing import Any, Dict, Optional

DEFAULT_AGENT = "unknown"
MAX_AGENTS = 50
MAX_CHECKS = 40


def _state_path() -> str:
    from tokensafe.paths import resolve_data_dir

    data_dir = resolve_data_dir()
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, "guard_scans.json")


def _empty_agent() -> Dict[str, Any]:
    return {"scanned": 0, "blocked": 0, "warned": 0, "by_check": {}}


def _read(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {"agents": {}}
    except Exception:
        return {"agents": {}}


def record_scan(agent: str, decision: str = "allow", check: str = "") -> None:
    """Bump the per-agent scan counters for one shell command inspection.

    `decision` is the guard's verdict: allow | deny | ask (a warning). `check`
    is the guard flag name that fired, recorded only for a non-allow verdict.
    """
    try:
        try:
            import fcntl  # type: ignore
        except ImportError:
            fcntl = None  # Windows: fall back to msvcrt locking

        from tokensafe.atomic_io import write_text_atomic

        key = str(agent or "").strip().lower() or DEFAULT_AGENT
        verdict = str(decision or "allow").strip().lower()
        path = _state_path()
        with open(path + ".lock", "a+", encoding="utf-8") as lock_fh:
            _locked_win = False
            try:
                try:
                    if fcntl is not None:
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                    elif os.name == "nt":
                        import msvcrt
                        lock_fh.seek(0)
                        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_LOCK, 1)
                        _locked_win = True
                except Exception as _ts_exc:
                    _ts_record_swallowed('guard_telemetry', _ts_exc)
                state = _read(path)
                agents = state.get("agents")
                if not isinstance(agents, dict):
                    agents = {}
                entry = agents.get(key)
                if not isinstance(entry, dict):
                    entry = _empty_agent()
                entry["scanned"] = int(entry.get("scanned") or 0) + 1
                if verdict == "deny":
                    entry["blocked"] = int(entry.get("blocked") or 0) + 1
                elif verdict in ("ask", "warn", "warning"):
                    entry["warned"] = int(entry.get("warned") or 0) + 1
                if verdict != "allow" and check:
                    by_check = entry.get("by_check")
                    if not isinstance(by_check, dict):
                        by_check = {}
                    by_check[check] = int(by_check.get(check) or 0) + 1
                    if len(by_check) > MAX_CHECKS:
                        by_check = dict(list(by_check.items())[-MAX_CHECKS:])
                    entry["by_check"] = by_check
                agents[key] = entry
                if len(agents) > MAX_AGENTS:
                    agents = dict(list(agents.items())[-MAX_AGENTS:])
                state["agents"] = agents
                state["updated"] = time.time()
                write_text_atomic(path, json.dumps(state), fsync=False)
            finally:
                if _locked_win:
                    try:
                        import msvcrt
                        lock_fh.seek(0)
                        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except Exception:
                        pass
    except Exception as _ts_exc:
        _ts_record_swallowed('guard_telemetry', _ts_exc)


def snapshot() -> Dict[str, Any]:
    """Current counters by agent, plus the last update timestamp."""
    try:
        data = _read(_state_path())
    except Exception:
        data = {"agents": {}}
    agents = data.get("agents")
    if not isinstance(agents, dict):
        agents = {}
    return {"agents": agents, "updated": data.get("updated")}


def format_line(data: Optional[Dict[str, Any]] = None) -> str:
    """One doctor line: scanned / blocked / warned per agent, with the block rate."""
    snap = snapshot() if data is None else data
    agents = snap.get("agents") or {}
    if not agents:
        return "Guard scans: no shell command scanned yet (guard_scan counters are empty)."
    parts = []
    for name in sorted(agents):
        entry = agents.get(name) or {}
        scanned = int(entry.get("scanned") or 0)
        blocked = int(entry.get("blocked") or 0)
        warned = int(entry.get("warned") or 0)
        rate = (100.0 * blocked / scanned) if scanned else 0.0
        checks = entry.get("by_check") or {}
        top = ""
        if isinstance(checks, dict) and checks:
            top_check = max(checks, key=lambda k: int(checks.get(k) or 0))
            top = f" [{top_check} {int(checks.get(top_check) or 0)}]"
        parts.append(
            f"{name}: {scanned:,} scanned · {blocked:,} blocked ({rate:.2f}%) · {warned:,} warned{top}"
        )
    return "Guard scans: " + " | ".join(parts)
