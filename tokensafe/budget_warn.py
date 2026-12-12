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

from typing import Any, Dict

_EVENT = "BUDGET_WARNING"

# Agents whose transcript parser knows where the provider's usage block is.
_KNOWN_AGENTS = ("claude_code", "claude", "kimi", "kimi_code", "zcode")


def budget_warning(tracker: Any, session_id: str, *, model: str = "",
                   history_tokens: int = 0, transcript_path: str = "",
                   agent: str = "auto") -> Dict[str, Any]:
    """The warning for this step as {"text", "band", "budget_pct"}, or {}.

    Records the BUDGET_WARNING event itself, so both hooks share one dedupe.
    `agent` selects the transcript parser: `auto` guesses, and a guess can fall
    back to a text estimate that never crosses the band — the host's own hook
    knows which agent it runs under, so it passes the name.
    """
    if tracker is None or not session_id:
        return {}
    hint = (agent or "auto").strip().lower()
    if hint not in _KNOWN_AGENTS:
        hint = "auto"
    try:
        from tokensafe.agent import context as kernel
        budget = kernel.estimate_budget(
            tracker,
            session_id,
            model=model,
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
    if (isinstance(details, dict)
            and str(details.get("band") or "") == band
            and int(details.get("turn_id") or 0) == turn_id):
        return {}
    if transcript_path:
        action = (f"Call tokensafe:session_context(action='compact', "
                  f"transcript_path='{transcript_path}') now to fold past turns before continuing.")
    else:
        action = str(budget.get("recommendation") or "")
    used = budget.get("used_tokens") or budget.get("used_estimated") or 0
    limit = budget.get("effective_limit_tokens") or budget.get("window_tokens") or 0
    window = int(budget.get("window_tokens") or 0)
    text = (
        f"🧠 **Context Budget:** ~{budget_pct}% of the fold budget measured "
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
                "agent": hint,
            },
        )
    except Exception:
        return {}
    return {"text": text, "band": band, "budget_pct": budget_pct}
