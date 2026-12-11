"""Read-only data assembly for the control panel.

Everything here is a thin, cached view over modules the CLI already uses:
`MetricsTracker` (SQLite), `savings`, `quality_score`, `license_manager`,
`oumv_policy`, `version_checker` and `backend_release`. The panel never
invents numbers: the headline is always the measured figure, with the
counterfactual (estimated/legacy) mass reported separately.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from . import discovery

_CACHE: Dict[str, tuple] = {}
_CACHE_LOCK = threading.Lock()
_BUILD_LOCKS: Dict[str, threading.Lock] = {}

# Per-project card facts are expensive on monorepos (stack detection walks each
# repo), so they are built off-request with a short page budget. A slow project
# never blocks the first paint; its card arrives on the next poll. The facts
# survive for ten minutes: manifests rarely change, and actions invalidate them.
_FACTS: Dict[str, tuple] = {}
_INFLIGHT: set = set()
_FACTS_COND = threading.Condition()
_FACTS_TTL = 600.0
_FACTS_BUDGET = 2.5

# One-shot background seed of the version cache (see overview()).
_VERSION_SEED_STARTED = False


def _cached(key: str, ttl: float, build: Callable[[], Any]) -> Any:
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        lock = _BUILD_LOCKS.setdefault(key, threading.Lock())
    # One builder per key: two tabs polling at the same boundary must not run
    # the expensive stack scan twice.
    with lock:
        now = time.time()
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        value = build()
        with _CACHE_LOCK:
            _CACHE[key] = (time.time(), value)
    return value


def invalidate(*keys: str) -> None:
    with _CACHE_LOCK:
        if not keys:
            _CACHE.clear()
        else:
            for key in keys:
                _CACHE.pop(key, None)
    if not keys:
        with _FACTS_COND:
            _FACTS.clear()


def _safe(build: Callable[[], Any], fallback: Any) -> Any:
    try:
        return build()
    except Exception:
        return fallback


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def find_oumv_release() -> Dict[str, Any]:
    """Reads a local OUMV checkout's compatibility ledger when one is on disk.

    The wheel does not ship the protocol repo, so this is a bonus row in the
    versions card, not a dependency: absence simply omits it.
    """

    def build() -> Dict[str, Any]:
        candidates = []
        env = os.environ.get("TOKENSAFE_OUMV_REPO", "").strip()
        if env:
            candidates.append(env)
        repo_root = _repo_root()
        candidates += [
            os.path.join(os.path.dirname(repo_root), "oumv"),
            os.path.join(repo_root, "oumv"),
            os.path.join(os.getcwd(), "oumv"),
            os.path.join(os.path.dirname(os.getcwd()), "oumv"),
        ]
        for base in candidates:
            path = os.path.join(base, "compatibility.json")
            if not os.path.isfile(path):
                continue
            try:
                import json
                with open(path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                current = data.get("current") or {}
                packages = current.get("packages") or {}
                return {
                    "path": path,
                    "release": str(current.get("release") or ""),
                    "wireProtocolVersion": str(current.get("wireProtocolVersion") or ""),
                    "specRevision": str(current.get("specRevision") or ""),
                    "packages": {str(k): str(v) for k, v in packages.items()},
                }
            except (OSError, ValueError):
                continue
        return {}

    return _cached("oumv_release", 60.0, build)


def versions() -> Dict[str, Any]:
    from tokensafe import oumv_gateway
    from tokensafe.backend_release import (
        BACKEND_DOTNET_VERSION,
        BACKEND_NPM_VERSION,
        BACKEND_RELEASE_TAG,
        BACKEND_WIRE_VERSION,
    )
    from tokensafe.version_checker import CURRENT_VERSION, VersionChecker

    cache = _safe(VersionChecker.load_cache, None) or {}
    update: Dict[str, Any] = {"state": "unknown"}
    if cache:
        raw_state = str(cache.get("state") or "")
        state = raw_state if raw_state in ("offline", "error") else (
            "available" if cache.get("update_available") else "current")
        update = {
            "state": state,
            "client_version": cache.get("client_version"),
            "latest_version": cache.get("latest_version"),
            "message": cache.get("message"),
            "checked_at": cache.get("checked_at"),
            "update_command": cache.get("update_command"),
            "source": cache.get("source"),
        }
    return {
        "tokensafe": CURRENT_VERSION,
        "wire": BACKEND_WIRE_VERSION,
        "client_protocol": str(getattr(oumv_gateway, "_CLIENT_PROTOCOL_VERSION", "") or ""),
        "pins": {
            "go": BACKEND_RELEASE_TAG,
            "node": BACKEND_NPM_VERSION,
            "dotnet": BACKEND_DOTNET_VERSION,
        },
        "oumv": find_oumv_release(),
        "update": update,
    }


def _stats(tracker: Any) -> Dict[str, Any]:
    from tokensafe.metrics import USD_PER_TOKEN

    summary = tracker.get_summary()
    measured = int(summary.get("total_saved_tokens_measured", 0) or 0)
    # The monotonic ledger outlives the 5k event window: use it (reconciled with
    # events and the sidecar mirror) for the 30-day headline, and say so.
    measured_30d = int(tracker.get_monthly_saved_tokens())
    daily = tracker.get_daily_saved(14)
    # `get_weekly_saved` reads raw events, which autopruning caps at 5k rows —
    # the monotonic quota_daily ledger is the honest week figure for the panel.
    week_saved = sum(int(point.get("saved", 0) or 0) for point in daily[-7:])
    return {
        "measured": measured,
        "measured_30d": measured_30d or measured,
        "usd_30d": round((measured_30d or measured) * USD_PER_TOKEN, 2),
        "estimated": int(summary.get("total_saved_tokens_estimated", 0) or 0),
        "legacy": int(summary.get("total_saved_tokens_legacy", 0) or 0),
        "usd_measured": float(summary.get("total_usd_saved_measured", 0.0) or 0.0),
        "usd_estimated": float(summary.get("total_usd_saved_estimated", 0.0) or 0.0),
        "usd_legacy": float(summary.get("total_usd_saved_legacy", 0.0) or 0.0),
        "reduction_pct": float(summary.get("measured_reduction_pct", 0.0) or 0.0),
        "sessions": int(summary.get("session_count", 0) or 0),
        "events": int(summary.get("total_events", 0) or 0),
        "today": tracker.get_today_saved(),
        "week": tracker.get_weekly_saved(),
        "week_saved": week_saved,
        "week_usd": round(week_saved * USD_PER_TOKEN, 4),
        "daily": daily,
        "by_agent": summary.get("by_agent") or {},
        "breakdown": summary.get("breakdown") or {},
        "oumv_adoption": tracker.get_oumv_adoption(),
        "command_accuracy": tracker.get_command_accuracy(),
    }


def _quality(tracker: Any) -> Dict[str, Any]:
    from tokensafe.environment_auditor import EnvironmentAuditor
    from tokensafe.governor import ContextBudget
    from tokensafe.quality_score import ContextQualityScore

    budget = ContextBudget.estimate(tracker, session_id="panel_session", model="")
    audit = EnvironmentAuditor.audit()
    score = ContextQualityScore.calculate(budget=budget, audit=audit)
    score["recommendation"] = budget.get("recommendation")
    score["measurement"] = budget.get("measurement")
    score["breakdown"] = budget.get("breakdown")
    rules = audit.get("rules") or {}
    score["environment"] = {
        "total_static_tokens_per_turn": int(audit.get("total_static_tokens_per_turn", 0) or 0),
        "mcp_tokens_per_turn": int(audit.get("mcp_tokens_per_turn", 0) or 0),
        "skills_tokens_per_turn": int(audit.get("skills_tokens_per_turn", 0) or 0),
        "total_tools": int(audit.get("total_tools", 0) or 0),
        "total_active_servers": int(audit.get("total_active_servers", 0) or 0),
        "total_skills": int(audit.get("total_skills", 0) or 0),
        "bloated_servers": len(audit.get("bloated_servers") or []),
        "ghost_tokens": int((audit.get("ghost_tokens") or {}).get("ghost_tokens_per_turn", 0) or 0),
        "rules_files": int(rules.get("files", 0) or 0),
        "rules_tokens": int(rules.get("total_tokens", 0) or 0),
        "rules_issues": len(rules.get("violations") or []) + (1 if rules.get("budget_exceeded") else 0),
        "always_on_files": int((audit.get("always_on_files") or {}).get("files", 0) or 0),
        "always_on_tokens": int((audit.get("always_on_files") or {}).get("total_tokens", 0) or 0),
        "always_on_over_budget": len((audit.get("always_on_files") or {}).get("over_budget") or []),
    }
    return score


def _license(tracker: Any) -> Dict[str, Any]:
    from tokensafe import oumv_policy
    from tokensafe.license_manager import LicenseManager

    tier, _payload = LicenseManager.get_active_license()
    quota = LicenseManager.check_quota(tracker)
    profile, profile_tier = oumv_policy.current()
    return {
        "tier": str(tier or "guest"),
        "quota": quota,
        "oumv_profile": profile,
        "oumv_tier": profile_tier,
    }


def _health(tracker: Any) -> Dict[str, Any]:
    from tokensafe.paths import resolve_data_dir

    db_path = str(getattr(tracker, "db_path", "") or "")
    try:
        db_size = os.path.getsize(db_path) if db_path and os.path.isfile(db_path) else 0
    except OSError:
        db_size = 0
    sync: Dict[str, Any] = {}
    try:
        from tokensafe.telemetry_sync import TelemetrySync
        sync = TelemetrySync.get_sync_status()
    except Exception:
        sync = {}
    return {
        "data_dir": resolve_data_dir(),
        "db_path": db_path,
        "db_size": db_size,
        "sync": sync,
    }


def overview() -> Dict[str, Any]:
    """One poll-sized payload: versions, stats, quality, license, health."""

    def build() -> Dict[str, Any]:
        global _VERSION_SEED_STARTED
        from tokensafe.metrics import MetricsTracker
        from tokensafe.version_checker import VersionChecker

        tracker = MetricsTracker()
        # Seed the version cache in the background so a fresh data dir never
        # shows "unknown" forever: a cache_only read writes the offline-fallback
        # payload without any network traffic at boot.
        if not _VERSION_SEED_STARTED:
            _VERSION_SEED_STARTED = True
            threading.Thread(
                target=lambda: _safe(
                    lambda: VersionChecker.check_version(cache_only=True), {}),
                daemon=True,
            ).start()
        stats = _safe(lambda: _stats(tracker), {"measured": 0, "estimated": 0, "legacy": 0})
        quality = _cached("quality", 45.0, lambda: _safe(lambda: _quality(tracker), {}))
        return {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "versions": _cached("versions", 30.0, lambda: _safe(versions, {})),
            "stats": stats,
            "quality": quality,
            # Read-only spend report: every bucket priced by tokensafe.pricing,
            # with unpriced tokens still counted so a gap is visible.
            "cost": _cached("cost", 30.0, lambda: _safe(lambda: tracker.get_cost_summary(), {})),
            "license": _cached("license", 30.0, lambda: _safe(lambda: _license(tracker), {})),
            "health": _cached("health", 30.0, lambda: _safe(lambda: _health(tracker), {})),
            "command_accuracy": stats.get("command_accuracy") or {},
        }

    return _cached("overview", 1.5, build)


def _spend_model(tracker: Any) -> str:
    """The newest model the ledger has seen, for pricing the schema tax.

    Falling back to claude-sonnet is deliberate: it is the reference model the
    panel's saved-token dollars already use, so two cards never disagree about
    what a token costs without saying which model they priced."""
    try:
        for row in tracker.get_usage_rows():
            model = str(row.get("model") or "").strip()
            if model:
                return model
    except Exception:
        pass
    return "claude-sonnet"


def _live_schema_map() -> Dict[str, Any]:
    """Server -> declared schema size from the last real request body.

    Cached longer than a poll: the tail read is cheap but not free, and a
    session's declared tool set changes far less often than the page refreshes.
    """

    def build() -> Dict[str, Any]:
        try:
            from tokensafe.burn_monitor import collect_live_burn_snapshot

            snapshot = collect_live_burn_snapshot(agent="auto") or {}
            by_server = snapshot.get("tool_schema_by_server") or {}
            if isinstance(by_server, dict) and by_server:
                return {
                    "by_server": by_server,
                    "source": str(snapshot.get("tool_schema_source") or "live_request"),
                }
        except Exception:
            pass
        return {"by_server": {}, "source": ""}

    return _cached("mcp_live_schema", 30.0, build)


def _mcp_row(
    name: str,
    host: str,
    config_path: str,
    disabled: bool,
    record: Dict[str, Any],
    live: Dict[str, Any],
    model: str,
) -> Dict[str, Any]:
    from tokensafe import pricing

    name = str(name or "")
    tokens = 0
    tools = int(record.get("tool_count") or 0)
    source = "estimated"
    if not disabled:
        live_entry = None
        by_server = live.get("by_server") or {}
        if isinstance(by_server, dict) and name in by_server and isinstance(by_server[name], dict):
            live_entry = by_server[name]
        elif isinstance(by_server, dict) and by_server:
            # Plugin tools arrive as one owner (`plugin_<dir>_<server>`); match a
            # configured server by the suffix rather than inventing the split.
            matched = next(
                (key for key in by_server
                 if isinstance(key, str) and (key == name or key.endswith("_" + name))),
                None,
            )
            if matched and isinstance(by_server.get(matched), dict):
                live_entry = by_server[matched]
        if live_entry:
            tokens = int(live_entry.get("tokens") or 0)
            tools = int(live_entry.get("tools") or tools)
            source = "live"
        elif record:
            tokens = int(record.get("est_tokens_per_turn") or 0)

    hundred = tokens * 100
    cached = pricing.usd(model, 0, hundred, 0)
    cold = pricing.usd(model, hundred, 0, 0)
    return {
        "name": name,
        "host": host,
        "config_path": config_path,
        "tools": tools,
        "tokens_per_turn": tokens,
        "source": source,
        "usd_per_100_turns_cached": float(cached.get("usd") or 0.0),
        "usd_per_100_turns_cold": float(cold.get("usd") or 0.0),
        "priced": bool(cold.get("priced")),
        "used_recently": record.get("used_recently"),
        "disabled": bool(disabled),
    }


def mcp_servers() -> Dict[str, Any]:
    """Every declared MCP server, its per-turn rent and what turning it off saves.

    Two sources are kept apart on purpose. A row from a real request body is
    `live`; a row from the cached schema directory or the 5-tool placeholder is
    `estimated`. The panel may only offer a disable action with the exact host,
    because the same server name can live in several configs."""
    from tokensafe.environment_auditor import EnvironmentAuditor
    from tokensafe.metrics import MetricsTracker

    def build() -> Dict[str, Any]:
        tracker = MetricsTracker()
        model = _spend_model(tracker)
        audit = _safe(lambda: EnvironmentAuditor.audit(), {})
        records = audit.get("servers") or {}
        live = _live_schema_map()
        rows: List[Dict[str, Any]] = []
        seen = set()
        for entry in _safe(lambda: EnvironmentAuditor.list_mcp_hosts(), []):
            key = (entry.get("name"), entry.get("host"), entry.get("config_path"))
            if key in seen:
                continue
            seen.add(key)
            rows.append(_mcp_row(
                str(entry.get("name") or ""),
                str(entry.get("host") or ""),
                str(entry.get("config_path") or ""),
                bool(entry.get("disabled")),
                records.get(str(entry.get("name") or "")) or {},
                live,
                model,
            ))
            rows[-1]["configurable"] = True
        # A cached schema with no matching config still costs rent while the
        # host has it loaded; show it rather than dropping it silently.
        known = {row["name"] for row in rows}
        for name, record in records.items():
            if name in known:
                continue
            rows.append(_mcp_row(
                name,
                "schema cache",
                os.path.join(EnvironmentAuditor.get_mcp_schemas_dir(), name),
                bool(record.get("disabled")) or not record.get("active"),
                record,
                live,
                model,
            ))
            # No host config file backs this row (a plugin manifest or a stale
            # cache), so the panel must not offer an edit that cannot scope.
            rows[-1]["configurable"] = False
        rows.sort(key=lambda row: (row["disabled"], -row["tokens_per_turn"], row["name"].lower()))
        total = sum(row["tokens_per_turn"] for row in rows if not row["disabled"])
        return {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "model": model,
            "schema_source": live.get("source") or "",
            "total_tokens_per_turn": total,
            "servers": rows,
        }

    return _cached("mcp_servers", 10.0, build)


def config_snapshot() -> Dict[str, Any]:
    """data/config.json keys the engine reads, plus which env vars would win."""
    from tokensafe.paths import resolve_data_dir

    import json as _json

    raw: Dict[str, Any] = {}
    try:
        with open(os.path.join(resolve_data_dir(), "config.json"), "r", encoding="utf-8") as handle:
            loaded = _json.load(handle)
        if isinstance(loaded, dict):
            raw = loaded
    except Exception:
        raw = {}

    mcp_block = raw.get("mcp_enforcement")
    if isinstance(mcp_block, str):
        mode = mcp_block.strip()
    elif isinstance(mcp_block, dict):
        mode = str(mcp_block.get("mode") or "").strip()
    else:
        mode = ""



    def _bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        return str(value or "").strip().lower() not in ("0", "false", "no", "off", "")

    overrides = []
    for var, key in (
        ("TOKENSAFE_MCP_ENFORCEMENT", "mcp_enforcement"),
        ("TOKENSAFE_VERIFY_DEFAULT", "verify_default"),

        ("TOKENSAFE_MCP_PROFILE", ""),
        ("TOKENSAFE_TOOL_PROFILE", ""),  # alias of TOKENSAFE_MCP_PROFILE
        ("TOKENSAFE_DATA_DIR", ""),
    ):
        value = os.environ.get(var, "")
        overrides.append({"var": var, "key": key, "value": value, "wins": bool(value)})
    return {
        "config": {
            "mcp_enforcement": mode,

            "verify_default": str(raw.get("verify_default") or "").strip(),
        },
        "env_overrides": overrides,
    }


def write_config(updates: Dict[str, Any]) -> Dict[str, Any]:
    """Atomic read-modify-write of the panel-editable data/config.json keys."""
    from tokensafe.paths import resolve_data_dir

    import json as _json

    allowed = ("mcp_enforcement", "verify_default")
    data_dir = resolve_data_dir()
    path = os.path.join(data_dir, "config.json")
    raw: Dict[str, Any] = {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            loaded = _json.load(handle)
        if isinstance(loaded, dict):
            raw = loaded
    except Exception:
        raw = {}
    for key in allowed:
        if key not in updates:
            continue
        if updates[key] is None:
            raw.pop(key, None)
        else:
            raw[key] = updates[key]
    os.makedirs(data_dir, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        _json.dump(raw, handle, indent=1)
    os.replace(tmp, path)
    return config_snapshot()


def _team_local_metrics() -> list:
    """This machine's own traffic counters, same shape as the server rows."""
    from tokensafe.team_cache import TeamCache
    rows = []
    for cache_type, row in TeamCache.metrics_snapshot().items():
        gets = int(row.get("gets", 0))
        hits = int(row.get("hits", 0))
        misses = int(row.get("misses", 0))
        lookups = hits + misses
        rows.append({
            "cache_type": cache_type,
            "gets": gets,
            "hits": hits,
            "misses": misses,
            "hit_rate": (hits / lookups) if lookups else 0.0,
            "bytes": int(row.get("bytes", 0)),
            "avg_latency_ms": (float(row.get("latency_ms_total", 0.0)) / gets) if gets else 0.0,
            "max_latency_ms": float(row.get("latency_ms_max", 0.0)),
        })
    rows.sort(key=lambda item: item["gets"], reverse=True)
    return rows


