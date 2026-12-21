"""Owner-managed Team Cloud policy with a local notice and opt-out.

The organization owner enables Team Cloud in the dashboard. A device does not
ask for permission: it reads the owner policy, shows a one-line notice, and can
opt out unless the owner selected the ``managed`` enforcement mode.

A missing policy row (or an older API that answers 404) keeps the legacy
per-device consent behavior. The policy cache is bound to the active license so
switching accounts cannot reuse another team's switches.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

from tokensafe.atomic_io import write_text_atomic
from tokensafe.cloud_url import cloud_base_url
from tokensafe.oumv_home import tokensafe_home
from tokensafe.ssl_context import shared_ssl_context

__all__ = ["TeamCloudPolicy", "TEAM_CLOUD_FEATURE_CACHE", "TEAM_CLOUD_FEATURE_MEMORY"]

TEAM_CLOUD_FEATURE_CACHE = "team_cache"
TEAM_CLOUD_FEATURE_MEMORY = "team_memory"
TEAM_CLOUD_FEATURES = (TEAM_CLOUD_FEATURE_CACHE, TEAM_CLOUD_FEATURE_MEMORY)

STATE_FILENAME = "team_cloud.json"
STATE_VERSION = 1
POLICY_TTL_SECONDS = 60.0
FETCH_TIMEOUT_SECONDS = 1.2
_MAX_POLICY_BYTES = 1_048_576

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", "disabled"}


def state_path() -> str:
    return os.path.join(tokensafe_home(), STATE_FILENAME)


def _license_fingerprint(license_key: str) -> str:
    return hashlib.sha256(license_key.encode("utf-8", "ignore")).hexdigest()[:16]


def _empty_policy(*, supported: bool = True, reason: str = "") -> Dict[str, Any]:
    return {
        "supported": supported,
        "configured": False,
        "enabled": False,
        "features": {feature: False for feature in TEAM_CLOUD_FEATURES},
        "enforcement": "opt_out",
        "revision": 0,
        "team_id": "",
        "updated_at": 0,
        "reason": reason,
        "source": "default",
    }


class TeamCloudPolicy:
    """Reads the owner policy, caches it for 60 s, and records local opt-out."""

    _lock = threading.RLock()
    _memory: Optional[Dict[str, Any]] = None
    _memory_at: float = 0.0
    _memory_fingerprint: str = ""

    @classmethod
    def _env_disabled(cls) -> bool:
        raw = os.environ.get("TOKENSAFE_TEAM_CLOUD", "").strip().lower()
        return raw in _FALSE

    @classmethod
    def _load_state(cls) -> Dict[str, Any]:
        try:
            with open(state_path(), "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
            return {}
        return data

    @classmethod
    def _save_state(cls, data: Dict[str, Any]) -> None:
        payload = dict(data)
        payload["version"] = STATE_VERSION
        try:
            write_text_atomic(
                state_path(),
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                mode=0o600,
            )
        except OSError:
            pass

    @classmethod
    def _active_license(cls) -> Tuple[bool, str]:
        from tokensafe.license_manager import LicenseManager

        key = LicenseManager.get_active_license_key()
        if not key:
            return False, ""
        valid, payload, _ = LicenseManager.validate_license(key)
        if valid and str(payload.get("tier") or "").lower() in ("team", "enterprise"):
            return True, key
        return False, ""

    @classmethod
    def _fetch(cls, license_key: str) -> Optional[Dict[str, Any]]:
        url = f"{cloud_base_url()}/api/team/cloud"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {license_key}",
                "User-Agent": "TokenSafe-TeamCloud/1.0",
            },
        )
        try:
            with urllib.request.urlopen(
                req, timeout=FETCH_TIMEOUT_SECONDS, context=shared_ssl_context()
            ) as resp:
                if resp.status == 404:
                    return {"supported": False, "reason": "legacy-api"}
                if resp.status != 200:
                    return {
                        "supported": True,
                        "configured": True,
                        "enabled": False,
                        "reason": f"HTTP {resp.status}",
                        "source": "api",
                    }
                data = json.loads(resp.read(_MAX_POLICY_BYTES).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403, 404):
                # 404 is an older API without the policy endpoint. 401/403
                # mean the bearer did not resolve, not that the owner disabled
                # sharing; keep the legacy local-consent path.
                return {"supported": False, "reason": f"HTTP {exc.code}"}
            return None
        except Exception as exc:
            return None
        if not isinstance(data, dict):
            return None
        features = data.get("features")
        if not isinstance(features, dict):
            features = {}
        normalized_features = {
            feature: bool(features.get(feature, False)) for feature in TEAM_CLOUD_FEATURES
        }
        enforcement = str(data.get("enforcement") or "opt_out").lower()
        if enforcement not in ("opt_out", "managed"):
            enforcement = "opt_out"
        return {
            "supported": True,
            "configured": bool(data.get("configured", False)),
            "enabled": bool(data.get("enabled", False)),
            "features": normalized_features,
            "enforcement": enforcement,
            "revision": int(data.get("revision") or 0),
            "team_id": str(data.get("team_id") or ""),
            "updated_at": int(data.get("updated_at") or 0),
            "reason": "",
            "source": "api",
        }

    @classmethod
    def get(cls, force: bool = False) -> Dict[str, Any]:
        """Returns the current policy. Never raises and never blocks the agent."""
        if cls._env_disabled():
            policy = _empty_policy(reason="env-disabled")
            policy["source"] = "env"
            return policy

        is_team, license_key = cls._active_license()
        if not is_team:
            return _empty_policy(supported=False, reason="team-license-required")

        fingerprint = _license_fingerprint(license_key)
        now = time.time()
        with cls._lock:
            if (
                not force
                and cls._memory is not None
                and cls._memory_fingerprint == fingerprint
                and now - cls._memory_at < POLICY_TTL_SECONDS
            ):
                return dict(cls._memory)

            state = cls._load_state()
            cached = state.get("policy")
            if (
                not force
                and isinstance(cached, dict)
                and state.get("license_fingerprint") == fingerprint
                and now - float(state.get("fetched_at") or 0) < POLICY_TTL_SECONDS
            ):
                policy = dict(cached)
                policy["source"] = "cache"
                cls._memory = policy
                cls._memory_at = now
                cls._memory_fingerprint = fingerprint
                return dict(policy)

            fetched = cls._fetch(license_key)
            if fetched is None:
                if (
                    isinstance(cached, dict)
                    and state.get("license_fingerprint") == fingerprint
                ):
                    policy = dict(cached)
                    policy["source"] = "stale-cache"
                    return policy
                return _empty_policy(reason="unreachable")

            policy = dict(fetched)
            policy["license_fingerprint"] = fingerprint
            state.update({
                "license_fingerprint": fingerprint,
                "policy": policy,
                "fetched_at": now,
                "opt_out": bool(state.get("opt_out", False)),
            })
            cls._save_state(state)
            cls._memory = policy
            cls._memory_at = now
            cls._memory_fingerprint = fingerprint
            return dict(policy)

    @classmethod
    def opted_out(cls) -> bool:
        return bool(cls._load_state().get("opt_out", False))

    @classmethod
    def set_opt_out(cls, value: bool) -> None:
        state = cls._load_state()
        state["opt_out"] = bool(value)
        state["opt_out_updated_at"] = int(time.time())
        cls._save_state(state)
        if value:
            try:
                from tokensafe.team_cache import TeamCache
                from tokensafe import team_outbox

                TeamCache.clear_local_state()
                team_outbox.drop_all()
            except Exception as _ts_exc:
                _ts_record_swallowed('team_cloud', _ts_exc)

    @classmethod
    def clear(cls) -> None:
        with cls._lock:
            cls._memory = None
            cls._memory_at = 0.0
            cls._memory_fingerprint = ""
        try:
            os.remove(state_path())
        except OSError:
            pass

    @classmethod
    def effective(cls, feature: str = TEAM_CLOUD_FEATURE_CACHE) -> bool:
        if cls._env_disabled():
            return False
        policy = cls.get()
        if not policy.get("supported"):
            try:
                from tokensafe.consent import Consent

                return bool(Consent.team_cache_enabled())
            except Exception:
                return False
        if not policy.get("configured"):
            try:
                from tokensafe.consent import Consent

                return bool(Consent.team_cache_enabled())
            except Exception:
                return False
        if not policy.get("enabled"):
            return False
        features = policy.get("features") or {}
        if not features.get(feature, False):
            return False
        if policy.get("enforcement") == "managed":
            return True
        return not cls.opted_out()

    @classmethod
    def effective_any(cls) -> bool:
        """True when at least one Team Cloud feature is effective."""
        if cls._env_disabled():
            return False
        policy = cls.get()
        if not policy.get("supported") or not policy.get("configured"):
            try:
                from tokensafe.consent import Consent

                return bool(Consent.team_cache_enabled())
            except Exception:
                return False
        if not policy.get("enabled"):
            return False
        features = policy.get("features") or {}
        if not any(features.get(feature, False) for feature in TEAM_CLOUD_FEATURES):
            return False
        if policy.get("enforcement") == "managed":
            return True
        return not cls.opted_out()

    @classmethod
    def effective_for_type(cls, cache_type: str) -> bool:
        feature = (
            TEAM_CLOUD_FEATURE_MEMORY
            if str(cache_type or "").strip().upper() == "TEAM_MISTAKE"
            else TEAM_CLOUD_FEATURE_CACHE
        )
        return cls.effective(feature)

    @classmethod
    def status(cls) -> Dict[str, Any]:
        policy = cls.get()
        result = dict(policy)
        result["opt_out"] = cls.opted_out()
        result["effective"] = {
            feature: cls.effective(feature) for feature in TEAM_CLOUD_FEATURES
        }
        return result

    @classmethod
    def notice_text(cls) -> str:
        policy = cls.get()
        if not policy.get("supported") or not policy.get("configured"):
            return ""
        if not policy.get("enabled"):
            return "Team Cloud: OFF (disabled by the organization owner)"
        status = "opted out" if cls.opted_out() and policy.get("enforcement") != "managed" else "active"
        effective = "ON" if any(cls.effective(feature) for feature in TEAM_CLOUD_FEATURES) else "OFF"
        if policy.get("enforcement") == "managed":
            status = "managed by owner"
        return (
            f"Team Cloud: ON (owner policy) | device: {status} | effective: {effective}"
        )
