"""Canonical savings report for agents and hooks.

Agents must never quote savings from a guess or from a stray database file: the
one source of truth is the canonical data dir resolved by ``tokensafe.paths``
(``TOKENSAFE_DATA_DIR`` or ``~/.tokensafe/data``). This module exposes it as a
single JSON-able report, including the difference between:
  * live events still in ``events`` / ``lifetime_aggregates``, and
  * how much of that history has already been synced to the cloud mirror
    (``pruned_synced_*``), a subset of the live total, not an addition.

Repository-local ``data/metrics.db`` files are legacy/test artifacts and are NOT
read here.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, Optional

from tokensafe.metrics import MetricsTracker
from tokensafe.paths import resolve_data_dir


def _pruned_synced(db_path: str) -> Dict[str, int]:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT pruned_synced_orig_tokens, pruned_synced_saved_tokens FROM lifetime_aggregates WHERE id = 1"
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return {"original_tokens": 0, "saved_tokens": 0}
        return {"original_tokens": int(row[0] or 0), "saved_tokens": int(row[1] or 0)}
    except Exception:
        return {"original_tokens": 0, "saved_tokens": 0}


def build_savings_report(tracker: Optional[MetricsTracker] = None) -> Dict[str, Any]:
    """Returns canonical totals, last event, and the cumulative explanation."""
    tracker = tracker or MetricsTracker()
    summary = tracker.get_summary()
    last_events = tracker.get_recent_events(limit=1)

    live_saved = int(summary.get("total_saved_tokens", 0))
    pruned = _pruned_synced(tracker.db_path)
    # summary already folds pruned events into lifetime_aggregates; the
    # pruned_synced_* columns hold the subset of that history already pushed to
    # the cloud mirror (telemetry_sync sends total - pruned_synced), so adding
    # them here would count the same tokens twice.
    cumulative = live_saved

    last_event = None
    if last_events:
        event = last_events[0]
        last_event = {
            "timestamp": event.get("timestamp"),
            "event_type": event.get("event_type"),
            "tool": event.get("event_type"),
            "session_id": event.get("session_id"),
            "saved_tokens": int(event.get("saved_tokens") or 0),
            "original_tokens": int(event.get("original_tokens") or 0),
            "optimized_tokens": int(event.get("optimized_tokens") or 0),
            "measurement": event.get("measurement") or "measured",
        }

    # Counts per event type, so a marker such as STRING_REPLACEMENT or PARSE_DROP
    # is readable from `tokensafe stats --json` without opening the database.
    events = {
        str(name): int((entry or {}).get("count") or 0)
        for name, entry in (summary.get("breakdown") or {}).items()
    }
    return {
        "source": "canonical",
        "events": events,
        "data_dir": resolve_data_dir(),
        "db_path": tracker.db_path,
        "total_events": int(summary.get("total_events", 0)),
        "sessions": int(summary.get("session_count", 0)),
        "saved_tokens_live": live_saved,
        "saved_tokens_measured": int(summary.get("total_saved_tokens_measured", 0)),
        "saved_tokens_estimated": int(summary.get("total_saved_tokens_estimated", 0)),
        "saved_tokens_legacy_unclassified": int(summary.get("total_saved_tokens_legacy", 0)),
        "saved_tokens_basis": summary.get("total_saved_tokens_basis", "estimated"),
        "pruned_synced_saved_tokens": pruned["saved_tokens"],
        "cumulative_saved_tokens": cumulative,
        "usd_saved_approx": summary.get("total_usd_saved", 0.0),
        "usd_saved_measured_approx": summary.get("total_usd_saved_measured", 0.0),
        "usd_saved_estimated_approx": summary.get("total_usd_saved_estimated", 0.0),
        "reduction_pct": summary.get("overall_reduction_pct", 0.0),
        "measured_reduction_pct": summary.get("measured_reduction_pct", 0.0),
        "last_event": last_event,
        "note": (
            "quote saved_tokens_measured as the savings figure; "
            "saved_tokens_estimated is counterfactual and saved_tokens_legacy_unclassified "
            "is pre-split rollup mass, both reported apart, never added to the measured figure; "
            "cumulative = measured + estimated + legacy (all sources) incl. locally pruned rollups; "
            "pruned_synced_* is the already-synced subset, not additive; "
            "per-turn delta must be read from last_event, never guessed"
        ),
    }
