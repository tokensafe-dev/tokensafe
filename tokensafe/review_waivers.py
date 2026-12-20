"""Explicit, auditable waivers for the pre-PR loop cap.

A waiver never disables security blockers (secrets, guard hits, failing CI). It
only lets a human accept the non-security findings for one diff hash (or PR) for
a bounded time, with a mandatory reason.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional

from tokensafe.atomic_io import write_atomic
from tokensafe.oumv_home import file_write_lock

_MAX_TTL_HOURS = 168


def waivers_path(workspace: str) -> str:
    ws_real = os.path.realpath(os.path.abspath(workspace or "."))
    ws_hash = hashlib.sha256(ws_real.encode("utf-8")).hexdigest()[:16]
    home = os.environ.get("TOKENSAFE_HOME") or os.path.expanduser("~/.tokensafe")
    return os.path.join(os.path.abspath(home), "waivers", f"{ws_hash}.json")


def _parse_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _load_waivers_strict(workspace: str) -> List[Dict[str, Any]]:
    path = waivers_path(workspace)
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"waivers store is corrupt or unreadable ({path}): {exc}") from exc
    if isinstance(data, dict):
        if "waivers" in data and not isinstance(data.get("waivers"), list):
            raise ValueError(f"waivers store has invalid structure ({path})")
        raw = data.get("waivers") or []
    elif isinstance(data, list):
        raw = data
    else:
        raise ValueError(f"waivers store must be a JSON object or array ({path})")
    return [w for w in raw if isinstance(w, dict)]


def load_waivers(workspace: str) -> List[Dict[str, Any]]:
    try:
        return _load_waivers_strict(workspace)
    except ValueError:
        return []


def _save(workspace: str, waivers: List[Dict[str, Any]]) -> None:
    path = waivers_path(workspace)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_atomic(path, json.dumps({"waivers": waivers}, indent=2, ensure_ascii=False) + "\n", mode=0o600)


def add_waiver(
    workspace: str,
    *,
    reason: str,
    diff_hash: str = "",
    pr: int = 0,
    ttl_hours: int = 24,
    actor: str = "",
    now: Optional[float] = None,
) -> Dict[str, Any]:
    text = str(reason or "").strip()
    if len(text) < 10:
        raise ValueError("A waiver reason of at least 10 characters is required.")
    pr_num = _parse_int(pr, 0)
    if not diff_hash and pr_num <= 0:
        raise ValueError("A waiver needs a diff hash or a PR number.")
    hours = max(1, min(_MAX_TTL_HOURS, _parse_int(ttl_hours, 24) or 24))
    ts = float(now if now is not None else time.time())
    waiver = {
        "id": uuid.uuid4().hex[:12],
        "diff_hash": str(diff_hash or ""),
        "pr": pr_num,
        "reason": text,
        "actor": str(actor or ""),
        "created_at": int(ts),
        "expires_at": int(ts + hours * 3600),
        "scope": "loop",
    }
    path = waivers_path(workspace)
    with file_write_lock(path):
        waivers = _load_waivers_strict(workspace)
        waivers.append(waiver)
        _save(workspace, waivers)
    return waiver


def revoke_waiver(workspace: str, waiver_id: str) -> bool:
    path = waivers_path(workspace)
    with file_write_lock(path):
        waivers = _load_waivers_strict(workspace)
        kept = [w for w in waivers if str(w.get("id") or "") != str(waiver_id or "")]
        if len(kept) == len(waivers):
            return False
        _save(workspace, kept)
        return True


def active_waiver(
    workspace: str,
    *,
    diff_hash: str = "",
    pr: int = 0,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Newest matching, unexpired waiver (exact diff hash wins; PR only when hash-less)."""
    ts = float(now if now is not None else time.time())
    pr_num = _parse_int(pr, 0)
    matches = []
    for waiver in load_waivers(workspace):
        created_at = _parse_int(waiver.get("created_at"), 0)
        expires_at = _parse_int(waiver.get("expires_at"), 0)
        reason_text = str(waiver.get("reason") or "").strip()
        if len(reason_text) < 10 or created_at <= 0 or created_at > (ts + 60) or expires_at <= ts:
            continue
        if (expires_at - created_at) > (_MAX_TTL_HOURS * 3600):
            continue
        w_hash = str(waiver.get("diff_hash") or "").strip()
        w_pr = _parse_int(waiver.get("pr"), 0)
        if w_hash:
            if diff_hash and w_hash == str(diff_hash):
                matches.append(waiver)
        elif pr_num > 0 and w_pr == pr_num:
            matches.append(waiver)
    if not matches:
        return None
    return sorted(matches, key=lambda w: _parse_int(w.get("created_at"), 0))[-1]


def security_blocked(findings: List[Any]) -> bool:
    for finding in findings or []:
        sev = finding.get("severity", "") if isinstance(finding, dict) else getattr(finding, "severity", "")
        cat = finding.get("category", "") if isinstance(finding, dict) else getattr(finding, "category", "")
        if sev != "blocker":
            continue
        if cat in ("security", "secret", "syntax", "policy"):
            return True
    return False
