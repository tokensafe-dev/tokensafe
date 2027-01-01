"""TokenSafe Zero-Touch 5h & 7d Quota Autopilot (PID Cruise Control).

Tracks rolling 5-hour (18,000s) and 7-day (604,800s) Weighted Quota Units (WQU)
across ALL providers, models, IDEs, and parallel subagents in one local ledger
(`<data_dir>/quota_autopilot.json`), auto-infers sensible plan budgets with zero
manual setup, self-calibrates empirical ceilings on real 429 / 1302 / 1308 / 1310
rate-limit responses, and selects Gears 0..3:

- Gear 0 (Cruise):          normal operation, 200k epoch ceiling
- Gear 1 (Eco):             45k epoch, aggressive offload, tighter budgets
- Gear 2 (Endurance):       24k epoch, local-first / fast-tier default, low thinking
- Gear 3 (Reserve Shield):  16k epoch, preserves final 10% frontier reserve until reset

A plan that was only guessed from the provider name never raises the gear: the
gears drop context and thinking, and a guess can be off by two orders of
magnitude. Name the plan, set a budget, or let a real rate limit calibrate it.

Pure Python stdlib. Fail-open everywhere. Kill switch: `TOKENSAFE_QUOTA_AUTOPILOT=0`.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

from tokensafe.atomic_io import write_text_atomic
from tokensafe.bounded_flock import lock_file, unlock_file
from tokensafe.burn_monitor import get_model_multipliers, is_zai_peak_hour
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
from tokensafe.paths import resolve_data_dir

STATE_FILENAME = "quota_autopilot.json"
WINDOW_5H_S = 5 * 3600.0
WINDOW_7D_S = 7 * 86400.0
EWMA_SHORT_S = 15 * 60.0
EWMA_LONG_S = 60 * 60.0
MAX_EVENTS_PER_BUCKET = 2000
CALIBRATION_SAFETY_MARGIN = 0.92
RESERVE_SHIELD_MIN_REMAINING_S = 15 * 60.0

# Plan presets in Weighted Quota Units (WQU). Calibrated automatically once a
# real 429 / rate-limit header is observed on the account.
PLAN_PRESETS: Dict[str, Tuple[float, float]] = {
    "claude-pro": (450_000.0, 4_500_000.0),
    "claude-max-5x": (2_250_000.0, 22_500_000.0),
    "claude-max-20x": (9_000_000.0, 90_000_000.0),
    "codex-plus": (600_000.0, 6_000_000.0),
    "codex-pro": (4_000_000.0, 40_000_000.0),
    "zai-coding": (1_200_000.0, 12_000_000.0),
    "gemini-pro": (2_000_000.0, 20_000_000.0),
    "antigravity": (2_000_000.0, 20_000_000.0),
    "deepseek": (10_000_000.0, 100_000_000.0),
    "local-only": (1e12, 1e12),
    "custom": (1_500_000.0, 15_000_000.0),
}

_PROVIDER_DEFAULT_PLAN = {
    "anthropic": "claude-pro",
    "openai": "codex-plus",
    "codex": "codex-plus",
    "gemini": "gemini-pro",
    "antigravity": "antigravity",
    "deepseek": "deepseek",
    "z.ai": "zai-coding",
    "zai": "zai-coding",
    "local": "local-only",
}

_GEAR_POLICY: Dict[int, Dict[str, Any]] = {
    0: {
        "name": "Cruise",
        "epoch_ceiling": 200_000,
        "mcp_response_budget_bytes": 24_000,
        "thinking_cap_tokens": None,
        "effort_cap": None,
        "offload_policy": "conservative",
        "max_parallel_subagents": 8,
        "handoff_threshold_tokens": 60_000,
    },
    1: {
        "name": "Eco",
        "epoch_ceiling": 45_000,
        "mcp_response_budget_bytes": 10_000,
        "thinking_cap_tokens": 1024,
        "effort_cap": "medium",
        "offload_policy": "aggressive",
        "max_parallel_subagents": 3,
        "handoff_threshold_tokens": 45_000,
    },
    2: {
        "name": "Endurance",
        "epoch_ceiling": 24_000,
        "mcp_response_budget_bytes": 6_000,
        "thinking_cap_tokens": 512,
        "effort_cap": "low",
        "offload_policy": "local_first",
        "max_parallel_subagents": 1,
        "handoff_threshold_tokens": 30_000,
    },
    3: {
        "name": "Reserve Shield",
        "epoch_ceiling": 16_000,
        "mcp_response_budget_bytes": 4_000,
        "thinking_cap_tokens": 256,
        "effort_cap": "low",
        "offload_policy": "reserve_shield",
        "max_parallel_subagents": 0,
        "handoff_threshold_tokens": 24_000,
    },
}

_MEM_LOCK = threading.Lock()
_CACHED_DECISION: Dict[str, Tuple[float, "AutopilotDecision"]] = {}
_DECISION_CACHE_TTL_S = 2.0
_RATE_LIMIT_BODY_RE = re.compile(r"\b(1310|1308|1302|rate[_\s-]?limit|quota[_\s-]?exceeded|too many requests)\b", re.IGNORECASE)


@dataclass
class AutopilotDecision:
    enabled: bool
    provider: str
    account_key: str
    plan: str
    gear: int
    gear_name: str
    pressure: float
    util_5h: float
    util_7d: float
    used_5h_wqu: float
    budget_5h_wqu: float
    used_7d_wqu: float
    budget_7d_wqu: float
    eta_5h_hours: Optional[float]
    eta_7d_days: Optional[float]
    epoch_ceiling: int
    mcp_response_budget_bytes: int
    thinking_cap_tokens: Optional[int]
    effort_cap: Optional[str]
    offload_policy: str
    max_parallel_subagents: int
    handoff_threshold_tokens: int
    calibrated: bool
    peak_active: bool
    parallel_sessions: int
    hud_line: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def autopilot_enabled() -> bool:
    raw = os.environ.get("TOKENSAFE_QUOTA_AUTOPILOT", "")
    if raw.strip():
        return raw.strip().lower() not in ("0", "false", "no", "off")
    try:
        from tokensafe.config_store import read_config
        val = read_config().get("quota_autopilot")
        if val is False:
            return False
    except Exception as exc:
        _ts_record_swallowed("quota_autopilot", exc)
    return True


def state_path() -> str:
    return os.path.join(resolve_data_dir(), STATE_FILENAME)


def normalize_provider(provider: str = "", model: str = "") -> str:
    p = (provider or "").strip().lower()
    m = (model or "").strip().lower()
    if p == "local" or m.startswith("local/"):
        return "local"
    if p == "antigravity":
        return "antigravity"
    if "glm" in m or "zai" in p or "z.ai" in p:
        return "zai"
    if p == "anthropic" or "claude" in m:
        return "anthropic"
    if p == "deepseek" or "deepseek" in m:
        return "deepseek"
    if p in ("gemini", "google") or "gemini" in m:
        return "gemini"
    if p in ("openai", "codex") or m.startswith(("gpt-", "o1", "o3", "o4", "codex")):
        return "openai"
    return p or "generic"


def _plan_configured() -> str:
    """The plan the user named (environment or config), "" when none was."""
    env_plan = os.environ.get("TOKENSAFE_QUOTA_PLAN", "").strip().lower()
    if env_plan and env_plan != "auto" and env_plan in PLAN_PRESETS:
        return env_plan
    try:
        from tokensafe.config_store import read_config
        cfg_plan = str(read_config().get("quota_plan") or "").strip().lower()
        if cfg_plan and cfg_plan != "auto" and cfg_plan in PLAN_PRESETS:
            return cfg_plan
    except Exception as exc:
        _ts_record_swallowed("quota_autopilot", exc)
    return ""


def infer_plan(provider: str = "", model: str = "") -> str:
    named = _plan_configured()
    if named:
        return named
    norm = normalize_provider(provider, model)
    return _PROVIDER_DEFAULT_PLAN.get(norm, "custom")


def _bucket_key(provider: str = "", account_fp: str = "") -> str:
    norm = normalize_provider(provider)
    acct = (account_fp or "default").strip()[:16] or "default"
    return f"{norm}:{acct}"


def compute_wqu(
    fresh_input: int,
    cache_read: int,
    cache_write: int,
    output_tokens: int,
    model: str = "",
    provider: str = "",
    ttl_1h: bool = False,
    peak: Optional[bool] = None,
) -> float:
    """Compute provider-weighted Quota Units (WQU) for a single model turn."""
    norm_p = normalize_provider(provider, model)
    if norm_p == "local":
        return 0.0
    m_in, m_cache, m_out = get_model_multipliers(model, norm_p)
    write_mult = m_in * (2.0 if ttl_1h else 1.25)
    raw = (
        max(0, int(fresh_input or 0)) * m_in
        + max(0, int(cache_read or 0)) * m_cache
        + max(0, int(cache_write or 0)) * write_mult
        + max(0, int(output_tokens or 0)) * m_out
    )
    if norm_p == "zai":
        is_peak = is_zai_peak_hour() if peak is None else bool(peak)
        raw *= 1.0 if is_peak else 0.5
    return round(raw, 2)


def _empty_state() -> Dict[str, Any]:
    return {"version": 1, "buckets": {}, "overrides": {}}


def _load_state(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("buckets"), dict):
            data.setdefault("overrides", {})
            return data
    except (OSError, ValueError) as exc:
        if os.path.exists(path):
            _ts_record_swallowed("quota_autopilot", exc)
    return _empty_state()


def _prune_events(events: List[Any], now: float) -> List[List[Any]]:
    cutoff = now - WINDOW_7D_S
    kept: List[List[Any]] = []
    for ev in events:
        if isinstance(ev, (list, tuple)) and len(ev) >= 2:
            try:
                ts = float(ev[0])
                wqu = float(ev[1])
            except (TypeError, ValueError):
                continue
            if cutoff <= ts <= now + 3600.0 and wqu >= 0:
                kept.append([min(ts, now), wqu])
    if len(kept) > MAX_EVENTS_PER_BUCKET:
        kept.sort(key=lambda e: e[0])
        kept = kept[-MAX_EVENTS_PER_BUCKET:]
    return kept


def _with_state_lock(write: bool, fn: Any) -> Any:
    path = state_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    lh = None
    lk = ""
    try:
        lh = open(path + ".lock", "a+", encoding="utf-8")
        lk = lock_file(lh, 1.0)
    except Exception as exc:
        _ts_record_swallowed("quota_autopilot", exc)
        lh = None
    try:
        state = _load_state(path)
        res = fn(state)
        if write and lk:
            try:
                write_text_atomic(path, json.dumps(state, ensure_ascii=False), fsync=False)
            except Exception as exc:
                _ts_record_swallowed("quota_autopilot", exc)
        return res
    finally:
        if lh is not None:
            unlock_file(lh, lk)
            try:
                lh.close()
            except Exception as exc:
                _ts_record_swallowed("quota_autopilot", exc)


def record_turn(
    provider: str,
    model: str = "",
    *,
    fresh_input: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
    output_tokens: int = 0,
    account_fp: str = "default",
    ttl_1h: bool = False,
    now: Optional[float] = None,
    wqu_override: Optional[float] = None,
) -> float:
    """Append one model turn's WQU to the rolling 5h/7d ledger."""
    if not autopilot_enabled():
        return 0.0
    ts = float(now if now is not None else time.time())
    wqu = float(wqu_override) if wqu_override is not None else compute_wqu(
        fresh_input, cache_read, cache_write, output_tokens,
        model=model, provider=provider, ttl_1h=ttl_1h,
    )
    if wqu <= 0:
        return 0.0
    bkey = _bucket_key(normalize_provider(provider, model), account_fp)

    def _mutate(state: Dict[str, Any]) -> None:
        bucket = state["buckets"].setdefault(bkey, {"events": []})
        events = _prune_events(bucket.get("events") or [], ts)
        events.append([ts, wqu])
        bucket["events"] = events
        bucket["last_model"] = str(model or "")
        bucket["last_seen"] = ts

    _with_state_lock(True, _mutate)
    with _MEM_LOCK:
        for _k in [k for k in _CACHED_DECISION if k == bkey or k.startswith(bkey + ":p") or k.startswith("auto:")]:
            _CACHED_DECISION.pop(_k, None)
    return wqu


