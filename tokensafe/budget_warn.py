"""One measured context-budget warning per (session, band), for every host.

Antigravity's PreInvocation hook carried this logic; the Claude Code family
(ZCode, Claude, Kimi, ...) had no such signal, so the installed protocol rule
had to tell the model to poll `session_context(action='budget')` by hand — a
model call per large task for a figure the harness can compute for free.

The warning is the harness's own resource signal: it fires on a *measured*
figure only (an estimate is a floor and would warn on the wrong turns), once
per (session_id, band) with at most one escalation when budget_pct crosses
150% in critical band, so long sessions are not spammed on every turn.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

_EVENT = "BUDGET_WARNING"

# Agents whose transcript parser knows where the provider's usage block is.
_KNOWN_AGENTS = ("claude_code", "claude", "kimi", "kimi_code", "zcode")

# Bare Layer-1 Antigravity sessions already open at ~23k-26k tokens (system
# prompt + skills + MCP schemas). Keep Gear 2/3 autopilot ceilings at or above
# this floor when no L2 proxy is active so turn 1 never starts at >150% critical.
_MIN_L1_AUTOPILOT_CEILING = 45_000


def _proxy_active() -> bool:
    try:
        import time as _time
        from tokensafe.paths import resolve_data_dir
        marker = os.path.join(resolve_data_dir(), ".proxy_active")
        return os.path.exists(marker) and (_time.time() - os.path.getmtime(marker) < 120.0)
    except Exception:
        return False


def budget_warning(tracker: Any, session_id: str, *, model: str = "",
                   history_tokens: int = 0, transcript_path: str = "",
                   agent: str = "auto") -> Dict[str, Any]:
    """The warning for this step as {"text", "band", "budget_pct"}, or {}.

    Records the BUDGET_WARNING event itself, so both hooks share one dedupe.
    Deduplicates per (session_id, band) with at most one escalation when
    budget_pct crosses 150% in critical band.
    """
    if tracker is None or not session_id:
        return {}
    host_agent = (agent or "auto").strip().lower()
    hint = host_agent if host_agent in _KNOWN_AGENTS else "auto"
    try:
        from tokensafe.agent import context as kernel
        eff_model = (model or "").strip()
        if not eff_model and transcript_path:
            try:
                from tokensafe.adapter_core import resolve_event_model
                eff_model = resolve_event_model(transcript_path, session_id) or ""
            except Exception:
                eff_model = ""
        budget = kernel.estimate_budget(
            tracker,
            session_id,
            model=eff_model,
            history_tokens=history_tokens,
            transcript_path=transcript_path,
            agent=hint,
        )
    except Exception:
        return {}
    budget_pct = budget.get("budget_pct")
    band = str(budget.get("threshold") or "")
    if budget.get("measurement") != "measured" or budget_pct is None:
        return {}
    used = int(budget.get("used_tokens") or budget.get("used_estimated") or 0)
    limit = int(budget.get("effective_limit_tokens") or budget.get("window_tokens") or 0)
    if used > int(budget.get("window_tokens") or 0) > 0:
        # A prompt larger than the assumed window was accepted, so the assumption
        # (200k for any "claude") is wrong: this is a 1M-window session.
        try:
            from tokensafe.governor import ContextBudget
            window_real = max(1_000_000, used)
            limit = ContextBudget.effective_limit(eff_model, window_real) or limit
            budget_pct = round(used * 100.0 / max(1, limit), 1)
            budget = {**budget, "window_tokens": window_real, "effective_limit_tokens": limit,
                      "used_pct": round(used * 100.0 / window_real, 1)}
            band = "critical" if budget_pct >= 95.0 else "warning" if budget_pct >= 80.0 else "healthy"
        except Exception:
            pass
    autopilot_note = ""
    try:
        from tokensafe.quota_autopilot import evaluate_autopilot as _qa_eval
        _qa = _qa_eval(provider="" if host_agent == "auto" else host_agent)
        if _qa.enabled and _qa.gear >= 1 and _qa.epoch_ceiling is not None:
            _ceil = int(_qa.epoch_ceiling)
            if not _proxy_active():
                _ceil = max(_ceil, _MIN_L1_AUTOPILOT_CEILING)
            gear_limit = min(limit or _ceil, _ceil)
            if gear_limit > 0 and (limit <= 0 or gear_limit < limit):
                limit = gear_limit
                budget_pct = round(used * 100.0 / max(1, limit), 1)
                if budget_pct >= 95.0:
                    band = "critical"
                elif budget_pct >= 75.0:
                    band = "warning"
                else:
                    band = "ok"
                autopilot_note = f" [Autopilot Gear {_qa.gear}: {_qa.gear_name}]"
    except Exception:
        pass
    if band not in ("warning", "critical"):
        return {}
    try:
        turn_start = tracker.get_last_event(session_id, "TURN_START") or {}
    except Exception:
        turn_start = {}
    turn_id = int(turn_start.get("id") or 0)
    try:
        already = tracker.get_last_event(session_id, _EVENT) or {}
    except Exception:
        already = {}
    details = already.get("details") if isinstance(already, dict) else {}
    if isinstance(details, str):
        try:
            import json as _json
            details = _json.loads(details)
        except (ValueError, TypeError):
            details = {}
    if not isinstance(details, dict):
        details = {}
    prev_band = str(details.get("band") or "")
    try:
        prev_pct = float(details.get("budget_pct") or 0.0)
    except (TypeError, ValueError):
        prev_pct = 0.0
    try:
        prev_turn_id = int(details.get("turn_id") or 0)
    except (TypeError, ValueError):
        prev_turn_id = 0
    try:
        prev_used = int(details.get("used_tokens") or 0)
    except (TypeError, ValueError):
        prev_used = 0
    try:
        cur_pct = float(budget_pct)
    except (TypeError, ValueError):
        cur_pct = 0.0
    # Suppress immediate post-compaction churn: after a fresh COMPACTION_RECOVERY,
    # let the session grow back past 60k tokens (and >= 20% of a >= 500k window)
    # before re-emitting BUDGET_WARNING.
    try:
        last_rec = tracker.get_last_event(session_id, "COMPACTION_RECOVERY") or {}
        rec_id = int(last_rec.get("id") or 0) if isinstance(last_rec, dict) else 0
        warn_id = int(already.get("id") or 0) if isinstance(already, dict) else 0
        win_tokens_chk = int(budget.get("window_tokens") or 0)
        raw_win_pct = budget.get("used_pct")
        win_pct_chk = (
            float(raw_win_pct)
            if raw_win_pct is not None
            else (used * 100.0 / win_tokens_chk if win_tokens_chk > 0 else 0.0)
        )
        if rec_id > 0 and rec_id >= warn_id and used < 60_000 and (win_tokens_chk <= 0 or win_pct_chk < 25.0):
            return {}
    except Exception:
        pass
    if prev_band == band:
        if not (band == "critical" and cur_pct >= 150.0 and int(cur_pct // 50) > int(prev_pct // 50)):
            return {}
        if prev_used > 0:
            window_for_growth = int(budget.get("window_tokens") or 0)
            win_pct_cur = float(budget.get("used_pct") or 0.0)
            if window_for_growth >= 500_000 and win_pct_cur < 30.0 and prev_pct >= 200.0:
                min_growth = 80_000
            else:
                min_growth = 60_000 if (turn_id > 0 and prev_turn_id == turn_id) else 40_000
            if (used - prev_used) < min_growth:
                return {}
    escalated = band == "critical" and cur_pct >= 150.0
    safe_tp = str(transcript_path or "").replace("\r", "").replace("\n", "")
    if host_agent == "antigravity" and not _proxy_active():
        compact_note = (
            f" Optional: session_context(action='compact', transcript_path={safe_tp!r}) "
            "builds a resumable digest and resets read deltas, but does not evict host history."
            if safe_tp
            else " Note: session_context(action='compact') only builds a digest/resets read deltas "
            "and does not evict host history."
        )
        if escalated:
            action = (
                "URGENT: context exceeded 150% of the fold budget. Stop growing this window — "
                "ask the user to run /compact or delegate the next subtask to a subagent before "
                "editing more files." + compact_note
            )
        else:
            action = (
                "Context is large; consider /compact or delegating independent subtasks to a "
                "subagent before continuing." + compact_note
            )
    elif safe_tp:
        prefix = "URGENT: " if escalated else ""
        action = (f"{prefix}Call tokensafe:session_context(action='compact', "
                  f"transcript_path={safe_tp!r}) now to fold past turns before continuing.")
    else:
        action = str(budget.get("recommendation") or "")
    window = int(budget.get("window_tokens") or 0)
    win_pct = budget.get("used_pct")
    win_label = f"window {window:,} ({win_pct}%)" if win_pct is not None and window > 0 else f"window {window:,}"
    lead = "🚨 **Context Budget (URGENT):**" if escalated else "🧠 **Context Budget:**"
    text = (
        f"{lead}{autopilot_note} ~{budget_pct}% of fold budget "
        f"({int(used):,}/{int(limit):,} tokens; {win_label} measured). {action}"
    )
    try:
        tracker.record_event(
            session_id=session_id,
            event_type=_EVENT,
            original_tokens=0,
            optimized_tokens=0,
            details={
                "used_pct": budget.get("used_pct"),
                "budget_pct": budget_pct,
                "used_tokens": int(used),
                "effective_limit": budget.get("effective_limit_tokens"),
                "window": budget.get("window_tokens"),
                "band": band,
                "turn_id": turn_id,
                "measurement": budget.get("measurement"),
                "agent": host_agent,
            },
        )
    except Exception:
        return {}
    return {"text": text, "band": band, "budget_pct": budget_pct}


_COLD_EVENT = "COLD_CACHE_WARNING"


def _parse_iso_epoch(raw: Any) -> float:
    s = str(raw or "").strip()
    if not s:
        return 0.0
    try:
        import datetime as _dt
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = _dt.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return float(dt.timestamp())
    except (TypeError, ValueError):
        return 0.0


def _norm_model_name(name: str) -> str:
    return str(name or "").strip().lower()


def cold_cache_warning(
    tracker: Any,
    session_id: str,
    *,
    model: str = "",
    transcript_path: str = "",
    agent: str = "auto",
    workspace: str = "",
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Warn before a huge cold-cache spike (idle > TTL or model switch at large ctx).

    Kill switch: TOKENSAFE_COLD_CACHE_GUARD=0.
    Threshold: TOKENSAFE_COLD_CACHE_GUARD_TOKENS (default 100,000, lowered to Gear ceiling in Gear >= 1).
    """
    if os.environ.get("TOKENSAFE_COLD_CACHE_GUARD", "1").strip().lower() in ("0", "false", "no", "off"):
        return {}
    if tracker is None or not session_id:
        return {}
    get_turn = getattr(tracker, "get_last_usage_turn", None)
    if not callable(get_turn):
        return {}
    row = get_turn(session_id)
    if not isinstance(row, dict):
        return {}
    last_ctx = int(row.get("fresh_tokens") or 0) + int(row.get("cache_read_tokens") or 0)
    last_model = str(row.get("model") or "").strip()
    last_turn_id = int(row.get("id") or 0)
    last_ts = _parse_iso_epoch(row.get("ts"))
    raw_min = os.environ.get("TOKENSAFE_COLD_CACHE_GUARD_TOKENS", "").strip()
    try:
        min_ctx = max(10_000, int(raw_min)) if raw_min else 100_000
    except (TypeError, ValueError):
        min_ctx = 100_000
    host_agent = (agent or "auto").strip().lower()
    try:
        from tokensafe.quota_autopilot import evaluate_autopilot as _qa_eval
        _qa = _qa_eval(provider="" if host_agent == "auto" else host_agent)
        if _qa.enabled and _qa.gear >= 1:
            min_ctx = min(min_ctx, int(_qa.epoch_ceiling))
    except Exception:
        pass
    if last_ctx < min_ctx:
        return {}
    import time as _time
    now_ts = float(now if now is not None else _time.time())
    ttl_s = 290.0
    try:
        from tokensafe.proxy_pkg.governor import provider_cache_ttl_seconds
        ttl_s = float(provider_cache_ttl_seconds(host_agent, model or last_model))
    except Exception:
        pass
    idle_s = max(0.0, now_ts - last_ts) if last_ts > 0 else 0.0
    is_idle_cold = last_ts > 0 and idle_s >= ttl_s
    eff_model = (model or "").strip()
    is_model_switch = bool(eff_model and last_model and _norm_model_name(eff_model) != _norm_model_name(last_model))
    if not is_idle_cold and not is_model_switch:
        return {}
    if is_model_switch and is_idle_cold:
        reason = "model_switch_and_idle_ttl"
        cause = f"switched model ({last_model} → {eff_model}) after {int(idle_s)}s idle (TTL ~{int(ttl_s)}s)"
    elif is_model_switch:
        reason = "model_switch"
        cause = f"model changed ({last_model} → {eff_model})"
    else:
        reason = "idle_ttl"
        cause = f"idle {int(idle_s)}s >= ~{int(ttl_s)}s cache TTL"
    try:
        already = tracker.get_last_event(session_id, _COLD_EVENT) or {}
        prev_d = already.get("details") if isinstance(already, dict) else {}
        if isinstance(prev_d, dict) and int(prev_d.get("last_turn_id") or -1) == last_turn_id and str(prev_d.get("reason") or "") == reason:
            return {}
    except Exception:
        pass
    capsule_saved = False
    if transcript_path and os.path.isfile(transcript_path):
        try:
            from tokensafe.session_handoff import compile_resume_capsule
            compile_resume_capsule(transcript_path, workspace or "", session_id=session_id, agent=host_agent)
            capsule_saved = True
        except Exception:
            capsule_saved = False
    cap_note = " (Resume Capsule saved)" if capsule_saved else ""
    text = (
        f"🧊 **Cold-Cache Guard:** context is ~{last_ctx:,} tokens and {cause} — "
        f"continuing here will bill ~{last_ctx:,} fresh uncached tokens. "
        f"Run /compact or open a new session{cap_note} before continuing."
    )
    try:
        tracker.record_event(
            session_id=session_id,
            event_type=_COLD_EVENT,
            original_tokens=0,
            optimized_tokens=0,
            details={
                "last_turn_id": last_turn_id,
                "last_ctx": last_ctx,
                "idle_s": round(idle_s, 1),
                "ttl_s": ttl_s,
                "reason": reason,
                "prev_model": last_model,
                "model": eff_model or last_model,
                "capsule_saved": capsule_saved,
            },
        )
    except Exception:
        return {}
    return {"text": text, "reason": reason, "last_ctx": last_ctx, "idle_s": round(idle_s, 1)}
