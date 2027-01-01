"""
Cryptographically secure License Engine for TokenSafe.
Supports offline-verifiable Ed25519 (TS2) licenses, 7-day trials, and quota checks.
Compatible with Stripe webhook lifecycle and B2B on-premise proxy deployments.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
import sys
import json
import time
import hmac
import hashlib
import base64
import platform
import uuid
import threading
from typing import Dict, Any, Tuple, Optional, List
from tokensafe.cloud_url import cloud_base_url

from tokensafe.paths import resolve_data_dir
from tokensafe.ssl_context import shared_ssl_context

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = resolve_data_dir()
LICENSE_FILE = os.path.join(DATA_DIR, "license.json")
GLOBAL_DATA_DIR = os.path.expanduser("~/.tokensafe")
GLOBAL_LICENSE_FILE = os.path.join(GLOBAL_DATA_DIR, "license.json")
_DEFAULT_LICENSE_FILE = LICENSE_FILE
_DEFAULT_GLOBAL_LICENSE_FILE = GLOBAL_LICENSE_FILE

# Master Public Key for client-side offline verification (RFC 8032 Ed25519).
# Hardcoded intentionally so environment overrides cannot substitute an attacker key.
EMBEDDED_ED25519_PUBLIC_KEY = "3911e2ffe5ad07ee23be392b88f238af302f9d3a0bf51881de8b5e0e6af71430"
DEFAULT_ED25519_PUBLIC_KEY = EMBEDDED_ED25519_PUBLIC_KEY
# Retired keys (never include unit-test public keys here)
LEGACY_ED25519_PUBLIC_KEYS: Tuple[str, ...] = ()
# Private key for cloud server signing (never distributed to client, loaded strictly from environment)
DEFAULT_ED25519_PRIVATE_KEY = os.environ.get("TOKENSAFE_PRIVATE_KEY", "")
# Server-only HMAC salt for legacy TS1 migration (never hardcoded in clients)
ROTATED_HMAC_SALT = os.environ.get("TOKENSAFE_HMAC_SALT", "")
DEFAULT_SIGNING_SALT = ROTATED_HMAC_SALT

# ---------------------------------------------------------------------------
# Required Cryptography-Backed RFC 8032 Ed25519 Verification & Signing
# ---------------------------------------------------------------------------
def _load_ed25519_module():
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519
        return ed25519
    except ImportError as exc:
        raise RuntimeError(
            "TokenSafe requires 'cryptography>=49.0.0'. Install it via: pip install 'cryptography>=49.0.0'"
        ) from exc


def _ed25519_sign_bytes(msg: bytes, priv_bytes: bytes, pub_bytes: bytes = b"") -> bytes:
    ed25519 = _load_ed25519_module()
    priv_obj = ed25519.Ed25519PrivateKey.from_private_bytes(priv_bytes)
    return priv_obj.sign(msg)


def _ed25519_verify_bytes(sig: bytes, msg: bytes, pub_bytes: bytes) -> bool:
    if len(sig) != 64 or len(pub_bytes) != 32:
        return False
    ed25519 = _load_ed25519_module()
    try:
        pub_obj = ed25519.Ed25519PublicKey.from_public_bytes(pub_bytes)
        pub_obj.verify(sig, msg)
        return True
    except Exception:
        return False


class LicenseManager:
    """Manages TokenSafe subscription tiers, offline signature verification, and 7-day trials."""

    # Successful signature verifications are cached per license key (thread-safe).
    # Rationale: the pure-Python Ed25519 fallback path costs ~0.6s per verification and
    # validate_license() runs on every lifecycle hook invocation (check_quota). The cache
    # TTL never outlives the license's own expiry window.
    _VALIDATION_CACHE: Dict[str, Tuple[Dict[str, Any], float]] = {}
    _VALIDATION_CACHE_LOCK = threading.Lock()
    _VALIDATION_CACHE_TTL = 3600.0  # 1 hour
    _VALIDATION_CACHE_MAX = 64
    _QUOTA_TURN_COUNTERS: Dict[str, int] = {}

    TIERS = {
        "guest": {"max_tokens_monthly": 50_000, "team_analytics": False, "review_gatekeeper": False},
        "free": {"max_tokens_monthly": 500_000, "team_analytics": False, "review_gatekeeper": False},
        "solo": {"max_tokens_monthly": None, "team_analytics": False, "review_gatekeeper": False},
        "team": {"max_tokens_monthly": None, "team_analytics": True, "review_gatekeeper": True},
        "enterprise": {"max_tokens_monthly": None, "team_analytics": True, "self_hosted": True, "review_gatekeeper": True}
    }

    @classmethod
    def tier_monthly_limit(cls, tier: str = "guest") -> int:
        """Return the configured monthly token limit for a free/guest tier."""
        norm = str(tier or "guest").strip().lower()
        cfg = cls.TIERS.get(norm) or cls.TIERS["guest"]
        raw = cfg.get("max_tokens_monthly")
        if raw is None:
            raw = cls.TIERS["guest"]["max_tokens_monthly"]
        return int(raw or 0)

    @classmethod
    def get_machine_fingerprint(cls) -> str:
        """
        One-way anonymized machine identifier for server-side quota continuity.
        Uses persistent ~/.tokensafe/data/.machine_id backed by hardware UUID
        (IOPlatformUUID on macOS / /etc/machine-id on Linux) to prevent Wi-Fi/DHCP drift.
        """
        try:
            data_dir = resolve_data_dir()
            mid_file = os.path.join(data_dir, ".machine_id")
            if os.path.exists(mid_file):
                with open(mid_file, "r", encoding="utf-8") as f:
                    content = f.read().strip().lower()
                if re.fullmatch(r"[0-9a-f]{32}", content):
                    return content
        except Exception as _ts_exc:
            _ts_record_swallowed('license_manager', _ts_exc)

        hw_uuid = ""
        try:
            if platform.system() == "Darwin":
                import subprocess
                cmd = ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
                if res.returncode == 0:
                    for line in res.stdout.splitlines():
                        if "IOPlatformUUID" in line:
                            parts = line.split("=")
                            if len(parts) > 1:
                                hw_uuid = parts[1].strip().strip('"')
                                break
            elif platform.system() == "Linux":
                for p in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
                    if os.path.exists(p):
                        with open(p, "r", encoding="utf-8") as f:
                            hw_uuid = f.read().strip()
                            if hw_uuid:
                                break
        except Exception:
            hw_uuid = ""

        raw = f"ts:{platform.system()}:{hw_uuid or uuid.getnode()}"
        fp = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

        try:
            data_dir = resolve_data_dir()
            os.makedirs(data_dir, exist_ok=True)
            mid_file = os.path.join(data_dir, ".machine_id")
            with open(mid_file, "w", encoding="utf-8") as f:
                f.write(fp)
        except Exception as _ts_exc:
            _ts_record_swallowed('license_manager', _ts_exc)

        return fp

    @classmethod
    def detect_agent(cls) -> str:
        """Best-effort agent attribution for adoption analytics: explicit
        TOKENSAFE_AGENT env wins, then well-known agent env markers, then the
        historic default (mirrors MetricsTracker._infer_agent conventions)."""
        explicit = os.environ.get("TOKENSAFE_AGENT", "").strip()
        if explicit:
            return explicit[:32]
        for env_key, tag in (
            ("CLAUDECODE", "claude-code"),
            ("CURSOR_TRACE_ID", "cursor"),
            ("CODEX_HOME", "codex"),
            ("GEMINI_CLI", "gemini-cli"),
        ):
            if os.environ.get(env_key):
                return tag
        return "antigravity"

    @classmethod
    def generate_license(
        cls,
        tier: str,
        email: str,
        duration_days: int = 30,
        signing_key: Optional[str] = None,
        is_trial: bool = False,
        version: int = 2,
        org_id: Optional[str] = None,
        jti: Optional[str] = None,
        quota_monthly: Optional[int] = None
    ) -> str:
        """
        Generates a tamper-proof cryptographically signed license key.
        - Version 2 (Default): Asymmetric Ed25519 signed (Format: TS2.<b64_payload>.<b64_sig>)
        - Version 1: Legacy HMAC-SHA256 signed (Format: TS1.<b64_payload>.<sig_hex>)
        quota_monthly: optional server-managed monthly token quota embedded into
        the signed payload (used for Community Edition remote quota control).
        """
        now = int(time.time())
        expires_at = 0 if duration_days == 0 else now + (duration_days * 86400)

        payload: Dict[str, Any] = {
            "tier": tier.lower(),
            "email": email.strip().lower(),
            "issued_at": now,
            "expires_at": expires_at,
            "trial": is_trial,
            "v": version
        }
        if org_id:
            payload["org"] = org_id.strip()
        if jti:
            payload["jti"] = jti.strip()
        if quota_monthly:
            payload["max_tokens_monthly"] = int(quota_monthly)

        payload_bytes = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode("utf-8")
        payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")

        if version == 2:
            priv_hex = signing_key or os.environ.get("TOKENSAFE_PRIVATE_KEY") or DEFAULT_ED25519_PRIVATE_KEY
            if not priv_hex:
                raise ValueError("TOKENSAFE_PRIVATE_KEY environment variable is required to generate license signatures.")
            priv_bytes = bytes.fromhex(priv_hex)
            pub_hex = os.environ.get("TOKENSAFE_PUBLIC_KEY") or DEFAULT_ED25519_PUBLIC_KEY
            pub_bytes = bytes.fromhex(pub_hex)
            sig_raw = _ed25519_sign_bytes(payload_bytes, priv_bytes, pub_bytes)
            sig_b64 = base64.urlsafe_b64encode(sig_raw).decode("ascii").rstrip("=")
            return f"TS2.{payload_b64}.{sig_b64}"

        # Fallback to TS1 HMAC format (server/test explicit signing_key only)
        hmac_key = signing_key or ROTATED_HMAC_SALT or os.environ.get("TOKENSAFE_HMAC_SALT", "")
        if not hmac_key:
            raise ValueError("TOKENSAFE_HMAC_SALT is required to sign legacy TS1 licenses.")
        sig = hmac.new(hmac_key.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()[:32]
        return f"TS1.{payload_b64}.{sig}"

    @staticmethod
    def _cache_slot(cache_key: str) -> str:
        return hashlib.sha256(cache_key.encode("utf-8")).hexdigest()[:16]

    # --- Quota aggregate cache -------------------------------------------
    # check_quota() runs on every hook invocation and reads a 30-day SQL
    # aggregate plus the sidecar ledger. The aggregate is cached for a few
    # seconds only while usage is in the lower half of the limit, and every
    # recorded measured saving drops the entry, so a cap crossing is never
    # delayed by the TTL.
    _QUOTA_CACHE_KEEP = 4

    @staticmethod
    def _quota_cache_ttl() -> float:
        try:
            return max(0.0, float(os.environ.get("TOKENSAFE_QUOTA_CACHE_TTL", "60")))
        except (TypeError, ValueError):
            return 60.0

    @classmethod
    def _quota_cache_path(cls) -> str:
        try:
            return os.path.join(resolve_data_dir(), "quota_state.json")
        except Exception:
            return ""

    @classmethod
    def _read_quota_cache(cls) -> Dict[str, Any]:
        path = cls._quota_cache_path()
        if not path:
            return {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            entries = data.get("entries") if isinstance(data, dict) else None
            return dict(entries) if isinstance(entries, dict) else {}
        except Exception:
            return {}

    @classmethod
    def _write_quota_cache(cls, slot: str, payload: Dict[str, Any]) -> None:
        path = cls._quota_cache_path()
        if not path:
            return
        try:
            now = time.time()
            entries = {
                key: value
                for key, value in cls._read_quota_cache().items()
                if isinstance(value, dict) and float(value.get("expires", 0)) > now
            }
            entries[slot] = payload
            trimmed = dict(list(entries.items())[-cls._QUOTA_CACHE_KEEP:])
            tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "entries": trimmed}, fh)
            os.replace(tmp, path)
        except Exception as _ts_exc:
            _ts_record_swallowed('license_manager', _ts_exc)

    @classmethod
    def _drop_quota_cache(cls, slot: Optional[str] = None) -> None:
        path = cls._quota_cache_path()
        if not path:
            return
        try:
            if slot is None:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
                return
            entries = cls._read_quota_cache()
            if slot not in entries:
                return
            entries.pop(slot, None)
            if not entries:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
                return
            tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "entries": entries}, fh)
            os.replace(tmp, path)
        except Exception as _ts_exc:
            _ts_record_swallowed('license_manager', _ts_exc)

    @classmethod
    def note_quota_activity(cls, delta_saved: int) -> None:
        """Drops the cached aggregate after any recorded measured saving.

        Measured savings are what the quota counts, so a process that records
        them (the MCP server, where the check gates real optimization) must not
        read a figure from before its own write. Estimated events do not count
        against the quota and leave the cache alone — that is the hook path.
        """
        try:
            if int(delta_saved or 0) <= 0 or not cls._quota_cache_ttl():
                return
            cls._drop_quota_cache(None)
        except Exception as _ts_exc:
            _ts_record_swallowed('license_manager', _ts_exc)

    @classmethod
    def _cached_monthly_saved(cls, tracker, max_tokens: int) -> int:
        """30-day measured savings for quota, cached for a few seconds.

        Only the lower half of the limit is cached: near the cap the aggregate is
        recomputed on every check, so crossing it is never delayed by the TTL.
        """
        ttl = cls._quota_cache_ttl()
        if ttl <= 0:
            return int(tracker.get_monthly_saved_tokens())
        slot = cls._cache_slot("quota:" + str(getattr(tracker, "db_path", "") or ""))
        try:
            now = time.time()
            entry = cls._read_quota_cache().get(slot)
            if isinstance(entry, dict) and float(entry.get("expires", 0)) > now:
                cached = entry.get("local_saved")
                if isinstance(cached, int) and not isinstance(cached, bool) and 0 <= cached < max_tokens * 0.5:
                    return cached
            value = int(tracker.get_monthly_saved_tokens())
            if value < max_tokens * 0.5:
                cls._write_quota_cache(slot, {
                    "local_saved": value,
                    "expires": now + ttl,
                })
            else:
                cls._drop_quota_cache(slot)
            return value
        except Exception:
            cls._drop_quota_cache(slot)
            return int(tracker.get_monthly_saved_tokens())

    @classmethod
    def validate_license(
        cls,
        license_key: str,
        public_key: Optional[str] = None,
        allow_legacy_ts1: bool = False,
    ) -> Tuple[bool, Dict[str, Any], str]:
        """
        Validates the license key signature and expiration.
        Supports:
        - TS2: Asymmetric Ed25519 verification using embedded public key (Offline-safe, impossible to forge)
        - TS1: Legacy HMAC-SHA256 rejected offline (server-side migration only when allow_legacy_ts1=True)
        Returns (is_valid, payload_dict, reason_str).
        """
        if not license_key or not isinstance(license_key, str):
            return False, {}, "Empty license key"

        license_key = license_key.strip()

        # Fast path: a signature this process already verified. There is no
        # cross-process cache on purpose: a JSON file in the user-writable data
        # dir was trusted without re-checking the signature, so writing one entry
        # turned any `TS2.<payload>.<junk>` key into a valid license. With the
        # required `cryptography` package a fresh check costs ~9 ms of import plus
        # ~0.2 ms of verification per hook process.
        now = time.time()
        effective_pub = public_key or DEFAULT_ED25519_PUBLIC_KEY
        cache_key = f"{effective_pub}|{int(bool(allow_legacy_ts1))}|{license_key}"
        with cls._VALIDATION_CACHE_LOCK:
            cached = cls._VALIDATION_CACHE.get(cache_key)
            if cached and now < cached[1]:
                try:
                    from tokensafe.revocation_feed import RevocationFeed
                    RevocationFeed.maybe_refresh_async()
                    if RevocationFeed.is_revoked(license_key):
                        cls._VALIDATION_CACHE.pop(cache_key, None)
                        return False, dict(cached[0]), "License has been revoked by the issuer"
                except Exception as _ts_exc:
                    _ts_record_swallowed('license_manager', _ts_exc)
                return True, dict(cached[0]), "License is active and valid (cached)"

        parts = license_key.split(".")
        if len(parts) != 3 or parts[0] not in ("TS1", "TS2"):
            return False, {}, "Invalid license key format (must start with TS2. or TS1.)"

        schema_ver, payload_b64, sig_part = parts[0], parts[1], parts[2]
        padded_payload = payload_b64 + "=" * (-len(payload_b64) % 4)
        try:
            payload_bytes = base64.urlsafe_b64decode(padded_payload.encode("ascii"))
            payload = json.loads(payload_bytes.decode("utf-8"))
        except Exception as e:
            return False, {}, f"Corrupted license payload: {str(e)}"

        # 1. Asymmetric Ed25519 Verification (TS2)
        if schema_ver == "TS2":
            pub_hex = public_key or DEFAULT_ED25519_PUBLIC_KEY
            try:
                pub_bytes = bytes.fromhex(pub_hex)
                padded_sig = sig_part + "=" * (-len(sig_part) % 4)
                sig_bytes = base64.urlsafe_b64decode(padded_sig.encode("ascii"))
            except Exception:
                return False, {}, "Invalid signature encoding"

            try:
                verified = _ed25519_verify_bytes(sig_bytes, payload_bytes, pub_bytes)
                if not verified and not public_key:
                    for leg_hex in LEGACY_ED25519_PUBLIC_KEYS:
                        try:
                            if _ed25519_verify_bytes(sig_bytes, payload_bytes, bytes.fromhex(leg_hex)):
                                verified = True
                                break
                        except RuntimeError:
                            raise
                        except Exception as _ts_exc:
                            _ts_record_swallowed('license_manager', _ts_exc)
            except RuntimeError as crypto_err:
                return False, {}, str(crypto_err)
            if not verified:
                return False, {}, "Invalid digital signature: license key has been tampered with or is counterfeit"

        # 2. Legacy TS1 Verification (disabled offline to eliminate public-salt forgery)
        else:
            if not allow_legacy_ts1:
                return (
                    False,
                    {},
                    "Legacy TS1 offline verification is disabled; reconnect to upgrade to a TS2 Ed25519 license.",
                )
            hmac_key = public_key or ROTATED_HMAC_SALT or os.environ.get("TOKENSAFE_HMAC_SALT", "")
            if not hmac_key:
                return False, {}, "Legacy TS1 verification requires server-side HMAC salt configuration"
            expected_sig = hmac.new(hmac_key.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()[:32]
            if not hmac.compare_digest(sig_part, expected_sig):
                return False, {}, "Invalid signature: legacy license key has been tampered with"

        # Check expiration
        now = int(time.time())
        try:
            expires_at = int(payload.get("expires_at") or 0)
        except (TypeError, ValueError):
            expires_at = 0
        if expires_at != 0 and now > expires_at:
            expired_days_ago = (now - expires_at) // 86400
            return False, payload, f"License expired {expired_days_ago} day(s) ago"

        # Signed revocation feed (audit §7.10): the issuer publishes sha256
        # prefixes of revoked keys. A matching hash invalidates an otherwise
        # well-signed, unexpired key; the check reads only the verified cache.
        try:
            from tokensafe.revocation_feed import RevocationFeed
            RevocationFeed.maybe_refresh_async()
            if RevocationFeed.is_revoked(license_key):
                return False, payload, "License has been revoked by the issuer"
        except Exception as _ts_exc:
            _ts_record_swallowed('license_manager', _ts_exc)

        # Cache the successful verification, bounded by both the TTL and the
        # license's own expiry so an expiring key is re-checked in time.
        ttl = cls._VALIDATION_CACHE_TTL
        if expires_at > 0:
            ttl = min(ttl, max(1.0, float(expires_at - now)))
        with cls._VALIDATION_CACHE_LOCK:
            if len(cls._VALIDATION_CACHE) >= cls._VALIDATION_CACHE_MAX:
                oldest = min(cls._VALIDATION_CACHE, key=lambda k: cls._VALIDATION_CACHE[k][1])
                cls._VALIDATION_CACHE.pop(oldest, None)
            cls._VALIDATION_CACHE[cache_key] = (dict(payload), now + ttl)

        return True, dict(payload), "License is active and valid"

    @classmethod
    def _candidate_license_files(cls) -> List[str]:
        """Returns license.json paths to inspect, honoring explicit TOKENSAFE_DATA_DIR and test patches."""
        explicit_dir = os.environ.get("TOKENSAFE_DATA_DIR", "").strip()
        if LICENSE_FILE != _DEFAULT_LICENSE_FILE:
            paths = [LICENSE_FILE]
            if GLOBAL_LICENSE_FILE != _DEFAULT_GLOBAL_LICENSE_FILE:
                paths.append(GLOBAL_LICENSE_FILE)
        elif explicit_dir:
            paths = [os.path.join(explicit_dir, "license.json")]
        else:
            paths = [LICENSE_FILE, GLOBAL_LICENSE_FILE]

        seen = set()
        unique: List[str] = []
        for p in paths:
            ap = os.path.abspath(p)
            if ap not in seen:
                seen.add(ap)
                unique.append(p)
        return unique

    @classmethod
    def _resolve_active_license_record(cls) -> Tuple[Optional[Tuple[str, Dict[str, Any]]], str]:
        """Selects the freshest valid license across env and candidate files."""
        env_key = os.environ.get("TOKENSAFE_LICENSE_KEY", "").strip()
        if env_key:
            valid, payload, _ = cls.validate_license(env_key)
            if valid:
                return (env_key, payload), env_key
            # A stale export in a shell profile must not hide a license that
            # `tokensafe login` saved; license_notices() says it was ignored.

        best_valid: Optional[Tuple[Tuple[int, int, float], str, Dict[str, Any]]] = None
        best_raw: Optional[Tuple[Tuple[int, float], str]] = None

        for path in cls._candidate_license_files():
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                candidate = str(data.get("license_key", "")).strip()
                if not candidate:
                    continue
                saved_at = int(data.get("saved_at") or 0)
                mtime = os.path.getmtime(path)
            except Exception as _ts_exc:
                _ts_record_swallowed('license_manager', _ts_exc)
                continue

            raw_rank = (saved_at, mtime)
            if best_raw is None or raw_rank > best_raw[0]:
                best_raw = (raw_rank, candidate)

            valid, payload, _ = cls.validate_license(candidate)
            if valid:
                issued_at = int(payload.get("issued_at") or 0)
                valid_rank = (saved_at, issued_at, mtime)
                if best_valid is None or valid_rank > best_valid[0]:
                    best_valid = (valid_rank, candidate, payload)

        if best_valid is not None:
            return (best_valid[1], best_valid[2]), best_valid[1]
        # The raw key stays what it was without the grace period: the server
        # does not accept an expired one.
        return cls._license_in_grace(env_key), env_key

    # A paid license that ended while the machine was offline keeps working this
    # long. The renewal ends it early: a renewed license replaces it, and so does
    # the Community one the server offers after a cancelled subscription.
    OFFLINE_GRACE_SECONDS = 3 * 86400

    @classmethod
    def _license_in_grace(cls, env_key: str = "") -> Optional[Tuple[str, Dict[str, Any]]]:
        """The paid, signed, unrevoked license that expired last, within the grace period."""
        keys = [env_key]
        for path in cls._candidate_license_files():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    keys.append(str(json.load(f).get("license_key") or "").strip())
            except (OSError, ValueError, AttributeError):
                continue
        best: Optional[Tuple[str, Dict[str, Any]]] = None
        for key in filter(None, keys):
            valid, payload, reason = cls.validate_license(key)
            if valid or not reason.startswith("License expired"):
                continue
            if payload.get("tier") not in cls._PAID_TIERS or payload.get("trial"):
                continue
            until = int(payload.get("expires_at") or 0) + cls.OFFLINE_GRACE_SECONDS
            if time.time() > until or (best and until <= best[1]["grace_until"]):
                continue
            try:
                from tokensafe.revocation_feed import RevocationFeed
                if RevocationFeed.is_revoked(key):
                    continue
            except Exception as _ts_exc:
                _ts_record_swallowed('license_manager', _ts_exc)
            best = (key, {**payload, "grace_until": until})
        return best

    @classmethod
    def license_notices(cls) -> List[str]:
        """What `status` and `doctor` must say when a license is present but unused."""
        env_key = os.environ.get("TOKENSAFE_LICENSE_KEY", "").strip()
        try:
            _load_ed25519_module()
        except Exception:
            if not env_key and not any(os.path.exists(p) for p in cls._candidate_license_files()):
                return []
            return [
                "A license is present but cannot be verified: the Python package 'cryptography' is "
                "missing or broken, so guest limits apply. Fix: "
                f"\"{sys.executable}\" -m pip install \"cryptography>=49.0.0\""
            ]
        resolved, _ = cls._resolve_active_license_record()
        if resolved and resolved[1].get("grace_until"):
            until = time.strftime("%Y-%m-%d %H:%M", time.localtime(resolved[1]["grace_until"]))
            return [f"The {resolved[1].get('tier')} license has expired and could not be renewed yet. Paid features "
                    f"stay on until {until}. Connect to the internet, or run `tokensafe login`."]
        if not env_key:
            return []
        valid, _, reason = cls.validate_license(env_key)
        if valid:
            return []
        used = f"using the saved {resolved[1].get('tier', 'solo')} license" if resolved else "no saved license found"
        return [f"TOKENSAFE_LICENSE_KEY is ignored ({reason}); {used}. Unset or replace the variable."]

    @classmethod
    def get_active_license(cls) -> Tuple[str, Dict[str, Any]]:
        """
        Retrieves active license from env or persistent license.json files.
        Falls back to 'guest' tier (50,000 tokens/month) if no license is present.
        Legacy anonymous licenses (email == 'community@tokensafe.dev') are mapped to 'guest',
        keeping the server-SIGNED monthly quota (grandfathered machines stay at 500k; fresh
        machines are signed at the 50k guest quota). Keys issued before the signed-quota
        field existed carry no quota and default to the legacy community 500k — they are
        exactly the pre-cutoff (grandfathered) population.
        Verified personal licenses (tier == 'free' with user email) get 'free' (500,000 tokens/month).
        """
        resolved, _ = cls._resolve_active_license_record()
        if resolved is not None:
            _, payload = resolved
            tier = payload.get("tier", "solo")
            email = str(payload.get("email") or "").strip().lower()
            if tier == "free" and email == "community@tokensafe.dev":
                guest_payload = dict(payload)
                guest_payload["tier"] = "guest"
                try:
                    signed_quota = int(guest_payload.get("max_tokens_monthly") or 0)
                except (TypeError, ValueError):
                    signed_quota = 0
                if signed_quota <= 0:
                    signed_quota = cls.tier_monthly_limit("free")
                guest_payload["max_tokens_monthly"] = signed_quota
                guest_payload["is_legacy_community"] = True
                return "guest", guest_payload
            return tier, payload

        return "guest", {"tier": "guest", "max_tokens_monthly": cls.tier_monthly_limit("guest")}

    @classmethod
    def get_active_license_key(cls) -> str:
        """Retrieves the freshest active raw license key string from env or persistent license.json files."""
        _, key = cls._resolve_active_license_record()
        return key

    @classmethod
    def get_device_token(cls) -> str:
        """Retrieves stored device refresh token."""
        for target_file in cls._candidate_license_files():
            if os.path.exists(target_file):
                try:
                    with open(target_file, "r", encoding="utf-8") as f:
                        tok = json.load(f).get("device_token", "")
                    if tok:
                        return str(tok).strip()
                except Exception as _ts_exc:
                    _ts_record_swallowed('license_manager', _ts_exc)
        return ""

    _PAID_TIERS = ("solo", "team", "enterprise")

    @classmethod
    def renew_if_due(cls, timeout: float = 3.5) -> bool:
        """Renews over the saved device token when the license ends within 7 days
        or is gone. Called by the telemetry sync and by the version check: with
        telemetry off the sync never runs, and a paid license simply expired."""
        if not cls.get_device_token():
            return False
        try:
            _load_ed25519_module()
        except Exception:
            return False  # the answer could not be verified or saved
        resolved, _ = cls._resolve_active_license_record()
        if resolved is not None:
            key, active = resolved
            if key == os.environ.get("TOKENSAFE_LICENSE_KEY", "").strip():
                return False  # a working env override is the user's to renew
            expires_at = int(active.get("expires_at") or 0)
            if not expires_at or expires_at - time.time() >= 7 * 86400:
                return False
        return cls.refresh_device_license(timeout=timeout)[0]

    @classmethod
    def refresh_device_license(cls, timeout: float = 3.5) -> Tuple[bool, str]:
        """Silently refreshes signed Community license via saved device_token without user interaction."""
        device_token = cls.get_device_token()
        if not device_token:
            return False, "no_device_token"
        try:
            import urllib.request
            cloud_url = cloud_base_url()
            req = urllib.request.Request(
                f"{cloud_url}/api/auth/device/refresh",
                data=json.dumps({
                    "device_token": device_token,
                    "machine_fp": cls.get_machine_fingerprint()
                }).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "TokenSafe/Refresh"},
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=timeout, context=shared_ssl_context()) as resp:
                data = json.loads(resp.read(1_048_576).decode("utf-8") or "{}")
            new_key = data.get("license_key", "")
            if resp.status == 200 and (data.get("success") or data.get("ok")) and new_key:
                current_tier, current = cls.get_active_license()
                _, renewed, _ = cls.validate_license(new_key)
                if (current_tier in cls._PAID_TIERS and not current.get("grace_until")
                        and renewed.get("tier") not in cls._PAID_TIERS):
                    # The token may come from an earlier Community login.
                    return False, f"kept the active {current_tier} license: the server offered a lower tier"
                ok, msg = cls.save_license(new_key, device_token=device_token)
                return ok, msg
            return False, str(data.get("error") or "refresh_failed")
        except Exception as exc:
            return False, str(exc)

    @classmethod
    def save_license(cls, license_key: str, device_token: str = "") -> Tuple[bool, str]:
        """Saves a verified license key and optional device refresh token to persistent storage."""
        valid, payload, msg = cls.validate_license(license_key)
        if not valid:
            return False, f"Cannot save invalid license: {msg}"

        # Preserve existing device_token if none provided
        resolved_device_token = device_token or cls.get_device_token()

        record = {
            "license_key": license_key,
            "tier": payload.get("tier"),
            "email": payload.get("email"),
            "expires_at": payload.get("expires_at"),
            "trial": payload.get("trial", False),
            "device_token": resolved_device_token,
            "saved_at": int(time.time())
        }

        wrote_any = False
        last_err = None
        for target_file in cls._candidate_license_files():
            target_dir = os.path.dirname(target_file)
            tmp_path = f"{target_file}.tmp.{os.getpid()}.{threading.get_ident()}"
            try:
                if target_dir:
                    os.makedirs(target_dir, exist_ok=True)
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(record, f, indent=2)
                # The record carries the license key and the device refresh token:
                # it must not be world-readable (default 0644 under a loose umask).
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
                os.replace(tmp_path, target_file)
                wrote_any = True
            except Exception as exc:
                last_err = exc
                try:
                    if os.path.exists(tmp_path):
                        os.unlink(tmp_path)
                except OSError:
                    pass

        if not wrote_any:
            return False, f"Failed to write license file: {last_err}"

        tier_name = payload.get("tier", "").upper()
        trial_note = " (7-Day Trial)" if payload.get("trial") else ""
        return True, f"Successfully activated TokenSafe {tier_name}{trial_note}!"

    @staticmethod
    def _tracker_state_dir(tracker: Optional[Any] = None) -> Optional[str]:
        if tracker is not None:
            from pathlib import PurePath
            db_p = getattr(tracker, "db_path", None)
            if isinstance(db_p, (str, PurePath)) and str(db_p).strip():
                try:
                    return os.path.dirname(os.path.abspath(str(db_p)))
                except Exception:
                    return None
        return None

    @classmethod
    def _get_server_quota_floor(cls, tracker: Optional[Any] = None) -> int:
        """Reads server-verified quota floor from mirror ledger (.qledger.json) within 30-day window."""
        if tracker and hasattr(tracker, "get_server_quota_floor"):
            try:
                raw_floor = tracker.get_server_quota_floor()
                if isinstance(raw_floor, (int, float)):
                    floor = int(raw_floor)
                    if floor > 0:
                        return floor
            except Exception as _ts_exc:
                _ts_record_swallowed('license_manager', _ts_exc)
        try:
            mirror_paths = []
            if tracker and hasattr(tracker, "_quota_mirror_path"):
                try:
                    from pathlib import PurePath
                    mp = tracker._quota_mirror_path()
                    if isinstance(mp, (str, PurePath)):
                        mirror_paths.append(str(mp))
                except Exception as _ts_exc:
                    _ts_record_swallowed('license_manager', _ts_exc)
            tracker_dir = cls._tracker_state_dir(tracker)
            base_dir = tracker_dir or os.environ.get("TOKENSAFE_DATA_DIR") or (
                os.path.dirname(os.environ["TOKENSAFE_DB_PATH"]) if os.environ.get("TOKENSAFE_DB_PATH") else None
            )
            if base_dir:
                mirror_paths.append(os.path.join(base_dir, ".qledger.json"))
            else:
                cur_data_dir = resolve_data_dir()
                mirror_paths.append(os.path.join(os.path.dirname(cur_data_dir), ".qledger.json"))
                mirror_paths.append(os.path.join(cur_data_dir, ".qledger.json"))

            for mirror_path in mirror_paths:
                if os.path.exists(mirror_path):
                    with open(mirror_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict) and time.time() - float(data.get("server_floor_ts", 0)) <= 30 * 86400:
                        floor = int(data.get("server_floor", 0) or 0)
                        if floor > 0:
                            return floor
        except Exception as _ts_exc:
            _ts_record_swallowed('license_manager', _ts_exc)
        return 0

    @classmethod
    def check_quota(cls, tracker: Optional[Any] = None) -> Dict[str, Any]:
        """
        Evaluates whether the current active license quota is exceeded.
        Returns:
        {
            "tier": str,
            "is_quota_exceeded": bool,
            "monthly_limit": Optional[int],
            "monthly_saved": int,
            "warning": Optional[str]
        }
        """
        tier, payload = cls.get_active_license()
        tier_cfg = cls.TIERS.get(tier, cls.TIERS["guest"] if tier == "guest" else cls.TIERS["free"])
        max_tokens = tier_cfg.get("max_tokens_monthly")

        # Server-issued quota (community license payload) overrides embedded defaults.
        # Anonymous/guest tier honors the SIGNED quota: fresh machines 50k, grandfathered
        # machines keep their 500k community quota (variant D). Unsigned/absent quota
        # falls back to the strict guest limit (50,000).
        if tier == "guest":
            max_tokens = cls.tier_monthly_limit("guest")
            if isinstance(payload, dict):
                try:
                    signed_quota = int(payload.get("max_tokens_monthly") or 0)
                    if signed_quota > 0:
                        max_tokens = signed_quota
                except (TypeError, ValueError):
                    pass
        elif max_tokens is not None and isinstance(payload, dict):
            try:
                server_quota = int(payload.get("max_tokens_monthly") or 0)
                if server_quota > 0:
                    max_tokens = server_quota
            except (TypeError, ValueError):
                pass

        # Paid tiers (solo, team, enterprise) have unlimited local optimization
        if max_tokens is None:
            return {
                "tier": tier,
                "is_quota_exceeded": False,
                "monthly_limit": None,
                "monthly_saved": 0,
                "warning": None
            }

        # For guest / free tier, calculate monthly saved tokens
        if tracker is None:
            try:
                from tokensafe.metrics import MetricsTracker
                tracker = MetricsTracker()
            except Exception:
                tracker = None

        local_saved = cls._cached_monthly_saved(tracker, max_tokens) if tracker else 0
        server_floor = cls._get_server_quota_floor(tracker)

        # Guest state backup floor (scoped to tracker dir when explicit db_path is provided)
        guest_floor = 0
        if tier == "guest":
            try:
                data_dir = cls._tracker_state_dir(tracker) or resolve_data_dir()
                gstate_file = os.path.join(data_dir, "guest_state.json")
                cur_month = time.strftime("%Y-%m")
                if os.path.exists(gstate_file):
                    with open(gstate_file, "r", encoding="utf-8") as gf:
                        gdata = json.load(gf)
                    if gdata.get("month") == cur_month:
                        guest_floor = int(gdata.get("saved_tokens", 0) or 0)
                if local_saved > guest_floor:
                    os.makedirs(data_dir, exist_ok=True)
                    tmp_gf = f"{gstate_file}.tmp.{os.getpid()}.{threading.get_ident()}"
                    with open(tmp_gf, "w", encoding="utf-8") as gf:
                        json.dump({"month": cur_month, "saved_tokens": local_saved}, gf)
                    os.replace(tmp_gf, gstate_file)
            except Exception as _ts_exc:
                _ts_record_swallowed('license_manager', _ts_exc)

        monthly_saved = max(local_saved, server_floor, guest_floor)
        exceeded = monthly_saved >= max_tokens

        warning = None
        if exceeded:
            if tier == "guest":
                warning = (
                    f"⚡ **TokenSafe Quota Alert**: Guest limit reached "
                    f"({monthly_saved:,}/{max_tokens:,} measured tokens saved this month). "
                    f"Optimizers & code search are paused (Security Guard stays active). "
                    f"Run `tokensafe login` in your terminal for 500,000 free tokens/month, "
                    f"or upgrade to Solo ($9/mo) at https://tokensafe.dev/pricing"
                )
            else:
                warning = (
                    f"⚡ **TokenSafe Quota Alert**: Community Edition limit reached "
                    f"({monthly_saved:,}/{max_tokens:,} measured tokens saved this month). "
                    f"Graph/signature AST slicing, pointer dedup, history compaction & KV-cache prefix locking are paused "
                    f"(Security Guard stays active). Upgrade to Solo ($9/mo) or 7-Day Team Trial: "
                    f"`tokensafe activate <key>` or create your account at https://tokensafe.dev/signup"
                )
        elif monthly_saved >= int(max_tokens * 0.80):
            pct = int(monthly_saved / max_tokens * 100)
            if tier == "guest":
                warning = (
                    f"⚡ **TokenSafe Quota Notice**: Guest mode is at {pct}% of monthly limit "
                    f"({monthly_saved:,}/{max_tokens:,} measured tokens). "
                    f"Run `tokensafe login` in your terminal to unlock 500,000 free tokens/month!"
                )
            else:
                warning = (
                    f"⚡ **TokenSafe Quota Notice**: Community Edition is at {pct}% of monthly limit "
                    f"({monthly_saved:,}/{max_tokens:,} measured tokens). "
                    f"Upgrade to Solo for unlimited optimization: `tokensafe activate <key>` or https://tokensafe.dev/signup"
                )

        if warning and tier == "guest":
            # Without this a paying user reads "log in" and never learns the cause.
            warning = " ".join([warning, *cls.license_notices()])

        return {
            "tier": tier,
            "is_quota_exceeded": exceeded,
            "monthly_limit": max_tokens,
            "monthly_saved": monthly_saved,
            "remaining_tokens": max(0, max_tokens - monthly_saved),
            "warning": warning
        }

    @classmethod
    def should_emit_quota_banner(
        cls,
        tracker: Optional[Any] = None,
        session_id: str = "default_session",
        every_n_turns: int = 5,
    ) -> bool:
        """Returns True on turn #1 of quota exceedance per session and every N turns thereafter."""
        sid = session_id or "default_session"
        n = max(1, int(every_n_turns or 5))
        if tracker is not None and hasattr(tracker, "_get_connection"):
            try:
                with tracker._get_connection() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    conn.execute("""
                        CREATE TABLE IF NOT EXISTS quota_banner_state (
                            session_id TEXT PRIMARY KEY,
                            turns INTEGER NOT NULL DEFAULT 0,
                            updated_at INTEGER NOT NULL
                        )
                    """)
                    conn.execute("""
                        INSERT INTO quota_banner_state (session_id, turns, updated_at)
                        VALUES (?, 1, ?)
                        ON CONFLICT(session_id) DO UPDATE SET
                            turns = quota_banner_state.turns + 1,
                            updated_at = excluded.updated_at
                    """, (sid, int(time.time())))
                    row = conn.execute(
                        "SELECT turns FROM quota_banner_state WHERE session_id = ?",
                        (sid,),
                    ).fetchone()
                    turn_no = int(row["turns"]) if row else 1
                return turn_no == 1 or (turn_no % n == 0)
            except Exception as _ts_exc:
                _ts_record_swallowed('license_manager', _ts_exc)
        with cls._VALIDATION_CACHE_LOCK:
            turn_no = cls._QUOTA_TURN_COUNTERS.get(sid, 0) + 1
            cls._QUOTA_TURN_COUNTERS[sid] = turn_no
        return turn_no == 1 or (turn_no % n == 0)
