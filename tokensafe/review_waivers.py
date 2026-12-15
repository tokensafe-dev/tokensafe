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

_MAX_TTL_HOURS = 168


def waivers_path(workspace: str) -> str:
    ws_real = os.path.realpath(os.path.abspath(workspace or "."))
    ws_hash = hashlib.sha256(ws_real.encode("utf-8")).hexdigest()[:16]
    home = os.environ.get("TOKENSAFE_HOME") or os.path.expanduser("~/.tokensafe")
    return os.path.join(os.path.abspath(home), "waivers", f"{ws_hash}.json")


def load_waivers(workspace: str) -> List[Dict[str, Any]]:
    path = waivers_path(workspace)
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, dict):
        data = data.get("waivers") or []
    return [w for w in data if isinstance(w, dict)] if isinstance(data, list) else []


def _save(workspace: str, waivers: List[Dict[str, Any]]) -> None:
    path = waivers_path(workspace)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_atomic(path, json.dumps({"waivers": waivers}, indent=2, ensure_ascii=False) + "\n")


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
    if not diff_hash and pr <= 0:
        raise ValueError("A waiver needs a diff hash or a PR number.")
    hours = max(1, min(_MAX_TTL_HOURS, int(ttl_hours or 24)))
    ts = float(now if now is not None else time.time())
    waiver = {
        "id": uuid.uuid4().hex[:12],
        "diff_hash": str(diff_hash or ""),
        "pr": int(pr or 0),
        "reason": text,
        "actor": str(actor or ""),
        "created_at": int(ts),
        "expires_at": int(ts + hours * 3600),
        "scope": "loop",
    }
    waivers = load_waivers(workspace)
    waivers.append(waiver)
    _save(workspace, waivers)
    return waiver


def revoke_waiver(workspace: str, waiver_id: str) -> bool:
    waivers = load_waivers(workspace)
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
    """Newest matching, unexpired waiver (diff hash first, then PR)."""
    ts = float(now if now is not None else time.time())
    matches = []
    for waiver in load_waivers(workspace):
        created_at = int(waiver.get("created_at") or 0)
        expires_at = int(waiver.get("expires_at") or 0)
        reason_text = str(waiver.get("reason") or "").strip()
        if len(reason_text) < 10 or created_at <= 0 or expires_at <= ts:
            continue
        if (expires_at - created_at) > (_MAX_TTL_HOURS * 3600):
            continue
        if diff_hash and str(waiver.get("diff_hash") or "") == str(diff_hash):
            matches.append(waiver)
        elif pr and int(waiver.get("pr") or 0) == int(pr):
            matches.append(waiver)
    if not matches:
        return None
    return sorted(matches, key=lambda w: int(w.get("created_at") or 0))[-1]


def security_blocked(findings: List[Any]) -> bool:
    for finding in findings or []:
        sev = finding.get("severity", "") if isinstance(finding, dict) else getattr(finding, "severity", "")
        cat = finding.get("category", "") if isinstance(finding, dict) else getattr(finding, "category", "")
        if sev != "blocker":
            continue
        if cat in ("security", "secret", "syntax"):
            return True
    return False
