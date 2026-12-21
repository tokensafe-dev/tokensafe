"""Signed license-revocation feed client (audit §7.10).

The cloud publishes ``sha256(license)[:16]`` for every revoked key, signed with
the same Ed25519 master key that signs licenses. The client verifies the
signature with its embedded public key and rejects its own key when its hash
appears.

Offline-first: a cached, verified copy is used; when it is stale one background
thread refreshes it. A network failure never turns a valid license invalid, and
a feed with a bad signature is ignored entirely.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import base64
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from tokensafe.atomic_io import write_text_atomic
from tokensafe.cloud_url import cloud_base_url
from tokensafe.license_manager import LicenseManager, _ed25519_verify_bytes
from tokensafe.paths import resolve_data_dir
from tokensafe.ssl_context import shared_ssl_context

__all__ = [
    "FEED_TTL_SECONDS",
    "RevocationFeed",
    "canonical_message",
    "feed_path",
    "verify_feed",
]

FEED_TTL_SECONDS = 3600.0
FEED_TIMEOUT = 2.5
_MIN_RETRY_SECONDS = 300.0

_refresh_lock = threading.Lock()
_last_attempt = 0.0
_refreshing = False


def feed_path() -> str:
    return os.path.join(resolve_data_dir(), "license_revocations.json")


def _public_key_hex() -> str:
    from tokensafe import license_manager
    return license_manager.DEFAULT_ED25519_PUBLIC_KEY


def canonical_message(version: int, generated_at: int, hashes: List[str]) -> bytes:
    ordered = sorted(str(h) for h in hashes)
    body = "tsrevoke1\n%d\n%d" % (int(version), int(generated_at))
    if ordered:
        body += "\n" + "\n".join(ordered)
    return body.encode("utf-8")


def verify_feed(payload: Any, public_key_hex: Optional[str] = None) -> bool:
    """True when the feed's Ed25519 signature covers its contents."""
    try:
        if not isinstance(payload, dict):
            return False
        hashes = payload.get("revoked") or []
        if not isinstance(hashes, list):
            return False
        msg = canonical_message(
            int(payload.get("version", 1)),
            int(payload.get("generated_at") or 0),
            hashes,
        )
        sig = base64.b64decode(str(payload.get("signature") or ""))
        return _ed25519_verify_bytes(sig, msg, bytes.fromhex(public_key_hex or _public_key_hex()))
    except Exception:
        return False


def load_cache() -> Optional[Dict[str, Any]]:
    """Returns the cached feed only when its signature still verifies."""
    try:
        with open(feed_path(), "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    return payload if verify_feed(payload) else None


def _save_cache(payload: Dict[str, Any]) -> None:
    write_text_atomic(feed_path(), json.dumps(payload, sort_keys=True) + "\n", mode=0o644)


def _cache_age_seconds(payload: Dict[str, Any]) -> float:
    try:
        return max(0.0, time.time() - float(payload.get("generated_at") or 0))
    except (TypeError, ValueError):
        return FEED_TTL_SECONDS + 1


def fetch_feed(timeout: float = FEED_TIMEOUT) -> Optional[Dict[str, Any]]:
    req = urllib.request.Request(
        cloud_base_url().rstrip("/") + "/api/license/revocations",
        headers={"User-Agent": "TokenSafe-License/1.0", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=shared_ssl_context()) as resp:
            if resp.status != 200:
                return None
            payload = json.loads(resp.read(1_048_576).decode("utf-8"))
    except Exception:
        return None
    return payload if verify_feed(payload) else None


def refresh(force: bool = False) -> bool:
    """Fetches and stores a fresh feed. Returns True when a new one was stored."""
    cached = load_cache()
    if not force and cached is not None and _cache_age_seconds(cached) < FEED_TTL_SECONDS:
        return False
    payload = fetch_feed()
    if payload is None:
        return False
    try:
        _save_cache(payload)
    except OSError:
        return False
    return True


def _refresh_in_background() -> None:
    global _last_attempt, _refreshing
    with _refresh_lock:
        if _refreshing:
            return
        now = time.time()
        if now - _last_attempt < _MIN_RETRY_SECONDS:
            return
        _last_attempt = now
        _refreshing = True

    def _run():
        global _refreshing
        try:
            refresh()
        except Exception as _ts_exc:
            _ts_record_swallowed('revocation_feed', _ts_exc)
        finally:
            with _refresh_lock:
                _refreshing = False

    threading.Thread(target=_run, name="tokensafe-revocation-feed", daemon=True).start()


def _revoked_set(payload: Dict[str, Any]) -> set:
    values = payload.get("revoked") or []
    if not isinstance(values, list):
        return set()
    return {str(v).strip().lower() for v in values if str(v).strip()}


def is_revoked(license_key: str, payload: Optional[Dict[str, Any]] = None) -> bool:
    """Checks the cached feed only; never blocks on the network."""
    cached = payload if payload is not None else load_cache()
    if not cached or not license_key:
        return False
    digest = hashlib.sha256(license_key.strip().encode("utf-8")).hexdigest()[:16]
    return digest in _revoked_set(cached)


class RevocationFeed:
    """Class facade used by the license manager and tests."""

    FEED_TTL_SECONDS = FEED_TTL_SECONDS

    @staticmethod
    def cache_path() -> str:
        return feed_path()

    @staticmethod
    def canonical_message(version: int, generated_at: int, hashes: List[str]) -> bytes:
        return canonical_message(version, generated_at, hashes)

    @staticmethod
    def verify(payload: Any, public_key_hex: Optional[str] = None) -> bool:
        return verify_feed(payload, public_key_hex)

    @staticmethod
    def load() -> Optional[Dict[str, Any]]:
        return load_cache()

    @staticmethod
    def refresh(force: bool = False) -> bool:
        return refresh(force=force)

    @staticmethod
    def is_revoked(license_key: str) -> bool:
        return is_revoked(license_key)

    @staticmethod
    def maybe_refresh_async() -> None:
        cached = load_cache()
        if cached is not None and _cache_age_seconds(cached) < FEED_TTL_SECONDS:
            return
        _refresh_in_background()