def _parse_iso_ts(raw: Any) -> Optional[float]:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        import math as _math
        val = float(raw)
        return val if _math.isfinite(val) else None
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        import datetime as _dt
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = _dt.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return float(dt.timestamp())
    except (TypeError, ValueError):
        return None


def _wm_ts_of(entry: Any) -> float:
    if isinstance(entry, dict):
        try:
            return float(entry.get("ts") or 0.0)
        except (TypeError, ValueError):
            return 0.0
    try:
        return float(entry or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _safe_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    import math as _math
    try:
        n = float(val)
        if not _math.isfinite(n) or n <= 0:
            return 0
        return int(n)
    except (TypeError, ValueError, OverflowError):
        return 0


def record_turns_batch(
    rows: List[Mapping[str, Any]],
    *,
    provider: str = "",
    session_id: str = "",
    account_fp: str = "default",
    now: Optional[float] = None,
) -> int:
    """Batch-ingest transcript turn rows into rolling WQU ledger (idempotent via watermark).

    Acquires the state file lock once for the entire batch. Returns the number of
    newly ingested turns with positive WQU.
    """
    if not autopilot_enabled() or not rows:
        return 0
    ts_now = float(now if now is not None else time.time())
    cutoff = ts_now - WINDOW_7D_S
    by_bucket: Dict[str, List[Tuple[Optional[float], float, str, str]]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        row_model = str(row.get("model") or "")
        row_ts = _parse_iso_ts(row.get("ts"))
        eff_ts: Optional[float] = None
        if row_ts is not None:
            if row_ts < cutoff or row_ts > ts_now + 3600.0:
                continue
            eff_ts = min(row_ts, ts_now)
        fresh = _safe_nonneg_int(row.get("fresh")) or _safe_nonneg_int(row.get("fresh_tokens"))
        cache_read = _safe_nonneg_int(row.get("cache_read")) or _safe_nonneg_int(row.get("cache_read_tokens"))
        cache_write = _safe_nonneg_int(row.get("cache_write")) or _safe_nonneg_int(row.get("cache_write_tokens"))
        output = _safe_nonneg_int(row.get("output")) or _safe_nonneg_int(row.get("output_tokens"))
        wqu = compute_wqu(
            fresh,
            cache_read,
            cache_write,
            output,
            model=row_model,
            provider=provider,
        )
        if wqu <= 0:
            continue
        fp = f"{row.get('turn_index', '')}:{row_model}:{fresh}:{cache_read}:{cache_write}:{output}"
        bkey = _bucket_key(normalize_provider(provider, row_model), account_fp)
        by_bucket.setdefault(bkey, []).append((eff_ts, wqu, row_model, fp))
    if not by_bucket:
        return 0
    sid_key = str(session_id or "default")[:96]
    added_total = 0

    def _mutate(state: Dict[str, Any]) -> int:
        added = 0
        for bkey, items in by_bucket.items():
            bucket = state["buckets"].setdefault(bkey, {"events": []})
            watermarks = bucket.get("transcript_watermarks")
            if not isinstance(watermarks, dict):
                watermarks = {}
            raw_wm = watermarks.get(sid_key)
            if isinstance(raw_wm, dict):
                prev_ts = _wm_ts_of(raw_wm)
                at_ts_fps = [str(x) for x in (raw_wm.get("at_ts_fps") or []) if x][-512:]
                no_ts_fps = [str(x) for x in (raw_wm.get("no_ts_fps") or []) if x][-512:]
            else:
                prev_ts = _wm_ts_of(raw_wm)
                at_ts_fps = []
                no_ts_fps = []
            events = _prune_events(bucket.get("events") or [], ts_now)
            last_model = str(bucket.get("last_model") or "")
            dirty = False
            had_no_ts_added = False
            ordered_items = sorted(items, key=lambda x: (x[0] is None, x[0] if x[0] is not None else 0.0))
            for eff_ts, wqu, row_model, fp in ordered_items:
                if eff_ts is None:
                    if fp in no_ts_fps:
                        continue
                    events.append([ts_now, wqu])
                    no_ts_fps.append(fp)
                    if len(no_ts_fps) > 512:
                        no_ts_fps = no_ts_fps[-512:]
                    had_no_ts_added = True
                    dirty = True
                elif eff_ts < prev_ts:
                    continue
                elif eff_ts == prev_ts:
                    if fp in at_ts_fps:
                        continue
                    events.append([eff_ts, wqu])
                    at_ts_fps.append(fp)
                    if len(at_ts_fps) > 512:
                        at_ts_fps = at_ts_fps[-512:]
                    dirty = True
                else:
                    events.append([eff_ts, wqu])
                    prev_ts = eff_ts
                    at_ts_fps = [fp]
                    dirty = True
                if row_model:
                    last_model = row_model
                added += 1
            if dirty:
                watermarks[sid_key] = {
                    "ts": prev_ts,
                    "at_ts_fps": at_ts_fps[-512:],
                    "no_ts_fps": no_ts_fps[-512:],
                }
                if len(watermarks) > 64:
                    ordered = sorted(watermarks.items(), key=lambda kv: _wm_ts_of(kv[1]), reverse=True)
                    watermarks = dict(ordered[:64])
                bucket["transcript_watermarks"] = watermarks
            bucket["events"] = _prune_events(events, ts_now)
            bucket["last_model"] = last_model
            bucket["last_seen"] = max(
                float(bucket.get("last_seen") or 0.0),
                prev_ts,
                ts_now if had_no_ts_added else 0.0,
            )
        return added

    added_total = int(_with_state_lock(True, _mutate) or 0)
    if added_total > 0:
        with _MEM_LOCK:
            for bkey in by_bucket:
                for _k in [k for k in _CACHED_DECISION if k == bkey or k.startswith(bkey + ":p") or k.startswith("auto:")]:
                    _CACHED_DECISION.pop(_k, None)
    return added_total


def _parse_header_float(headers: Mapping[str, Any], *names: str) -> Optional[float]:
    lower = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    for name in names:
        raw = lower.get(name.lower())
        if raw is None or not raw.strip():
            continue
        try:
            return float(raw.strip())
        except ValueError:
            continue
    return None


def record_rate_limit_signal(
    provider: str,
    model: str = "",
    *,
    status_code: int = 429,
    headers: Optional[Mapping[str, Any]] = None,
    body_text: str = "",
    account_fp: str = "default",
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Self-calibrate empirical 5h/7d WQU ceilings from real 429/1308/1310 signals."""
    if status_code != 429 and not _RATE_LIMIT_BODY_RE.search(body_text or ""):
        return {"calibrated": False}
    ts = float(now if now is not None else time.time())
    norm_p = normalize_provider(provider, model)
    bkey = _bucket_key(norm_p, account_fp)
    hdrs = headers or {}
    retry_after = _parse_header_float(hdrs, "retry-after")
    is_weekly = (
        (retry_after is not None and retry_after > WINDOW_5H_S)
        or "week" in (body_text or "").lower()
        or "7d" in (body_text or "").lower()
    )
    _body_low = (body_text or "").lower()
    is_5h = (
        "5h" in _body_low
        or "5-hour" in _body_low
        or "1308" in _body_low
        or (not is_weekly and retry_after is not None and retry_after >= 300.0)
    )

    def _mutate(state: Dict[str, Any]) -> Dict[str, Any]:
        bucket = state["buckets"].setdefault(bkey, {"events": []})
        events = _prune_events(bucket.get("events") or [], ts)
        bucket["events"] = events
        used_5h = sum(w for t, w in events if t >= ts - WINDOW_5H_S)
        used_7d = sum(w for t, w in events if t >= ts - WINDOW_7D_S)
        changed = False
        if is_5h and used_5h > 10_000:
            bucket["calibrated_5h_wqu"] = round(used_5h * CALIBRATION_SAFETY_MARGIN, 2)
            changed = True
        if is_weekly and used_7d > 50_000:
            bucket["calibrated_7d_wqu"] = round(used_7d * CALIBRATION_SAFETY_MARGIN, 2)
            changed = True
        # Parse Anthropic/OpenAI remaining token headers as a secondary hint.
        rem_tok = _parse_header_float(
            hdrs,
            "anthropic-ratelimit-tokens-remaining",
            "x-ratelimit-remaining-tokens",
        )
        lim_tok = _parse_header_float(
            hdrs,
            "anthropic-ratelimit-tokens-limit",
            "x-ratelimit-limit-tokens",
        )
        if lim_tok and lim_tok > 0:
            bucket["header_token_limit"] = lim_tok
        if rem_tok is not None:
            bucket["header_token_remaining"] = rem_tok
        bucket["last_rate_limit_at"] = ts
        bucket["last_rate_limit_code"] = int(status_code)
        return {
            "calibrated": changed,
            "calibrated_5h_wqu": bucket.get("calibrated_5h_wqu"),
            "calibrated_7d_wqu": bucket.get("calibrated_7d_wqu"),
        }

    res = _with_state_lock(True, _mutate)
    with _MEM_LOCK:
        for _k in [k for k in _CACHED_DECISION if k == bkey or k.startswith(bkey + ":p") or k.startswith("auto:")]:
            _CACHED_DECISION.pop(_k, None)
    return res


def set_plan(plan: str, *, provider: str = "", account_fp: str = "default") -> Dict[str, Any]:
    norm_plan = (plan or "").strip().lower()
    if norm_plan not in PLAN_PRESETS and norm_plan != "auto":
        raise ValueError(f"Unknown plan '{plan}'. Valid: auto, {', '.join(sorted(PLAN_PRESETS))}")
    if provider:
        bkey = _bucket_key(provider, account_fp)

        def _mutate(state: Dict[str, Any]) -> None:
            ov = state["overrides"].setdefault(bkey, {})
            ov["plan"] = norm_plan
            _b = state["buckets"].get(bkey)
            if isinstance(_b, dict):
                _b.pop("calibrated_5h_wqu", None)
                _b.pop("calibrated_7d_wqu", None)

        _with_state_lock(True, _mutate)
    else:
        from tokensafe.config_store import write_config
        write_config({"quota_plan": norm_plan}, reason="quota set-plan")
    with _MEM_LOCK:
        _CACHED_DECISION.clear()
    return {"plan": norm_plan, "provider": provider or "global"}


def set_budget(
    *,
    budget_5h_wqu: Optional[float] = None,
    budget_7d_wqu: Optional[float] = None,
    provider: str = "generic",
    account_fp: str = "default",
) -> Dict[str, Any]:
    bkey = _bucket_key(provider, account_fp)

    def _mutate(state: Dict[str, Any]) -> Dict[str, Any]:
        ov = state["overrides"].setdefault(bkey, {})
        if budget_5h_wqu is not None and budget_5h_wqu > 0:
            ov["budget_5h_wqu"] = float(budget_5h_wqu)
        if budget_7d_wqu is not None and budget_7d_wqu > 0:
            ov["budget_7d_wqu"] = float(budget_7d_wqu)
        return dict(ov)

    res = _with_state_lock(True, _mutate)
    with _MEM_LOCK:
        for _k in [k for k in _CACHED_DECISION if k == bkey or k.startswith(bkey + ":p") or k.startswith("auto:")]:
            _CACHED_DECISION.pop(_k, None)
    return {"bucket": bkey, "override": res}


def reset_state(provider: str = "", account_fp: str = "") -> None:
    def _mutate(state: Dict[str, Any]) -> None:
        if provider:
            state["buckets"].pop(_bucket_key(provider, account_fp or "default"), None)
        else:
            state["buckets"] = {}
            state["overrides"] = {}

    _with_state_lock(True, _mutate)
    with _MEM_LOCK:
        _CACHED_DECISION.clear()


def _format_hud(util_5h: float, util_7d: float, eta_5h_h: Optional[float], eta_7d_d: Optional[float], gear: int) -> str:
    p5 = int(round(min(999.0, util_5h * 100.0)))
    p7 = int(round(min(999.0, util_7d * 100.0)))
    e5 = f"{eta_5h_h:.1f}h ✓" if (eta_5h_h is not None and eta_5h_h >= 5.0) else (f"{eta_5h_h:.1f}h" if eta_5h_h is not None else "∞")
    e7 = f"{eta_7d_d:.1f}d ✓" if (eta_7d_d is not None and eta_7d_d >= 7.0) else (f"{eta_7d_d:.1f}d" if eta_7d_d is not None else "∞")
    return f"5h: {p5}% (ETA {e5}) | 7d: {p7}% (ETA {e7}) | Gear {gear}"


def _window_time_remaining(events: List[List[Any]], now: float, window_s: float) -> float:
    oldest_in_win = None
    cutoff = now - window_s
    for t, _w in events:
        if t >= cutoff:
            oldest_in_win = t if oldest_in_win is None else min(oldest_in_win, t)
    if oldest_in_win is None:
        return window_s
    return max(60.0, (oldest_in_win + window_s) - now)


def _evaluate_bucket_from_state(
    state: Dict[str, Any],
    norm_p: str,
    model: str,
    account_fp: str,
    par: int,
    ts: float,
) -> AutopilotDecision:
    bkey = _bucket_key(norm_p, account_fp)
    bucket = (state.get("buckets") or {}).get(bkey) or {}
    ov = (state.get("overrides") or {}).get(bkey) or {}
    events = _prune_events(bucket.get("events") or [], ts)
    plan = str(ov.get("plan") or infer_plan(norm_p, model))
    if plan == "auto" or plan not in PLAN_PRESETS:
        plan = infer_plan(norm_p, model)
    preset_5h, preset_7d = PLAN_PRESETS.get(plan, PLAN_PRESETS["custom"])
    _ov_b5 = ov.get("budget_5h_wqu")
    _ov_b7 = ov.get("budget_7d_wqu")
    _cal_b5 = bucket.get("calibrated_5h_wqu")
    _cal_b7 = bucket.get("calibrated_7d_wqu")
    calibrated = bool(_cal_b5 or _cal_b7)
    b5 = float(_ov_b5 if _ov_b5 is not None else (_cal_b5 if _cal_b5 is not None else preset_5h))
    b7 = float(_ov_b7 if _ov_b7 is not None else (_cal_b7 if _cal_b7 is not None else preset_7d))
    b5 = max(1.0, b5)
    b7 = max(1.0, b7)
    budget_known = bool(
        calibrated or _ov_b5 is not None or _ov_b7 is not None
        or str(ov.get("plan") or "auto") in PLAN_PRESETS or _plan_configured()
    )

    used_5h = sum(w for t, w in events if t >= ts - WINDOW_5H_S)
    used_7d = sum(w for t, w in events if t >= ts - WINDOW_7D_S)
    u5 = used_5h / b5
    u7 = used_7d / b7

    # EWMA-like blended short (15m) and medium (60m) burn rate in WQU/sec.
    burn_15m = sum(w for t, w in events if t >= ts - EWMA_SHORT_S) / EWMA_SHORT_S
    burn_60m = sum(w for t, w in events if t >= ts - EWMA_LONG_S) / EWMA_LONG_S
    burn_7d = used_7d / WINDOW_7D_S
    eff_burn_5h = max(burn_15m * 0.65 + burn_60m * 0.35, 0.0)
    eff_burn_7d = max(burn_60m * 0.35 + burn_7d * 0.65, 0.0)
    if par > 1:
        # Parallel windows accelerate consumption pressure proportionally.
        par_factor = min(3.0, 1.0 + 0.25 * (par - 1))
        eff_burn_5h *= par_factor

    t_rem_5h = _window_time_remaining(events, ts, WINDOW_5H_S)
    t_rem_7d = _window_time_remaining(events, ts, WINDOW_7D_S)
    r_safe_5h = max(1e-6, (b5 - used_5h) / t_rem_5h) if used_5h < b5 else 1e-6
    r_safe_7d = max(1e-6, (b7 - used_7d) / t_rem_7d) if used_7d < b7 else 1e-6

    p5 = (eff_burn_5h / r_safe_5h) if eff_burn_5h > 0 else 0.0
    p7 = (eff_burn_7d / r_safe_7d) if eff_burn_7d > 0 else 0.0
    pressure = max(p5, p7, u5, u7)

    # Gear selection (Reserve Shield keeps final 10% intact when >15m left in window).
    if not budget_known:
        gear = 0
    elif (u5 >= 0.90 and t_rem_5h > RESERVE_SHIELD_MIN_REMAINING_S) or (u7 >= 0.90 and t_rem_7d > RESERVE_SHIELD_MIN_REMAINING_S):
        gear = 3
    elif pressure >= 0.90 or u5 >= 0.75 or u7 >= 0.75:
        gear = 2
    elif pressure >= 0.65 or u5 >= 0.50 or u7 >= 0.50:
        gear = 1
    else:
        gear = 0

    import datetime as _dt
    peak_active = norm_p == "zai" and is_zai_peak_hour(_dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc))
    if peak_active and budget_known and u5 >= 0.35 and gear < 3:
        gear += 1

    eta_5h_h = round((max(0.0, b5 - used_5h) / eff_burn_5h) / 3600.0, 2) if eff_burn_5h > 0 else None
    eta_7d_d = round((max(0.0, b7 - used_7d) / eff_burn_7d) / 86400.0, 2) if eff_burn_7d > 0 else None

    pol = _GEAR_POLICY[gear]
    return AutopilotDecision(
        enabled=True,
        provider=norm_p,
        account_key=bkey,
        plan=plan,
        gear=gear,
        gear_name=pol["name"],
        pressure=round(pressure, 3),
        util_5h=round(u5, 4),
        util_7d=round(u7, 4),
        used_5h_wqu=round(used_5h, 2),
        budget_5h_wqu=round(b5, 2),
        used_7d_wqu=round(used_7d, 2),
        budget_7d_wqu=round(b7, 2),
        eta_5h_hours=eta_5h_h,
        eta_7d_days=eta_7d_d,
        epoch_ceiling=int(pol["epoch_ceiling"]),
        mcp_response_budget_bytes=int(pol["mcp_response_budget_bytes"]),
        thinking_cap_tokens=pol["thinking_cap_tokens"],
        effort_cap=pol["effort_cap"],
        offload_policy=str(pol["offload_policy"]),
        max_parallel_subagents=int(pol["max_parallel_subagents"]),
        handoff_threshold_tokens=int(pol["handoff_threshold_tokens"]),
        calibrated=calibrated,
        peak_active=peak_active,
        parallel_sessions=par,
        hud_line=_format_hud(u5, u7, eta_5h_h, eta_7d_d, gear),
    )


def evaluate_autopilot(
    provider: str = "",
    model: str = "",
    *,
    account_fp: str = "default",
    parallel_sessions: int = 1,
    now: Optional[float] = None,
    use_cache: bool = True,
) -> AutopilotDecision:
    """Compute live Gear 0..3 policy from rolling 5h/7d WQU and burn-rate EWMA."""
    norm_p = normalize_provider(provider, model)
    ts = float(now if now is not None else time.time())
    par = max(1, int(parallel_sessions or 1))
    is_auto_bucket = (not (provider or "").strip() and not (model or "").strip() and (account_fp or "default") == "default")
    bkey = _bucket_key(norm_p, account_fp)
    _ck = f"auto:p{par}" if is_auto_bucket else f"{bkey}:p{par}"
    if use_cache and now is None:
        with _MEM_LOCK:
            cached = _CACHED_DECISION.get(_ck)
            if cached and (ts - cached[0]) < _DECISION_CACHE_TTL_S:
                return cached[1]

    if not autopilot_enabled():
        pol = _GEAR_POLICY[0]
        plan = infer_plan(norm_p, model)
        b5, b7 = PLAN_PRESETS.get(plan, PLAN_PRESETS["custom"])
        return AutopilotDecision(
            enabled=False, provider=norm_p, account_key=bkey, plan=plan,
            gear=0, gear_name="Cruise", pressure=0.0,
            util_5h=0.0, util_7d=0.0, used_5h_wqu=0.0, budget_5h_wqu=b5,
            used_7d_wqu=0.0, budget_7d_wqu=b7, eta_5h_hours=None, eta_7d_days=None,
            epoch_ceiling=pol["epoch_ceiling"],
            mcp_response_budget_bytes=pol["mcp_response_budget_bytes"],
            thinking_cap_tokens=pol["thinking_cap_tokens"],
            effort_cap=pol["effort_cap"],
            offload_policy=pol["offload_policy"],
            max_parallel_subagents=pol["max_parallel_subagents"],
            handoff_threshold_tokens=pol["handoff_threshold_tokens"],
            calibrated=False, peak_active=False, parallel_sessions=par,
            hud_line="Quota Autopilot: OFF",
        )

    def _read_all_state(state: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "buckets": dict(state.get("buckets") or {}),
            "overrides": dict(state.get("overrides") or {}),
        }

    snapshot = _with_state_lock(False, _read_all_state) or {"buckets": {}, "overrides": {}}
    if is_auto_bucket:
        cutoff_5h = ts - WINDOW_5H_S
        best: Optional[AutopilotDecision] = None
        for k, b in snapshot["buckets"].items():
            if not isinstance(b, dict):
                continue
            p_part, _, a_part = k.partition(":")
            if not p_part.strip():
                continue
            evs = _prune_events(b.get("events") or [], ts)
            if not any(t >= cutoff_5h for t, _w in evs):
                continue
            cand = _evaluate_bucket_from_state(
                snapshot, normalize_provider(p_part, ""), "", a_part or "default", par, ts,
            )
            if best is None or (cand.gear, max(cand.util_5h, cand.util_7d)) > (best.gear, max(best.util_5h, best.util_7d)):
                best = cand
        if best is not None:
            if use_cache and now is None:
                with _MEM_LOCK:
                    if len(_CACHED_DECISION) >= 256:
                        _CACHED_DECISION.clear()
                    _CACHED_DECISION[_ck] = (ts, best)
            return best

    decision = _evaluate_bucket_from_state(snapshot, norm_p, model, account_fp, par, ts)
    if use_cache and now is None:
        with _MEM_LOCK:
            if len(_CACHED_DECISION) >= 256:
                _CACHED_DECISION.clear()
            _CACHED_DECISION[_ck] = (ts, decision)
    return decision


def summary_all_buckets(now: Optional[float] = None) -> Dict[str, Any]:
    """Snapshot of all tracked provider/account buckets for CLI/MCP status."""
    def _keys(state: Dict[str, Any]) -> List[str]:
        return sorted(set(state.get("buckets", {}).keys()) | set(state.get("overrides", {}).keys()))

    keys = _with_state_lock(False, _keys)
    buckets: Dict[str, Any] = {}
    for k in keys:
        prov, _, acct = k.partition(":")
        buckets[k] = evaluate_autopilot(prov, account_fp=acct or "default", now=now, use_cache=False).to_dict()
    return {"enabled": autopilot_enabled(), "state_path": state_path(), "buckets": buckets}
