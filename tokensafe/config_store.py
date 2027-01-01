"""The engine settings file, and a way back from a bad edit.

`data/config.json` holds the keys the panel's PUT /api/config and
`tokensafe config` both edit. One registry lives here so the CLI and the UI
cannot accept different values, and every write is preceded by a snapshot in
`data/config-history/`: a setting that changed the wrong thing (or a script
that wrote a value nobody meant) is one command away from being undone.

Snapshots are full documents, not diffs: the file is a few hundred bytes, and
restoring a document cannot half-apply.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple

CONFIG_KEYS = (
    "mcp_enforcement", "verify_default", "history_fold_min_pct", "telemetry_disabled",
    "session_token_budget", "session_call_budget", "subagent_token_budget",
    "mcp_profile", "quota_plan", "quota_autopilot", "auto_gateway", "local_slm_url",
)
_MCP_MODES = ("off", "advise", "deny")
_VERIFY_VALUES = ("auto", "off")
_MCP_PROFILES = ("default", "compact", "lean", "full")
_QUOTA_PLANS = (
    "auto", "claude-pro", "claude-max-5x", "claude-max-20x",
    "codex-plus", "codex-pro", "zai-coding", "gemini-pro",
    "antigravity", "deepseek", "local-only", "custom",
)

# Enough history to undo a session's worth of mistakes without turning the data
# dir into a log.
HISTORY_LIMIT = 20
HISTORY_DIRNAME = "config-history"

# The env var that wins over each file key. Listed once so `config set` can warn
# about the exact variable that will ignore the write.
ENV_OVERRIDES = {
    "mcp_enforcement": "TOKENSAFE_MCP_ENFORCEMENT",
    "verify_default": "TOKENSAFE_VERIFY_DEFAULT",
    "history_fold_min_pct": "TOKENSAFE_HISTORY_FOLD_MIN_PCT",
    "session_token_budget": "TOKENSAFE_SESSION_TOKEN_BUDGET",
    "session_call_budget": "TOKENSAFE_SESSION_CALL_BUDGET",
    "subagent_token_budget": "TOKENSAFE_SUBAGENT_TOKEN_BUDGET",
    "mcp_profile": "TOKENSAFE_MCP_PROFILE",
    "quota_plan": "TOKENSAFE_QUOTA_PLAN",
    "quota_autopilot": "TOKENSAFE_QUOTA_AUTOPILOT",
    "auto_gateway": "TOKENSAFE_AUTO_GATEWAY",
    "local_slm_url": "TOKENSAFE_LOCAL_SLM_URL",
}


def config_path() -> str:
    """Absolute path of the settings file these keys live in."""
    from tokensafe.paths import resolve_data_dir

    return os.path.join(resolve_data_dir(), "config.json")


def history_dir() -> str:
    from tokensafe.paths import resolve_data_dir

    return os.path.join(resolve_data_dir(), HISTORY_DIRNAME)


def read_config() -> Dict[str, Any]:
    """Current settings document; an unreadable file reads as empty."""
    try:
        with open(config_path(), "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except Exception:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def validate_config_updates(body: Dict[str, Any]) -> Dict[str, Any]:
    """Normalizes a partial config update, or raises ValueError.

    One place for the rules, so the panel's PUT /api/config and
    `tokensafe config set` cannot drift and accept different values.
    An empty string means "clear this key" (None).
    """
    updates: Dict[str, Any] = {}
    if "mcp_enforcement" in body:
        mode = str(body.get("mcp_enforcement") or "").strip().lower()
        if mode and mode not in _MCP_MODES:
            raise ValueError("mcp_enforcement must be off|advise|deny (or empty)")
        updates["mcp_enforcement"] = mode or None
    if "verify_default" in body:
        value = str(body.get("verify_default") or "").strip().lower()
        if value and value not in _VERIFY_VALUES:
            raise ValueError("verify_default must be 'auto'|'off' (or empty)")
        updates["verify_default"] = value or None
    if "history_fold_min_pct" in body:
        raw_value = body.get("history_fold_min_pct")
        text = str(raw_value if raw_value is not None else "").strip()
        if text:
            try:
                pct = float(text)
            except (TypeError, ValueError):
                raise ValueError("history_fold_min_pct must be a number 0-100 (or empty)")
            if not 0.0 <= pct <= 100.0:
                raise ValueError("history_fold_min_pct must be a number 0-100 (or empty)")
            updates["history_fold_min_pct"] = int(pct) if pct == int(pct) else pct
        else:
            updates["history_fold_min_pct"] = None
    if "telemetry_disabled" in body:
        raw_value = body.get("telemetry_disabled")
        text = str(raw_value if raw_value is not None else "").strip().lower()
        if text:
            if text not in ("1", "0", "true", "false", "yes", "no", "on", "off"):
                raise ValueError("telemetry_disabled must be on|off (or empty)")
            updates["telemetry_disabled"] = text in ("1", "true", "yes", "on")
        else:
            updates["telemetry_disabled"] = None
    for budget_key in ("session_token_budget", "session_call_budget", "subagent_token_budget"):
        if budget_key in body:
            raw_budget = body.get(budget_key)
            budget_text = str(raw_budget if raw_budget is not None else "").strip()
            if budget_text:
                import math as _math
                try:
                    _bf = float(budget_text)
                except (TypeError, ValueError):
                    raise ValueError(f"{budget_key} must be a non-negative integer (or empty)")
                if not _math.isfinite(_bf) or not _bf.is_integer() or _bf < 0:
                    raise ValueError(f"{budget_key} must be a non-negative integer (or empty)")
                budget_val = int(_bf)
                updates[budget_key] = budget_val
            else:
                updates[budget_key] = None
    if "mcp_profile" in body:
        prof = str(body.get("mcp_profile") or "").strip().lower()
        if prof and prof not in _MCP_PROFILES:
            raise ValueError(f"mcp_profile must be {'|'.join(_MCP_PROFILES)} (or empty)")
        updates["mcp_profile"] = prof or None
    if "quota_plan" in body:
        plan = str(body.get("quota_plan") or "").strip().lower()
        if plan and plan not in _QUOTA_PLANS:
            raise ValueError(f"quota_plan must be {'|'.join(_QUOTA_PLANS)} (or empty)")
        updates["quota_plan"] = plan or None
    for bool_key in ("quota_autopilot", "auto_gateway"):
        if bool_key in body:
            raw_b = body.get(bool_key)
            b_text = str(raw_b if raw_b is not None else "").strip().lower()
            if b_text:
                if b_text not in ("1", "0", "true", "false", "yes", "no", "on", "off"):
                    raise ValueError(f"{bool_key} must be on|off (or empty)")
                updates[bool_key] = b_text in ("1", "true", "yes", "on")
            else:
                updates[bool_key] = None
    if "local_slm_url" in body:
        url_val = str(body.get("local_slm_url") or "").strip()
        if url_val:
            import ipaddress as _ip
            import urllib.parse as _up
            _p = _up.urlsplit(url_val)
            if _p.scheme.lower() not in ("http", "https") or not _p.hostname:
                raise ValueError("local_slm_url must start with http:// or https:// (or empty)")
            _allow_remote = os.environ.get("TOKENSAFE_ALLOW_REMOTE_SLM", "").strip().lower() in ("1", "true", "yes", "on")
            if not _allow_remote:
                _h = _p.hostname.lower().strip("[]")
                _is_loop = _h in ("localhost", "127.0.0.1", "::1") or _h.endswith(".localhost")
                if not _is_loop:
                    try:
                        _is_loop = _ip.ip_address(_h).is_loopback
                    except ValueError:
                        _is_loop = False
                if not _is_loop:
                    raise ValueError("local_slm_url must point to loopback (set TOKENSAFE_ALLOW_REMOTE_SLM=1 for remote)")
        updates["local_slm_url"] = url_val or None
    return updates

def parse_value(key: str, text: str) -> Any:
    """Validates one `key value` pair the way the panel would.

    Returns the normalized value, or None for "clear". Raises ValueError with
    the same wording the panel uses, because the message is the contract.
    """
    if key not in CONFIG_KEYS:
        raise ValueError(
            f"unknown config key '{key}' (known: {', '.join(CONFIG_KEYS)})"
        )
    return validate_config_updates({key: text}).get(key)


def _write_document(path: str, document: Dict[str, Any]) -> None:
    from tokensafe.atomic_io import write_text_atomic
    write_text_atomic(path, json.dumps(document, indent=1), fsync=False)


def _prune_history() -> None:
    entries = _history_files()
    for stale in entries[HISTORY_LIMIT:]:
        try:
            os.remove(stale)
        except OSError:
            pass


def _history_files() -> List[str]:
    """Snapshot paths, newest first (the filename starts with the timestamp)."""
    directory = history_dir()
    try:
        names = [n for n in os.listdir(directory) if n.endswith(".json")]
    except OSError:
        return []
    names.sort(reverse=True)
    return [os.path.join(directory, n) for n in names]


def _keep_unreadable_config() -> None:
    """Saves a config.json that does not parse before a write replaces it: one
    stray comma read as "no settings" and the next `config set` erased them all."""
    path = config_path()
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return
    try:
        if not raw.strip() or isinstance(json.loads(raw), dict):
            return
    except ValueError:
        pass
    from tokensafe.atomic_io import write_atomic
    write_atomic(path + ".unreadable", raw, fsync=False)


def snapshot(reason: str = "") -> Optional[str]:
    """Saves the current document before it changes. Returns the snapshot id.

    A fresh machine has no file yet, and that is a state worth getting back to:
    the entry records `absent`, so a restore removes the file instead of leaving
    an empty document that reads the same but looks like a deliberate config.
    """
    path = config_path()
    document = read_config()
    absent = not os.path.isfile(path)
    directory = history_dir()
    os.makedirs(directory, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    entry_path = ""
    # Exclusive create in a loop: two writes inside the same second (a script
    # setting several keys, the panel and the CLI at once) must not overwrite
    # each other's history entry. The nanosecond fraction is zero padded so the
    # name still sorts newest-last, which is what `list_snapshots` relies on.
    for _ in range(1000):
        unique = f"{stamp}-{time.time_ns() % 1_000_000_000:09d}"
        candidate = os.path.join(directory, unique + ".json")
        try:
            handle_fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            json.dump({
                "saved_at": int(time.time()),
                "reason": str(reason or "")[:200],
                "absent": absent,
                "content": document,
            }, handle, indent=1)
        entry_path = candidate
        break
    if not entry_path:
        return None
    _prune_history()
    return os.path.basename(entry_path)[: -len(".json")]


def list_snapshots(limit: int = HISTORY_LIMIT) -> List[Dict[str, Any]]:
    """Snapshots newest first, without their documents."""
    out: List[Dict[str, Any]] = []
    for path in _history_files()[:limit]:
        entry = _load_snapshot(path)
        if entry is None:
            continue
        out.append({
            "id": entry["id"],
            "saved_at": entry["saved_at"],
            "reason": entry["reason"],
            "keys": sorted((entry["content"] or {}).keys()),
        })
    return out


def _load_snapshot(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            body = json.load(handle)
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    content = body.get("content")
    return {
        "id": os.path.basename(path)[: -len(".json")],
        "saved_at": int(body.get("saved_at") or 0),
        "reason": str(body.get("reason") or ""),
        "absent": bool(body.get("absent")),
        "content": content if isinstance(content, dict) else {},
        "existed": bool(body.get("existed", True)),
        "path": path,
    }


def restore(snapshot_id: str = "") -> Dict[str, Any]:
    """Puts a snapshot back. Restores the newest one when no id is given.

    Raises ValueError for an unknown id and FileNotFoundError when there is
    nothing to restore from: both are answers, not silent no-ops.
    """
    files = _history_files()
    if not files:
        raise FileNotFoundError("no config snapshots to restore")
    if snapshot_id:
        wanted = snapshot_id[: -len(".json")] if snapshot_id.endswith(".json") else snapshot_id
        matching = [p for p in files if os.path.basename(p)[: -len(".json")] == wanted]
        if not matching:
            raise ValueError(f"unknown snapshot '{snapshot_id}' (see `tokensafe config restore --list`)")
        path = matching[0]
    else:
        path = files[0]
    entry = _load_snapshot(path)
    if entry is None:
        raise ValueError(f"snapshot '{os.path.basename(path)}' is unreadable")
    before = read_config()
    # The pre-restore state is itself a snapshot: restore must be undoable.
    snapshot(reason=f"before restore {entry['id']}")
    if entry.get("absent"):
        # The snapshot was taken before the file existed: restoring it means
        # going back to "no file", not to an empty document.
        try:
            os.remove(config_path())
        except FileNotFoundError:
            pass
    else:
        _write_document(config_path(), entry["content"])
    return {
        "restored_from": entry["id"],
        "saved_at": entry["saved_at"],
        "reason": entry["reason"],
        "before": before,
        "after": {} if entry.get("absent") else entry["content"],
    }


def write_config(updates: Dict[str, Any], reason: str = "") -> Dict[str, Any]:
    """Atomic read-modify-write of the settings keys, snapshotted first."""
    raw = read_config()
    merged = dict(raw)
    for key in CONFIG_KEYS:
        if key not in updates:
            continue
        if updates[key] is None:
            merged.pop(key, None)
        else:
            merged[key] = updates[key]
    if merged == raw:
        # A no-op write must not bury real history under duplicates.
        return merged
    _keep_unreadable_config()
    snapshot(reason=reason or "config change")
    _write_document(config_path(), merged)
    return merged


def effective_config() -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """File values plus the env vars that override them (env wins)."""
    raw = read_config()
    overrides: List[Dict[str, Any]] = []
    for key, var in list(ENV_OVERRIDES.items()) + [(None, "TOKENSAFE_DATA_DIR")]:
        value = os.environ.get(var, "")
        overrides.append({"var": var, "key": key or "", "value": value, "wins": bool(value)})
    return raw, overrides