def team_dashboard() -> Dict[str, Any]:
    """Team cache dashboard (audit §7.8).

    Server stats give stored entries/hits/bytes per type and the traffic other
    members reported; ``local`` is this machine's own counters, so the card can
    show the team view without inventing numbers.
    """
    def build():
        from tokensafe.team_cache import TeamCache
        payload = _safe(lambda: TeamCache.team_dashboard(timeout=2.0),
                        {"available": False, "reason": "unavailable"})
        payload = dict(payload)
        payload["local"] = _safe(_team_local_metrics, [])
        try:
            from tokensafe.team_cloud import TeamCloudPolicy
            payload["cloud"] = TeamCloudPolicy.status()
        except Exception:
            payload["cloud"] = {"supported": False, "reason": "unavailable"}
        return payload

    return _cached("team", 60.0, build)


def invalidate_facts() -> None:
    """Forces the next projects poll to re-read manifests and stacks."""
    with _FACTS_COND:
        _FACTS.clear()


def _facts_worker(path: str) -> None:
    from . import actions

    try:
        facts = actions.project_facts(path)
    except Exception as exc:
        facts = {"error": str(exc)}
    with _FACTS_COND:
        _FACTS[path] = (time.time(), facts)
        _INFLIGHT.discard(path)
        _FACTS_COND.notify_all()


