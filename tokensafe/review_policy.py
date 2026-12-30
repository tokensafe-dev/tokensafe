"""Policy, entitlement gating, and shadow ROI ledger for TokenSafe Review Gatekeeper.

Team / Enterprise tier only:
  - Uses Ed25519-signed license tiers via ``LicenseManager.get_active_license()``.
  - Optional signed license payload flag ``review_gatekeeper`` overrides tier default.
  - Operator env ``TOKENSAFE_REVIEW_DISABLED=1`` disables the gate fail-closed.

Default mode is ``dry_run`` (shadow mode) with ``auto_merge_tier0: false`` so teams
observe Tier 0/1/2 classifications and time saved before turning on ``enforce``.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import copy
import ipaddress
import json
import os
import re
import socket
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.atomic_io import write_atomic, write_text_atomic
from tokensafe.oumv_home import file_write_lock
from tokensafe.review_safety import append_jsonl_secure

TEAM_TIERS = frozenset({"team", "enterprise"})
VALID_MODES = frozenset({"dry_run", "enforce"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})

DEFAULT_CRITICAL_PATHS: Tuple[str, ...] = (
    "auth",
    "billing",
    "payment",
    "stripe",
    "checkout",
    "purchase",
    "subscription",
    "storekit",
    "revenuecat",
    "entitlement",
    "iap",
    "migration",
    "migrations",
    "schema",
    "security",
    "permission",
    "rbac",
    "acl",
    ".github/workflows",
    ".tokensafe/review.json",
    "secret",
)

DEFAULT_CONFIG: Dict[str, Any] = {
    "mode": "dry_run",
    "auto_merge_tier0": False,
    "base_branch": "main",
    "max_pre_review_loops": 2,
    "critical_paths": list(DEFAULT_CRITICAL_PATHS),
    "god_node_top_n": 10,
    "tier0_max_score": 20,
    "tier1_max_score": 55,
    "test_command": "",
    "test_timeout_seconds": 120,
    "check_ci": True,
    "rollout": {
        "stage": "report",
        "probation_clean_tier0": 10,
        "approval_requires_codeowner": True,
        "freeze": False,
        "freeze_reason": "",
        "legacy_full_migrated": False,
    },
    "outcomes": {
        "window_days": 7,
        "hotfix_window_days": 14,
        "incident_labels": ["incident", "sev1", "sev2", "security"],
        "revert_patterns": ["^revert\\b", "this reverts commit"],
    },
    "roi": {"min_sample": 30, "baseline": "tier_1_2"},
    "audit": {
        "enabled": True,
        "cloud": True,
        "retention_days": 400,
        "sink": {
            "url": "",
            "token_env": "TOKENSAFE_AUDIT_TOKEN",
            "format": "jsonl",
            "batch": 50,
        },
    },
    "routing": {
        "enabled": False,
        "max_reviewers": 2,
        "load_balance": True,
        "exclude_bots": True,
    },
    "rules": {
        "packs": ["migrations", "dependencies", "openapi", "network", "license"],
        "overrides": {},
    },
    "fix": {"enabled": False, "allow_tier2": False},
    "platforms": {
        "github": {"enabled": True},
        "gitlab": {"enabled": False, "base_url": "", "token_env": "GITLAB_TOKEN"},
    },
    "semantic_critic": {
        "enabled": False,
        "max_bundle_tokens": 4000,
    },
}

_EST_MINUTES_BY_TIER = {
    "tier_0": 15,
    "tier_1": 8,
    "tier_2": 0,
}


def _env_disabled() -> bool:
    raw = (os.environ.get("TOKENSAFE_REVIEW_DISABLED") or "").strip().lower()
    return raw in _TRUTHY


def _normalize_mode(value: Any, default: str = "dry_run") -> str:
    norm = str(value or "").strip().lower().replace("-", "_")
    if norm in VALID_MODES:
        return norm
    return default


def _coerce_int(value: Any, default: int, minimum: int = 0) -> int:
    """Tolerate malformed repo config: a bad value falls back, never raises."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = int(default)
    return max(minimum, parsed)


def _env_allow_downgrade() -> bool:
    raw = (os.environ.get("TOKENSAFE_REVIEW_MODE_ALLOW_DOWNGRADE") or "").strip().lower()
    return raw in _TRUTHY


_TOKEN_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_BLOCKED_TOKEN_ENV_RE = re.compile(
    r"(?:OPENAI|ANTHROPIC|GEMINI|DEEPSEEK|AWS_|AZURE_|GCP_|GOOGLE_|STRIPE|CLERK|"
    r"DATABASE|POSTGRES|MYSQL|MONGO|REDIS|NPM_TOKEN|PYPI|PRIVATE_KEY|SIGNING_KEY|"
    r"ENCRYPTION_KEY|MASTER_KEY|HMAC_SALT|LICENSE_KEY|PROXY_TOKEN|WEBHOOK_SECRET|"
    r"PASSWORD|PASSWD|SECRET_KEY|ACCESS_KEY|SESSION_SECRET|COOKIE)",
    re.IGNORECASE,
)
_BLOCKED_OUTBOUND_HOSTS = frozenset({
    "localhost", "127.0.0.1", "0.0.0.0", "::1", "169.254.169.254", "metadata.google.internal",
})


