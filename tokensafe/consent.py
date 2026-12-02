"""Explicit feature consent (audit §7.11).

The Cloud Prompt Booster shares distilled prompts through the team cache. It is
useful, but it is still a cross-machine data flow, so it stays off until the
user grants it explicitly — a paid tier is not consent. The decision lives in
``TOKENSAFE_HOME/consent.json``; ``TOKENSAFE_PROMPT_BOOSTER=1|0`` overrides it
for CI and scripted setups.

CLI::

    tokensafe consent status
    tokensafe consent grant prompt-booster
    tokensafe consent revoke prompt-booster
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List

from tokensafe.atomic_io import write_text_atomic
from tokensafe.oumv_home import tokensafe_home

__all__ = ["Consent", "FEATURES", "consent_path"]

CONSENT_FILENAME = "consent.json"
CONSENT_VERSION = 1

# feature -> human description shown by `tokensafe consent status`
FEATURES: Dict[str, str] = {
    "prompt_booster": "Cloud Prompt Booster: share distilled prompts through the team cache",
}

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def consent_path() -> str:
    return os.path.join(tokensafe_home(), CONSENT_FILENAME)


def _normalise_feature(feature: str) -> str:
    """Accepts both spellings users type: prompt-booster and prompt_booster."""
    return (feature or "").strip().lower().replace("-", "_")


def _load() -> Dict[str, Any]:
    try:
        with open(consent_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != CONSENT_VERSION:
        return {}
    granted = data.get("granted")
    return granted if isinstance(granted, dict) else {}


def _save(granted: Dict[str, Any]) -> None:
    payload = {
        "version": CONSENT_VERSION,
        "granted": granted,
        "updated_at": int(time.time()),
    }
    write_text_atomic(
        consent_path(),
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        mode=0o644,
    )


class Consent:
    """Reads and records explicit per-feature consent."""

    @classmethod
    def _env_override(cls, feature: str):
        if _normalise_feature(feature) != "prompt_booster":
            return None
        raw = os.environ.get("TOKENSAFE_PROMPT_BOOSTER", "").strip().lower()
        if raw in _TRUE:
            return True
        if raw in _FALSE:
            return False
        return None

    @classmethod
    def is_granted(cls, feature: str) -> bool:
        feature = _normalise_feature(feature)
        override = cls._env_override(feature)
        if override is not None:
            return override
        return feature in _load()

    @classmethod
    def grant(cls, feature: str) -> None:
        feature = _normalise_feature(feature)
        if feature not in FEATURES:
            raise ValueError(f"unknown feature '{feature}' (known: {', '.join(sorted(FEATURES))})")
        granted = _load()
        granted[feature] = int(time.time())
        _save(granted)

    @classmethod
    def revoke(cls, feature: str) -> None:
        feature = _normalise_feature(feature)
        if feature not in FEATURES:
            raise ValueError(f"unknown feature '{feature}' (known: {', '.join(sorted(FEATURES))})")
        granted = _load()
        if feature in granted:
            granted.pop(feature, None)
            _save(granted)

    @classmethod
    def prompt_booster_enabled(cls) -> bool:
        """Whether the L3 prompt cache may read and publish prompt entries."""
        return cls.is_granted("prompt_booster")

    @classmethod
    def status(cls) -> List[Dict[str, Any]]:
        granted = _load()
        rows = []
        for feature, description in sorted(FEATURES.items()):
            override = cls._env_override(feature)
            rows.append({
                "feature": feature,
                "description": description,
                "granted": cls.is_granted(feature),
                "granted_at": granted.get(feature),
                "source": "env" if override is not None else ("file" if feature in granted else "default"),
            })
        return rows
