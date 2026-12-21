"""Ed25519 member identity for signed team cache entries (audit §7.5).

The private key never leaves the machine. It is created on first use and lives
outside every repository in ``TOKENSAFE_HOME/team_signing.json`` with 0600; only
the public half is registered with the cloud (``POST /api/team/cache/keys``).
Every cache put is then signed over a canonical message, so the server can
attribute an entry to a member instead of trusting whoever holds the license.

Degrades to unsigned writes when ``cryptography`` is missing or the cloud cannot
register the key; the server keeps accepting legacy unsigned entries.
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
from typing import Any, Dict, Optional, Tuple

from tokensafe.atomic_io import write_text_atomic
from tokensafe.oumv_home import tokensafe_home
from tokensafe.ssl_context import shared_ssl_context

__all__ = [
    "TeamSigning",
    "canonical_message",
    "identity_path",
    "load_or_create_identity",
]

IDENTITY_FILE = "team_signing.json"
IDENTITY_VERSION = 1
REGISTER_TIMEOUT = 1.2
MAX_SIGNED_SKEW_SECONDS = 15 * 60

_identity_lock = threading.Lock()
_registered: set = set()
_rotation_blocked: set = set()


def identity_path() -> str:
    return os.path.join(tokensafe_home(), IDENTITY_FILE)


def canonical_message(key_id: str, cache_type: str, key_hash: str, value: str,
                      tokens_saved: int, issued_at: int) -> bytes:
    """The bytes a member signs. Must match services.CacheSignatureMessage."""
    digest = hashlib.sha256((value or "").encode("utf-8")).hexdigest()
    text = "tscache1\n%s\n%s\n%s\n%s\n%d\n%d" % (
        key_id,
        (cache_type or "").strip().upper(),
        (key_hash or "").strip().lower(),
        digest,
        int(tokens_saved),
        int(issued_at),
    )
    return text.encode("utf-8")


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def _key_id(public_raw: bytes) -> str:
    digest = hashlib.sha256(public_raw).digest()[:12]
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _load_identity() -> Optional[Dict[str, Any]]:
    path = identity_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != IDENTITY_VERSION:
        return None
    for field in ("key_id", "public_key", "private_key"):
        if not isinstance(data.get(field), str) or not data[field]:
            return None
    try:
        if os.stat(path).st_mode & 0o077:
            os.chmod(path, 0o600)
    except OSError:
        pass
    return data


def _new_identity() -> Optional[Dict[str, Any]]:
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519
        from cryptography.hazmat.primitives.serialization import (
            Encoding,
            NoEncryption,
            PrivateFormat,
            PublicFormat,
        )
    except Exception:
        return None
    private = ed25519.Ed25519PrivateKey.generate()
    public_raw = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    private_raw = private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    return {
        "version": IDENTITY_VERSION,
        "key_id": _key_id(public_raw),
        "public_key": _b64(public_raw),
        "private_key": _b64(private_raw),
        "created_at": int(time.time()),
    }


def load_or_create_identity() -> Optional[Dict[str, Any]]:
    """Returns the member identity, creating it (0600, outside the repo) once."""
    with _identity_lock:
        identity = _load_identity()
        if identity is not None:
            return identity
        identity = _new_identity()
        if identity is None:
            return None
        try:
            write_text_atomic(
                identity_path(),
                json.dumps(identity, indent=2, sort_keys=True) + "\n",
                mode=0o600,
            )
        except OSError:
            return None
        return identity


def _register(cloud_url: str, lic_key: str, identity: Dict[str, Any]) -> bool:
    """Registers the public key with the cloud, at most once per process."""
    cache_key = (cloud_url, identity["key_id"])
    if cache_key in _registered:
        return True
    if cache_key in _rotation_blocked:
        return False
    body = json.dumps({
        "key_id": identity["key_id"],
        "public_key": identity["public_key"],
        "label": "tokensafe-%s" % os.name,
    }).encode("utf-8")
    req = urllib.request.Request(
        "%s/api/team/cache/keys" % cloud_url.rstrip("/"),
        data=body,
        headers={
            "Authorization": "Bearer %s" % lic_key,
            "Content-Type": "application/json",
            "User-Agent": "TokenSafe-TeamCache/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=REGISTER_TIMEOUT,
                                    context=shared_ssl_context()) as resp:
            if resp.status == 200:
                _registered.add(cache_key)
                return True
    except urllib.error.HTTPError as exc:
        # The server refuses to revive a revoked key: rotate to a new identity
        # once per process instead of retrying the same dead key forever.
        if exc.code == 400:
            _rotation_blocked.add(cache_key)
    except Exception as _ts_exc:
        _ts_record_swallowed('team_signing', _ts_exc)
    return False


class TeamSigning:
    """Signs team cache entries with the member's Ed25519 identity."""

    @classmethod
    def enabled(cls) -> bool:
        return os.environ.get("TOKENSAFE_TEAM_SIGNING", "1").strip() not in ("0", "false", "off")

    @classmethod
    def sign_entry(cls, cloud_url: str, lic_key: str, cache_type: str, key_hash: str,
                   value: str, tokens_saved: int) -> Dict[str, Any]:
        """Returns the signature fields to merge into a put payload, or {}.

        Registration is attempted lazily and once per (cloud, key). A failure
        yields an unsigned write rather than blocking the caller.
        """
        if not cls.enabled() or not cloud_url or not lic_key:
            return {}
        identity = load_or_create_identity()
        if identity is None:
            return {}
        if not _register(cloud_url, lic_key, identity):
            return {}
        try:
            from cryptography.hazmat.primitives.asymmetric import ed25519
            private = ed25519.Ed25519PrivateKey.from_private_bytes(_unb64(identity["private_key"]))
        except Exception:
            return {}
        issued_at = int(time.time())
        message = canonical_message(identity["key_id"], cache_type, key_hash, value,
                                    tokens_saved, issued_at)
        signature = private.sign(message)
        return {
            "key_id": identity["key_id"],
            "signature": _b64(signature),
            "issued_at": issued_at,
        }


def verify_entry(public_key_b64: str, key_id: str, cache_type: str, key_hash: str,
                 value: str, tokens_saved: int, issued_at: int, signature_b64: str) -> bool:
    """Verifies an entry signature locally (used by tests and trust policies)."""
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519
        public = ed25519.Ed25519PublicKey.from_public_bytes(_unb64(public_key_b64))
        message = canonical_message(key_id, cache_type, key_hash, value, tokens_saved, issued_at)
        public.verify(_unb64(signature_b64), message)
        return True
    except Exception:
        return False