def allow_repo_external_sinks() -> bool:
    raw = (os.environ.get("TOKENSAFE_REVIEW_ALLOW_REPO_EXTERNAL_SINKS") or "").strip().lower()
    return raw in _TRUTHY


_ALLOWED_TOKEN_ENV_EXACT = frozenset({"TOKENSAFE_AUDIT_TOKEN", "GITLAB_TOKEN"})
_ALLOWED_TOKEN_ENV_RE = re.compile(
    r"^(?:(?:TOKENSAFE|REVIEW|AUDIT|SIEM|GITLAB|CI)_[A-Z0-9_]*(?:TOKEN|KEY|SECRET|AUTH)"
    r"|[A-Z0-9_]*(?:GH|GITHUB|GITLAB)[A-Z0-9_]*(?:TOKEN|PAT))$"
)


def is_safe_token_env(name: str) -> bool:
    """True when `name` is an explicit audit/VCS env var and not a high-risk secret key."""
    candidate = str(name or "").strip()
    if not _TOKEN_ENV_NAME_RE.fullmatch(candidate):
        return False
    if _BLOCKED_TOKEN_ENV_RE.search(candidate):
        return False
    if candidate in _ALLOWED_TOKEN_ENV_EXACT:
        return True
    return bool(_ALLOWED_TOKEN_ENV_RE.fullmatch(candidate))


def _is_public_ip(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_unspecified
        or ip.is_multicast
    )


def _parse_ipv4_flexible(host: str) -> Optional[ipaddress.IPv4Address]:
    """Parse standard, shorthand (127.1), decimal, octal (0177.0.0.1), or hex (0x7f.0.0.1) IPv4."""
    text = str(host or "").strip().rstrip(".")
    if not text:
        return None
    parts = text.split(".")
    if not (1 <= len(parts) <= 4):
        return None
    vals: List[int] = []
    for part in parts:
        if not part:
            return None
        try:
            if part.lower().startswith("0x"):
                if not re.fullmatch(r"0[xX][0-9a-fA-F]+", part):
                    return None
                val = int(part, 16)
            elif len(part) > 1 and part.startswith("0"):
                if not re.fullmatch(r"0[0-7]+", part):
                    return None
                val = int(part, 8)
            else:
                if not part.isdigit():
                    return None
                val = int(part, 10)
        except ValueError:
            return None
        if val < 0:
            return None
        vals.append(val)
    if len(vals) == 1:
        if vals[0] > 0xFFFFFFFF:
            return None
        return ipaddress.IPv4Address(vals[0])
    for v in vals[:-1]:
        if v > 255:
            return None
    rem_bits = 8 * (5 - len(vals))
    if vals[-1] >= (1 << rem_bits):
        return None
    num = 0
    for i, v in enumerate(vals[:-1]):
        num |= v << (8 * (3 - i))
    num |= vals[-1]
    return ipaddress.IPv4Address(num)


def validate_outbound_url(
    url: str,
    *,
    allow_http_loopback: bool = False,
    require_public: bool = True,
) -> Tuple[bool, str]:
    """Validate an outbound review/audit URL before sending credentials or requests."""
    raw = str(url or "").strip()
    if not raw:
        return False, "empty URL"
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return False, "malformed URL"
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if scheme not in ("http", "https") or not host:
        return False, "URL must use http:// or https:// with a valid host"
    if parsed.username or parsed.password or "@" in (parsed.netloc or ""):
        return False, "URL must not embed userinfo"

    parsed_ip: Optional[ipaddress._BaseAddress] = None
    try:
        parsed_ip = ipaddress.ip_address(host)
    except ValueError:
        parsed_ip = _parse_ipv4_flexible(host)

    is_loopback_host = host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost")
    if not is_loopback_host and parsed_ip is not None:
        eff_ip = getattr(parsed_ip, "ipv4_mapped", None) or parsed_ip
        is_loopback_host = eff_ip.is_loopback

    allow_insecure = (os.environ.get("TOKENSAFE_REVIEW_ALLOW_INSECURE_HTTP") or "").strip().lower() in _TRUTHY
    if scheme == "http" and not allow_insecure and not (allow_http_loopback and is_loopback_host):
        return False, "URL must use https://"

    allow_private = (os.environ.get("TOKENSAFE_REVIEW_ALLOW_PRIVATE_URLS") or "").strip().lower() in _TRUTHY
    if require_public and not allow_private:
        if host in _BLOCKED_OUTBOUND_HOSTS or host.endswith(".local") or host.endswith(".internal"):
            return False, f"refusing internal or metadata host '{host}'"
        if parsed_ip is not None:
            if not _is_public_ip(parsed_ip):
                return False, f"refusing non-public IP address '{host}'"
        else:
            try:
                infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
                for info in infos:
                    addr_str = info[4][0]
                    try:
                        resolved_ip = ipaddress.ip_address(addr_str)
                    except ValueError:
                        continue
                    if not _is_public_ip(resolved_ip):
                        return False, f"refusing host '{host}' resolving to non-public IP '{addr_str}'"
            except OSError:
                # Offline/unresolvable hostnames are pinned and re-checked by _safe_opener at connect time.
                pass
    return True, ""


