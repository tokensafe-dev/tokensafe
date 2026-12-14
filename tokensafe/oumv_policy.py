"""Per-tier OUMV capability policy.

Observation is free on every plan. Changing or verifying a running app
(``mutate``, ``preview``, ``verify``, ``build``) needs a paid tier, because those
are the runtime's write path: the adapters implement the read-only deployment
profile by not registering the methods at all, so a read-only runtime answers
``-32601`` before session validation and advertises ``capabilities.readOnly`` in
the handshake (spec §8.5).

Precedence:

1. ``TOKENSAFE_OUMV_READ_ONLY`` truthy -> read-only (operator switch, always wins)
2. a signed license payload key ``oumv_profile`` (``read_only`` / ``full``)
3. the tier map: guest/free -> read-only, solo/team/enterprise -> full

The tier comes from an Ed25519-signed payload, so the map is policy, not an
entitlement check: it cannot be edited into a paid tier. A future server-signed
``oumv_profile`` needs no engine change because ``validate_license`` returns the
signed payload unfiltered.
"""

from __future__ import annotations

import os
import secrets
from typing import Any, Dict, List, Optional, Sequence, Tuple

PROFILE_READ_ONLY = "read_only"
PROFILE_FULL = "full"

FULL_TIERS = frozenset({"solo", "team", "enterprise"})

# Tools whose adapters are absent in the read-only deployment profile. Mirrors
# READ_ONLY_ABSENT_METHODS in tokensafe-backend (python/.../core/runtime.py).
WRITE_TOOLS = frozenset({
    "oumv_mutate",
    "oumv_preview",
    "oumv_verify",
    "oumv_build",
})

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_READ_ONLY_ALIASES = frozenset({"read_only", "read-only", "readonly"})


def _env_forces_read_only() -> bool:
    raw = (os.environ.get("TOKENSAFE_OUMV_READ_ONLY") or "").strip().lower()
    return raw in _TRUTHY


def _signed_profile(payload: Optional[Dict[str, Any]]) -> Optional[str]:
    raw = str((payload or {}).get("oumv_profile") or "").strip().lower()
    if raw in _READ_ONLY_ALIASES:
        return PROFILE_READ_ONLY
    if raw == PROFILE_FULL:
        return PROFILE_FULL
    return None


def profile_for(tier: Optional[str] = None, payload: Optional[Dict[str, Any]] = None) -> str:
    """Resolves the OUMV profile for a tier (and an optional signed payload)."""
    if _env_forces_read_only():
        return PROFILE_READ_ONLY
    signed = _signed_profile(payload)
    if signed is not None:
        return signed
    if str(tier or "").strip().lower() in FULL_TIERS:
        return PROFILE_FULL
    return PROFILE_READ_ONLY


def current() -> Tuple[str, str]:
    """(profile, tier) for the active license. License reads are cached upstream."""
    from tokensafe.license_manager import LicenseManager

    try:
        tier, payload = LicenseManager.get_active_license()
    except Exception:
        return PROFILE_READ_ONLY, "guest"
    return profile_for(tier, payload), str(tier or "guest").strip().lower() or "guest"


def is_read_only(tier: Optional[str] = None, payload: Optional[Dict[str, Any]] = None) -> bool:
    """Return True when the given or active license resolves to read-only OUMV."""
    if tier is None and payload is None:
        return current()[0] == PROFILE_READ_ONLY
    return profile_for(tier, payload) == PROFILE_READ_ONLY


def spawn_env(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Environment for a spawned runtime: read-only flags only when licensed so.

    Node/Go/.NET and the generated Python sitecustomize read
    ``TOKENSAFE_OUMV_READ_ONLY``; the PHP sidecar reads ``OUMV_READ_ONLY``. Java
    takes the CLI flag instead (see ``sidecar_run_command``).

    ``TOKENSAFE_OUMV_APP_URL`` is forwarded as ``OUMV_APP_URL`` so a sidecar (PHP
    in built-in-server mode) dispatches verify to the running application and
    records real L4 traces instead of running only the static check.
    """
    base = dict(os.environ if env is None else env)
    if current()[0] == PROFILE_READ_ONLY:
        base["TOKENSAFE_OUMV_READ_ONLY"] = "1"
        base["OUMV_READ_ONLY"] = "1"
    app_url = str(base.get("TOKENSAFE_OUMV_APP_URL") or "").strip()
    if app_url:
        base["OUMV_APP_URL"] = app_url
    return base


# Session-token inputs the adapters read: Python/Go/Node/.NET, the Vite plugin,
# the Angular bridge and the Java sidecar read TOKENSAFE_OUMV_AUTH_TOKEN (then
# OUMV_TOKEN); the PHP sidecar reads OUMV_TOKEN first. Both are always set, and
# the token never goes on a command line, where `ps` would show it.
TOKEN_ENV = "TOKENSAFE_OUMV_AUTH_TOKEN"
PHP_TOKEN_ENV = "OUMV_TOKEN"


def _flag_value(argv: Sequence[str], flag: str) -> Optional[str]:
    for index, arg in enumerate(argv):
        if arg == flag and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return None


def with_session_token(
    env: Dict[str, str],
    workspaces: Sequence[str],
    kind: str,
    argv: Optional[Sequence[str]] = None,
    tool: Optional[str] = None,
) -> Tuple[Dict[str, str], List[str]]:
    """Gives a runtime TokenSafe spawns a session token and tells the gateway.

    A token the user already chose (``--token`` on the command line, or either
    env var) is kept; otherwise a fresh ``secrets.token_hex(16)`` is generated.
    It reaches the runtime through the environment only (both env vars, for
    every language, Java included); argv is never extended, so the token does
    not show up in ``ps``. It is recorded, mode 0600, in
    ``TOKENSAFE_HOME/tokens/<ws_id>.json`` for every root in ``workspaces`` so
    the gateway can send it even when the adapter's descriptor omits it.
    The token is never printed. Returns ``(env, argv)``.
    """
    out_env = dict(env)
    out_argv = list(argv or [])
    tool_name = os.path.basename(tool or (out_argv[0] if out_argv else "")).lower()
    php_first = tool_name.startswith("php")
    candidates = [_flag_value(out_argv, "--token")]
    env_order = (PHP_TOKEN_ENV, TOKEN_ENV) if php_first else (TOKEN_ENV, PHP_TOKEN_ENV)
    candidates += [out_env.get(name) for name in env_order]
    token = next((str(c).strip() for c in candidates if c and str(c).strip()), None) or secrets.token_hex(16)
    for name in (TOKEN_ENV, PHP_TOKEN_ENV):
        if not str(out_env.get(name) or "").strip():
            out_env[name] = token
    from tokensafe import oumv_home
    seen = set()
    for root in workspaces:
        if not root:
            continue
        key = os.path.realpath(os.path.abspath(root))
        if key in seen:
            continue
        seen.add(key)
        try:
            oumv_home.record_session_token(key, kind, token)
        except OSError:
            pass  # the runtime still starts token-protected; discovery may not authenticate
    return out_env, out_argv


def deny_text(target: str) -> str:
    """Refusal that mirrors the adapter's absent method instead of a quota banner."""
    action = str(target or "").strip()
    if action.startswith("oumv_"):
        action = action[len("oumv_"):]
    action = action or "mutate"
    return (
        f"'{action}' is a write-profile method and this license is read-only (free plan). "
        "Observation stays free: use status, observe, understand, graph or index. "
        "Change and verify the running app on Solo or higher "
        "(https://tokensafe.dev/pricing). Restart the dev server after upgrading so "
        "the runtime re-registers the write methods."
    )
