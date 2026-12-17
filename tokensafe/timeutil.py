"""Time helpers for the metrics store and its readers.

The metrics DB keeps instants as ISO-8601 UTC wall-clock strings without an
offset (``2026-12-17T02:11:14.123456``). That keeps SQL string comparisons and
``ORDER BY timestamp`` exact while every stored instant means the same moment
regardless of the machine's timezone. Local wall-clock time is used only for
user-facing calendar days (``quota_daily`` keys, the panel sparkline) and is
derived explicitly through the helpers below.

Before schema version 12 the DB stored local wall-clock strings, which were
read as UTC by the trajectory recorder and the transcript readers: a user in
Europe/Berlin saw every step shifted by two hours. ``_migrate_timestamps_to_utc``
in :mod:`tokensafe.metrics` rewrites those legacy rows once.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional


def utc_now() -> datetime:
    """Current instant as an aware UTC datetime."""
    return datetime.now(timezone.utc)


def utc_now_naive() -> datetime:
    """Current instant as a naive UTC datetime (the DB's storage convention)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_now_iso() -> str:
    """Current instant in the metrics DB's stored format (naive UTC ISO)."""
    return utc_now_naive().isoformat()


def utc_cutoff_iso(days: float = 0, minutes: float = 0, seconds: float = 0) -> str:
    """Stored-format cutoff `delta` before now, comparable to `events.timestamp`."""
    delta = timedelta(days=float(days), minutes=float(minutes), seconds=float(seconds))
    return (utc_now_naive() - delta).isoformat()


def local_today() -> date:
    """Today's calendar date in the machine's local timezone."""
    return datetime.now().astimezone().date()


def local_day_key(days_ago: int = 0) -> str:
    """Local calendar day (`YYYY-MM-DD`) for day-keyed ledgers."""
    return (local_today() - timedelta(days=int(days_ago or 0))).isoformat()


def local_midnight_utc_iso(day: Optional[date] = None) -> str:
    """Stored-format instant of the local midnight that starts `day`.

    `datetime.combine(...).astimezone()` resolves the local offset for that
    date, so a DST transition inside the day cannot shift the boundary.
    """
    target = day or local_today()
    start = datetime(target.year, target.month, target.day)
    return start.astimezone().astimezone(timezone.utc).replace(tzinfo=None).isoformat()


def parse_stored_ts(raw: Any) -> Optional[datetime]:
    """Parses a stored timestamp into a naive UTC datetime.

    Legacy rows (and mixed callers) may carry an explicit offset; those keep
    their instant and are normalised to UTC. Unparseable values return None.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def stored_ts_epoch(raw: Any) -> Optional[float]:
    """Epoch seconds for a stored timestamp; naive values are UTC."""
    dt = parse_stored_ts(raw)
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).timestamp()


def local_naive_to_utc_iso(raw: Any) -> Optional[str]:
    """Rewrites a legacy local wall-clock ISO string as naive UTC.

    Returns None when the value already carries an offset (already correct),
    is empty, or cannot be parsed. Only used by the schema v12 migration.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return None
    utc = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return utc.isoformat()