def _trusted_platforms_path() -> str:
    from tokensafe.oumv_home import tokensafe_home

    return os.path.join(tokensafe_home(), "trusted_review_platforms.json")


def _load_trusted_platforms() -> Dict[str, Any]:
    path = _trusted_platforms_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def record_trusted_platform(workspace: str, platform: str, base_url: str, token_env: str) -> None:
    """Record a user-configured platform binding outside the repository."""
    if not workspace or platform not in ("github", "gitlab"):
        return
    ws_key = os.path.realpath(os.path.abspath(workspace))
    data = _load_trusted_platforms()
    per_ws = data.get(ws_key) if isinstance(data.get(ws_key), dict) else {}
    per_ws[platform] = {
        "base_url": str(base_url or "").strip().rstrip("/"),
        "token_env": str(token_env or "").strip(),
    }
    data[ws_key] = per_ws
    try:
        write_text_atomic(
            _trusted_platforms_path(),
            json.dumps(data, indent=2, sort_keys=True) + "\n",
            mode=0o600,
        )
    except OSError:
        pass


def clear_trusted_platform(workspace: str, platform: str) -> None:
    ws_key = os.path.realpath(os.path.abspath(workspace))
    data = _load_trusted_platforms()
    per_ws = data.get(ws_key)
    if isinstance(per_ws, dict) and platform in per_ws:
        per_ws.pop(platform, None)
        if not per_ws:
            data.pop(ws_key, None)
        try:
            write_text_atomic(
                _trusted_platforms_path(),
                json.dumps(data, indent=2, sort_keys=True) + "\n",
                mode=0o600,
            )
        except OSError:
            pass


def is_trusted_platform(workspace: str, platform: str, base_url: str, token_env: str) -> bool:
    """True when (base_url, token_env) matches a user-approved Panel binding."""
    ws_key = os.path.realpath(os.path.abspath(workspace))
    entry = (_load_trusted_platforms().get(ws_key) or {}).get(platform)
    if not isinstance(entry, dict):
        return False
    return (
        str(entry.get("base_url") or "").strip().rstrip("/") == str(base_url or "").strip().rstrip("/")
        and str(entry.get("token_env") or "").strip() == str(token_env or "").strip()
    )


def check_access() -> Dict[str, Any]:
    """Check whether the active license entitles the Review Gatekeeper feature."""
    if _env_disabled():
        return {
            "allowed": False,
            "tier": "disabled",
            "reason": "Review Gatekeeper is disabled by TOKENSAFE_REVIEW_DISABLED.",
        }

    from tokensafe.license_manager import LicenseManager

    try:
        tier, payload = LicenseManager.get_active_license()
    except Exception:
        tier, payload = "guest", {}

    norm_tier = str(tier or "guest").strip().lower() or "guest"
    payload = payload if isinstance(payload, dict) else {}

    if "review_gatekeeper" in payload:
        allowed = bool(payload.get("review_gatekeeper"))
    else:
        allowed = norm_tier in TEAM_TIERS

    if not allowed:
        return {
            "allowed": False,
            "tier": norm_tier,
            "is_trial": bool(payload.get("is_trial", False)),
            "reason": (
                f"Review Gatekeeper & Risk Router requires a TokenSafe Team or Enterprise license "
                f"(active tier: '{norm_tier}'). Start a 7-day Team trial or upgrade via 'tokensafe activate <key>'."
            ),
        }

    return {
        "allowed": True,
        "tier": norm_tier,
        "is_trial": bool(payload.get("is_trial", False)),
        "reason": "ok",
    }


def config_path(workspace: str) -> str:
    return os.path.join(os.path.abspath(workspace or "."), ".tokensafe", "review.json")


def state_path(workspace: str) -> str:
    return os.path.join(os.path.abspath(workspace or "."), ".tokensafe", "review_state.json")


def history_path(workspace: str) -> str:
    return os.path.join(os.path.abspath(workspace or "."), ".tokensafe", "review_history.jsonl")


