"""Leaf reader for TokenSafe host wiring state (no installer dependency)."""

from __future__ import annotations

import json
import os
from typing import Any, Dict


def wiring_state_path() -> str:
    """Return the path to the persisted agent wiring state JSON."""
    home = os.environ.get("TOKENSAFE_HOME") or os.path.join(os.path.expanduser("~"), ".tokensafe")
    return os.path.join(home, "data", "wiring_state.json")


def read_wiring_state() -> Dict[str, Any]:
    """Read persisted wiring state JSON, returning an empty dict on error."""
    try:
        with open(wiring_state_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def mark_wiring_notice_seen(conversation_id: str) -> None:
    """Remember that this conversation already saw the repair notice."""
    from tokensafe.atomic_io import write_text_atomic

    conv = str(conversation_id or "")
    if not conv:
        return
    state = read_wiring_state()
    notice = state.get("notice") or {}
    at = notice.get("at") if isinstance(notice, dict) else None
    if not at:
        return
    raw_seen = state.get("seen")
    seen: Dict[str, Any] = raw_seen if isinstance(raw_seen, dict) else {}
    if str(seen.get(conv)) == str(at):
        return
    seen[conv] = at
    state["seen"] = seen
    try:
        write_text_atomic(wiring_state_path(), json.dumps(state, indent=2) + "\n", fsync=False)
    except OSError:
        pass
