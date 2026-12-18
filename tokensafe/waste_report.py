"""Waste report: where the token budget went without a return.

``tokensafe report --waste`` answers the question the savings dashboards do not:
which patterns still cost tokens. Every section carries the occurrence count,
the tokens at stake and the one action that removes the pattern. The report is
read-only -- it never writes to the metrics database.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from tokensafe.timeutil import utc_cutoff_iso, utc_now_iso

DEFAULT_DAYS = 7

# A repeat read that a hook refused: the full hit would have re-sent the file.
REREAD_EVENTS = ("READ_DEDUPE", "STALE_EDIT_ASK", "SUBAGENT_DEDUP", "IMAGE_DEDUPE")

_GUARD_PREFIXES = ("GUARD_", "WIRE_GUARD_")


def _section(key: str, title: str, count: int, tokens: int, action: str,
             evidence: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "key": key,
        "title": title,
        "count": int(count),
        "tokens": int(tokens),
        "action": action,
        "evidence": evidence or {},
    }


def _original_tokens(events: List[Dict[str, Any]]) -> int:
    return sum(max(0, int(e.get("original_tokens") or 0)) for e in events)


def _mistakes_in_window(days: int, project_root: Optional[str] = None) -> int:
    """Entries added to the mistakes ledger inside the window (epoch stamps)."""
    try:
        from tokensafe.mistakes import MistakesLedger
        entries = MistakesLedger.list_mistakes(project_root=project_root, active_only=False)
    except Exception:
        return 0
    floor = time.time() - days * 86400.0
    count = 0
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        try:
            stamp = float(entry.get("timestamp") or 0)
        except (TypeError, ValueError):
            continue
        if stamp >= floor:
            count += 1
    return count


def build_waste_report(days: int = DEFAULT_DAYS, tracker: Any = None,
                       project_root: Optional[str] = None) -> Dict[str, Any]:
    """Build the waste report from the metrics DB for the last ``days`` days.

    ``tokens`` per section is the mass at stake for that pattern (blocked
    re-reads, folded-away result size, cache-miss prompt tokens), never a
    dollar figure and never a claim that the tokens were billed twice.
    """
    days = max(1, int(days or DEFAULT_DAYS))
    if tracker is None:
        from tokensafe.metrics import MetricsTracker
        tracker = MetricsTracker()
    since = utc_cutoff_iso(days=days)
    events = tracker.get_events_since(since)

    by_type: Dict[str, List[Dict[str, Any]]] = {}
    for ev in events:
        by_type.setdefault(str(ev.get("event_type") or ""), []).append(ev)

    rereads = [ev for name in REREAD_EVENTS for ev in by_type.get(name, [])]
    loops = by_type.get("LOOP_GUARD", [])
    mistakes = _mistakes_in_window(days, project_root)
    no_path = by_type.get("APPLY_EDITS_NO_PATH", [])
    folds = by_type.get("MCP_FOLD", [])
    folded_tokens = sum(
        max(0, int(ev.get("original_tokens") or 0) - int(ev.get("optimized_tokens") or 0))
        for ev in folds
    )

    expands = []
    for ev in by_type.get("TOOL_CALL", []):
        details = ev.get("details") if isinstance(ev.get("details"), dict) else {}
        tool = str(details.get("tool") or "")
        action = str(details.get("action") or "").strip().lower()
        if tool == "expand_ref" or action == "expand":
            expands.append(ev)

    guard_events = [
        ev for name, group in by_type.items()
        if name.startswith(_GUARD_PREFIXES) for ev in group
    ]

    cache = tracker.get_cache_miss_summary(days=days)

    sections = [
        _section(
            "rereads", "Repeated reads", len(rereads), _original_tokens(rereads),
            "reuse the slice already in context or ask for a symbol/range "
            "(smart_read_file) instead of re-reading the same bytes",
            {"events": len(rereads)},
        ),
        _section(
            "loops", "Loops and mistakes", len(loops) + mistakes, _original_tokens(loops),
            "read session_context(action='mistakes') before retrying a failed approach; "
            "a loop guard firing means the same call was repeated",
            {"loop_guard": len(loops), "mistakes": mistakes},
        ),
        _section(
            "edits_no_path", "apply_edits without path", len(no_path), 0,
            "pass edits=[{path, hunks:[...]}] or a top-level path shorthand; "
            "a call without a path edits nothing and costs a round trip",
            {"events": len(no_path)},
        ),
        _section(
            "large_results", "Large tool results (MCP_FOLD)", len(folds), folded_tokens,
            "narrow the call (symbol/range, max_results, smaller pages) so the result "
            "fits without a fold; expanding it back costs another round trip",
            {"events": len(folds), "folded_tokens": folded_tokens},
        ),
        _section(
            "fold_expand", "Folded results expanded back", len(expands), 0,
            "a fold marker you expanded means the original call was too broad: "
            "ask for less up front instead of fold-then-expand",
            {"folds": len(folds), "expands": len(expands)},
        ),
        _section(
            "cache_miss", "Cache misses", int(cache.get("turns") or 0),
            int(cache.get("fresh_tokens") or 0),
            "keep the prompt prefix stable (no edits to earlier turns, no reordering) "
            "so the provider serves the cached prefix",
            {
                "turns": int(cache.get("turns") or 0),
                "fresh_tokens": int(cache.get("fresh_tokens") or 0),
                "cache_read_tokens": int(cache.get("cache_read_tokens") or 0),
                "cache_hit_pct": float(cache.get("cache_hit_pct") or 0.0),
            },
        ),
        _section(
            "guards", "Guard blocks", len(guard_events), _original_tokens(guard_events),
            "read the guard reason and fix the call instead of retrying it; "
            "WIRE_GUARD_* means the session ran without hooks -- run `tokensafe doctor`",
            {"events": len(guard_events)},
        ),
    ]

    total_tokens = sum(section["tokens"] for section in sections)
    return {
        "days": days,
        "window_start": since,
        "generated_at": utc_now_iso(),
        "events_scanned": len(events),
        "total_tokens": total_tokens,
        "sections": sections,
    }


def render_waste_report(report: Dict[str, Any]) -> str:
    """Markdown table of the sections; zero-count rows are summarised as clean."""
    days = report.get("days", DEFAULT_DAYS)
    lines = [
        f"TokenSafe waste report - last {days} day(s) since {report.get('window_start', '')}",
        f"Scanned {int(report.get('events_scanned') or 0):,} events - "
        f"tokens at stake: {int(report.get('total_tokens') or 0):,}",
        "",
        "| Area | Count | Tokens | Action |",
        "| --- | ---: | ---: | --- |",
    ]
    clean: List[str] = []
    for section in report.get("sections") or []:
        count = int(section.get("count") or 0)
        tokens = int(section.get("tokens") or 0)
        if count == 0 and tokens == 0:
            clean.append(str(section.get("title") or section.get("key") or ""))
            continue
        action = str(section.get("action") or "").replace("|", "/")
        lines.append(
            f"| {section.get('title', '')} | {count:,} | {tokens:,} | {action} |"
        )
    if clean:
        lines += ["", "No waste detected in: " + ", ".join(clean) + "."]
    if report.get("total_tokens") == 0 and not clean:
        lines += ["", "No waste detected."]
    return "\n".join(lines)