def _facts_for(paths: list, budget: float = _FACTS_BUDGET) -> Dict[str, Any]:
    now = time.time()
    with _FACTS_COND:
        for path in paths:
            hit = _FACTS.get(path)
            if hit and now - hit[0] < _FACTS_TTL:
                continue
            if path in _INFLIGHT:
                continue
            _INFLIGHT.add(path)
            threading.Thread(target=_facts_worker, args=(path,), name="panel-facts", daemon=True).start()
        deadline = now + max(0.0, budget)
        while True:
            missing = []
            for path in paths:
                hit = _FACTS.get(path)
                if not (hit and time.time() - hit[0] < _FACTS_TTL):
                    missing.append(path)
            if not missing:
                break
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            _FACTS_COND.wait(remaining)
        return {path: (_FACTS.get(path) or (0.0, {"pending": True}))[1] for path in paths}


def projects_list() -> Dict[str, Any]:
    """Card data with a page budget — slow monorepos never block the first paint."""
    def build() -> Dict[str, Any]:
        refs = discovery.known_projects()
        facts = _facts_for([ref["path"] for ref in refs])
        items = []
        for ref in refs:
            card = dict(ref)
            card.update(facts.get(ref["path"]) or {"pending": True})
            items.append(card)
        return {"projects": items, "cwd": os.getcwd()}

    # The card payload only needs to be fresh enough for polling; actions
    # invalidate this cache explicitly.
    return _cached("projects", 5.0, build)
