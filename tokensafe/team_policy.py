"""Team cache policy from ``.tokensafe/team.json`` (audit §7.7).

A team decides which cache types this machine shares, whether ``TEAM_MISTAKE``
entries must be signed, and which signing keys it pins. The file is
repository-local and meant to be committed; a user-level copy in
``TOKENSAFE_HOME/team.json`` supplies defaults when the repository has none.
Invalid or missing files fall back to the permissive defaults (share
everything, accept signed and legacy unsigned entries) so an upgrade alone
never silently stops synchronising.

Example::

    {
      "sync_types": ["PROMPT", "PROMPT_TMPL", "SKELETON", "ARCH_INDEX", "TEAM_MISTAKE"],
      "require_signed_mistakes": true,
      "pinned_mistake_keys": ["abc123def456"],
      "disable_sync": false
    }
"""

from __future__ import annotations

import json
import os
import re
import threading
from typing import Any, Dict, Optional, Tuple

from tokensafe.oumv_home import tokensafe_home

__all__ = ["TeamPolicy", "policy_path"]

POLICY_FILENAME = "team.json"
_ALLOWED_TYPE_RE = re.compile(r"^[A-Z0-9_]{1,32}$")

_lock = threading.Lock()
_cache: Dict[str, Any] = {"path": "", "stamp": None, "policy": None}


def policy_path(workspace: Optional[str] = None) -> str:
    """Repository policy first, then the user-level default."""
    root = os.path.abspath(workspace or os.getcwd())
    repo_path = os.path.join(root, ".tokensafe", POLICY_FILENAME)
    if os.path.isfile(repo_path):
        return repo_path
    home_path = os.path.join(tokensafe_home(), POLICY_FILENAME)
    if os.path.isfile(home_path):
        return home_path
    return repo_path


def _stamp(path: str):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _load(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _normalise(raw: Dict[str, Any]) -> Dict[str, Any]:
    sync_types = raw.get("sync_types")
    if isinstance(sync_types, list):
        clean_types = []
        for item in sync_types:
            value = str(item or "").strip().upper()
            if _ALLOWED_TYPE_RE.match(value):
                clean_types.append(value)
    else:
        clean_types = None
    pinned = raw.get("pinned_mistake_keys")
    if isinstance(pinned, list):
        clean_pinned = [str(v).strip() for v in pinned if str(v or "").strip()]
    else:
        clean_pinned = []
    return {
        # Audit P0-4: a team.json that names sync_types is the admin's explicit
        # opt-in; a file that only pins mistakes (or no file at all) keeps sync off.
        "disable_sync": bool(raw.get("disable_sync", clean_types is None)),
        "sync_types": clean_types,
        "require_signed_mistakes": bool(raw.get("require_signed_mistakes", False)),
        "pinned_mistake_keys": clean_pinned,
    }


class TeamPolicy:
    """Reads and applies the team policy for the active workspace."""

    DEFAULTS: Dict[str, Any] = {
        # Audit P0-4: strict opt-in. A team must put an explicit
        # `.tokensafe/team.json` with `disable_sync: false` (or a sync allowlist)
        # on disk before any skeleton leaves the machine.
        "disable_sync": True,
        "sync_types": None,
        "require_signed_mistakes": False,
        "pinned_mistake_keys": [],
    }

    @classmethod
    def load(cls, workspace: Optional[str] = None) -> Dict[str, Any]:
        path = policy_path(workspace)
        stamp = _stamp(path)
        with _lock:
            if _cache["path"] == path and _cache["stamp"] == stamp and _cache["policy"] is not None:
                return dict(_cache["policy"])
            policy = _normalise(_load(path)) if stamp is not None else dict(cls.DEFAULTS)
            _cache.update({"path": path, "stamp": stamp, "policy": policy})
            return dict(policy)

    @classmethod
    def is_sync_allowed(cls, cache_type: str, workspace: Optional[str] = None) -> bool:
        """Whether this machine may publish the given cache type."""
        policy = cls.load(workspace)
        if policy["disable_sync"]:
            return False
        sync_types = policy["sync_types"]
        if sync_types is None:
            return True
        return str(cache_type or "").strip().upper() in sync_types

    @classmethod
    def mistake_trust(
        cls,
        entry: Dict[str, Any],
        workspace: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Whether a ``TEAM_MISTAKE`` entry may be injected into a prompt.

        Returns ``(accepted, reason)``; the reason names the policy that
        rejected the entry so a caller can log it.
        """
        policy = cls.load(workspace)
        key_id = str(entry.get("key_id") or "").strip()
        signature = str(entry.get("signature") or "").strip()
        if policy["require_signed_mistakes"] and not (key_id and signature):
            return False, "unsigned entry while require_signed_mistakes is set"
        pinned = policy["pinned_mistake_keys"]
        if pinned:
            if not key_id:
                return False, "unsigned entry while pinned_mistake_keys is set"
            if key_id not in pinned:
                return False, f"signing key {key_id} is not pinned"
        return True, ""
