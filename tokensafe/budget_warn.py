"""One measured context-budget warning per turn, for every host.

Antigravity's PreInvocation hook carried this logic; the Claude Code family
(ZCode, Claude, Kimi, ...) had no such signal, so the installed protocol rule
had to tell the model to poll `session_context(action='budget')` by hand — a
model call per large task for a figure the harness can compute for free.

The warning is the harness's own resource signal: it fires on a *measured*
figure only (an estimate is a floor and would warn on the wrong turns), once
per (turn, band), so a turn cannot warn twice while growing past the next band.
"""

from __future__ import annotations

import os
from typing import Any, Dict

_EVENT = "BUDGET_WARNING"

# Agents whose transcript parser knows where the provider's usage block is.
_KNOWN_AGENTS = ("claude_code", "claude", "kimi", "kimi_code", "zcode")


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
    prev_band = str(details.get("band") or "") if isinstance(details, dict) else ""
    try:
        prev_pct = float(details.get("budget_pct") or 0.0) if isinstance(details, dict) else 0.0
    except (TypeError, ValueError):
        prev_pct = 0.0
    try:
        cur_pct = float(budget_pct)
    except (TypeError, ValueError):
        cur_pct = 0.0
    if prev_band == band:
        if not (band == "critical" and cur_pct >= 150.0 and int(cur_pct // 50) > int(prev_pct // 50)):
            return {}
    escalated = band == "critical" and cur_pct >= 150.0
    if host_agent == "antigravity" and not _proxy_active():
        compact_note = (
            f" Optional: session_context(action='compact', transcript_path='{transcript_path}') "
            "builds a resumable digest and resets read deltas, but does not evict host history."
            if transcript_path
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
    elif transcript_path:
        prefix = "URGENT: " if escalated else ""
        action = (f"{prefix}Call tokensafe:session_context(action='compact', "
                  f"transcript_path='{transcript_path}') now to fold past turns before continuing.")
    else:
        action = str(budget.get("recommendation") or "")
    used = budget.get("used_tokens") or budget.get("used_estimated") or 0
    limit = budget.get("effective_limit_tokens") or budget.get("window_tokens") or 0
    window = int(budget.get("window_tokens") or 0)
    lead = "🚨 **Context Budget (URGENT):**" if escalated else "🧠 **Context Budget:**"
    text = (
        f"{lead} ~{budget_pct}% of the fold budget measured "
        f"({int(used):,}/{int(limit):,} tokens; window {window:,}). {action}"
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
