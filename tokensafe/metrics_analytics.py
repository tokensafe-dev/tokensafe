"""Read-only analytics, cost, OUMV adoption, and turn-summary mixin for MetricsTracker."""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.timeutil import (
    local_day_key,
    local_midnight_utc_iso,
    local_today,
    parse_stored_ts,
    utc_cutoff_iso,
)


def _metrics_const(name: str, default: Any = None) -> Any:
    import tokensafe.metrics as _m
    return getattr(_m, name, default)


_short_tokens: Any = None
utc_now_iso: Any = None
utc_now_naive: Any = None

class _MetricsAnalyticsMixin:
    """Analytics and reporting query methods inherited by MetricsTracker."""

    def get_summary(self) -> Dict[str, Any]:
        """Returns cumulative statistics across all sessions, including lifetime rollups."""
        with self._get_connection() as conn:
            cursor = conn.cursor()

            # 1. Lifetime aggregates
            cursor.execute("SELECT * FROM lifetime_aggregates WHERE id = 1")
            life_row = cursor.fetchone()
            life_events = life_row["total_events"] if life_row else 0
            life_orig = life_row["total_original_tokens"] if life_row else 0
            life_opt = life_row["total_optimized_tokens"] if life_row else 0
            life_saved = life_row["total_saved_tokens"] if life_row else 0
            life_usd = life_row["total_usd_saved"] if life_row else 0.0
            life_breakdown = json.loads(life_row["breakdown"] or "{}") if life_row else {}
            life_keys = set(life_row.keys()) if life_row else set()

            def _life(col: str, default=0):
                return (life_row[col] or default) if col in life_keys else default

            life_m_orig = int(_life("measured_original_tokens"))
            life_m_saved = int(_life("measured_saved_tokens"))
            life_m_usd = float(_life("measured_usd_saved", 0.0))
            life_e_orig = int(_life("estimated_original_tokens"))
            life_e_saved = int(_life("estimated_saved_tokens"))
            life_e_usd = float(_life("estimated_usd_saved", 0.0))

            # 2. Active events (anything not labelled 'measured' counts as estimated)
            cursor.execute("""
                SELECT
                    COALESCE(SUM(CASE WHEN measurement <> 'invalid' THEN 1 ELSE 0 END), 0) as active_events,
                    COALESCE(SUM(CASE WHEN measurement <> 'invalid' THEN original_tokens ELSE 0 END), 0) as active_orig,
                    COALESCE(SUM(CASE WHEN measurement <> 'invalid' THEN optimized_tokens ELSE 0 END), 0) as active_opt,
                    COALESCE(SUM(CASE WHEN measurement <> 'invalid' THEN saved_tokens ELSE 0 END), 0) as active_saved,
                    COALESCE(SUM(CASE WHEN measurement <> 'invalid' THEN est_usd_saved ELSE 0.0 END), 0.0) as active_usd,
                    COALESCE(SUM(CASE WHEN measurement = 'measured' THEN saved_tokens ELSE 0 END), 0) as active_saved_measured,
                    COALESCE(SUM(CASE WHEN measurement = 'estimated' THEN saved_tokens ELSE 0 END), 0) as active_saved_estimated,
                    COALESCE(SUM(CASE WHEN measurement = 'measured' THEN original_tokens ELSE 0 END), 0) as active_orig_measured,
                    COALESCE(SUM(CASE WHEN measurement = 'measured' THEN est_usd_saved ELSE 0.0 END), 0.0) as active_usd_measured,
                    COALESCE(SUM(CASE WHEN measurement = 'estimated' THEN est_usd_saved ELSE 0.0 END), 0.0) as active_usd_estimated,
                    COALESCE(SUM(CASE WHEN measurement = 'invalid' THEN 1 ELSE 0 END), 0) as invalid_events,
                    COALESCE(SUM(CASE WHEN measurement = 'invalid' THEN saved_tokens ELSE 0 END), 0) as invalid_saved
                FROM events
            """)
            ev_row = cursor.fetchone()

            cursor.execute("SELECT COUNT(DISTINCT session_id) as session_count FROM sessions")
            sess_row = cursor.fetchone()
            session_count = sess_row["session_count"] if sess_row else 0

            # 3. Breakdown of active events
            cursor.execute("""
                SELECT event_type, COUNT(*) as count, COALESCE(SUM(saved_tokens), 0) as saved,
                       COALESCE(SUM(CASE WHEN measurement = 'estimated' THEN saved_tokens ELSE 0 END), 0) as estimated_saved
                FROM events
                WHERE measurement <> 'invalid'
                GROUP BY event_type
            """)
            combined_breakdown = dict(life_breakdown)
            for r in cursor.fetchall():
                ev_type = r["event_type"]
                if ev_type not in combined_breakdown:
                    combined_breakdown[ev_type] = {"count": 0, "saved": 0, "estimated_saved": 0}
                else:
                    combined_breakdown[ev_type] = dict(combined_breakdown[ev_type])
                    combined_breakdown[ev_type].setdefault("estimated_saved", 0)
                combined_breakdown[ev_type]["count"] += r["count"]
                combined_breakdown[ev_type]["saved"] += r["saved"]
                combined_breakdown[ev_type]["estimated_saved"] += r["estimated_saved"]

            # 4. Output Guard meter (v5.8.0): output tokens a rewrite re-emitted
            # where a surgical edit would have carried the change. A cost, never
            # a saving; active events only, pruning drops the per-event detail.
            cursor.execute("SELECT details FROM events WHERE event_type = 'OUTPUT_GUARD'")
            overspend_tokens = 0
            overspend_events = 0
            for r in cursor.fetchall():
                try:
                    value = json.loads(r["details"] or "{}").get("overspend_tokens")
                except (TypeError, ValueError):
                    value = None
                if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                    overspend_tokens += int(value)
                    overspend_events += 1

        total_events = life_events + (ev_row["active_events"] if ev_row else 0)
        total_orig = life_orig + (ev_row["active_orig"] if ev_row else 0)
        total_opt = life_opt + (ev_row["active_opt"] if ev_row else 0)
        total_saved = life_saved + (ev_row["active_saved"] if ev_row else 0)
        total_usd = life_usd + (ev_row["active_usd"] if ev_row else 0.0)
        overall_reduction = (total_saved / total_orig * 100.0) if total_orig > 0 else 0.0

        # Honesty split. Active events are split by their measurement column;
        # the lifetime rollup by the user_version 7 split columns (filled by
        # prune). Rollup mass from before v7 has no trustworthy split (labels
        # were looser then), so it is reported as legacy unclassified — never
        # folded into the measured figure.
        def _ev(col: str, default=0):
            return (ev_row[col] or default) if ev_row else default

        saved_measured = int(_ev("active_saved_measured")) + life_m_saved
        saved_estimated = int(_ev("active_saved_estimated")) + life_e_saved
        saved_legacy = max(0, int(life_saved or 0) - life_m_saved - life_e_saved)
        orig_measured = int(_ev("active_orig_measured")) + life_m_orig
        orig_legacy = max(0, int(life_orig or 0) - life_m_orig - life_e_orig)
        usd_measured = float(_ev("active_usd_measured", 0.0)) + life_m_usd
        usd_estimated = float(_ev("active_usd_estimated", 0.0)) + life_e_usd
        usd_legacy = max(0.0, float(life_usd or 0.0) - life_m_usd - life_e_usd)
        measured_reduction = (saved_measured / orig_measured * 100.0) if orig_measured > 0 else 0.0
        if saved_measured and (saved_estimated or saved_legacy):
            savings_basis = "mixed"
        elif saved_estimated or saved_legacy:
            savings_basis = "estimated"
        else:
            savings_basis = "measured"

        return {
            "session_count": max(session_count, 1 if total_events > 0 else 0),
            "total_events": total_events,
            "total_original_tokens": total_orig,
            "total_optimized_tokens": total_opt,
            # Sum of measured + estimated + legacy: kept for API compatibility,
            # never a headline (see dashboard.py).
            "total_saved_tokens": total_saved,
            "total_saved_tokens_measured": saved_measured,
            "total_saved_tokens_estimated": saved_estimated,
            "total_saved_tokens_legacy": saved_legacy,
            "total_saved_tokens_basis": savings_basis,
            "output_overspend_tokens": overspend_tokens,
            "output_overspend_events": overspend_events,
            "invalid_saved_tokens": int(_ev("invalid_saved")),
            "invalid_events": int(_ev("invalid_events")),
            "total_original_tokens_measured": orig_measured,
            "total_original_tokens_legacy": orig_legacy,
            "measured_reduction_pct": round(measured_reduction, 1),
            "overall_reduction_pct": round(overall_reduction, 1),
            "total_usd_saved": round(total_usd, 4),
            "total_usd_saved_measured": round(usd_measured, 4),
            "total_usd_saved_estimated": round(usd_estimated, 4),
            "total_usd_saved_legacy": round(usd_legacy, 4),
            "total_usd_saved_approx": True,  # USD is a derived estimate (~$3.0/M Claude Sonnet baseline), never a bill
            "by_agent": self.get_by_agent(),
            "breakdown": combined_breakdown
        }

    def get_oumv_adoption(self, session_id: Optional[str] = None, days: int = 30) -> Dict[str, Any]:
        """OUMV adoption from tool-call/edit events.

        Counts `TOOL_CALL` rows (the MCP server always writes them, so the
        figure does not depend on host hooks) and `BATCH_EDIT` rows. The
        `oumv_backed`/`oumv_informed`/`oumv_supported` flags exist only on
        5.5.0+ events; older rows are excluded from those denominators
        instead of being guessed.

        The tool-call share divides by calls made where an adapter exists
        (`oumv_stack`), because a workspace without one is told by the routing
        brief not to call oumv at all: mixing those calls in reported a correct
        verdict as a miss.
        """
        window = max(1, int(days or 30))
        cutoff = utc_cutoff_iso(days=window)
        tool_calls = 0
        oumv_calls = 0
        substantive_calls = 0
        scoped_calls = 0
        no_adapter_calls = 0
        unknown_scope_calls = 0
        scoped_oumv_calls = 0
        scoped_substantive_calls = 0
        brief_sessions: set = set()
        understand_sessions: set = set()
        by_action: Dict[str, int] = {}
        edit_sessions: set = set()
        supported_edit_sessions: set = set()
        informed_sessions: set = set()
        supported_edits = 0
        informed_edits = 0
        backed_edits = 0
        advisory_shown = 0
        advisory_sessions: set = set()
        delegated = 0
        delegated_live = 0
        delegated_static = 0
        delegated_sessions: set = set()
        delegated_saved = 0
        verified_live = 0
        verified_live_passed = 0
        verified_live_sessions: set = set()
        skipped_non_code_edits = 0
        try:
            with self._get_connection() as conn:
                rows = conn.cursor().execute(
                    "SELECT session_id, timestamp, event_type, saved_tokens, details FROM events "
                    "WHERE timestamp >= ? AND event_type IN ('TOOL_CALL', 'BATCH_EDIT', 'OUMV_NUDGE', 'OUMV_DELEGATED', 'OUMV_VERIFIED') "
                    "ORDER BY timestamp ASC",
                    (cutoff,),
                ).fetchall()
        except Exception:
            rows = []
        for row in rows:
            if session_id and str(row["session_id"]) != session_id:
                continue
            try:
                details = json.loads(row["details"] or "{}")
            except Exception:
                details = {}
            if not isinstance(details, dict):
                details = {}
            if row["event_type"] == "OUMV_NUDGE":
                advisory_shown += 1
                advisory_sessions.add(str(row["session_id"]))
                continue
            if row["event_type"] == "OUMV_DELEGATED":
                delegated += 1
                if details.get("live") is True or details.get("provenance") == "live":
                    delegated_live += 1
                else:
                    delegated_static += 1
                delegated_sessions.add(str(row["session_id"]))
                delegated_saved += int(row["saved_tokens"] or 0)
                continue
            if row["event_type"] == "OUMV_VERIFIED":
                verified_live += 1
                if details.get("passed") is True:
                    verified_live_passed += 1
                verified_live_sessions.add(str(row["session_id"]))
                continue
            if row["event_type"] == "TOOL_CALL":
                tool_calls += 1
                # Which denominator this call belongs to. `oumv_stack` is the
                # workspace verdict written by the MCP server (5.15.0+): a repo
                # with no adapter is told by the routing brief not to call oumv,
                # so its calls can never be missed adoption.
                scope = details.get("oumv_stack")
                if scope is True:
                    scoped_calls += 1
                elif scope is False:
                    no_adapter_calls += 1
                else:
                    unknown_scope_calls += 1
                tool = str(details.get("tool") or "")
                if tool == "oumv" or tool.startswith("oumv_"):
                    oumv_calls += 1
                    action = str(
                        details.get("action")
                        or (tool[len("oumv_"):] if tool.startswith("oumv_") else "unknown")
                    )
                    by_action[action] = by_action.get(action, 0) + 1
                    is_substantive = action in ("brief", "observe", "understand", "mutate", "verify")
                    if is_substantive:
                        substantive_calls += 1
                    if scope is True:
                        scoped_oumv_calls += 1
                        if is_substantive:
                            scoped_substantive_calls += 1
                    sid_text = str(row["session_id"])
                    if action == "brief":
                        brief_sessions.add(sid_text)
                    elif action == "understand":
                        understand_sessions.add(sid_text)
            else:
                sid = str(row["session_id"])
                edit_sessions.add(sid)
                if details.get("oumv_route") == "skip":
                    skipped_non_code_edits += 1
                if details.get("oumv_supported") is True:
                    supported_edits += 1
                    supported_edit_sessions.add(sid)
                    if details.get("oumv_informed") is True:
                        informed_edits += 1
                        informed_sessions.add(sid)
                    if details.get("oumv_backed") is True:
                        backed_edits += 1

        def _share(num: int, den: int) -> Optional[float]:
            return round(num / den, 4) if den else None

        return {
            "window_days": window,
            "tool_calls": tool_calls,
            "oumv_calls": oumv_calls,
            "oumv_substantive_calls": substantive_calls,
            "oumv_substantive_share": _share(substantive_calls, tool_calls),
            "sessions_with_brief": len(brief_sessions),
            "sessions_with_understand": len(understand_sessions),
            # The headline share: calls that used oumv over calls made in a
            # workspace that has an adapter. Calls in a no-adapter workspace are
            # counted separately — the brief told the agent not to call oumv
            # there, so including them measures obedience as failure.
            "tool_calls_in_oumv_scope": scoped_calls,
            "tool_calls_no_adapter": no_adapter_calls,
            "tool_calls_scope_unknown": unknown_scope_calls,
            "oumv_calls_in_oumv_scope": scoped_oumv_calls,
            "oumv_substantive_calls_in_oumv_scope": scoped_substantive_calls,
            "oumv_call_share": _share(scoped_oumv_calls, scoped_calls),
            "oumv_substantive_share_in_scope": _share(scoped_substantive_calls, scoped_calls),
            # Kept for continuity with earlier dashboards: the same division over
            # every recorded call, adapter or not.
            "oumv_call_share_all_calls": _share(oumv_calls, tool_calls),
            "oumv_by_action": dict(sorted(by_action.items(), key=lambda kv: (-kv[1], kv[0]))),
            "edit_sessions": len(edit_sessions),
            "supported_edit_sessions": len(supported_edit_sessions),
            "oumv_informed_edit_sessions": len(informed_sessions),
            "oumv_followthrough": _share(len(informed_sessions), len(supported_edit_sessions)),
            "supported_edits": supported_edits,
            "oumv_informed_edits": informed_edits,
            "oumv_backed_edits": backed_edits,
            "oumv_advisory_shown": advisory_shown,
            "oumv_advisory_sessions": len(advisory_sessions),
            "oumv_delegated": delegated,
            "oumv_delegated_live": delegated_live,
            "oumv_delegated_static": delegated_static,
            "oumv_delegated_sessions": len(delegated_sessions),
            "oumv_delegated_saved_tokens": delegated_saved,
            "oumv_verified_live": verified_live,
            "oumv_verified_live_passed": verified_live_passed,
            "oumv_verified_live_sessions": len(verified_live_sessions),
            "oumv_skipped_non_code_edits": skipped_non_code_edits,
            "oumv_live_sessions": len(delegated_sessions | verified_live_sessions),
            "oumv_backed_share": _share(backed_edits, supported_edits),
            "basis": "event_details",
            "note": (
                "TOOL_CALL is written by the MCP server; edit flags exist only on "
                "5.5.0+ events. `oumv_call_share` divides by calls recorded in a "
                "workspace that has an OUMV adapter (`oumv_stack`); calls in "
                "no-adapter workspaces are reported separately, and rows written "
                "before the workspace verdict existed land in "
                "`tool_calls_scope_unknown`. OUMV_DELEGATED "
                "counts automatic OUMV-first reads on supported+live stacks. "
                "Session ids are per MCP connection, not per chat; "
                "details are kept for the retention window (30 days)."
            ),
        }

    def get_command_accuracy(self, session_id: Optional[str] = None, days: int = 30) -> Dict[str, Any]:
        """Aggregates command-shape, repair, input-error, and read-dedupe events."""
        window = max(1, int(days or 30))
        cutoff = utc_cutoff_iso(days=window)
        shapes = 0
        repairs = 0
        read_dedupes = 0
        input_errors = 0
        masked_exit = 0
        raw_search = 0
        tool_calls = 0
        try:
            with self._get_connection() as conn:
                rows = conn.cursor().execute(
                    "SELECT session_id, event_type, details FROM events "
                    "WHERE timestamp >= ? AND event_type IN "
                    "('COMMAND_SHAPE', 'COMMAND_REPAIR', 'READ_DEDUPE', 'TOOL_CALL') "
                    "ORDER BY timestamp ASC",
                    (cutoff,),
                ).fetchall()
        except Exception:
            rows = []
        for row in rows:
            if session_id and str(row["session_id"]) != session_id:
                continue
            etype = str(row["event_type"] or "")
            try:
                details = json.loads(row["details"] or "{}")
            except Exception:
                details = {}
            if not isinstance(details, dict):
                details = {}
            if etype == "TOOL_CALL":
                tool_calls += 1
            elif etype == "COMMAND_REPAIR":
                repairs += 1
            elif etype == "READ_DEDUPE":
                read_dedupes += 1
            elif etype == "COMMAND_SHAPE":
                shapes += 1
                if details.get("error_class") == "invalid_input" or details.get("invalid_input"):
                    input_errors += 1
                if details.get("masked_exit"):
                    masked_exit += 1
                if details.get("raw_search"):
                    raw_search += 1
        denom = max(tool_calls, shapes)
        # Accuracy is about outcomes (a call that failed on bad input), while the
        # shape flags are hygiene signals: a piped test run is noisy, not wrong.
        # Mixing both into one number reported 0% for a session of green piped runs.
        accuracy = round(max(0.0, 1.0 - (input_errors / denom)), 4) if denom else None
        hygiene = round(max(0.0, 1.0 - ((masked_exit + raw_search) / denom)), 4) if denom else None
        return {
            "window_days": window,
            "tool_calls": tool_calls,
            "shape_events": shapes,
            "repairs": repairs,
            "read_dedupes": read_dedupes,
            "input_errors": input_errors,
            "masked_exit": masked_exit,
            "raw_search": raw_search,
            "accuracy": accuracy,
            "hygiene": hygiene,
        }

    def get_usage_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Returns the stored transcript-usage row for one session, if any."""
        try:
            with self._get_connection() as conn:
                row = conn.cursor().execute(
                    "SELECT * FROM usage_sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
            return dict(row) if row else None
        except Exception:
            return None

    def get_usage_session_spend(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """List price of one usage_sessions row; a price can depend on each request's
        length, so the stored requests are priced one by one when they exist."""
        from tokensafe import pricing

        total = pricing.usd(row.get("model") or "", int(row.get("miss_tokens") or 0),
                            int(row.get("cache_read_tokens") or 0), int(row.get("output_tokens") or 0),
                            int(row.get("cache_write_tokens") or 0))
        if not total["priced"] or not any(name in str(row.get("model") or "").lower().replace(".", "-")
                                          for name in pricing.LONG_PROMPTS):
            return total
        try:
            with self._get_connection() as conn:
                turns = conn.cursor().execute(
                    "SELECT model, fresh_tokens, cache_read_tokens, cache_write_tokens, output_tokens "
                    "FROM usage_turns WHERE session_id = ?", (row.get("session_id"),)).fetchall()
        except Exception:
            return total
        costs = [pricing.usd(model or row.get("model") or "", fresh, cached, output, write, fresh + cached + write)
                 for model, fresh, cached, write, output in map(tuple, turns)]
        if costs and all(cost["priced"] for cost in costs):
            total["usd"] = round(sum(cost["usd"] for cost in costs), 6)
        return total

    def upsert_usage(
        self,
        session_id: str,
        agent: str,
        model: str,
        source: str,
        llm_turns: int,
        tool_calls: int,
        input_tokens: int,
        cache_read_tokens: int,
        output_tokens: int,
        reasoning_chars: int,
        visible_chars: int,
        offset: int,
        peak_context_tokens: int = 0,
        last_context_tokens: int = 0,
        compactions: int = 0,
        miss_tokens: int = 0,
        miss_events: int = 0,
        cache_write_tokens: int = 0,
    ) -> None:
        """Upserts one session's measured transcript totals plus the byte offset."""
        now = utc_now_iso()
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO usage_sessions (
                    session_id, updated_at, agent, model, source, llm_turns, tool_calls,
                    input_tokens, cache_read_tokens, cache_write_tokens, output_tokens,
                    reasoning_chars, visible_chars, offset, peak_context_tokens,
                    last_context_tokens, compactions, miss_tokens, miss_events
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    agent = excluded.agent,
                    model = excluded.model,
                    source = excluded.source,
                    llm_turns = excluded.llm_turns,
                    tool_calls = excluded.tool_calls,
                    input_tokens = excluded.input_tokens,
                    cache_read_tokens = excluded.cache_read_tokens,
                    cache_write_tokens = excluded.cache_write_tokens,
                    output_tokens = excluded.output_tokens,
                    reasoning_chars = excluded.reasoning_chars,
                    visible_chars = excluded.visible_chars,
                    offset = excluded.offset,
                    peak_context_tokens = excluded.peak_context_tokens,
                    last_context_tokens = excluded.last_context_tokens,
                    compactions = excluded.compactions,
                    miss_tokens = excluded.miss_tokens,
                    miss_events = excluded.miss_events
                """,
                (
                    session_id, now, agent, model, source, int(llm_turns), int(tool_calls),
                    int(input_tokens), int(cache_read_tokens), int(cache_write_tokens),
                    int(output_tokens), int(reasoning_chars), int(visible_chars), int(offset),
                    int(peak_context_tokens), int(last_context_tokens), int(compactions),
                    int(miss_tokens), int(miss_events),
                ),
            )

    def record_usage_turns(self, session_id: str, agent: str, rows: List[Dict[str, Any]]) -> None:
        """Stores one row per model call (idempotent on ``session_id, turn_index``)."""
        if not rows:
            return
        payload = [
            (
                session_id,
                int(row.get("turn_index") or 0),
                str(row.get("ts") or ""),
                str(agent or ""),
                str(row.get("model") or ""),
                int(row.get("fresh") or 0),
                int(row.get("cache_read") or 0),
                int(row.get("cache_write") or 0),
                int(row.get("output") or 0),
            )
            for row in rows
        ]
        with self._get_connection() as conn:
            conn.executemany(
                """
                INSERT INTO usage_turns (
                    session_id, turn_index, ts, agent, model,
                    fresh_tokens, cache_read_tokens, cache_write_tokens, output_tokens
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, turn_index) DO UPDATE SET
                    ts = excluded.ts,
                    agent = excluded.agent,
                    model = excluded.model,
                    fresh_tokens = excluded.fresh_tokens,
                    cache_read_tokens = excluded.cache_read_tokens,
                    cache_write_tokens = excluded.cache_write_tokens,
                    output_tokens = excluded.output_tokens
                """,
                payload,
            )

    def get_last_usage_turn(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Most recent measured usage_turns row for a session (Cold-Cache Guard)."""
        if not session_id:
            return None
        try:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT id, turn_index, ts, agent, model, fresh_tokens, "
                    "cache_read_tokens, cache_write_tokens, output_tokens "
                    "FROM usage_turns WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                    (session_id,),
                ).fetchone()
            if not row:
                return None
            return {
                "id": int(row[0] or 0),
                "turn_index": int(row[1] or 0),
                "ts": str(row[2] or ""),
                "agent": str(row[3] or ""),
                "model": str(row[4] or ""),
                "fresh_tokens": int(row[5] or 0),
                "cache_read_tokens": int(row[6] or 0),
                "cache_write_tokens": int(row[7] or 0),
                "output_tokens": int(row[8] or 0),
            }
        except Exception:
            return None

    def clear_usage_turns(self, session_id: str) -> None:
        """Drops per-turn rows for a session whose transcript was rewritten."""
        try:
            with self._get_connection() as conn:
                conn.execute("DELETE FROM usage_turns WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM turn_inputs WHERE session_id = ?", (session_id,))
        except Exception as _ts_exc:
            _ts_record_swallowed('metrics_analytics', _ts_exc)

    def get_cost_summary(self, days: Optional[int] = None) -> Dict[str, Any]:
        """Cache-aware API-equivalent spend over the measured usage ledger.

        Prices every bucket with :mod:`tokensafe.pricing`; a model that is not
        in the table contributes its tokens but no dollars, and the response
        says so instead of pricing it at a made-up rate.
        """
        from tokensafe import pricing

        cutoff = ""
        if days:
            cutoff = utc_cutoff_iso(days=int(days))

        with self._get_connection() as conn:
            turn_sql = (
                "SELECT session_id, agent, model, fresh_tokens, cache_read_tokens, "
                "cache_write_tokens, output_tokens FROM usage_turns"
            )
            params: Tuple[Any, ...] = ()
            if cutoff:
                turn_sql += " WHERE ts >= ?"
                params = (cutoff,)
            turn_rows = [dict(r) for r in conn.cursor().execute(turn_sql, params).fetchall()]

            sess_sql = "SELECT * FROM usage_sessions"
            if cutoff:
                sess_sql += " WHERE updated_at >= ?"
            session_rows = [dict(r) for r in conn.cursor().execute(sess_sql, params).fetchall()]

        covered = {str(r.get("session_id") or "") for r in turn_rows}
        buckets = {"fresh": 0, "cache_read": 0, "cache_write": 0, "output": 0}
        by_model: Dict[str, Dict[str, Any]] = {}
        unpriced_tokens = 0

        def clean_model(value: Any) -> str:
            """Old rows stored the host's model dict as its repr; unwrap it."""
            text = str(value or "")
            if text.startswith("{"):
                import ast

                try:
                    parsed = ast.literal_eval(text)
                    if isinstance(parsed, dict):
                        text = str(parsed.get("modelId") or parsed.get("model") or text)
                except (ValueError, SyntaxError):
                    pass
            return text

        def add(model: str, fresh: int, cached: int, write: int, output: int, prompt: int = 0) -> None:
            nonlocal unpriced_tokens
            entry = by_model.setdefault(
                model or "unknown",
                {"model": model or "unknown", "fresh": 0, "cache_read": 0,
                 "cache_write": 0, "output": 0, "usd": 0.0, "priced": False},
            )
            entry["fresh"] += fresh
            entry["cache_read"] += cached
            entry["cache_write"] += write
            entry["output"] += output
            cost = pricing.usd(model, fresh, cached, output, write, prompt)
            if cost["priced"]:
                entry["usd"] = round(entry["usd"] + float(cost["usd"]), 6)
                entry["priced"] = True
            else:
                unpriced_tokens += fresh + cached + write + output

        for row in turn_rows:
            fresh = int(row.get("fresh_tokens") or 0)
            cached = int(row.get("cache_read_tokens") or 0)
            write = int(row.get("cache_write_tokens") or 0)
            output = int(row.get("output_tokens") or 0)
            buckets["fresh"] += fresh
            buckets["cache_read"] += cached
            buckets["cache_write"] += write
            buckets["output"] += output
            add(clean_model(row.get("model")), fresh, cached, write, output, fresh + cached + write)

        # Sessions parsed before v10 have no per-turn rows: price their totals
        # from the session row. `miss_tokens` is the uncached part where the
        # ledger recorded it; older rows predate that column, so derive it from
        # the host convention: Claude reports the uncached part in input_tokens,
        # ZCode and Codex report the whole prompt there.
        claude_like = ("claude", "claude_code", "claude-code", "kimi", "kimi_code")
        for row in session_rows:
            if str(row.get("session_id") or "") in covered:
                continue
            if (row.get("source") or "measured") != "measured":
                continue
            cached = int(row.get("cache_read_tokens") or 0)
            write = int(row.get("cache_write_tokens") or 0)
            output = int(row.get("output_tokens") or 0)
            fresh = int(row.get("miss_tokens") or 0)
            if not fresh:
                inp = int(row.get("input_tokens") or 0)
                if str(row.get("agent") or "").strip().lower() in claude_like:
                    fresh = inp
                else:
                    fresh = max(0, inp - cached - write)
            if not (fresh or cached or write or output):
                continue
            buckets["fresh"] += fresh
            buckets["cache_read"] += cached
            buckets["cache_write"] += write
            buckets["output"] += output
            add(clean_model(row.get("model")), fresh, cached, write, output)

        billable = buckets["fresh"] + buckets["cache_read"] + buckets["cache_write"]
        total_usd = round(sum(entry["usd"] for entry in by_model.values()), 6)
        return {
            "window_days": days,
            **buckets,
            "prompt_tokens": billable,
            "cache_hit_pct": round(
                buckets["cache_read"] / billable * 100.0, 2
            ) if billable else 0.0,
            "usd_api_equiv": total_usd,
            "pricing_snapshot": pricing.snapshot(),
            "unpriced_tokens": unpriced_tokens,
            "by_model": sorted(
                by_model.values(), key=lambda item: item["fresh"] + item["cache_read"], reverse=True
            ),
        }

    def get_usage_turns(self, session_id: str, limit: int = 200) -> List[Dict[str, Any]]:
        """Per-call rows for one session, newest last."""
        try:
            with self._get_connection() as conn:
                rows = conn.cursor().execute(
                    "SELECT * FROM usage_turns WHERE session_id = ? ORDER BY turn_index DESC LIMIT ?",
                    (session_id, int(limit)),
                ).fetchall()
        except Exception:
            return []
        return [dict(r) for r in reversed(rows)]

    def get_usage_summary(self) -> Dict[str, Any]:
        """Aggregates measured output usage. Steps-only sessions never enter
        token averages: an unknown is reported as unknown, never estimated."""
        with self._get_connection() as conn:
            rows = [dict(r) for r in conn.cursor().execute(
                "SELECT * FROM usage_sessions ORDER BY output_tokens DESC"
            ).fetchall()]
        measured = [r for r in rows if (r.get("source") or "") == "measured"]

        def total(key: str) -> int:
            return int(sum((r.get(key) or 0) for r in measured))

        output = total("output_tokens")
        turns = total("llm_turns")
        tools = total("tool_calls")
        reason = total("reasoning_chars")
        visible = total("visible_chars")
        return {
            "sessions": len(rows),
            "measured_sessions": len(measured),
            "steps_only_sessions": len(rows) - len(measured),
            "llm_turns": turns,
            "tool_calls": tools,
            "input_tokens": total("input_tokens"),
            "cache_read_tokens": total("cache_read_tokens"),
            "cache_write_tokens": total("cache_write_tokens"),
            # `miss_tokens` is the uncached part of the prompt in both host
            # conventions, so it is the fresh bucket of a spend report.
            "fresh_tokens": total("miss_tokens"),
            "compactions": total("compactions"),
            "output_tokens": output,
            "output_per_call": round(output / turns, 1) if turns else 0.0,
            "output_per_tool_call": round(output / tools, 1) if tools else 0.0,
            "reasoning_chars": reason,
            "visible_chars": visible,
            "reasoning_share_pct": round(reason / (reason + visible) * 100.0, 1) if (reason + visible) else 0.0,
            "top": rows[:5],
        }

    def get_tool_adoption(self) -> Dict[str, Any]:
        """Counts tool calls by variant from TOOL_CALL events.

        `repo_map` records its `view`, `scoped_search` its `mode`, `run_helper`
        and `oumv` their action. Rows written before the instrumentation carry
        only `tool`, so they land under "unknown" instead of inflating graph.
        """
        from collections import Counter, defaultdict

        counts: Dict[str, Counter] = defaultdict(Counter)
        variant_sessions: Dict[Tuple[str, str], set] = defaultdict(set)
        tool_sessions: Dict[str, set] = defaultdict(set)
        with self._get_connection() as conn:
            rows = conn.cursor().execute(
                "SELECT session_id, details FROM events "
                "WHERE event_type = 'TOOL_CALL' AND measurement <> 'invalid'"
            ).fetchall()
        for row in rows:
            sid = str(row["session_id"] or "")
            try:
                details = json.loads(row["details"] or "{}")
            except Exception:
                details = {}
            tool = str(details.get("tool") or details.get("name") or "").strip()
            if not tool:
                continue
            if tool == "repo_map":
                key, variant = "repo_map", str(details.get("view") or "unknown").lower()
            elif tool == "scoped_search":
                key, variant = "scoped_search", str(details.get("mode") or "unknown").lower()
            elif tool == "run_helper":
                key, variant = "run_helper", str(details.get("action") or "unknown").lower()
            elif tool == "oumv" or tool.startswith("oumv_"):
                key = "oumv"
                variant = str(details.get("action") or (tool[5:] if tool.startswith("oumv_") else "status")).lower()
            else:
                key, variant = tool, "calls"
            counts[key][variant] += 1
            if sid:
                variant_sessions[(key, variant)].add(sid)
                tool_sessions[key].add(sid)
        repo = counts.get("repo_map", Counter())
        variants = ("graph", "tree", "api", "importers", "unknown")
        return {
            "repo_map": {v: int(repo.get(v, 0)) for v in variants},
            "repo_map_sessions": {v: len(variant_sessions.get(("repo_map", v), set())) for v in variants},
            "oumv_actions": {k: int(v) for k, v in counts.get("oumv", Counter()).items()},
            "scoped_search_modes": {k: int(v) for k, v in counts.get("scoped_search", Counter()).items()},
            "run_helper_actions": {k: int(v) for k, v in counts.get("run_helper", Counter()).items()},
            "smart_read_file": {
                "calls": int(sum(counts.get("smart_read_file", Counter()).values())),
                "sessions": len(tool_sessions.get("smart_read_file", set())),
            },
            "god_nodes": {
                "calls": int(repo.get("graph", 0)),
                "sessions": len(variant_sessions.get(("repo_map", "graph"), set())),
            },
        }

    def get_usage_rows(self) -> List[Dict[str, Any]]:
        """All transcript-usage rows (measured and steps-only) for calibration."""
        with self._get_connection() as conn:
            return [dict(r) for r in conn.cursor().execute(
                "SELECT * FROM usage_sessions ORDER BY updated_at DESC"
            ).fetchall()]

    def get_monthly_saved_tokens(self, measured_only: bool = True) -> int:
        """Returns trailing 30-day tokens saved for quota calculations (measured-only by default).

        Reconciles live `events`, the un-prunable `quota_daily` table, and the
        persistent sidecar ledger so neither >5,000-row auto-pruning nor deleting
        `metrics.db` drops counted Community usage.
        """
        thirty_days_ago = utc_cutoff_iso(days=30)
        thirty_days_day = local_day_key(30)
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if measured_only:
                cursor.execute("""
                    SELECT COALESCE(SUM(saved_tokens), 0) as monthly_saved
                    FROM events
                    WHERE timestamp >= ? AND measurement = 'measured'
                """, (thirty_days_ago,))
                ev_sum = int(cursor.fetchone()["monthly_saved"])
                cursor.execute("""
                    SELECT COALESCE(SUM(measured_saved), 0) as daily_saved
                    FROM quota_daily
                    WHERE day_key >= ?
                """, (thirty_days_day,))
                daily_sum = int(cursor.fetchone()["daily_saved"])
                mirror_sum = self._sync_quota_mirror(thirty_days_day, 0)
                return max(ev_sum, daily_sum, mirror_sum)
            else:
                cursor.execute("""
                    SELECT COALESCE(SUM(saved_tokens), 0) as monthly_saved
                    FROM events
                    WHERE timestamp >= ?
                """, (thirty_days_ago,))
                row = cursor.fetchone()
                return int(row["monthly_saved"]) if row else 0

    def get_events_since(self, since_iso: str, event_types: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """Events recorded at/after ``since_iso``, oldest first.

        ``report --waste`` needs every event in a time window, not the newest N:
        a busy week has more than any fixed LIMIT. ``event_types`` narrows the
        scan with the index instead of filtering Python-side.
        """
        sql = ("SELECT id, session_id, timestamp, event_type, original_tokens,"
               " optimized_tokens, saved_tokens, measurement, details"
               " FROM events WHERE timestamp >= ?")
        params: List[Any] = [str(since_iso)]
        if event_types:
            wanted = [str(t) for t in event_types if t]
            if wanted:
                sql += " AND event_type IN (" + ",".join("?" for _ in wanted) + ")"
                params.extend(wanted)
        sql += " ORDER BY id ASC"
        try:
            with self._get_connection() as conn:
                rows = conn.cursor().execute(sql, tuple(params)).fetchall()
        except Exception:
            return []
        return [self._event_row(row) for row in rows]

    def get_cache_miss_summary(self, days: int = 7) -> Dict[str, Any]:
        """Per-call cache misses over the usage ledger window.

        A cache miss is a prompt token billed at the fresh rate: turns with any
        fresh tokens are the ones that broke the prefix. Returns
        ``{turns, fresh_tokens, cache_read_tokens, cache_hit_pct}``.
        """
        cutoff = utc_cutoff_iso(days=max(1, int(days)))
        empty = {"turns": 0, "fresh_tokens": 0, "cache_read_tokens": 0, "cache_hit_pct": 0.0}
        try:
            with self._get_connection() as conn:
                row = conn.cursor().execute(
                    "SELECT COALESCE(SUM(CASE WHEN fresh_tokens > 0 THEN 1 ELSE 0 END), 0) AS turns,"
                    " COALESCE(SUM(fresh_tokens), 0) AS fresh,"
                    " COALESCE(SUM(cache_read_tokens), 0) AS cached"
                    " FROM usage_turns WHERE ts >= ?",
                    (cutoff,),
                ).fetchone()
        except Exception:
            return dict(empty)
        fresh = int(row["fresh"] or 0)
        cached = int(row["cached"] or 0)
        total = fresh + cached
        return {
            "turns": int(row["turns"] or 0),
            "fresh_tokens": fresh,
            "cache_read_tokens": cached,
            "cache_hit_pct": round(cached / total * 100.0, 2) if total else 0.0,
        }

    def get_recent_events(self, limit: int = 10, session_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Returns the most recent optimization events (optionally scoped to one session)."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if session_id:
                cursor.execute("""
                    SELECT id, session_id, timestamp, event_type, original_tokens,
                           optimized_tokens, saved_tokens, reduction_pct, est_usd_saved, details,
                           measurement
                    FROM events
                    WHERE event_type NOT IN ('TOOL_CALL', 'TURN_START', 'TURN_END')
                      AND session_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                """, (session_id, limit))
            else:
                cursor.execute("""
                    SELECT id, session_id, timestamp, event_type, original_tokens,
                           optimized_tokens, saved_tokens, reduction_pct, est_usd_saved, details,
                           measurement
                    FROM events
                    WHERE event_type NOT IN ('TOOL_CALL', 'TURN_START', 'TURN_END')
                    ORDER BY id DESC
                    LIMIT ?
                """, (limit,))
            rows = cursor.fetchall()

        events = []
        for r in rows:
            ev = dict(r)
            try:
                parsed = json.loads(ev["details"]) if ev.get("details") else {}
                ev["details"] = parsed if isinstance(parsed, dict) else {}
            except Exception:
                ev["details"] = {}
            events.append(ev)
        return events

    @staticmethod
    def _event_row(row) -> Dict[str, Any]:
        res = dict(row)
        try:
            parsed = json.loads(res["details"]) if res.get("details") else {}
            res["details"] = parsed if isinstance(parsed, dict) else {}
        except Exception:
            res["details"] = {}
        return res

    def get_last_events(self, session_id: str, event_types: List[str]) -> Dict[str, Dict[str, Any]]:
        """Most recent event per type for a session, in ONE query.

        The per-turn hook asks for up to five types (history fold, guard, protocol
        reminder, budget warning, notification turn); five round trips cost more
        than the scan itself and the hook is on the keystroke path.
        """
        wanted = [str(event_type) for event_type in (event_types or []) if event_type]
        if not wanted:
            return {}
        placeholders = ",".join("?" for _ in wanted)
        sql = (
            "SELECT id, session_id, timestamp, event_type, original_tokens, optimized_tokens,"
            " saved_tokens, reduction_pct, est_usd_saved, details FROM ("
            " SELECT id, session_id, timestamp, event_type, original_tokens, optimized_tokens,"
            " saved_tokens, reduction_pct, est_usd_saved, details,"
            " ROW_NUMBER() OVER (PARTITION BY event_type ORDER BY id DESC) AS rn"
            " FROM events WHERE session_id = ? AND event_type IN (" + placeholders + ")"
            ") WHERE rn = 1"
        )
        latest: Dict[str, Dict[str, Any]] = {}
        with self._get_connection() as conn:
            for row in conn.execute(sql, (session_id, *wanted)).fetchall():
                res = self._event_row(row)
                latest[str(res.get("event_type"))] = res
        return latest

    def get_last_event(self, session_id: str, event_type: str) -> Optional[Dict[str, Any]]:
        """Returns the most recent event of a given type for a session."""
        return self.get_last_events(session_id, [event_type]).get(str(event_type))

    def count_events(self, session_id: str, event_type: str, since_iso: str = "") -> int:
        """Number of events of one type for a session (protocol enforcement)."""
        try:
            sql = "SELECT COUNT(*) FROM events WHERE session_id = ? AND event_type = ?"
            params: list = [session_id, event_type]
            if since_iso:
                sql += " AND timestamp >= ?"
                params.append(since_iso)
            with self._get_connection() as conn:
                row = conn.execute(sql, tuple(params)).fetchone()
            return int(row[0]) if row else 0
        except Exception:
            return 0

    def count_all_events(self, event_type: str, since_iso: str = "") -> int:
        """Events of one type across every session (doctor-wide counters)."""
        try:
            sql = "SELECT COUNT(*) FROM events WHERE event_type = ?"
            params: list = [event_type]
            if since_iso:
                sql += " AND timestamp >= ?"
                params.append(since_iso)
            with self._get_connection() as conn:
                row = conn.execute(sql, tuple(params)).fetchone()
            return int(row[0]) if row else 0
        except Exception:
            return 0

    def count_events_after(self, session_id: str, event_type: str, after_id: int = 0) -> int:
        """Events of one type for a session recorded after `after_id` (row id order)."""
        try:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE session_id = ? AND event_type = ? AND id > ?",
                    (session_id, event_type, int(after_id or 0)),
                ).fetchone()
            return int(row[0]) if row else 0
        except Exception:
            return 0

    def get_turn_step_mix(self, session_id: str, after_id: int = 0, top: int = 3) -> List[Tuple[str, int]]:
        """Tool mix of a long turn: TURN_STEP rows after `after_id`, top N tools."""
        try:
            with self._get_connection() as conn:
                rows = conn.execute(
                    "SELECT COALESCE(NULLIF(json_extract(details, '$.tool'), ''), 'unknown') AS tool, COUNT(*) AS n"
                    " FROM events WHERE session_id = ? AND event_type = 'TURN_STEP' AND id > ?"
                    " GROUP BY tool ORDER BY n DESC, tool ASC LIMIT ?",
                    (session_id, int(after_id or 0), max(1, int(top or 3))),
                ).fetchall()
            return [(str(r[0]), int(r[1])) for r in rows]
        except Exception:
            return []

    def count_events_by_action(self, session_id: str, event_type: str, action: str) -> int:
        """Number of events of one type+action for a session (protocol enforcement)."""
        try:
            sql = ("SELECT COUNT(*) FROM events WHERE session_id = ? AND event_type = ? "
                   "AND json_extract(details, '$.action') = ?")
            with self._get_connection() as conn:
                row = conn.execute(sql, (session_id, event_type, action)).fetchone()
            return int(row[0]) if row else 0
        except Exception:
            return 0

    def get_first_event_timestamp(self, session_id: str) -> str:
        """ISO timestamp of the session's earliest event ("" when unknown)."""
        try:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT MIN(timestamp) FROM events WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
            return str(row[0]) if row and row[0] else ""
        except Exception:
            return ""

    def get_recent_turn_start_root(self, exclude_root: str = "",
                                   max_age_min: float = 10.0) -> str:
        """Root of the newest TURN_START within the window ("" when none).

        The MCP process cannot see the host's conversation id, so the newest
        hook-recorded turn is the cross-process proof of which repo is live.
        Used to retry a 0-match search against the right repo when the shared
        server's cwd belongs to another workspace.
        """
        excluded = os.path.realpath(exclude_root) if exclude_root else ""
        try:
            cutoff = utc_now_naive() - timedelta(minutes=float(max_age_min))
            with self._get_connection() as conn:
                rows = conn.execute(
                    "SELECT timestamp, details FROM events "
                    "WHERE event_type = 'TURN_START' ORDER BY id DESC LIMIT 50"
                ).fetchall()
            for row in rows:
                stored_ts = parse_stored_ts(row["timestamp"])
                if stored_ts is None:
                    continue
                if stored_ts < cutoff:
                    break
                try:
                    details = json.loads(row["details"] or "{}")
                except Exception as _ts_exc:
                    _ts_record_swallowed('metrics_analytics', _ts_exc)
                    continue
                event_root = str(details.get("root") or "")
                if not event_root:
                    continue
                if excluded and os.path.realpath(event_root) == excluded:
                    continue
                return event_root
        except Exception as _ts_exc:
            _ts_record_swallowed('metrics_analytics', _ts_exc)
        return ""

    def _get_turn_summary_legacy(self, root: Optional[str] = None, session_id: str = "") -> Dict[str, Any]:
        """Root-based turn summary used by the CLI and callers without a host id.

        Only the prompt hook knows where a turn begins, so it writes a zero-value
        TURN_START event; every event after it belongs to that turn. MCP tool
        calls add one TOOL_CALL event each (the step count). Without a marker for
        this workspace the turn is reported as unknown - a footer must never guess.
        """
        wanted_root = os.path.realpath(root) if root else ""
        anchor = None
        anchor_root = ""
        root_fallback = False

        def _root_matches(event_root: str) -> bool:
            if not wanted_root or not event_root:
                return False
            real = os.path.realpath(event_root)
            return (
                real == wanted_root
                or real.startswith(wanted_root + os.sep)
            )

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, session_id, timestamp, details FROM events "
                "WHERE event_type = 'TURN_START' ORDER BY id DESC LIMIT 50"
            )
            rows = cursor.fetchall()
            for row in rows:
                details = self._event_row(row)["details"]
                event_root = str(details.get("root") or "")
                if wanted_root:
                    if _root_matches(event_root):
                        anchor = row
                        anchor_root = event_root
                        break
                    continue
                anchor = row
                anchor_root = event_root
                break
            # The MCP server can be bound to a different cwd than the hook
            # workspace (one Antigravity window per repo, a shared server). A
            # footer must not report "unknown" when this session's TURN_START is
            # right there under another root: fall back to the newest recent turn
            # and label it, so the caller never sees a silently wrong scope.
            if anchor is None and wanted_root:
                for row in rows:
                    details = self._event_row(row)["details"]
                    event_root = str(details.get("root") or "")
                    if not event_root:
                        continue
                    stored_ts = parse_stored_ts(row["timestamp"])
                    if stored_ts is None:
                        continue
                    age = utc_now_naive() - stored_ts
                    if age > timedelta(minutes=30):
                        continue
                    anchor = row
                    anchor_root = event_root
                    root_fallback = True
                    break

            turn_saved = 0
            turn_saved_estimated = 0
            steps = 0
            token_tools = 0
            turn_events = 0
            since = None
            basis = "unknown"
            if anchor is not None:
                since = anchor["timestamp"]
                # Only this conversation's hook events and this server's tool
                # events belong to the turn; concurrent sessions in the same
                # metrics DB must not inflate the footer.
                if root_fallback:
                    # The anchor belongs to another workspace/session; summing
                    # its event stream is the cross-session inflation this
                    # footer must never repeat. Count only this MCP session.
                    scope = [str(session_id)] if session_id else [""]
                else:
                    scope = [str(anchor["session_id"] or "")]
                    if session_id and session_id not in scope:
                        scope.append(str(session_id))
                placeholders = ",".join("?" for _ in scope)
                cursor.execute(
                    "SELECT COALESCE(SUM(CASE WHEN measurement <> 'invalid' THEN 1 ELSE 0 END), 0) AS events,"
                    " COALESCE(SUM(CASE WHEN measurement = 'measured' THEN saved_tokens ELSE 0 END), 0) AS measured_saved,"
                    " COALESCE(SUM(CASE WHEN measurement = 'estimated' THEN saved_tokens ELSE 0 END), 0) AS estimated_saved,"
                    " COALESCE(SUM(CASE WHEN event_type = 'HOST_TOOL_CALL' THEN 1 ELSE 0 END), 0) AS host_calls,"
                    " COALESCE(SUM(CASE WHEN event_type = 'MCP_TOOL_USED' AND details NOT LIKE '%\"tool\": \"session_context\"%' THEN 1 ELSE 0 END), 0) AS mcp_uses,"
                    " COALESCE(SUM(CASE WHEN event_type = 'TOOL_CALL' AND details NOT LIKE '%\"tool\": \"session_context\"%' THEN 1 ELSE 0 END), 0) AS mcp_tool_calls,"
                    " COALESCE(SUM(CASE WHEN event_type IN ('COMMAND_FILTER','COMMAND_REPAIR') THEN 1 ELSE 0 END), 0) AS command_filters,"
                    " COALESCE(SUM(CASE WHEN measurement = 'measured' THEN 1 ELSE 0 END), 0) AS measured_events"
                    f" FROM events WHERE id > ? AND event_type NOT IN ('BUDGET_NUDGE','BUDGET_WARNING','FOOTER_MISSING',"
                    "  'FOOTER_PRINTED','FOOTER_REMINDER','FOOTER_SERVED','NOTIFICATION_TURN','PRIOR_CONTEXT_INJECTED',"
                    "  'APPLY_EDITS_NO_PATH','PROTOCOL_REMINDER','SUBAGENT_BUDGET_WARN','SUBAGENT_BUDGET_STOP','TURN_END','TURN_START','TURN_SUPERSEDED',"
                    "  'TURN_STEP','TURN_STEP_REMINDER')"
                    " AND NOT (event_type IN ('MCP_TOOL_USED','TOOL_CALL')"
                    "          AND details LIKE '%\"tool\": \"session_context\"%')"
                    f" AND measurement <> 'invalid' AND session_id IN ({placeholders})",
                    (int(anchor["id"]), *scope),
                )
                row = cursor.fetchone()
                turn_events = int(row["events"] or 0)
                turn_saved = int(row["measured_saved"] or 0)
                turn_saved_estimated = int(row["estimated_saved"] or 0)
                token_tools = max(int(row["mcp_uses"] or 0), int(row["mcp_tool_calls"] or 0))
                host_steps = max(int(row["host_calls"] or 0), int(row["command_filters"] or 0))
                steps = host_steps + token_tools
                if turn_saved > 0:
                    basis = "measured"
                elif turn_saved_estimated > 0:
                    basis = "estimated"
                elif token_tools > 0:
                    basis = "measured"
                elif anchor is not None:
                    basis = "none"

        summary = self.get_summary()
        if root_fallback:
            note = (
                f"no TURN_START matched root '{wanted_root}'; used the newest turn from "
                f"'{anchor_root}' (root_fallback=true). Pass root='<workspace>' to pin the scope."
            )
        elif basis == "unknown" and anchor is None:
            note = (
                "no TURN_START matched this workspace; the turn boundary is unknown "
                "(the footer says so). Pass root='<workspace>' to pin the scope."
            )
        elif basis == "unknown":
            note = (
                "the TURN_START is known and no TokenSafe event followed it; "
                "the footer says no calls this turn."
            )
        else:
            note = "quote saved_tokens/steps/total_measured_tokens; n/a for the turn fields only when basis is unknown"
        total_measured = int(summary.get("total_saved_tokens_measured") or 0)
        session_saved = 0
        if anchor is not None and not root_fallback:
            try:
                with self._get_connection() as conn:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT total_saved_tokens FROM sessions WHERE session_id = ?",
                        (str(anchor["session_id"]),),
                    )
                    srow = cur.fetchone()
                    session_saved = int(srow["total_saved_tokens"] or 0) if srow else 0
            except Exception:
                session_saved = 0
        unknown_boundary = basis == "unknown" and (anchor is None or root_fallback)
        if unknown_boundary:
            turn_label = "turn boundary unknown"
        elif turn_saved == 0 and turn_saved_estimated == 0 and token_tools == 0:
            turn_label = f"no TokenSafe calls this turn | {steps} steps"
        else:
            parts = [f"+{turn_saved:,} measured"]
            if turn_saved_estimated > 0:
                parts.append(f"+{turn_saved_estimated:,} est")
            turn_label = " ".join(parts) + f" | {steps} steps"
        if unknown_boundary:
            footer = (
                f"⚡ **TokenSafe**: {turn_label} "
                f"| Session unknown | Lifetime {_short_tokens(total_measured)} measured"
            )
        else:
            footer = (
                f"⚡ **TokenSafe**: {turn_label} "
                f"| Session {session_saved:,} | Lifetime {_short_tokens(total_measured)} measured"
            )
        try:
            from tokensafe.version_checker import CURRENT_VERSION as _server_version
        except Exception:
            _server_version = ""
        wiring_notice = None
        try:
            import time as _time
            from tokensafe.wiring_state import read_wiring_state
            notice = (read_wiring_state().get("notice") or {})
            if notice and _time.time() - int(notice.get("at") or 0) < 7 * 86400:
                wiring_notice = str(notice.get("text") or "") or None
        except Exception:
            wiring_notice = None
        install_notice = None
        try:
            from tokensafe.install_drift import notice as _install_drift_notice
            install_notice = _install_drift_notice(
                _server_version, os.path.realpath(root) if root else "")
        except Exception:
            install_notice = None
        return {
            "basis": basis,
            "server_version": _server_version,
            "install_notice": install_notice,
            "wiring_notice": wiring_notice,
            "saved_tokens": turn_saved,
            "estimated_saved_tokens": turn_saved_estimated,
            "steps": steps,
            "token_tools": token_tools,
            "turn_events": turn_events,
            "total_measured_tokens": total_measured,
            "session_saved_tokens": session_saved,
            "session_measured_tokens": None,
            "session_estimated_tokens": None,
            "turn_id": int(anchor["id"]) if anchor is not None else None,
            "since": since,
            "root": wanted_root or None,
            "turn_root": anchor_root or None,
            "root_fallback": root_fallback,
            "boundary_known": bool(anchor is not None and not root_fallback),
            "session_known": bool(anchor is not None and not root_fallback),
            "conversation_id": None,
            "binding": "legacy",
            "binding_reason": "legacy_root",
            "unknown_reason": None if anchor is not None and not root_fallback else "no_turn_start",
            "mcp_shared": False,
            "note": note,
            "footer": footer,
        }

    def get_turn_summary(self, root: Optional[str] = None, session_id: str = "",
                         conversation_id: Optional[str] = None,
                         bound_exact: Optional[bool] = None,
                         binding_reason: str = "") -> Dict[str, Any]:
        """Turn + session savings for the host conversation the MCP server bound.

        `conversation_id=None` keeps the legacy root-based path for CLI/tests.
        A non-empty id anchors strictly on that conversation's TURN_START and
        sums only events stamped with it (hook events and MCP events recorded by
        this server). An empty string means the server could not bind the call
        to a host conversation: the boundary is unknown, and no other window's
        data is ever used."""
        if conversation_id is None:
            return self._get_turn_summary_legacy(root=root, session_id=session_id)
        conv = str(conversation_id or "")
        # exact = a per-call PreToolUse marker matched this tool + args hash;
        # prompt = the single live prompt marker for the workspace was used;
        # unknown = the call could not be bound without borrowing another window.
        binding = "unknown"
        wanted_root = os.path.realpath(root) if root else ""
        anchor = None
        anchor_root = ""
        since = None
        boundary_known = False
        turn_saved = 0
        turn_saved_estimated = 0
        steps = 0
        token_tools = 0
        turn_events = 0
        unbound_tools = 0
        turn_folded = 0
        turn_expanded = 0
        session_saved = 0
        session_measured = 0
        session_estimated = 0
        session_known = False
        basis = "unknown"
        window = "none"
        unknown_reason = ""

        # A subagent's calls carry `<conversation>:subagent:<id>`. The user sees only
        # this footer, so their savings belong in it (";" follows ":").
        sub_range = (f"{conv}:subagent:", f"{conv}:subagent;")
        if conv:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT id, session_id, timestamp, details FROM events "
                    "WHERE event_type = 'TURN_START' "
                    "AND (conversation_id = ? OR (conversation_id IS NULL AND session_id = ?)) "
                    "ORDER BY id DESC LIMIT 1",
                    (conv, conv),
                )
                anchor = cursor.fetchone()
                if anchor is not None:
                    boundary_known = True
                    binding = "exact" if bound_exact else "prompt"
                    since = anchor["timestamp"]
                    anchor_root = str(self._event_row(anchor)["details"].get("root") or "")
                    # Report what the user has not seen yet: the window starts at
                    # the previous footer, not at TURN_START. A TURN_START can land
                    # after the first calls of its own turn (PreInvocation fallback,
                    # a superseded prompt, a mid-turn Stop), and anchoring on it
                    # silently dropped those calls. The first footer of a
                    # conversation still starts at its TURN_START.
                    window_id = int(anchor["id"])
                    window = "turn"
                    # A footer the model did not print never reached the user, so
                    # its window must not be consumed: when the Stop audit marked a
                    # served footer as missing, this window falls back to the serve
                    # before it and carries those calls forward (2026-12-16: a
                    # 60-step, 131K-token turn vanished from the next footer after
                    # the model skipped the line). Without an audit row the latest
                    # served footer still anchors the window.
                    served_rows = cursor.execute(
                        "SELECT id FROM events WHERE event_type = 'FOOTER_SERVED'"
                        " AND (conversation_id = ? OR (conversation_id IS NULL AND session_id = ?))"
                        " ORDER BY id DESC LIMIT 20",
                        (conv, conv),
                    ).fetchall()
                    last_footer = None
                    if served_rows:
                        missing_rows = cursor.execute(
                            "SELECT id, details FROM events WHERE event_type = 'FOOTER_MISSING'"
                            " AND (conversation_id = ? OR (conversation_id IS NULL AND session_id = ?))"
                            " ORDER BY id DESC LIMIT 20",
                            (conv, conv),
                        ).fetchall()
                        unprinted_ids: List[int] = []
                        for mrow in missing_rows:
                            try:
                                mdetails = json.loads(mrow["details"] or "{}")
                            except (TypeError, ValueError):
                                mdetails = {}
                            if int(mdetails.get("footer_served") or 0) > 0:
                                unprinted_ids.append(int(mrow["id"]))
                        for idx, srow in enumerate(served_rows):
                            lo = int(srow["id"])
                            hi = int(served_rows[idx - 1]["id"]) if idx > 0 else None
                            if any(m > lo and (hi is None or m < hi) for m in unprinted_ids):
                                continue
                            last_footer = srow
                            break
                        if last_footer is None and unprinted_ids:
                            # Every served footer was unprinted: carry the window
                            # back to the TURN_START that opened the first one.
                            prior = cursor.execute(
                                "SELECT id FROM events WHERE event_type = 'TURN_START'"
                                " AND (conversation_id = ? OR (conversation_id IS NULL AND session_id = ?))"
                                " AND id < ? ORDER BY id DESC LIMIT 1",
                                (conv, conv, int(served_rows[-1]["id"])),
                            ).fetchone()
                            if prior is not None:
                                window_id = int(prior["id"])
                                window = "since_last_footer"
                    if last_footer is not None:
                        window_id = int(last_footer["id"])
                        window = "since_last_footer"
                    cursor.execute(
                        "SELECT COALESCE(SUM(CASE WHEN measurement <> 'invalid' THEN 1 ELSE 0 END), 0) AS events,"
                        " COALESCE(SUM(CASE WHEN measurement = 'measured' THEN saved_tokens ELSE 0 END), 0) AS measured_saved,"
                        " COALESCE(SUM(CASE WHEN measurement = 'estimated' THEN saved_tokens ELSE 0 END), 0) AS estimated_saved,"
                        " COALESCE(SUM(CASE WHEN event_type = 'HOST_TOOL_CALL' THEN 1 ELSE 0 END), 0) AS host_calls,"
                        " COALESCE(SUM(CASE WHEN event_type = 'MCP_TOOL_USED' THEN 1 ELSE 0 END), 0) AS mcp_uses,"
                        " COALESCE(SUM(CASE WHEN event_type = 'TOOL_CALL' THEN 1 ELSE 0 END), 0) AS mcp_tool_calls,"
                        " COALESCE(SUM(CASE WHEN event_type IN ('COMMAND_FILTER','COMMAND_REPAIR') THEN 1 ELSE 0 END), 0) AS command_filters,"
                        " COALESCE(SUM(CASE WHEN event_type = 'MCP_FOLD' THEN 1 ELSE 0 END), 0) AS folds,"
                        " COALESCE(SUM(CASE WHEN event_type = 'TOOL_CALL' AND (details LIKE '%\"tool\": \"expand_ref\"%' OR details LIKE '%\"action\": \"expand\"%') THEN 1 ELSE 0 END), 0) AS expands,"
                        " COALESCE(SUM(CASE WHEN measurement = 'measured' THEN 1 ELSE 0 END), 0) AS measured_events"
                        " FROM events WHERE id > ? AND measurement <> 'invalid'"
                        " AND event_type NOT IN ('BUDGET_NUDGE','BUDGET_WARNING','COLD_CACHE_WARNING','FOOTER_MISSING',"
                        "  'FOOTER_PRINTED','FOOTER_REMINDER','FOOTER_SERVED','NOTIFICATION_TURN','PRIOR_CONTEXT_INJECTED',"
                        "  'APPLY_EDITS_NO_PATH','PROTOCOL_REMINDER','QUOTA_AUTOPILOT_NUDGE','SUBAGENT_BUDGET_WARN','SUBAGENT_BUDGET_STOP','SUBAGENT_GEAR_WARN','TURN_END','TURN_START','TURN_SUPERSEDED',"
                    "  'TURN_STEP','TURN_STEP_REMINDER')"
                        " AND NOT (event_type IN ('MCP_TOOL_USED','TOOL_CALL')"
                        "          AND details LIKE '%\"tool\": \"session_context\"%')"
                        " AND (conversation_id = ? OR (conversation_id IS NULL AND session_id = ?)"
                        "      OR (conversation_id >= ? AND conversation_id < ?))",
                        (window_id, conv, conv, *sub_range),
                    )
                    row = cursor.fetchone()
                    turn_events = int(row["events"] or 0)
                    turn_saved = int(row["measured_saved"] or 0)
                    turn_saved_estimated = int(row["estimated_saved"] or 0)
                    token_tools = max(int(row["mcp_uses"] or 0), int(row["mcp_tool_calls"] or 0))
                    host_steps = max(int(row["host_calls"] or 0), int(row["command_filters"] or 0))
                    steps = host_steps + token_tools
                    turn_folded = int(row["folds"] or 0)
                    turn_expanded = int(row["expands"] or 0)
                    if turn_events == 0 and token_tools == 0:
                        # A missing PreToolUse marker for an MCP tool (older
                        # hooks.json did not match mcp__tokensafe__*) leaves the
                        # call with no conversation_id, so the bound window above
                        # sees nothing. Count those calls as unbound instead of
                        # claiming "no calls this turn".
                        urow = cursor.execute(
                            "SELECT COUNT(*) AS n FROM events WHERE id > ?"
                            " AND measurement <> 'invalid'"
                            " AND conversation_id IS NULL"
                            " AND session_id LIKE 'mcp%'"
                            " AND event_type IN ('MCP_TOOL_USED','TOOL_CALL')"
                            " AND NOT (details LIKE '%\"tool\": \"session_context\"%')",
                            (window_id,),
                        ).fetchone()
                        unbound_tools = int(urow["n"] or 0) if urow else 0
                    # Basis follows the money, not the event count: a measured
                    # zero-value TOOL_CALL used to force "+0 tokens" while the
                    # real estimated savings sat in estimated_saved.
                    if turn_saved > 0:
                        basis = "measured"
                    elif turn_saved_estimated > 0:
                        basis = "estimated"
                    elif token_tools > 0:
                        # A genuinely zero measured delta (a zero-value tool
                        # call) stays measured and prints "+0"; the old bug was
                        # zero measured shadowing real estimated savings, which
                        # the branch above now wins.
                        basis = "measured"
                    elif unbound_tools > 0:
                        basis = "partial"
                    elif boundary_known:
                        basis = "none"
                    try:
                        crow = cursor.execute(
                            "SELECT SUM(measured_saved) AS measured_saved, SUM(estimated_saved) AS estimated_saved,"
                            " MAX(conversation_id = ?) AS own FROM conversation_totals "
                            "WHERE conversation_id = ? OR (conversation_id >= ? AND conversation_id < ?)",
                            (conv, conv, *sub_range),
                        ).fetchone()
                    except sqlite3.Error:
                        crow = None
                    if crow is not None and crow["own"]:
                        session_measured = int(crow["measured_saved"] or 0)
                        session_estimated = int(crow["estimated_saved"] or 0)
                        session_saved = session_measured + session_estimated
                    else:
                        first = cursor.execute(
                            "SELECT MIN(id) FROM events WHERE event_type = 'TURN_START' "
                            "AND (conversation_id = ? OR (conversation_id IS NULL AND session_id = ?))",
                            (conv, conv),
                        ).fetchone()
                        first_id = int(first[0]) if first and first[0] is not None else int(anchor["id"])
                        srow = cursor.execute(
                            "SELECT COALESCE(SUM(CASE WHEN measurement = 'measured' THEN saved_tokens ELSE 0 END), 0) AS measured,"
                            " COALESCE(SUM(CASE WHEN measurement = 'estimated' THEN saved_tokens ELSE 0 END), 0) AS estimated"
                            " FROM events WHERE id >= ? AND measurement <> 'invalid'"
                            " AND (conversation_id = ? OR (conversation_id IS NULL AND session_id = ?)"
                            "      OR (conversation_id >= ? AND conversation_id < ?))",
                            (first_id, conv, conv, *sub_range),
                        ).fetchone()
                        session_measured = int(srow["measured"] or 0) if srow else 0
                        session_estimated = int(srow["estimated"] or 0) if srow else 0
                        session_saved = session_measured + session_estimated
                    session_known = True

        # The footer needs one lifetime number. get_summary() aggregates every
        # event row and re-parses every OUTPUT_GUARD payload for a dashboard it
        # does not build here; on a warm DB that scan was the turn path's cost.
        total_measured = int(self.get_lifetime_measured_tokens())
        if not conv:
            note = (
                "turn boundary unknown: the MCP server could not bind this call to a host "
                "conversation (no per-call marker; another window may share this workspace). "
                "No other session's numbers are used."
            )
        elif not boundary_known:
            note = (
                f"no TURN_START for conversation '{conv}' in the metrics DB; "
                "the turn boundary is unknown (the footer says so)."
            )
        elif turn_events == 0 and unbound_tools > 0:
            note = (
                f"the TURN_START is known, but {unbound_tools} TokenSafe call(s) in this window "
                "were recorded without a conversation marker; the footer says unbound, not zero. "
                "Run `tokensafe repair` so the MCP PreToolUse matcher is installed."
            )
        elif turn_events == 0:
            note = (
                "the TURN_START is known and no TokenSafe event followed it; "
                "the footer says no calls this turn."
            )
        else:
            note = "quote saved_tokens/steps/total_measured_tokens; Session is hook + MCP for this conversation"
        if window == "since_last_footer":
            note += (" window=since_last_footer: the TURN_START landed after the first calls of "
                     "this turn, so the footer counts everything since the previous one.")
        if binding == "prompt":
            note += (" binding=prompt: the per-call marker was missing; the single live prompt "
                     "marker for this workspace was used.")
        if binding == "exact":
            binding_reason = binding_reason or "tool_marker"
        elif binding == "prompt":
            binding_reason = binding_reason or "prompt_marker"
        if not conv:
            unknown_reason = binding_reason or "no_marker"
        elif not boundary_known:
            unknown_reason = "no_turn_start"
        elif binding == "unknown":
            unknown_reason = binding_reason or "ambiguous_windows"
        elif basis == "partial":
            unknown_reason = "unbound_events"
        if not boundary_known:
            turn_label = "turn boundary unknown"
        elif turn_saved == 0 and turn_saved_estimated == 0 and token_tools == 0 and unbound_tools > 0:
            plural = "" if unbound_tools == 1 else "s"
            turn_label = f"{unbound_tools} unbound call{plural} | savings unavailable"
        elif turn_saved == 0 and turn_saved_estimated == 0 and token_tools == 0:
            turn_label = f"no TokenSafe calls this turn | {steps} steps"
        else:
            parts = [f"+{turn_saved:,} measured"]
            if turn_saved_estimated > 0:
                parts.append(f"+{turn_saved_estimated:,} est")
            savings_str = " ".join(parts)
            if turn_folded > 0:
                # Output was shortened by fold markers the model may restore:
                # say so, so the count is visible instead of silently lost.
                expanded = f"{turn_expanded} expanded" if turn_expanded else "none expanded"
                savings_str += f" | {turn_folded} folded, {expanded}"
            turn_label = f"{savings_str} | {steps} steps"
        if session_known:
            _total = session_measured + session_estimated
            if _total > 0:
                _pct = round(session_measured * 100 / _total)
                _share = f"{_pct}% measured" if _pct > 0 else "all estimated"
                session_label = f"{_total:,} ({_share})"
            else:
                session_label = "0"
        else:
            session_label = "unknown"
        footer = (
            f"⚡ **TokenSafe**: {turn_label} "
            f"| Session {session_label} | Lifetime {_short_tokens(total_measured)} measured"
        )
        try:
            from tokensafe.version_checker import CURRENT_VERSION as _server_version
        except Exception:
            _server_version = ""
        # The version the SERVING process loaded, not whatever this module sees
        # on import: a long-lived host can run an older engine than the file on
        # disk (2026-12-11 audit: turn said 5.14.0 while the runtime was 5.14.1).
        try:
            from tokensafe.mcp_status import serving_version
            _server_version = serving_version() or _server_version
        except Exception as _ts_exc:
            _ts_record_swallowed('metrics_analytics', _ts_exc)
        mcp_shared = binding == "unknown"
        try:
            from tokensafe.host_session import live_conversations
            mcp_shared = mcp_shared or live_conversations(wanted_root) > 1
        except Exception as _ts_exc:
            _ts_record_swallowed('metrics_analytics', _ts_exc)
        wiring_notice = None
        try:
            import time as _time
            from tokensafe.wiring_state import mark_wiring_notice_seen, read_wiring_state
            state = read_wiring_state()
            notice = (state.get("notice") or {})
            seen = state.get("seen") if isinstance(state.get("seen"), dict) else {}
            if (
                notice
                and _time.time() - int(notice.get("at") or 0) < 7 * 86400
                and str(seen.get(conv) or "") != str(notice.get("at") or "")
            ):
                wiring_notice = str(notice.get("text") or "") or None
                if wiring_notice and conv:
                    mark_wiring_notice_seen(conv)
        except Exception:
            wiring_notice = None
        install_notice = None
        try:
            from tokensafe.install_drift import notice as _install_drift_notice
            install_notice = _install_drift_notice(_server_version, wanted_root)
        except Exception:
            install_notice = None
        return {
            "basis": basis,
            "server_version": _server_version,
            "install_notice": install_notice,
            "wiring_notice": wiring_notice,
            "saved_tokens": turn_saved,
            "estimated_saved_tokens": turn_saved_estimated,
            "steps": steps,
            "token_tools": token_tools,
            "turn_events": turn_events,
            "unbound_tools": unbound_tools,
            "window": window,
            "total_measured_tokens": total_measured,
            "session_saved_tokens": session_saved,
            "session_measured_tokens": session_measured,
            "session_estimated_tokens": session_estimated,
            "folded_blocks": turn_folded,
            "expanded_blocks": turn_expanded,
            "turn_id": int(anchor["id"]) if anchor is not None else None,
            "since": since,
            "root": wanted_root or None,
            "turn_root": anchor_root or None,
            "root_fallback": False,
            "boundary_known": boundary_known,
            "session_known": session_known,
            "conversation_id": conv or None,
            "binding": binding,
            "binding_reason": binding_reason or None,
            "unknown_reason": unknown_reason or None,
            "mcp_shared": mcp_shared,
            "note": note,
            "footer": footer,
        }
