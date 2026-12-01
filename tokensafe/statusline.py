"""Zero-token status line: today's measured savings for the host status bar.

The line is rendered by a host command, never injected into the conversation, so
it costs no tokens. It reads one aggregate row from the metrics DB and stays
silent (empty output) on any failure.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional


def _human(number: int) -> str:
    value = float(number or 0)
    for suffix in ("", "k", "M", "B"):
        if abs(value) < 1000 or suffix == "B":
            if suffix == "":
                return f"{int(value)}"
            return f"{value:.1f}{suffix}".replace(".0", "")
        value /= 1000.0
    return str(int(number or 0))


def render_statusline() -> str:
    """One compact line, or an empty string when there is nothing to show."""
    try:
        from tokensafe.metrics import MetricsTracker

        tracker = MetricsTracker()
        start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        with tracker._get_connection() as conn:
            row = conn.cursor().execute(
                "SELECT COUNT(*) AS events, COALESCE(SUM(saved_tokens), 0) AS saved "
                "FROM events WHERE timestamp >= ? AND saved_tokens > 0",
                (start,),
            ).fetchone()
        saved = int(row["saved"] or 0)
        events = int(row["events"] or 0)
    except Exception:
        return ""
    if saved <= 0:
        return "TS · 0 saved today"
    return f"TS ⚡ {_human(saved)} saved · {events} steps"