def _deep_merge_config(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge_config(merged[k], v)
        elif v is not None:
            merged[k] = copy.deepcopy(v)
    return merged


def _fail_closed_config(source: str = "corrupt", reason: str = "corrupt or unreadable .tokensafe/review.json") -> Dict[str, Any]:
    """Return a fail-closed enforce/frozen policy when policy JSON is corrupt or unreadable."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "enforce"
    cfg["auto_merge_tier0"] = False
    cfg["rollout"]["freeze"] = True
    cfg["rollout"]["freeze_reason"] = reason
    effective = _normalize_config(cfg)
    effective["mode"] = "enforce"
    effective["auto_merge_tier0"] = False
    effective["rollout"]["freeze"] = True
    effective["rollout"]["freeze_reason"] = reason
    effective["policy_source"] = source
    effective["corrupt_policy"] = True
    effective["policy_error"] = reason
    return effective


def _normalize_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Coerce an arbitrary config dict into the effective, safe shape."""
    from tokensafe.review_contracts import STAGES, canonical_policy_hash

    cfg = _deep_merge_config(DEFAULT_CONFIG, cfg)
    repo_mode = _normalize_mode(cfg.get("mode"), "dry_run")
    env_mode = (os.environ.get("TOKENSAFE_REVIEW_MODE") or "").strip().lower().replace("-", "_")
    if env_mode in VALID_MODES:
        # The environment may tighten (dry_run -> enforce) but must not silently
        # downgrade a repo that declared enforce; operators need the explicit
        # TOKENSAFE_REVIEW_MODE_ALLOW_DOWNGRADE escape hatch.
        if repo_mode == "enforce" and env_mode == "dry_run" and not _env_allow_downgrade():
            cfg["mode"] = repo_mode
        else:
            cfg["mode"] = env_mode
    else:
        cfg["mode"] = repo_mode

    cfg["auto_merge_tier0"] = bool(cfg.get("auto_merge_tier0", False))
    cfg["max_pre_review_loops"] = _coerce_int(cfg.get("max_pre_review_loops", 2), 2, 1)
    cfg["god_node_top_n"] = _coerce_int(cfg.get("god_node_top_n", 10), 10, 1)
    cfg["tier0_max_score"] = _coerce_int(cfg.get("tier0_max_score", 20), 20, 0)
    cfg["tier1_max_score"] = max(
        cfg["tier0_max_score"] + 1,
        _coerce_int(cfg.get("tier1_max_score", 55), 55, 1),
    )
    cfg["test_command"] = str(cfg.get("test_command") or "").strip()
    cfg["test_timeout_seconds"] = _coerce_int(cfg.get("test_timeout_seconds", 120), 120, 10)
    cfg["check_ci"] = bool(cfg.get("check_ci", True))
    # Opt-in key, absent from DEFAULT_CONFIG so existing policy hashes do not move.
    if "oumv_verify" in cfg:
        raw_ov = cfg["oumv_verify"]
        if isinstance(raw_ov, str) and raw_ov.strip().lower() == "auto":
            cfg["oumv_verify"] = "auto"
        else:
            cfg["oumv_verify"] = bool(raw_ov)

    rollout = cfg.get("rollout") if isinstance(cfg.get("rollout"), dict) else {}
    stage = str(rollout.get("stage") or "report").strip().lower()
    if stage not in STAGES:
        stage = "report"
    explicit_stage = bool(cfg.pop("_explicit_rollout_stage", False))
    legacy_full = bool(cfg.get("auto_merge_tier0")) and stage == "report" and not explicit_stage
    if legacy_full:
        # 5.0/5.1 teams that already enabled auto-merge keep the previous
        # behaviour; the flag is surfaced so the UI can ask for a re-confirmation.
        stage = "full"
    env_freeze = (os.environ.get("TOKENSAFE_REVIEW_FREEZE") or "").strip().lower()
    cfg["rollout"] = {
        "stage": stage,
        "probation_clean_tier0": _coerce_int(rollout.get("probation_clean_tier0", 10), 10, 0),
        "approval_requires_codeowner": bool(rollout.get("approval_requires_codeowner", True)),
        "freeze": bool(rollout.get("freeze", False)) or env_freeze in _TRUTHY,
        "freeze_reason": str(rollout.get("freeze_reason") or "").strip(),
        "legacy_full_migrated": bool(rollout.get("legacy_full_migrated", False)) or legacy_full,
    }

    outcomes = cfg.get("outcomes") if isinstance(cfg.get("outcomes"), dict) else {}
    labels = outcomes.get("incident_labels")
    patterns = outcomes.get("revert_patterns")
    cfg["outcomes"] = {
        "window_days": _coerce_int(outcomes.get("window_days", 7), 7, 1),
        "hotfix_window_days": _coerce_int(outcomes.get("hotfix_window_days", 14), 14, 1),
        "incident_labels": [str(x).strip().lower() for x in labels if str(x).strip()]
        if isinstance(labels, list)
        else list(DEFAULT_CONFIG["outcomes"]["incident_labels"]),
        "revert_patterns": [str(x) for x in patterns if str(x).strip()]
        if isinstance(patterns, list)
        else list(DEFAULT_CONFIG["outcomes"]["revert_patterns"]),
    }

    roi = cfg.get("roi") if isinstance(cfg.get("roi"), dict) else {}
    baseline = str(roi.get("baseline") or "tier_1_2").strip().lower()
    cfg["roi"] = {
        "min_sample": _coerce_int(roi.get("min_sample", 30), 30, 1),
        "baseline": baseline if baseline in ("tier_1_2", "pre_enforce") else "tier_1_2",
    }

    audit = cfg.get("audit") if isinstance(cfg.get("audit"), dict) else {}
    sink = audit.get("sink") if isinstance(audit.get("sink"), dict) else {}
    fmt = str(sink.get("format") or "jsonl").strip().lower()
    cfg["audit"] = {
        "enabled": bool(audit.get("enabled", True)),
        "cloud": bool(audit.get("cloud", True)),
        "retention_days": _coerce_int(audit.get("retention_days", 400), 400, 1),
        "sink": {
            "url": str(sink.get("url") or "").strip(),
            "token_env": str(sink.get("token_env") or "TOKENSAFE_AUDIT_TOKEN").strip(),
            "format": fmt if fmt in ("jsonl", "cef") else "jsonl",
            "batch": _coerce_int(sink.get("batch", 50), 50, 1),
        },
    }

    routing = cfg.get("routing") if isinstance(cfg.get("routing"), dict) else {}
    cfg["routing"] = {
        "enabled": bool(routing.get("enabled", False)),
        "max_reviewers": _coerce_int(routing.get("max_reviewers", 2), 2, 1),
        "load_balance": bool(routing.get("load_balance", True)),
        "exclude_bots": bool(routing.get("exclude_bots", True)),
    }

    rules = cfg.get("rules") if isinstance(cfg.get("rules"), dict) else {}
    packs = rules.get("packs")
    overrides = rules.get("overrides")
    cfg["rules"] = {
        "packs": [str(x).strip() for x in packs if str(x).strip()]
        if isinstance(packs, list)
        else list(DEFAULT_CONFIG["rules"]["packs"]),
        "overrides": dict(overrides) if isinstance(overrides, dict) else {},
    }

    fix = cfg.get("fix") if isinstance(cfg.get("fix"), dict) else {}
    cfg["fix"] = {
        "enabled": bool(fix.get("enabled", False)),
        "allow_tier2": bool(fix.get("allow_tier2", False)),
    }

    platforms = cfg.get("platforms") if isinstance(cfg.get("platforms"), dict) else {}
    github = platforms.get("github") if isinstance(platforms.get("github"), dict) else {}
    gitlab = platforms.get("gitlab") if isinstance(platforms.get("gitlab"), dict) else {}
    # Repository identity is optional: a config without a binding keeps exactly
    # the old shape, so policy hashes of existing repos do not move.
    github_entry: Dict[str, Any] = {"enabled": bool(github.get("enabled", True))}
    repo_slug = str(github.get("repo") or "").strip()
    if repo_slug:
        github_entry["repo"] = repo_slug
    installation = _coerce_int(github.get("installation_id", 0), 0, 0)
    if installation:
        github_entry["installation_id"] = installation
    github_token_env = str(github.get("token_env") or "").strip()
    if github_token_env:
        github_entry["token_env"] = github_token_env
    gitlab_entry: Dict[str, Any] = {
        "enabled": bool(gitlab.get("enabled", False)),
        "base_url": str(gitlab.get("base_url") or "").strip().rstrip("/"),
        "token_env": str(gitlab.get("token_env") or "GITLAB_TOKEN").strip(),
    }
    gitlab_project = str(gitlab.get("project") or "").strip().strip("/")
    if gitlab_project:
        gitlab_entry["project"] = gitlab_project
    gitlab_project_id = _coerce_int(gitlab.get("project_id", 0), 0, 0)
    if gitlab_project_id:
        gitlab_entry["project_id"] = gitlab_project_id
    cfg["platforms"] = {"github": github_entry, "gitlab": gitlab_entry}

    raw_critic = cfg.get("semantic_critic")
    if not isinstance(raw_critic, dict):
        raw_critic = copy.deepcopy(DEFAULT_CONFIG["semantic_critic"])
    critic: Dict[str, Any] = {
        "enabled": bool(raw_critic.get("enabled", False)),
        "max_bundle_tokens": _coerce_int(raw_critic.get("max_bundle_tokens", 4000), 4000, 500),
    }
    # The critic is hosted-only; legacy provider keys (e.g. "byok") are dropped
    # so the canonical policy matches the Go mirror.
    if "blocking" in raw_critic:
        critic["blocking"] = bool(raw_critic["blocking"])
    cfg["semantic_critic"] = critic
    cfg["policy_hash"] = canonical_policy_hash(cfg)
    return cfg


def load_config_from_dict(raw: Any, *, source: str = "override") -> Dict[str, Any]:
    """Build an effective config from an already-parsed policy dict.

    The GitHub App uses this with `.tokensafe/review.json` read from the BASE
    ref: a pull request must never be able to choose its own gate policy.
    """
    if raw is not None and not isinstance(raw, dict):
        return _fail_closed_config(source=source, reason="policy root must be a JSON object")
    if isinstance(raw, dict) and raw.get("corrupt_policy"):
        return _fail_closed_config(
            source=str(raw.get("policy_source") or source or "corrupt"),
            reason=str(raw.get("policy_error") or "corrupt or unreadable policy"),
        )
    base = copy.deepcopy(DEFAULT_CONFIG)
    if isinstance(raw, dict):
        explicit_stage = isinstance(raw.get("rollout"), dict) and ("stage" in raw["rollout"])
        base = _deep_merge_config(base, raw)
        if explicit_stage:
            base["_explicit_rollout_stage"] = True
    cfg = _normalize_config(base)
    cfg["policy_source"] = source
    return cfg


def load_config(workspace: str, *, config_override: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Load effective repo review config merged over safe defaults.

    `config_override` bypasses the on-disk file entirely (base-ref policy for
    the GitHub App). An existing unreadable or malformed `.tokensafe/review.json`
    fails closed (`mode=enforce`, `rollout.freeze=True`).
    """
    if config_override is not None:
        return load_config_from_dict(config_override, source="override")

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    path = config_path(workspace)
    source = "defaults"
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            return _fail_closed_config(source="corrupt", reason=f"corrupt or unreadable .tokensafe/review.json: {exc}")
        if not isinstance(raw, dict):
            return _fail_closed_config(source="corrupt", reason=".tokensafe/review.json must be a JSON object")
        explicit_stage = isinstance(raw.get("rollout"), dict) and ("stage" in raw["rollout"])
        cfg = _deep_merge_config(cfg, raw)
        if explicit_stage:
            cfg["_explicit_rollout_stage"] = True
        source = "repo"

    effective = _normalize_config(cfg)
    effective["policy_source"] = source
    return effective


def save_config(workspace: str, cfg: Dict[str, Any]) -> str:
    """Persist repo review config atomically to .tokensafe/review.json."""
    path = config_path(workspace)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cleaned = {
        k: v
        for k, v in (cfg or {}).items()
        if k not in ("policy_hash", "policy_source", "corrupt_policy", "policy_error", "_explicit_rollout_stage")
    }
    normalized = _deep_merge_config(DEFAULT_CONFIG, cleaned)
    normalized.pop("policy_hash", None)
    normalized.pop("policy_source", None)
    normalized.pop("corrupt_policy", None)
    normalized.pop("policy_error", None)
    normalized.pop("_explicit_rollout_stage", None)
    normalized["mode"] = _normalize_mode(normalized.get("mode"), "dry_run")
    with file_write_lock(path):
        write_atomic(path, json.dumps(normalized, indent=2, ensure_ascii=False) + "\n")
    return path


def ensure_repo_config(workspace: str, mode: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
    """Create .tokensafe/review.json if absent (or update mode if given)."""
    path = config_path(workspace)
    with file_write_lock(path):
        cfg = load_config(workspace)
        if mode is not None:
            cfg["mode"] = _normalize_mode(mode, cfg["mode"])
        cleaned = {
            k: v
            for k, v in (cfg or {}).items()
            if k not in ("policy_hash", "policy_source", "corrupt_policy", "policy_error", "_explicit_rollout_stage")
        }
        normalized = _deep_merge_config(DEFAULT_CONFIG, cleaned)
        normalized["mode"] = _normalize_mode(normalized.get("mode"), "dry_run")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_atomic(path, json.dumps(normalized, indent=2, ensure_ascii=False) + "\n")
    return path, cfg


def set_mode(workspace: str, mode: str, auto_merge_tier0: Optional[bool] = None) -> Dict[str, Any]:
    """Switch repo mode between 'dry_run' and 'enforce'."""
    norm = _normalize_mode(mode, "")
    if norm not in VALID_MODES:
        raise ValueError(f"Invalid review mode '{mode}'. Expected 'dry_run' or 'enforce'.")
    path = config_path(workspace)
    with file_write_lock(path):
        cfg = load_config(workspace)
        cfg["mode"] = norm
        if auto_merge_tier0 is not None:
            cfg["auto_merge_tier0"] = bool(auto_merge_tier0)
        cleaned = {
            k: v
            for k, v in (cfg or {}).items()
            if k not in ("policy_hash", "policy_source", "corrupt_policy", "policy_error", "_explicit_rollout_stage")
        }
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_atomic(path, json.dumps(_deep_merge_config(DEFAULT_CONFIG, cleaned), indent=2, ensure_ascii=False) + "\n")
    return cfg


def set_stage(workspace: str, stage: str) -> Dict[str, Any]:
    """Set the rollout stage: report | approval | full (explicit operator action)."""
    from tokensafe.review_contracts import STAGES

    norm = str(stage or "").strip().lower()
    if norm not in STAGES:
        raise ValueError(f"Invalid rollout stage '{stage}'. Expected one of {', '.join(STAGES)}.")
    path = config_path(workspace)
    with file_write_lock(path):
        cfg = load_config(workspace)
        rollout = dict(cfg.get("rollout") or {})
        rollout["stage"] = norm
        rollout["legacy_full_migrated"] = False
        cfg["rollout"] = rollout
        if norm != "full":
            cfg["auto_merge_tier0"] = False
        cleaned = {
            k: v
            for k, v in (cfg or {}).items()
            if k not in ("policy_hash", "policy_source", "corrupt_policy", "policy_error", "_explicit_rollout_stage")
        }
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_atomic(path, json.dumps(_deep_merge_config(DEFAULT_CONFIG, cleaned), indent=2, ensure_ascii=False) + "\n")
    return load_config(workspace)


def set_freeze(workspace: str, frozen: bool, reason: str = "") -> Dict[str, Any]:
    """Freeze/unfreeze auto-merge for a repo; checks and briefs keep running."""
    path = config_path(workspace)
    with file_write_lock(path):
        cfg = load_config(workspace)
        rollout = dict(cfg.get("rollout") or {})
        rollout["freeze"] = bool(frozen)
        rollout["freeze_reason"] = str(reason or "").strip() if frozen else ""
        cfg["rollout"] = rollout
        cleaned = {
            k: v
            for k, v in (cfg or {}).items()
            if k not in ("policy_hash", "policy_source", "corrupt_policy", "policy_error", "_explicit_rollout_stage")
        }
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_atomic(path, json.dumps(_deep_merge_config(DEFAULT_CONFIG, cleaned), indent=2, ensure_ascii=False) + "\n")
    return load_config(workspace)


def load_loop_state(workspace: str) -> Dict[str, Any]:
    path = state_path(workspace)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_loop_state(workspace: str, state: Dict[str, Any]) -> None:
    path = state_path(workspace)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with file_write_lock(path):
        write_atomic(path, json.dumps(state, indent=2, ensure_ascii=False) + "\n")


def record_review_run(
    workspace: str,
    *,
    tier: str,
    score: int,
    mode: str,
    diff_hash: str,
    gate_passed: bool,
    source: str = "cli",
    orig_diff_tokens: int = 0,
    bundle_tokens: int = 0,
    pr_number: Optional[int] = None,
    hotspots_count: int = 0,
    loop_count: int = 0,
) -> Dict[str, Any]:
    """Append a review telemetry entry locally and into MetricsTracker."""
    est_min = _EST_MINUTES_BY_TIER.get(tier, 0) if gate_passed else 0
    entry = {
        "ts": time.time(),
        "tier": tier,
        "score": int(score),
        "mode": mode,
        "diff_hash": diff_hash,
        "gate_passed": bool(gate_passed),
        "source": source,
        "pr_number": pr_number,
        "hotspots_count": int(hotspots_count),
        "loop_count": int(loop_count),
        "estimated_minutes_saved": est_min,
        "orig_diff_tokens": int(orig_diff_tokens),
        "bundle_tokens": int(bundle_tokens),
    }

    hist = history_path(workspace)
    try:
        with file_write_lock(hist):
            append_jsonl_secure(
                hist,
                json.dumps(entry, ensure_ascii=False) + "\n",
                max_bytes=5 * 1024 * 1024,
                backup_count=1,
                fsync=False,
            )
    except OSError:
        pass

    try:
        from tokensafe.metrics import MetricsTracker

        tracker = MetricsTracker()
        measurement = "measured" if orig_diff_tokens > 0 and bundle_tokens > 0 else "estimated"
        orig = max(0, int(orig_diff_tokens))
        opt = max(0, int(bundle_tokens)) if bundle_tokens > 0 else orig

        def _emit(event_type: str, details: Dict[str, Any]) -> None:
            tracker.record_event(
                session_id=f"review_{os.path.basename(os.path.abspath(workspace or '.'))}",
                event_type=event_type,
                original_tokens=orig,
                optimized_tokens=opt,
                details=details,
                measurement=measurement,
            )

        empty_dry_run = (
            mode == "dry_run"
            and orig == 0
            and str(diff_hash or "") == "e3b0c44298fc1c14"
        )
        _emit("REVIEW_GATE_RUN", entry)
        if tier == "tier_0" and gate_passed and not empty_dry_run:
            _emit(
                "REVIEW_TIER_0_ELIGIBLE",
                {**entry, "estimated_minutes_saved": _EST_MINUTES_BY_TIER.get("tier_0", 15)},
            )
        if str(source).startswith("hook_") and not empty_dry_run:
            _emit("REVIEW_AGENT_LOOPBACK", {**entry, "agent": str(source)[5:]})
    except Exception as _ts_exc:
        _ts_record_swallowed('review_policy', _ts_exc)

    return entry


def summarize_roi(workspace: str, limit: int = 50) -> Dict[str, Any]:
    """Summarize recent review runs and dry-run / enforce ROI for CLI & Panel UI."""
    hist = history_path(workspace)
    entries: List[Dict[str, Any]] = []
    if os.path.isfile(hist):
        try:
            with open(hist, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            entries.append(obj)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            pass

    recent = entries[-max(1, int(limit)):]
    counts = {"tier_0": 0, "tier_1": 0, "tier_2": 0}
    total_minutes = 0
    dry_run_count = 0
    enforce_count = 0
    gate_passed_count = 0

    for item in recent:
        t = str(item.get("tier") or "tier_2")
        if t in counts:
            counts[t] += 1
        total_minutes += int(item.get("estimated_minutes_saved") or 0)
        if item.get("mode") == "dry_run":
            dry_run_count += 1
        elif item.get("mode") == "enforce":
            enforce_count += 1
        if item.get("gate_passed"):
            gate_passed_count += 1

    total = len(recent)
    fast_eligible = counts["tier_0"] + counts["tier_1"]
    return {
        "total_runs": total,
        "tiers": counts,
        "tier0_pct": round((counts["tier_0"] / total) * 100, 1) if total else 0.0,
        "fast_track_pct": round((fast_eligible / total) * 100, 1) if total else 0.0,
        "estimated_minutes_saved": total_minutes,
        "estimated_hours_saved": round(total_minutes / 60.0, 2),
        "dry_run_runs": dry_run_count,
        "enforce_runs": enforce_count,
        "gate_pass_rate_pct": round((gate_passed_count / total) * 100, 1) if total else 0.0,
        "latest": recent[-1] if recent else None,
    }


def validate_policy_config(raw: Any, workspace: str = ".") -> Dict[str, Any]:
    """Validate a raw review policy dict/object and compute its canonical hash."""
    from tokensafe.review_contracts import STAGES, canonical_policy_hash
    from tokensafe.review_rules import DEFAULT_PACKS

    errors: List[str] = []
    warnings: List[str] = []
    if not isinstance(raw, dict):
        return {"valid": False, "errors": ["policy root must be a JSON object"], "warnings": [], "policy_hash": ""}

    known_top = set(DEFAULT_CONFIG.keys()) | {"policy_hash", "policy_source", "oumv_verify"}
    for key in sorted(raw.keys()):
        if key not in known_top:
            warnings.append(f"unknown top-level key '{key}' will be ignored or normalized")

    oumv_verify = raw.get("oumv_verify")
    if oumv_verify is not None and not isinstance(oumv_verify, bool) and oumv_verify != "auto":
        errors.append("oumv_verify must be a boolean or 'auto'")

    mode_val = raw.get("mode")
    if mode_val is not None and _normalize_mode(mode_val, "") not in VALID_MODES:
        errors.append(f"invalid mode '{mode_val}'; expected one of {sorted(VALID_MODES)}")

    t0 = raw.get("tier0_max_score")
    t1 = raw.get("tier1_max_score")
    if t0 is not None and (not isinstance(t0, int) or isinstance(t0, bool) or not (0 <= t0 <= 100)):
        errors.append("tier0_max_score must be an integer 0..100")
    if t1 is not None and (not isinstance(t1, int) or isinstance(t1, bool) or not (0 <= t1 <= 100)):
        errors.append("tier1_max_score must be an integer 0..100")
    if isinstance(t0, int) and isinstance(t1, int) and t0 > t1:
        errors.append(f"tier0_max_score ({t0}) cannot exceed tier1_max_score ({t1})")

    rollout = raw.get("rollout")
    if rollout is not None:
        if not isinstance(rollout, dict):
            errors.append("rollout must be an object")
        else:
            stage = rollout.get("stage")
            if stage is not None and str(stage).strip().lower() not in STAGES:
                errors.append(f"invalid rollout.stage '{stage}'; expected {STAGES}")

    rules_cfg = raw.get("rules")
    if rules_cfg is not None:
        if not isinstance(rules_cfg, dict):
            errors.append("rules must be an object")
        else:
            packs = rules_cfg.get("packs")
            if packs is not None:
                if not isinstance(packs, list):
                    errors.append("rules.packs must be an array of strings")
                else:
                    known_packs = set(DEFAULT_PACKS)
                    for pack in packs:
                        p = str(pack or "").strip()
                        if p and p not in known_packs:
                            warnings.append(f"custom/unknown rule pack '{p}'")

    crit = raw.get("critical_paths")
    if crit is not None:
        if not isinstance(crit, list):
            errors.append("critical_paths must be an array of strings")
        else:
            for item in crit:
                pat = str(item or "").strip()
                if not pat:
                    warnings.append("empty pattern in critical_paths")
                elif len(pat) <= 3 and "*" not in pat and "/" not in pat:
                    warnings.append(f"short critical_paths token '{pat}' only matches whole path segments/tokens; use '*{pat}*' for substring matching")

    audit_cfg = raw.get("audit")
    if audit_cfg is not None and not isinstance(audit_cfg, dict):
        errors.append("audit must be an object")
    elif isinstance(audit_cfg, dict):
        sink = audit_cfg.get("sink")
        if sink is not None and not isinstance(sink, dict):
            errors.append("audit.sink must be an object")
        elif isinstance(sink, dict):
            tenv = str(sink.get("token_env") or "").strip()
            if tenv and not is_safe_token_env(tenv):
                errors.append(f"audit.sink.token_env '{tenv}' is not in the allowlist")
            surl = str(sink.get("url") or "").strip()
            if surl:
                ok_url, url_err = validate_outbound_url(surl)
                if not ok_url:
                    errors.append(f"audit.sink.url rejected: {url_err}")

    platforms_cfg = raw.get("platforms")
    if platforms_cfg is not None and not isinstance(platforms_cfg, dict):
        errors.append("platforms must be an object")
    elif isinstance(platforms_cfg, dict):
        plat_gl = platforms_cfg.get("gitlab")
        if plat_gl is not None and not isinstance(plat_gl, dict):
            errors.append("platforms.gitlab must be an object")
        elif isinstance(plat_gl, dict):
            gl_env = str(plat_gl.get("token_env") or "").strip()
            if gl_env and not is_safe_token_env(gl_env):
                errors.append(f"platforms.gitlab.token_env '{gl_env}' is not in the allowlist")
            gl_url = str(plat_gl.get("base_url") or "").strip()
            if gl_url:
                ok_url, url_err = validate_outbound_url(gl_url, allow_http_loopback=True)
                if not ok_url:
                    errors.append(f"platforms.gitlab.base_url rejected: {url_err}")

    normalized = load_config_from_dict(raw, source="validate")
    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "policy_hash": canonical_policy_hash(normalized),
        "normalized": normalized,
        "workspace": os.path.abspath(workspace or "."),
    }
