"""One resolver for the cloud base URL.

Every module used to read TOKENSAFE_CLOUD_URL itself, so an `http://` override
silently downgraded license keys and team-cache payloads. Plain HTTP is now only
accepted for a loopback host (local development); anything else falls back to
the HTTPS production origin.
"""

from __future__ import annotations

import os
import urllib.parse

DEFAULT_CLOUD_URL = "https://api.tokensafe.dev"
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def cloud_base_url(default: str = DEFAULT_CLOUD_URL) -> str:
    raw = (os.environ.get("TOKENSAFE_CLOUD_URL") or "").strip().rstrip("/")
    if not raw:
        return default
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return default
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return default
    if parsed.scheme == "http" and parsed.hostname not in _LOOPBACK_HOSTS:
        return default
    return raw
