"""
Metrics Storage & Analytics Engine for Antigravity Token Optimizer.
Tracks every token saved across sessions, calculating percentage gains and USD value.
Uses SQLite for persistent, fast, zero-dependency storage.
"""

import os
import json
import time
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Generator, Tuple

from tokensafe.paths import resolve_data_dir
from tokensafe.timeutil import (
    local_day_key,
    local_midnight_utc_iso,
    local_today,
    parse_stored_ts,
    utc_cutoff_iso,
    utc_now_iso,
    utc_now_naive,
)

USD_PER_TOKEN = 3.00 / 1_000_000.0  # Claude Sonnet baseline ($3.00 / 1M tokens)

# Event types whose `original_tokens` baseline is a counterfactual estimate rather
# than literally metered I/O (see METRICS.md). Everything else counts as measured.
#   GRAPH_TOPOLOGY: "original" is what a hypothetical full-file crawl would have cost.
#   HISTORY_FOLD:   a folded digest is INJECTED as a system message; the full history
#                   physically stays in the context window, so it records the
#                   injected mass with zero savings.
#   PROMPT:         the TOCP form is injected alongside the original prompt until
#                   replace-mode is verified end-to-end.
#   ROLLUP_LIFETIME: pruned-and-rolled-up historical mass of mixed provenance;
#                   conservatively labelled estimated.
# Counterfactual event types: their original_tokens are heuristic guesses of
# output that WOULD have entered context (command rewrites, blocked calls,
# prompt compaction), not metered I/O deltas. See METRICS.md.
ESTIMATED_EVENT_TYPES = frozenset({
    "GRAPH_TOPOLOGY",
    "HISTORY_FOLD",
    "PROMPT",
    "ROLLUP_LIFETIME",
    "COMMAND_FILTER",
    "COMMAND_REPAIR",
    "LOOP_GUARD",
    "SCOPED_SEARCH",
    "DIR_LIST",
    "OUTPUT_GUARD",
    "LOCKFILE_SUMMARY",
    "GUARD_SECRET",
    "GUARD_DESTRUCTIVE",
    "GUARD_TLS_VERIFY_BYPASS",
    "GUARD_JUNK_READ",
    "GUARD_INFINITE",
    "GUARD_RAW_CODE_SEARCH",
    # A blocked raw code-inspection call: the read/search never ran, so its
    # original_tokens is a bytes/4 counterfactual (zero in advise mode).
    "MCP_BYPASS",
    # Re-read mass of a stale file is a bytes/4 guess of a read that never ran.
    "STALE_EDIT_ASK",
    # Consolidation/analysis baselines: the "original" is a heuristic multiple
    # (x8 round-trips, bytes/4 for a raw dump), not metered I/O. Quota and savings
    # must never count them as measured.
    "BATCH_EDIT",
    "DEPLOY_PROBE",
    "SCHEMA_SLICE",
    "GAME_ASSET_SLICE",
    # A re-attached or downscaled image: the token savings are vision-token
    # estimates, not a metered text read.
    "IMAGE_DEDUPE",
    "IMAGE_DOWNSCALE",
    "PROXY_IMAGE_DOWNSCALE",
    "IMAGE_DELTA",
    "IMAGE_PDF_PAGE",
    # Wire guard: the blocked / quarantined payload is a counterfactual (it
    # would have reached the model otherwise), never a metered read.
    "WIRE_GUARD_BLOCK",
    "WIRE_GUARD_QUARANTINE",
    # Out-of-context repo compute: the sandbox reads the input files locally and
    # only its JSON result reaches the model, so `original` is bytes/4 of the
    # inputs — a counterfactual of a read that never ran.
    "REPO_COMPUTE",
})

# Zero-value bookkeeping events. They must not open or force a turn, change its
# basis, or count as agent steps: the 2026-12-08 Antigravity replay produced
# 102 FOOTER_MISSING rows and a `+0 tokens` footer from these markers alone.
# The bound/legacy SQL below lists them explicitly (no string interpolation
# into execute()).

# PRAGMA user_version this module migrates to. v7 split the lifetime rollup
# into measured / estimated columns; mass rolled up before v7 has no reliable
# split and is reported as "legacy unclassified", never as measured.
# v10 adds the cache-aware spend ledger: `usage_sessions.cache_write_tokens`
# (billed at a different rate from cache reads) and per-model-call rows in
# `usage_turns`, so a report can price fresh / cached / written / output tokens
# instead of multiplying one token ratio by a flat rate.
# v11 adds `turn_inputs`: the composition of ONE request (tool schemas,
# conversation history, tool results, output), which `usage_turns` cannot
# express — it holds only the four billing buckets. Without it a 134k request
# has no visible cause.
# v12 stores `events.timestamp` (and the other instant columns) in UTC:
# pre-v12 rows were local wall-clock strings that the trajectory recorder and
# the transcript readers read as UTC, shifting every step by the machine's
# offset. `_migrate_timestamps_to_utc` rewrites the legacy rows once;
# `quota_daily.day_key` stays a local calendar day because it names the user's
# day, not an instant.
# v13 relabels REPO_COMPUTE rows as estimated (the sandbox computes over repo
# files locally; its saved mass is bytes/4 of inputs that never entered the
# model) and takes their mass back out of the quota ledgers.
SCHEMA_VERSION = 13

# Lifetime rollup split columns (user_version 7). Pre-v7 rollup mass is
# total_* minus these, i.e. legacy.
_LIFETIME_SPLIT_COLUMNS = (
    ("measured_original_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("measured_saved_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("measured_usd_saved", "REAL NOT NULL DEFAULT 0.0"),
    ("estimated_original_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("estimated_saved_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("estimated_usd_saved", "REAL NOT NULL DEFAULT 0.0"),
)

# v7 relabel: every GUARD_* event is a counterfactual (blocked payloads never
# reach the model) and STALE_EDIT_ASK is a bytes/4 guess; rows recorded before
# those rules existed carried the old 'measured' default.
_V7_RELABEL_SQL = (
    "UPDATE events SET measurement = 'estimated' "
    "WHERE measurement = 'measured' AND "
    "(event_type LIKE 'GUARD\\_%' ESCAPE '\\' OR event_type = 'STALE_EDIT_ASK');"
)

def resolve_measurement(event_type: str, explicit: Optional[str] = None) -> str:
    """Resolves the measurement label for an event: explicit override wins,
    then the GUARD_ counterfactual prefix (blocked payloads never reach the
    model, so every GUARD_* event is a heuristic guess regardless of the
    historical check-name list), then the estimated-type map, then 'measured'."""
    if explicit in ("measured", "estimated"):
        return explicit
    if event_type.startswith("GUARD_"):
        return "estimated"
    return "estimated" if event_type in ESTIMATED_EVENT_TYPES else "measured"


def source_basis(event_type: str, data: Dict[str, Any]) -> str:
    """Honesty marker for one breakdown row: 'measured', 'estimated' or 'mixed'.

    `data` is a breakdown entry ({saved, estimated_saved}). GUARD_* rows are
    always estimated (any 'measured' share there is a pre-relabel legacy label);
    otherwise the recorded split decides, falling back to the type's rule.
    """
    rule = resolve_measurement(event_type)
    if event_type.startswith("GUARD_"):
        return "estimated"
    saved = int((data or {}).get("saved", 0) or 0)
    est = int((data or {}).get("estimated_saved", 0) or 0)
    if saved <= 0:
        return rule
    if est >= saved:
        return "estimated"
    if est == 0:
        return rule
    return "mixed"

_METRICS_INIT_LOCK = threading.Lock()
_INITIALIZED_METRICS_DBS: set = set()
# Retention / telemetry cadence is wall-clock based (marker file) rather than
# instance-based counters: lifecycle hooks construct a fresh MetricsTracker per
# invocation, so per-instance counters never reached the threshold in production.
_AUTOPRUNE_INTERVAL = float(os.environ.get("TOKENSAFE_AUTOPRUNE_INTERVAL", "3600"))

# Schema notes: there is deliberately no marker file that lets a process skip the
# `PRAGMA user_version` probe. In WAL mode a write does not bump the main
# database file's mtime, so an mtime-based marker can silently skip a pending
# migration (caught by test_legacy_rows_relabelled_on_migration). The probe is
# not a cost anyway — the cached connection means it runs on the same handle the
# first real query uses.


def _short_tokens(n: int) -> str:
    """Compact footer number: 1.20B / 16.35M above a million, commas below."""
    n = int(n or 0)
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    return f"{n:,}"


class MetricsTracker:
    """Manages persistent token savings metrics in SQLite with lifetime rollups and retention."""

    def __init__(self, db_path: Optional[str] = None):
        if db_path is None:
            data_dir = resolve_data_dir()
            os.makedirs(data_dir, exist_ok=True)
            db_path = os.environ.get("TOKENSAFE_DB_PATH", os.path.join(data_dir, "metrics.db"))

        self.db_path = os.path.abspath(db_path)
        self.retention_days = int(os.environ.get("TOKENSAFE_RETENTION_DAYS", "30"))
        self.max_events = int(os.environ.get("TOKENSAFE_MAX_EVENTS", "5000"))
        self._event_counter = 0
        # Connection policy:
        #   * main thread: one cached connection per tracker. Lifecycle hooks are
        #     short-lived single-threaded processes issuing ~10 short statements
        #     per invocation; a connect/pragma/close cycle around each one was
        #     pure overhead. The handle is dropped when the database file
        #     identity changes (reset, delete and recreate, restored backup).
        #   * any other thread: a connection is opened for the outermost
        #     `_get_connection()` and closed when it exits (nested calls reuse
        #     it). Worker threads (proxy request threads, telemetry) are
        #     short-lived, and a per-thread cache leaked one handle per thread.
        # Threads never share a handle (sqlite3 connections are not safe to
        # interleave).
        # No background writer thread by design (§6): lifecycle hooks are
        # short-lived processes that can be SIGKILLed at any moment, so a queued
        # batch would lose events the synchronous transaction already persisted.
        # WAL + one transaction per call serialises concurrent writers instead;
        # `tests/test_metrics_writer.py` proves no thread or process loses a
        # record.
        self._conn_lock = threading.Lock()
        self._conns: Dict[int, Any] = {}
        self._depth_state = threading.local()
        self._init_db()

    def _connection_identity(self):
        """Identity of the database file, used to notice delete-and-recreate."""
        try:
            stat = os.stat(self.db_path)
            return (stat.st_dev, stat.st_ino)
        except OSError:
            return None

    def _open_connection(self) -> sqlite3.Connection:
        """Opens a fresh connection with the per-connection pragmas applied."""
        conn = sqlite3.connect(self.db_path, timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
        except sqlite3.Error:
            pass
        return conn

    @staticmethod
    def _caches_connection() -> bool:
        """Only the main thread keeps a cached connection across calls."""
        return threading.current_thread() is threading.main_thread()

    def _acquire_connection(self) -> sqlite3.Connection:
        """Returns this thread's cached connection (identity-checked)."""
        thread_id = threading.get_ident()
        identity = self._connection_identity()
        stale = None
        with self._conn_lock:
            entry = self._conns.get(thread_id)
            if entry is not None and entry[1] == identity:
                return entry[0]
            if entry is not None:
                stale = self._conns.pop(thread_id)[0]
        if stale is not None:
            try:
                stale.close()
            except Exception:
                pass
        conn = self._open_connection()
        with self._conn_lock:
            previous = self._conns.get(thread_id)
            self._conns[thread_id] = (conn, identity)
        if previous is not None:
            try:
                previous[0].close()
            except Exception:
                pass
        return conn

    def close(self) -> None:
        """Closes every cached connection (VACUUM needs the file to itself)."""
        with self._conn_lock:
            conns = [entry[0] for entry in self._conns.values()]
            self._conns = {}
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
        try:
            self._depth_state.depth = 0
            self._depth_state.conn = None
        except Exception:
            pass

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    @contextmanager
    def _get_connection(self) -> Generator[sqlite3.Connection, None, None]:
        state = self._depth_state
        depth = int(getattr(state, "depth", 0) or 0)
        conn = getattr(state, "conn", None) if depth > 0 else None
        transient = False
        if conn is None:
            if self._caches_connection():
                conn = self._acquire_connection()
            else:
                conn = self._open_connection()
                transient = True
            state.conn = conn
        state.depth = depth + 1
        try:
            yield conn
        except BaseException:
            state.depth = depth
            if depth == 0:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            raise
        else:
            state.depth = depth
            if depth == 0:
                conn.commit()
        finally:
            if depth == 0:
                state.conn = None
                if transient:
                    try:
                        conn.close()
                    except Exception:
                        pass

    @classmethod
    def _maybe_autoprune(cls, db_path: str):
        """
        Wall-clock-gated retention + telemetry trigger, safe across short-lived
        hook processes. A marker file records the last run; an O_EXCL claim file
        prevents stampedes when several hooks fire concurrently.
        """
        marker = os.path.join(os.path.dirname(db_path) or ".", ".metrics_last_prune")
        claim = marker + ".claim"
        _CLAIM_STALE_TTL = 300.0
        try:
            now = time.time()
            if os.path.exists(marker) and (now - os.path.getmtime(marker)) < _AUTOPRUNE_INTERVAL:
                return
            if os.path.exists(claim):
                try:
                    if (now - os.path.getmtime(claim)) > _CLAIM_STALE_TTL:
                        os.unlink(claim)
                except OSError:
                    pass
            try:
                fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
            except FileExistsError:
                return  # another active process is pruning right now
            prune_ok = False
            try:
                tracker = cls(db_path)
                tracker.prune(days=tracker.retention_days, max_events=tracker.max_events, vacuum=False)
                prune_ok = True
                try:
                    from tokensafe.telemetry_sync import TelemetrySync
                    TelemetrySync.sync_background()
                except Exception:
                    pass
            finally:
                try:
                    if prune_ok:
                        with open(marker, "w", encoding="utf-8") as f:
                            f.write(str(int(time.time())))
                    if os.path.exists(claim):
                        os.unlink(claim)
                except Exception:
                    pass
        except Exception:
            pass

    @classmethod
    def run_maintenance(cls, db_path: Optional[str] = None) -> Dict[str, Any]:
        """Run periodic retention + passive WAL checkpoint off the hot write path."""
        if db_path is None:
            data_dir = resolve_data_dir()
            os.makedirs(data_dir, exist_ok=True)
            db_path = os.environ.get("TOKENSAFE_DB_PATH", os.path.join(data_dir, "metrics.db"))
        resolved = os.path.abspath(db_path)
        ran_prune = False
        wal_checkpointed = False
        try:
            cls._maybe_autoprune(resolved)
            ran_prune = True
        except Exception:
            pass
        try:
            tracker = cls(resolved)
            conn = tracker._acquire_connection()
            conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
            wal_checkpointed = True
        except Exception:
            pass
        return {"db_path": resolved, "pruned": ran_prune, "wal_checkpointed": wal_checkpointed}

    @staticmethod
    def _ensure_spend_tables(cursor) -> None:
        """Creates the per-model-call ledger (user_version 10).

        Session totals cannot be split by model, and a spend report needs the
        fresh / cached / written / output buckets separately because their rates
        differ by ~10x. Idempotent: both init branches call it.
        """
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS usage_turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                turn_index INTEGER NOT NULL,
                ts TEXT NOT NULL DEFAULT '',
                agent TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                fresh_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                UNIQUE(session_id, turn_index)
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_usage_turns_ts ON usage_turns(ts)")

    @staticmethod
    def _ensure_turn_inputs_table(cursor) -> None:
        """Creates the per-request composition ledger (user_version 11).

        `usage_turns` answers "what did the provider bill" (fresh / cache read /
        cache write / output) but not "what was in the request": a 134k prompt
        with 92 % cache reads is cheap per token and still the whole weight, and
        until now nothing recorded whether that weight was tool schemas,
        conversation history or tool results. This table holds those parts for
        one request, so the answer is measured rather than guessed.
        """
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS turn_inputs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                turn_index INTEGER NOT NULL,
                ts TEXT NOT NULL DEFAULT '',
                total_tokens INTEGER NOT NULL DEFAULT 0,
                schema_tokens INTEGER NOT NULL DEFAULT 0,
                history_tokens INTEGER NOT NULL DEFAULT 0,
                tool_result_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'estimated',
                UNIQUE(session_id, turn_index)
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_turn_inputs_ts ON turn_inputs(ts)")

    def record_turn_inputs(self, session_id: str, rows: List[Dict[str, Any]]) -> None:
        """Stores one composition row per model call (idempotent per turn)."""
        if not rows:
            return
        payload = [
            (
                session_id,
                int(row.get("turn_index") or 0),
                str(row.get("ts") or ""),
                int(row.get("total_tokens") or 0),
                int(row.get("schema_tokens") or 0),
                int(row.get("history_tokens") or 0),
                int(row.get("tool_result_tokens") or 0),
                int(row.get("output_tokens") or 0),
                str(row.get("source") or "estimated"),
            )
            for row in rows
        ]
        with self._get_connection() as conn:
            conn.executemany(
                """
                INSERT INTO turn_inputs (
                    session_id, turn_index, ts, total_tokens, schema_tokens,
                    history_tokens, tool_result_tokens, output_tokens, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, turn_index) DO UPDATE SET
                    ts = excluded.ts,
                    total_tokens = excluded.total_tokens,
                    schema_tokens = excluded.schema_tokens,
                    history_tokens = excluded.history_tokens,
                    tool_result_tokens = excluded.tool_result_tokens,
                    output_tokens = excluded.output_tokens,
                    source = excluded.source
                """,
                payload,
            )

    def get_last_turn_inputs(self, session_id: str) -> Optional[Dict[str, Any]]:
        """The most recent composition row for a session, or None when absent."""
        if not session_id:
            return None
        try:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT turn_index, ts, total_tokens, schema_tokens, history_tokens, "
                    "tool_result_tokens, output_tokens, source FROM turn_inputs "
                    "WHERE session_id = ? ORDER BY turn_index DESC LIMIT 1;",
                    (session_id,),
                ).fetchone()
        except Exception:
            return None
        if not row:
            return None
        return {
            "turn_index": int(row["turn_index"] or 0),
            "ts": str(row["ts"] or ""),
            "total_tokens": int(row["total_tokens"] or 0),
            "schema_tokens": int(row["schema_tokens"] or 0),
            "history_tokens": int(row["history_tokens"] or 0),
            "tool_result_tokens": int(row["tool_result_tokens"] or 0),
            "output_tokens": int(row["output_tokens"] or 0),
            "source": str(row["source"] or "estimated"),
        }

    @staticmethod
    def _ensure_usage_context_columns(cursor) -> None:
        """Adds the user_version 6 context/cache columns to an existing table.

        Both init branches reach an existing ``usage_sessions`` table: the
        legacy one through user_version >= 2 and the fresh one when events is
        missing. ALTER is idempotent here because the duplicate column raises
        OperationalError, which is swallowed per statement.
        """
        for alter_sql in (
            "ALTER TABLE usage_sessions ADD COLUMN peak_context_tokens INTEGER NOT NULL DEFAULT 0;",
            "ALTER TABLE usage_sessions ADD COLUMN last_context_tokens INTEGER NOT NULL DEFAULT 0;",
            "ALTER TABLE usage_sessions ADD COLUMN compactions INTEGER NOT NULL DEFAULT 0;",
            "ALTER TABLE usage_sessions ADD COLUMN miss_tokens INTEGER NOT NULL DEFAULT 0;",
            "ALTER TABLE usage_sessions ADD COLUMN miss_events INTEGER NOT NULL DEFAULT 0;",
            "ALTER TABLE usage_sessions ADD COLUMN cache_write_tokens INTEGER NOT NULL DEFAULT 0;",
        ):
            try:
                cursor.execute(alter_sql)
            except sqlite3.OperationalError:
                pass

    @staticmethod
    def _ensure_event_conversation_column(cursor) -> None:
        """Adds the user_version 8 conversation id used by the footer.

        MCP events keep their `mcp:<client>` session key (pointer caches, loop
        detection and telemetry depend on it); the conversation id is the
        per-window attribution the footer sums. Nullable: hook events backfill
        it from their session id, and legacy rows stay null.
        """
        try:
            cursor.execute("ALTER TABLE events ADD COLUMN conversation_id TEXT;")
        except sqlite3.OperationalError:
            pass  # column already present
        try:
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_conversation_id "
                "ON events(conversation_id);"
            )
        except sqlite3.OperationalError:
            pass

    @staticmethod
    def _ensure_lifetime_split_columns(cursor) -> None:
        """Adds the user_version 7 measured/estimated rollup columns.

        Idempotent: a duplicate column (or a legacy DB without the table)
        raises OperationalError, swallowed per statement. Defaults are 0, so a
        migrated database keeps its pre-v7 totals as legacy unclassified.
        """
        for column, decl in _LIFETIME_SPLIT_COLUMNS:
            try:
                cursor.execute(f"ALTER TABLE lifetime_aggregates ADD COLUMN {column} {decl};")
            except sqlite3.OperationalError:
                pass

    @staticmethod
    def _migrate_timestamps_to_utc(cursor) -> int:
        """user_version 12: rewrites legacy local wall-clock rows as UTC.

        Pre-v12 rows stored `datetime.now()`, so every instant column held the
        machine's local wall-clock time with no offset. Each naive ISO value is
        converted through the local zone once; values that already carry an
        offset (or are not ISO) are left alone. `quota_daily.day_key` is not
        touched: it is a local calendar day by design.
        """
        from tokensafe.timeutil import local_naive_to_utc_iso

        targets = (
            ("events", "id", "timestamp"),
            ("sessions", "rowid", "created_at"),
            ("sessions", "rowid", "last_updated"),
            ("conversation_totals", "rowid", "first_event_at"),
            ("conversation_totals", "rowid", "updated_at"),
            ("usage_sessions", "rowid", "updated_at"),
            ("quota_daily", "rowid", "updated_at"),
        )
        converted = 0
        for table, key, column in targets:
            try:
                exists = cursor.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (table,)
                ).fetchone()
                if not exists:
                    continue
                rows = cursor.execute(
                    f"SELECT {key} AS k, {column} AS v FROM {table} "
                    f"WHERE {column} IS NOT NULL AND {column} <> ''"
                ).fetchall()
            except sqlite3.Error:
                continue
            updates = []
            for row in rows:
                new_value = local_naive_to_utc_iso(row["v"])
                if new_value and new_value != str(row["v"]):
                    updates.append((new_value, row["k"]))
            if updates:
                try:
                    cursor.executemany(
                        f"UPDATE {table} SET {column} = ? WHERE {key} = ?", updates
                    )
                    converted += len(updates)
                except sqlite3.Error:
                    continue
        return converted

    def _migrate_repo_compute_to_estimated(self, cursor) -> Dict[str, int]:
        """user_version 13: REPO_COMPUTE is a bytes/4 counterfactual, not metered I/O.

        Relabels its historical rows as `estimated` and takes their mass back out
        of the quota ledgers (quota_daily, the conversation split and the
        .qledger.json mirror) so a compute call no longer burns the Community
        quota. Returns the per-local-day totals removed from quota_daily so the
        caller can subtract them from the mirror as well."""
        rows = cursor.execute(
            "SELECT COALESCE(conversation_id, ''), saved_tokens, timestamp "
            "FROM events WHERE event_type = 'REPO_COMPUTE' AND measurement = 'measured';"
        ).fetchall()
        if not rows:
            return {}
        conv_sums: Dict[str, int] = {}
        day_sums: Dict[str, int] = {}
        for row in rows:
            saved = int(row[1] or 0)
            if saved <= 0:
                continue
            conv_id = str(row[0] or "")
            if conv_id:
                conv_sums[conv_id] = conv_sums.get(conv_id, 0) + saved
            try:
                day_row = cursor.execute(
                    "SELECT date(?, 'localtime');", (row[2],)
                ).fetchone()
                day_key = str(day_row[0] or "") if day_row else ""
            except sqlite3.Error:
                day_key = ""
            if day_key:
                day_sums[day_key] = day_sums.get(day_key, 0) + saved
        for conv_id, amount in conv_sums.items():
            cursor.execute(
                "UPDATE conversation_totals SET "
                "measured_saved = MAX(0, measured_saved - ?), "
                "estimated_saved = estimated_saved + ? "
                "WHERE conversation_id = ?;",
                (amount, amount, conv_id),
            )
        for day_key, amount in day_sums.items():
            try:
                cursor.execute(
                    "UPDATE quota_daily SET measured_saved = MAX(0, measured_saved - ?) WHERE day_key = ?;",
                    (amount, day_key),
                )
            except sqlite3.Error:
                pass
        cursor.execute(
            "UPDATE events SET measurement = 'estimated' "
            "WHERE event_type = 'REPO_COMPUTE' AND measurement = 'measured';"
        )
        return day_sums

    def _init_db(self):
        with _METRICS_INIT_LOCK:
            if self.db_path in _INITIALIZED_METRICS_DBS and os.path.exists(self.db_path) and os.path.getsize(self.db_path) > 0:
                return
            with self._get_connection() as conn:
                cursor = conn.cursor()
                try:
                    uv_row = cursor.execute("PRAGMA user_version;").fetchone()
                    user_ver = int(uv_row[0]) if uv_row else 0
                except Exception:
                    user_ver = 0
                if user_ver >= SCHEMA_VERSION:
                    # Ensure WAL mode is active on existing DBs (upgrades prior DBs
                    # without rewriting when already WAL) so concurrent hooks/MCP
                    # readers do not contend with writers.
                    try:
                        jm = cursor.execute("PRAGMA journal_mode;").fetchone()
                        if not jm or str(jm[0]).lower() != "wal":
                            cursor.execute("PRAGMA journal_mode=WAL;")
                    except Exception:
                        pass
                    # Tables of the current version are ensured even on an
                    # up-to-date database. A bump and its table can land in
                    # different runs: the live DB reached user_version 11 with no
                    # `turn_inputs` table, and the version gate then short-
                    # circuited every later init. CREATE IF NOT EXISTS is cheap.
                    self._ensure_turn_inputs_table(cursor)
                    _INITIALIZED_METRICS_DBS.add(self.db_path)
                    return
                if user_ver >= 2:
                    tbl = cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='events';").fetchone()
                    if tbl is not None:
                        if user_ver < 3:
                            cursor.execute(
                                "UPDATE events SET measurement = 'estimated' "
                                "WHERE measurement = 'measured' AND event_type IN "
                                "('GRAPH_TOPOLOGY', 'HISTORY_FOLD', 'PROMPT', 'ROLLUP_LIFETIME', "
                                "'COMMAND_FILTER', 'LOOP_GUARD', 'SCOPED_SEARCH', 'DIR_LIST', "
                                "'GUARD_SECRET', 'GUARD_DESTRUCTIVE', 'GUARD_TLS_VERIFY_BYPASS', "
                                "'GUARD_JUNK_READ', 'GUARD_INFINITE', 'GUARD_RAW_CODE_SEARCH');"
                            )
                        for alter_sql in (
                            "ALTER TABLE lifetime_aggregates ADD COLUMN pruned_synced_orig_tokens INTEGER NOT NULL DEFAULT 0;",
                            "ALTER TABLE lifetime_aggregates ADD COLUMN pruned_synced_saved_tokens INTEGER NOT NULL DEFAULT 0;",
                            "ALTER TABLE lifetime_aggregates ADD COLUMN pruned_synced_usd REAL NOT NULL DEFAULT 0.0;",
                        ):
                            try:
                                cursor.execute(alter_sql)
                            except sqlite3.OperationalError:
                                pass
                        cursor.execute("""
                            CREATE TABLE IF NOT EXISTS usage_sessions (
                                session_id TEXT PRIMARY KEY,
                                updated_at TEXT NOT NULL,
                                agent TEXT NOT NULL DEFAULT '',
                                model TEXT NOT NULL DEFAULT '',
                                source TEXT NOT NULL DEFAULT 'measured',
                                llm_turns INTEGER NOT NULL DEFAULT 0,
                                tool_calls INTEGER NOT NULL DEFAULT 0,
                                input_tokens INTEGER NOT NULL DEFAULT 0,
                                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                                output_tokens INTEGER NOT NULL DEFAULT 0,
                                reasoning_chars INTEGER NOT NULL DEFAULT 0,
                                visible_chars INTEGER NOT NULL DEFAULT 0,
                                offset INTEGER NOT NULL DEFAULT 0
                            )
                        """)
                        # Context/cache accounting arrived in user_version 6: a
                        # session's peak prompt, its host compactions and the
                        # uncached reads are what a long session is billed for.
                        self._ensure_usage_context_columns(cursor)
                        # user_version 10: per-call spend ledger.
                        self._ensure_spend_tables(cursor)
                        # user_version 11: what one request was made of.
                        self._ensure_turn_inputs_table(cursor)
                        # user_version 7: measured/estimated lifetime split.
                        # New columns start at 0, so all pre-v7 rollup mass
                        # reads as legacy unclassified (total minus split).
                        self._ensure_lifetime_split_columns(cursor)
                        # user_version 8: per-conversation attribution for the
                        # turn footer (MCP events keep their mcp:* session key).
                        self._ensure_event_conversation_column(cursor)
                        # user_version 9: stable Session totals, independent of
                        # event pruning. Backfill once; record_event keeps it current.
                        cursor.execute("""
                            CREATE TABLE IF NOT EXISTS conversation_totals (
                                conversation_id TEXT PRIMARY KEY,
                                measured_saved INTEGER NOT NULL DEFAULT 0,
                                estimated_saved INTEGER NOT NULL DEFAULT 0,
                                first_event_at TEXT,
                                updated_at TEXT
                            )
                        """)
                        cursor.execute("""
                            INSERT OR IGNORE INTO conversation_totals (
                                conversation_id, measured_saved, estimated_saved,
                                first_event_at, updated_at
                            )
                            SELECT conversation_id,
                                   COALESCE(SUM(CASE WHEN measurement = 'measured' THEN saved_tokens ELSE 0 END), 0),
                                   COALESCE(SUM(CASE WHEN measurement = 'estimated' THEN saved_tokens ELSE 0 END), 0),
                                   MIN(timestamp), MAX(timestamp)
                            FROM events
                            WHERE conversation_id IS NOT NULL AND measurement <> 'invalid'
                            GROUP BY conversation_id
                        """)
                        if user_ver < 7:
                            cursor.execute(_V7_RELABEL_SQL)
                        if user_ver < 12:
                            self._migrate_timestamps_to_utc(cursor)
                        if user_ver < 13:
                            repo_compute_days = self._migrate_repo_compute_to_estimated(cursor)
                            if repo_compute_days:
                                self._subtract_quota_mirror_days(repo_compute_days)
                        try:
                            cursor.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
                        except sqlite3.Error:
                            pass
                        _INITIALIZED_METRICS_DBS.add(self.db_path)
                        return
                try:
                    cursor.execute("PRAGMA journal_mode=WAL;")
                except sqlite3.Error:
                    pass
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS sessions (
                        session_id TEXT PRIMARY KEY,
                        created_at TEXT NOT NULL,
                        last_updated TEXT NOT NULL,
                        total_original_tokens INTEGER DEFAULT 0,
                        total_optimized_tokens INTEGER DEFAULT 0,
                        total_saved_tokens INTEGER DEFAULT 0,
                        total_usd_saved REAL DEFAULT 0.0
                    )
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL,
                        timestamp TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        original_tokens INTEGER NOT NULL,
                        optimized_tokens INTEGER NOT NULL,
                        saved_tokens INTEGER NOT NULL,
                        reduction_pct REAL NOT NULL,
                        est_usd_saved REAL NOT NULL,
                        details TEXT,
                        measurement TEXT NOT NULL DEFAULT 'measured',
                        conversation_id TEXT
                    )
                """)
                self._ensure_event_conversation_column(cursor)
                # Migration for databases created before the measurement column existed.
                try:
                    cursor.execute(
                        "ALTER TABLE events ADD COLUMN measurement TEXT NOT NULL DEFAULT 'measured';"
                    )
                except sqlite3.OperationalError:
                    pass  # column already present
                # Retroactively label counterfactual event types recorded before the
                # measured/estimated split was introduced (idempotent: new events of
                # these types are already inserted with measurement='estimated').
                cursor.execute(
                    "UPDATE events SET measurement = 'estimated' "
                    "WHERE measurement = 'measured' AND event_type IN "
                    "('GRAPH_TOPOLOGY', 'HISTORY_FOLD', 'PROMPT', 'ROLLUP_LIFETIME', "
                    "'COMMAND_FILTER', 'LOOP_GUARD', 'SCOPED_SEARCH', 'DIR_LIST', "
                    "'GUARD_SECRET', 'GUARD_DESTRUCTIVE', 'GUARD_TLS_VERIFY_BYPASS', "
                    "'GUARD_JUNK_READ', 'GUARD_INFINITE', 'GUARD_RAW_CODE_SEARCH');"
                )
                cursor.execute(_V7_RELABEL_SQL)
                cursor.execute(
                    "UPDATE events SET measurement = 'estimated' "
                    "WHERE measurement = 'measured' AND event_type = 'REPO_COMPUTE';"
                )
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS lifetime_aggregates (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        total_events INTEGER DEFAULT 0,
                        total_original_tokens INTEGER DEFAULT 0,
                        total_optimized_tokens INTEGER DEFAULT 0,
                        total_saved_tokens INTEGER DEFAULT 0,
                        total_usd_saved REAL DEFAULT 0.0,
                        breakdown TEXT DEFAULT '{}',
                        pruned_synced_orig_tokens INTEGER NOT NULL DEFAULT 0,
                        pruned_synced_saved_tokens INTEGER NOT NULL DEFAULT 0,
                        pruned_synced_usd REAL NOT NULL DEFAULT 0.0,
                        measured_original_tokens INTEGER NOT NULL DEFAULT 0,
                        measured_saved_tokens INTEGER NOT NULL DEFAULT 0,
                        measured_usd_saved REAL NOT NULL DEFAULT 0.0,
                        estimated_original_tokens INTEGER NOT NULL DEFAULT 0,
                        estimated_saved_tokens INTEGER NOT NULL DEFAULT 0,
                        estimated_usd_saved REAL NOT NULL DEFAULT 0.0
                    )
                """)
                self._ensure_lifetime_split_columns(cursor)
                for alter_sql in (
                    "ALTER TABLE lifetime_aggregates ADD COLUMN pruned_synced_orig_tokens INTEGER NOT NULL DEFAULT 0;",
                    "ALTER TABLE lifetime_aggregates ADD COLUMN pruned_synced_saved_tokens INTEGER NOT NULL DEFAULT 0;",
                    "ALTER TABLE lifetime_aggregates ADD COLUMN pruned_synced_usd REAL NOT NULL DEFAULT 0.0;",
                ):
                    try:
                        cursor.execute(alter_sql)
                    except sqlite3.OperationalError:
                        pass
                cursor.execute("""
                    INSERT OR IGNORE INTO lifetime_aggregates (
                        id, total_events, total_original_tokens, total_optimized_tokens,
                        total_saved_tokens, total_usd_saved, breakdown
                    ) VALUES (1, 0, 0, 0, 0, 0.0, '{}')
                """)
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_events_timestamp ON events(timestamp)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_events_session_id ON events(session_id)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_events_measurement_type ON events(measurement, event_type)")
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS conversation_totals (
                        conversation_id TEXT PRIMARY KEY,
                        measured_saved INTEGER NOT NULL DEFAULT 0,
                        estimated_saved INTEGER NOT NULL DEFAULT 0,
                        first_event_at TEXT,
                        updated_at TEXT
                    )
                """)
                cursor.execute("""
                    INSERT OR IGNORE INTO conversation_totals (
                        conversation_id, measured_saved, estimated_saved,
                        first_event_at, updated_at
                    )
                    SELECT conversation_id,
                           COALESCE(SUM(CASE WHEN measurement = 'measured' THEN saved_tokens ELSE 0 END), 0),
                           COALESCE(SUM(CASE WHEN measurement = 'estimated' THEN saved_tokens ELSE 0 END), 0),
                           MIN(timestamp), MAX(timestamp)
                    FROM events
                    WHERE conversation_id IS NOT NULL AND measurement <> 'invalid'
                    GROUP BY conversation_id
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS usage_sessions (
                        session_id TEXT PRIMARY KEY,
                        updated_at TEXT NOT NULL,
                        agent TEXT NOT NULL DEFAULT '',
                        model TEXT NOT NULL DEFAULT '',
                        source TEXT NOT NULL DEFAULT 'measured',
                        llm_turns INTEGER NOT NULL DEFAULT 0,
                        tool_calls INTEGER NOT NULL DEFAULT 0,
                        input_tokens INTEGER NOT NULL DEFAULT 0,
                        cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                        cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                        output_tokens INTEGER NOT NULL DEFAULT 0,
                        reasoning_chars INTEGER NOT NULL DEFAULT 0,
                        visible_chars INTEGER NOT NULL DEFAULT 0,
                        peak_context_tokens INTEGER NOT NULL DEFAULT 0,
                        last_context_tokens INTEGER NOT NULL DEFAULT 0,
                        compactions INTEGER NOT NULL DEFAULT 0,
                        miss_tokens INTEGER NOT NULL DEFAULT 0,
                        miss_events INTEGER NOT NULL DEFAULT 0,
                        offset INTEGER NOT NULL DEFAULT 0
                    )
                """)
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_usage_updated ON usage_sessions(updated_at)")
                self._ensure_usage_context_columns(cursor)
                # Per-model-call spend ledger (user_version 10).
                self._ensure_spend_tables(cursor)
                # Per-request composition (user_version 11).
                self._ensure_turn_inputs_table(cursor)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS quota_daily (
                        day_key TEXT PRIMARY KEY,
                        measured_saved INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL
                    )
                """)
                # Legacy rows stored local wall-clock time: normalise them before
                # any UTC cutoff below reads them.
                if user_ver < 12:
                    self._migrate_timestamps_to_utc(cursor)
                # One-time backfill for existing DBs so pre-upgrade 30d measured usage is captured
                row_qd = cursor.execute("SELECT COUNT(*) FROM quota_daily").fetchone()
                if row_qd and int(row_qd[0]) == 0:
                    cutoff_30 = utc_cutoff_iso(days=30)
                    cursor.execute("""
                        INSERT OR IGNORE INTO quota_daily (day_key, measured_saved, updated_at)
                        SELECT date(timestamp, 'localtime'), COALESCE(SUM(saved_tokens), 0), MAX(timestamp)
                        FROM events
                        WHERE timestamp >= ? AND measurement = 'measured' AND saved_tokens > 0
                        GROUP BY date(timestamp, 'localtime')
                    """, (cutoff_30,))
                try:
                    cursor.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
                except sqlite3.Error:
                    pass
            _INITIALIZED_METRICS_DBS.add(self.db_path)

    def _quota_mirror_path(self) -> str:
        """Returns persistent sidecar ledger path (kept outside data/metrics.db for default installs)."""
        if os.environ.get("TOKENSAFE_DB_PATH") or os.environ.get("TOKENSAFE_DATA_DIR"):
            return os.path.join(os.path.dirname(self.db_path), ".qledger.json")
        default_data = os.path.abspath(resolve_data_dir())
        if os.path.abspath(os.path.dirname(self.db_path)) == default_data:
            return os.path.join(os.path.dirname(default_data), ".qledger.json")
        return os.path.join(os.path.dirname(self.db_path), ".qledger.json")

    @staticmethod
    def _qledger_write_atomic(mirror_path: str, data: Dict[str, Any]) -> None:
        parent = os.path.dirname(mirror_path) or "."
        os.makedirs(parent, exist_ok=True)
        tmp_p = f"{mirror_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp_p, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp_p, mirror_path)

    @staticmethod
    def _qledger_locked(mirror_path: str, mutate_fn):
        parent = os.path.dirname(mirror_path) or "."
        os.makedirs(parent, exist_ok=True)
        lock_path = mirror_path + ".lock"
        fh = open(lock_path, "a+")
        kind = ""
        try:
            # Bounded: the lock file is shared with hook processes, and a hung
            # hook must not stall every tool call. Past 2 s the merge runs
            # unlocked (as it already did where no lock primitive exists).
            from tokensafe.bounded_flock import lock_file
            kind = lock_file(fh, 2.0)
            return mutate_fn()
        finally:
            from tokensafe.bounded_flock import unlock_file
            unlock_file(fh, kind)
            fh.close()

    def _sync_quota_mirror(self, day_key: str, delta_measured: int = 0) -> int:
        """Merges quota_daily with a sidecar ledger under file lock so concurrent hooks cannot drop deltas."""
        mirror_path = self._quota_mirror_path()
        cutoff_day = local_day_key(30)  # local calendar day, like day_key

        def _do():
            data: Dict[str, Any] = {"days": {}, "server_floor": 0, "server_floor_ts": 0}
            try:
                if os.path.exists(mirror_path):
                    with open(mirror_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        data.update(loaded)
            except Exception:
                pass
            days = {
                str(k): int(v)
                for k, v in (data.get("days") or {}).items()
                if str(k) >= cutoff_day and int(v or 0) > 0
            }
            if delta_measured > 0 and day_key >= cutoff_day:
                days[day_key] = days.get(day_key, 0) + int(delta_measured)
            data["days"] = days
            if delta_measured > 0:
                try:
                    self._qledger_write_atomic(mirror_path, data)
                except Exception:
                    pass
            local_sum = sum(days.values())
            srv_floor = 0
            try:
                if time.time() - float(data.get("server_floor_ts", 0)) <= 30 * 86400:
                    srv_floor = int(data.get("server_floor", 0) or 0)
            except Exception:
                srv_floor = 0
            return max(local_sum, srv_floor)

        try:
            return self._qledger_locked(mirror_path, _do)
        except Exception:
            return _do()

    def record_server_quota_floor(self, server_monthly_measured: int) -> None:
        """Persists a server-verified 30-day measured quota floor under file lock."""
        if int(server_monthly_measured or 0) <= 0:
            return
        mirror_path = self._quota_mirror_path()

        def _do():
            data: Dict[str, Any] = {"days": {}, "server_floor": 0, "server_floor_ts": 0}
            try:
                if os.path.exists(mirror_path):
                    with open(mirror_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        data.update(loaded)
            except Exception:
                pass
            data["server_floor"] = max(int(data.get("server_floor", 0) or 0), int(server_monthly_measured))
            data["server_floor_ts"] = int(time.time())
            try:
                self._qledger_write_atomic(mirror_path, data)
            except Exception:
                pass

        try:
            self._qledger_locked(mirror_path, _do)
        except Exception:
            _do()

    def get_server_quota_floor(self) -> int:
        """Returns the active server-verified measured quota floor from mirror ledger (within 30-day window)."""
        mirror_path = self._quota_mirror_path()
        try:
            if os.path.exists(mirror_path):
                with open(mirror_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    if time.time() - float(data.get("server_floor_ts", 0)) <= 30 * 86400:
                        return int(data.get("server_floor", 0) or 0)
        except Exception:
            pass
        return 0

    def _subtract_quota_mirror_days(self, day_sums: Dict[str, int]) -> None:
        """Best-effort: drop relabelled REPO_COMPUTE mass from the .qledger.json mirror."""
        if not day_sums:
            return
        mirror_path = self._quota_mirror_path()

        def _do():
            if not os.path.exists(mirror_path):
                return
            try:
                with open(mirror_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                return
            if not isinstance(data, dict):
                return
            days = dict(data.get("days") or {})
            changed = False
            for day_key, amount in day_sums.items():
                current = int(days.get(day_key, 0) or 0)
                if current <= 0:
                    continue
                new_value = max(0, current - int(amount))
                if new_value != current:
                    days[day_key] = new_value
                    changed = True
            if changed:
                data["days"] = days
                try:
                    self._qledger_write_atomic(mirror_path, data)
                except Exception:
                    pass

        try:
            self._qledger_locked(mirror_path, _do)
        except Exception:
            try:
                _do()
            except Exception:
                pass

    def record_event(
        self,
        session_id: str,
        event_type: str,
        original_tokens: int,
        optimized_tokens: int,
        details: Optional[Dict[str, Any]] = None,
        measurement: Optional[str] = None,
        conversation_id: str = ""
    ) -> Dict[str, Any]:
        """Records an optimization event and updates session totals.

        `measurement` labels the honesty of `saved_tokens`:
          'measured'  - literally metered I/O reduction (tool output was smaller)
          'estimated' - counterfactual baseline (see ESTIMATED_EVENT_TYPES / METRICS.md)
        When omitted, the label is derived from the event type.
        """
        original_tokens = max(0, int(original_tokens or 0))
        optimized_tokens = max(0, int(optimized_tokens or 0))
        measurement_label = resolve_measurement(event_type, measurement)
        saved_tokens = max(0, original_tokens - optimized_tokens)
        reduction_pct = (saved_tokens / original_tokens * 100.0) if original_tokens > 0 else 0.0
        est_usd = round(saved_tokens * USD_PER_TOKEN, 6)
        now_iso = utc_now_iso()
        day_key = local_day_key()
        details_json = json.dumps(details or {}, ensure_ascii=False)
        # Hook events pass their conversation id (or it is their session id);
        # MCP events pass the host marker id, while global pseudo-sessions
        # (`mcp*`, `proxy_session`, `hook_*`) stay out of conversation_totals.
        sid_str = str(session_id or "")
        if not conversation_id and sid_str and not sid_str.startswith(("mcp", "hook_")) and sid_str != "proxy_session":
            conversation_id = sid_str

        with self._get_connection() as conn:
            cursor = conn.cursor()
            # 1. Insert event
            cursor.execute("""
                INSERT INTO events (
                    session_id, timestamp, event_type, original_tokens,
                    optimized_tokens, saved_tokens, reduction_pct, est_usd_saved, details,
                    measurement, conversation_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (session_id, now_iso, event_type, original_tokens,
                  optimized_tokens, saved_tokens, round(reduction_pct, 2), est_usd, details_json,
                  measurement_label, conversation_id or None))

            # 2. Upsert session
            cursor.execute("""
                INSERT INTO sessions (
                    session_id, created_at, last_updated, total_original_tokens,
                    total_optimized_tokens, total_saved_tokens, total_usd_saved
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    last_updated = excluded.last_updated,
                    total_original_tokens = total_original_tokens + excluded.total_original_tokens,
                    total_optimized_tokens = total_optimized_tokens + excluded.total_optimized_tokens,
                    total_saved_tokens = total_saved_tokens + excluded.total_saved_tokens,
                    total_usd_saved = total_usd_saved + excluded.total_usd_saved
            """, (session_id, now_iso, now_iso, original_tokens,
                  optimized_tokens, saved_tokens, est_usd))

            # 3. Per-conversation totals: stable Session without a SUM over a
            # pruned event table. Meta/invalid events contribute zero.
            if conversation_id and measurement_label in ("measured", "estimated"):
                cursor.execute("""
                    INSERT INTO conversation_totals (
                        conversation_id, measured_saved, estimated_saved,
                        first_event_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        measured_saved = conversation_totals.measured_saved + excluded.measured_saved,
                        estimated_saved = conversation_totals.estimated_saved + excluded.estimated_saved,
                        updated_at = excluded.updated_at
                """, (
                    conversation_id,
                    saved_tokens if measurement_label == "measured" else 0,
                    saved_tokens if measurement_label == "estimated" else 0,
                    now_iso, now_iso,
                ))

            # 4. Monotonic 30-day measured quota ledger (never eroded by >5k event pruning)
            if measurement_label == "measured" and saved_tokens > 0:
                cursor.execute("""
                    INSERT INTO quota_daily (day_key, measured_saved, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(day_key) DO UPDATE SET
                        measured_saved = quota_daily.measured_saved + excluded.measured_saved,
                        updated_at = excluded.updated_at
                """, (day_key, saved_tokens, now_iso))

        if measurement_label == "measured" and saved_tokens > 0:
            self._sync_quota_mirror(day_key, saved_tokens)
            # Measured savings are what the quota counts: drop the short-lived
            # aggregate so no quota check can read a figure from before this
            # write (estimated events leave it alone — that is the hook path).
            try:
                from tokensafe.license_manager import LicenseManager
                LicenseManager.note_quota_activity(saved_tokens)
            except Exception:
                pass

        # Retention / autoprune moved off the hot write path into Stop hooks
        # (MetricsTracker.run_maintenance) so record_event never blocks on bulk DELETEs.

        return {
            "saved_tokens": saved_tokens,
            "reduction_pct": round(reduction_pct, 1),
            "est_usd_saved": est_usd,
            "measurement": measurement_label
        }

    @staticmethod
    def _infer_agent(session_id: str, details: Dict[str, Any]) -> str:
        """Best-effort attribution of an event to the agent that produced it.
        Explicit details.agent (new adapters) wins; session_id prefixes cover
        the historic naming conventions."""
        explicit = details.get("agent")
        if explicit:
            return str(explicit)
        sid = session_id or ""
        if sid == "mcp_session":
            return "mcp"
        if sid == "proxy_session":
            return "proxy"
        if sid.startswith("hook_"):
            return sid[len("hook_"):] or "hook"
        if sid.startswith("mcp:"):
            return sid[4:] or "mcp"
        return "antigravity"

    def get_by_agent(self) -> Dict[str, Dict[str, Any]]:
        """Per-agent savings breakdown for the honest Cumulative Total:
        aggregates events by the agent that produced them, with the
        measured/estimated split (see METRICS.md)."""
        by_agent: Dict[str, Dict[str, Any]] = {}
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT session_id, saved_tokens, est_usd_saved, measurement, details
                    FROM events
                """)
                for row in cursor.fetchall():
                    try:
                        details = json.loads(row["details"] or "{}")
                        if not isinstance(details, dict):
                            details = {}
                    except Exception:
                        details = {}
                    agent = self._infer_agent(row["session_id"], details)
                    bucket = by_agent.setdefault(agent, {
                        "events": 0, "saved_tokens": 0, "saved_tokens_measured": 0,
                        "saved_tokens_estimated": 0, "est_usd_saved": 0.0,
                    })
                    saved = int(row["saved_tokens"] or 0)
                    measurement = row["measurement"] or "measured"
                    bucket["events"] += 1
                    bucket["saved_tokens"] += saved
                    bucket["saved_tokens_measured"] += saved if measurement == "measured" else 0
                    bucket["saved_tokens_estimated"] += saved if measurement == "estimated" else 0
                    bucket["est_usd_saved"] = round(bucket["est_usd_saved"] + float(row["est_usd_saved"] or 0.0), 4)
        except Exception:
            pass
        # Largest contributor first
        return dict(sorted(by_agent.items(), key=lambda kv: kv[1]["saved_tokens"], reverse=True))

    def get_weekly_saved(self, days: int = 7) -> Dict[str, Any]:
        """Rolling-window savings totals for the quick `tokensafe status` view.
        Reads raw events only (lifetime rollups have no timestamp and are
        deliberately excluded — this is the recent-activity signal).

        ``events`` / ``saved_tokens`` / ``usd_saved`` are MEASURED only; the
        counterfactual share is reported apart under the ``*_estimated`` keys."""
        days = max(1, int(days))
        cutoff = utc_cutoff_iso(days=days)
        empty = {
            "events": 0, "saved_tokens": 0, "usd_saved": 0.0,
            "events_estimated": 0, "saved_tokens_estimated": 0, "usd_saved_estimated": 0.0,
        }
        try:
            with self._get_connection() as conn:
                row = conn.cursor().execute(
                    """
                    SELECT COALESCE(SUM(CASE WHEN measurement = 'measured' THEN 1 ELSE 0 END), 0) AS events,
                           COALESCE(SUM(CASE WHEN measurement = 'measured' THEN saved_tokens ELSE 0 END), 0) AS saved_tokens,
                           COALESCE(SUM(CASE WHEN measurement = 'measured' THEN est_usd_saved ELSE 0.0 END), 0.0) AS usd_saved,
                           COALESCE(SUM(CASE WHEN measurement = 'measured' THEN 0 ELSE 1 END), 0) AS events_est,
                           COALESCE(SUM(CASE WHEN measurement = 'measured' THEN 0 ELSE saved_tokens END), 0) AS saved_est,
                           COALESCE(SUM(CASE WHEN measurement = 'measured' THEN 0.0 ELSE est_usd_saved END), 0.0) AS usd_est
                    FROM events
                    WHERE timestamp >= ? AND saved_tokens > 0
                    """, (cutoff,)
                ).fetchone()
                return {
                    "events": int(row["events"] or 0),
                    "saved_tokens": int(row["saved_tokens"] or 0),
                    "usd_saved": round(float(row["usd_saved"] or 0.0), 4),
                    "events_estimated": int(row["events_est"] or 0),
                    "saved_tokens_estimated": int(row["saved_est"] or 0),
                    "usd_saved_estimated": round(float(row["usd_est"] or 0.0), 4),
                }
        except Exception:
            return dict(empty)

    def get_daily_saved(self, days: int = 14) -> List[Dict[str, Any]]:
        """Per-day measured savings for the panel sparkline.

        `quota_daily` is monotonic and survives event pruning, so it is the
        primary series; today's live events can run ahead of the daily upsert,
        so today is reconciled against `events` as well. Missing days are
        returned as zeros rather than omitted (the chart needs a dense axis).
        """
        days = max(1, min(90, int(days or 14)))
        today = local_today()
        start = today - timedelta(days=days - 1)
        buckets: Dict[str, int] = {
            (start + timedelta(days=offset)).isoformat(): 0 for offset in range(days)
        }
        try:
            with self._get_connection() as conn:
                rows = conn.cursor().execute(
                    "SELECT day_key, measured_saved FROM quota_daily WHERE day_key >= ? ORDER BY day_key",
                    (start.isoformat(),),
                ).fetchall()
                for row in rows:
                    key = str(row["day_key"] or "")
                    if key in buckets:
                        buckets[key] = int(row["measured_saved"] or 0)
                live = conn.cursor().execute(
                    """
                    SELECT COALESCE(SUM(saved_tokens), 0) AS saved
                    FROM events
                    WHERE timestamp >= ? AND measurement = 'measured' AND saved_tokens > 0
                    """,
                    (local_midnight_utc_iso(today),),
                ).fetchone()
                if live:
                    day_key = today.isoformat()
                    buckets[day_key] = max(buckets.get(day_key, 0), int(live["saved"] or 0))
        except Exception:
            pass
        return [{"date": key, "saved": value} for key, value in buckets.items()]

    def get_today_saved(self) -> Dict[str, int]:
        """Today's measured positive-savings events and tokens (panel card)."""
        start = local_midnight_utc_iso()
        try:
            with self._get_connection() as conn:
                row = conn.cursor().execute(
                    """
                    SELECT COUNT(*) AS events, COALESCE(SUM(saved_tokens), 0) AS saved
                    FROM events
                    WHERE timestamp >= ? AND saved_tokens > 0 AND measurement = 'measured'
                    """,
                    (start,),
                ).fetchone()
                return {
                    "steps": int(row["events"] or 0) if row else 0,
                    "saved": int(row["saved"] or 0) if row else 0,
                }
        except Exception:
            return {"steps": 0, "saved": 0}

    def get_cache_obs(self, limit: int = 300) -> Dict[str, Any]:
        """Aggregates CACHE_OBS proxy events into clean-vs-mutated cache-hit
        ratios — the evidence for the cache-stability claim: history-mutation
        stages (ledger/thinking/prompt/governor) should NOT erode KV-cache
        hits versus clean requests.

        Hit definition per provider shape:
        - anthropic: cache_read / (input + cache_read + cache_write)
        - openai:    cached_tokens / prompt_tokens (prompt already includes cache)
        Zero-denominator samples are skipped."""
        samples: List[Dict[str, Any]] = []
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT details FROM events WHERE event_type = 'CACHE_OBS' ORDER BY id DESC LIMIT ?",
                (int(limit),),
            )
            for row in cursor.fetchall():
                try:
                    d = json.loads(row["details"] or "{}")
                    if isinstance(d, dict):
                        samples.append(d)
                except Exception:
                    continue

        def _hit(d: Dict[str, Any]) -> Optional[float]:
            cache_read = float(d.get("cache_read") or 0)
            if str(d.get("provider") or "") == "anthropic":
                denom = float(d.get("input") or 0) + cache_read + float(d.get("cache_write") or 0)
            else:
                denom = float(d.get("input") or 0)
            return (cache_read / denom) if denom > 0 else None

        buckets: Dict[str, List[float]] = {"mutated": [], "clean": []}
        for d in samples:
            hit = _hit(d)
            if hit is None:
                continue
            buckets["mutated" if d.get("mutations") else "clean"].append(hit)

        def _agg(hits: List[float]) -> Dict[str, Any]:
            return {
                "n": len(hits),
                "hit_pct": round(sum(hits) / len(hits) * 100.0, 1) if hits else None,
            }

        return {
            "mutated": _agg(buckets["mutated"]),
            "clean": _agg(buckets["clean"]),
            "total": len(samples),
        }

    def get_lifetime_measured_tokens(self) -> int:
        """Lifetime measured savings: the rollup row plus the live measured events.

        The turn footer quotes this one number, so it must agree with the
        dashboard: `get_summary()` adds `active_saved_measured` to the same
        rollup column. What it must not do on the turn path is the rest of
        `get_summary()` — read every event row and re-parse every OUTPUT_GUARD
        payload — which is why `session_context(action='turn')` could exceed the
        8 s transport budget on a large database. Two aggregates, no parsing.

        The rollup only accrues pruned events, so a fresh install (nothing
        pruned yet) reads 0 from it: the live sum is what makes the footer
        correct before the first prune.
        """
        with self._get_connection() as conn:
            rollup = 0
            try:
                row = conn.execute(
                    "SELECT measured_saved_tokens FROM lifetime_aggregates WHERE id = 1"
                ).fetchone()
                if row:
                    rollup = int(row["measured_saved_tokens"] or 0)
            except (sqlite3.Error, TypeError, ValueError, IndexError):
                rollup = 0
            live = 0
            try:
                row = conn.execute(
                    "SELECT COALESCE(SUM(saved_tokens), 0) AS live FROM events"
                    " WHERE measurement = 'measured'"
                ).fetchone()
                if row:
                    live = int(row["live"] or 0)
            except (sqlite3.Error, TypeError, ValueError, IndexError):
                live = 0
        return rollup + live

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

    def clear_usage_turns(self, session_id: str) -> None:
        """Drops per-turn rows for a session whose transcript was rewritten."""
        try:
            with self._get_connection() as conn:
                conn.execute("DELETE FROM usage_turns WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM turn_inputs WHERE session_id = ?", (session_id,))
        except Exception:
            pass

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

        def add(model: str, fresh: int, cached: int, write: int, output: int) -> None:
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
            cost = pricing.usd(model, fresh, cached, output, write)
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
            add(clean_model(row.get("model")), fresh, cached, write, output)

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
                except Exception:
                    continue
                event_root = str(details.get("root") or "")
                if not event_root:
                    continue
                if excluded and os.path.realpath(event_root) == excluded:
                    continue
                return event_root
        except Exception:
            pass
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
                                (conv, conv, int(served_rows[0]["id"])),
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
                        " AND event_type NOT IN ('BUDGET_NUDGE','BUDGET_WARNING','FOOTER_MISSING',"
                        "  'FOOTER_PRINTED','FOOTER_REMINDER','FOOTER_SERVED','NOTIFICATION_TURN','PRIOR_CONTEXT_INJECTED',"
                        "  'APPLY_EDITS_NO_PATH','PROTOCOL_REMINDER','SUBAGENT_BUDGET_WARN','SUBAGENT_BUDGET_STOP','TURN_END','TURN_START','TURN_SUPERSEDED',"
                    "  'TURN_STEP','TURN_STEP_REMINDER')"
                        " AND NOT (event_type IN ('MCP_TOOL_USED','TOOL_CALL')"
                        "          AND details LIKE '%\"tool\": \"session_context\"%')"
                        " AND (conversation_id = ? OR (conversation_id IS NULL AND session_id = ?))",
                        (window_id, conv, conv),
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
                            "SELECT measured_saved, estimated_saved FROM conversation_totals "
                            "WHERE conversation_id = ?",
                            (conv,),
                        ).fetchone()
                    except sqlite3.Error:
                        crow = None
                    if crow is not None:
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
                            " AND (conversation_id = ? OR (conversation_id IS NULL AND session_id = ?))",
                            (first_id, conv, conv),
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
        except Exception:
            pass
        mcp_shared = binding == "unknown"
        try:
            from tokensafe.host_session import live_conversations
            mcp_shared = mcp_shared or live_conversations(wanted_root) > 1
        except Exception:
            pass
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

    def get_footer_compliance(self, days: int = 0) -> Dict[str, Any]:
        """Footer audit counters: lifetime by default, or the last `days`.

        `printed` is the only real numerator: it comes from the final answer's
        text. A turn that called the footer tool while the audit could not read
        the final text is reported as `served_without_proof`, not as a success.
        """
        window = ""
        params: Tuple[Any, ...] = ()
        if days and int(days) > 0:
            window = " WHERE timestamp >= ?"
            params = (utc_cutoff_iso(days=int(days)),)
        try:
            with self._get_connection() as conn:
                row = conn.cursor().execute(
                    "SELECT "
                    " COALESCE(SUM(CASE WHEN event_type = 'FOOTER_PRINTED' THEN 1 ELSE 0 END), 0) AS printed,"
                    " COALESCE(SUM(CASE WHEN event_type = 'FOOTER_MISSING' THEN 1 ELSE 0 END), 0) AS missing,"
                    " COALESCE(SUM(CASE WHEN event_type = 'FOOTER_REMINDER' THEN 1 ELSE 0 END), 0) AS reminded,"
                    " COALESCE(SUM(CASE WHEN event_type = 'FOOTER_SERVED' THEN 1 ELSE 0 END), 0) AS served"
                    " FROM events" + window,
                    params,
                ).fetchone()
            printed = int(row["printed"] or 0)
            missing = int(row["missing"] or 0)
            served = int(row["served"] or 0)
            audited = printed + missing
            return {
                "printed": printed,
                "missing": missing,
                "reminded": int(row["reminded"] or 0),
                "turns": audited,
                "printed_share": round(printed / audited, 3) if audited else 0.0,
                "served_without_proof": max(0, served - printed),
            }
        except Exception:
            return {"printed": 0, "missing": 0, "reminded": 0, "turns": 0,
                    "printed_share": 0.0, "served_without_proof": 0}

    def get_followthrough_stats(self, days: int = 30) -> Dict[str, Any]:
        """Did the model act on a reminder or a guard hit?

        For every reminder/guard event the next event of the same session among
        MCP_TOOL_USED / MCP_BYPASS / GUARD_* decides the outcome: a TokenSafe MCP
        call = followed, another bypass or guard hit = ignored, nothing after it
        = unknown. Behavioural telemetry only — never counted as savings."""
        cutoff = utc_cutoff_iso(days=int(days)) if days and int(days) > 0 else ""
        empty = {"reminders": 0, "followed": 0, "ignored": 0, "unknown": 0,
                 "by_type": {}, "follow_through_share": 0.0}
        try:
            with self._get_connection() as conn:
                cur = conn.cursor()
                where = " AND timestamp >= ?" if cutoff else ""
                params: Tuple[Any, ...] = (cutoff,) if cutoff else ()
                rows = cur.execute(
                    "SELECT id, session_id, event_type FROM events"
                    " WHERE (event_type IN ('PROTOCOL_REMINDER','FOOTER_REMINDER',"
                    "'TURN_STEP_REMINDER','BUDGET_WARNING') OR event_type LIKE 'GUARD_%')"
                    + where + " ORDER BY id ASC", params).fetchall()
                stats: Dict[str, Any] = dict(empty)
                stats["by_type"] = {}
                for rid, sid, etype in rows:
                    stats["reminders"] += 1
                    nxt = cur.execute(
                        "SELECT event_type FROM events WHERE session_id = ? AND id > ?"
                        " AND (event_type IN ('MCP_TOOL_USED','MCP_BYPASS') OR event_type LIKE 'GUARD_%')"
                        " ORDER BY id ASC LIMIT 1", (sid, rid)).fetchone()
                    if not nxt:
                        outcome = "unknown"
                    elif nxt[0] == "MCP_TOOL_USED":
                        outcome = "followed"
                    else:
                        outcome = "ignored"
                    stats[outcome] += 1
                    slot = stats["by_type"].setdefault(etype, {"followed": 0, "ignored": 0, "unknown": 0})
                    slot[outcome] += 1
        except Exception:
            return empty
        decided = stats["followed"] + stats["ignored"]
        stats["follow_through_share"] = round(stats["followed"] / decided, 3) if decided else 0.0
        return stats

    def get_footer_audit(self, conversation_id: str) -> Dict[str, Any]:
        """Turn-scoped footer audit for the Stop hook.

        Counts TokenSafe tool uses after the conversation's latest TURN_START and
        checks for a FOOTER_SERVED marker written by session_context(action='turn').
        FOOTER_SERVED is a zero-value estimated event excluded from the turn
        aggregation, so it cannot change the footer's numbers."""
        conv = str(conversation_id or "")
        if not conv:
            return {}
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                anchor = cursor.execute(
                    "SELECT id FROM events WHERE event_type = 'TURN_START' "
                    "AND (conversation_id = ? OR (conversation_id IS NULL AND session_id = ?)) "
                    "ORDER BY id DESC LIMIT 1",
                    (conv, conv),
                ).fetchone()
                if anchor is None:
                    return {"conversation_id": conv, "turn_id": None}
                row = cursor.execute(
                    "SELECT "
                    " COALESCE(SUM(CASE WHEN event_type = 'MCP_TOOL_USED' AND measurement <> 'invalid' "
                    "  AND COALESCE(json_extract(details, '$.tool'), '') <> 'session_context' THEN 1 ELSE 0 END), 0) AS mcp_calls,"
                    " COALESCE(SUM(CASE WHEN event_type = 'TOOL_CALL' AND measurement <> 'invalid' "
                    "  AND COALESCE(json_extract(details, '$.tool'), '') <> 'session_context' THEN 1 ELSE 0 END), 0) AS tool_calls,"
                    " COALESCE(SUM(CASE WHEN event_type = 'FOOTER_SERVED' THEN 1 ELSE 0 END), 0) AS footer_calls"
                    " FROM events WHERE id > ? "
                    "AND (conversation_id = ? OR (conversation_id IS NULL AND session_id = ?))",
                    (int(anchor["id"]), conv, conv),
                ).fetchone()
                mcp_calls = int(row["mcp_calls"] or 0)
                tool_calls = int(row["tool_calls"] or 0)
                return {
                    "conversation_id": conv,
                    "turn_id": int(anchor["id"]),
                    "token_tools": max(mcp_calls, tool_calls),
                    "mcp_tool_uses": mcp_calls,
                    "tool_calls": tool_calls,
                    "footer_served": int(row["footer_calls"] or 0),
                }
        except Exception:
            return {}

    def recalculate_sessions(self):
        """Recalculates sessions table aggregates directly from events table."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM sessions")
            cursor.execute("""
                INSERT INTO sessions (
                    session_id, created_at, last_updated,
                    total_original_tokens, total_optimized_tokens,
                    total_saved_tokens, total_usd_saved
                )
                SELECT 
                    session_id,
                    MIN(timestamp) as created_at,
                    MAX(timestamp) as last_updated,
                    COALESCE(SUM(original_tokens), 0) as total_original_tokens,
                    COALESCE(SUM(optimized_tokens), 0) as total_optimized_tokens,
                    COALESCE(SUM(saved_tokens), 0) as total_saved_tokens,
                    COALESCE(SUM(est_usd_saved), 0.0) as total_usd_saved
                FROM events
                WHERE measurement <> 'invalid'
                GROUP BY session_id
            """)

    def invalidate_events(
        self,
        event_type: str = "TOOL_READ",
        extensions: Optional[List[str]] = None,
        reason: str = "invalid",
        dry_run: bool = True,
        purge: bool = False,
    ) -> Dict[str, Any]:
        """Marks bogus measured events as 'invalid' (audit-only) or deletes them.

        Invalid rows leave every total (summary, turn footer, sessions, prune).
        Active events are not part of lifetime_aggregates, so no lifetime edit
        is needed; already-pruned history cannot be audited and is reported.
        """
        exts = {str(e).lower() for e in (extensions or ())}
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, saved_tokens, details FROM events "
                "WHERE event_type = ? AND measurement <> 'invalid'",
                (event_type,),
            )
            matches = []
            for row in cursor.fetchall():
                try:
                    details = json.loads(row["details"] or "{}")
                except (TypeError, ValueError):
                    details = {}
                target = str(details.get("target_file") or details.get("file") or "")
                ext = os.path.splitext(target)[1].lower()
                if exts and ext not in exts:
                    continue
                matches.append((int(row["id"]), int(row["saved_tokens"] or 0), details))
            total_saved = sum(s for _, s, _ in matches)
            result: Dict[str, Any] = {
                "event_type": event_type,
                "extensions": sorted(exts),
                "reason": reason,
                "matched_events": len(matches),
                "matched_saved_tokens": total_saved,
                "applied": not dry_run,
                "purged": bool(purge and not dry_run),
                "measured_before": int(self.get_summary().get("total_saved_tokens_measured") or 0),
            }
            if dry_run or not matches:
                result["measured_after"] = result["measured_before"]
                return result
            if not purge:
                import shutil
                backup = f"{self.db_path}.bak-{int(time.time())}"
                try:
                    shutil.copy2(self.db_path, backup)
                    result["backup"] = backup
                except OSError:
                    pass
                updates = []
                for event_id, _saved, details in matches:
                    marked = dict(details)
                    marked["invalid_reason"] = reason
                    updates.append((json.dumps(marked, ensure_ascii=False), event_id))
                cursor.executemany(
                    "UPDATE events SET measurement = 'invalid', details = ? WHERE id = ?",
                    updates,
                )
            else:
                cursor.executemany(
                    "DELETE FROM events WHERE id = ?",
                    [(event_id,) for event_id, _saved, _details in matches],
                )
            conn.commit()
        self.recalculate_sessions()
        result["measured_after"] = int(self.get_summary().get("total_saved_tokens_measured") or 0)
        return result

    def prune(
        self,
        days: Optional[int] = None,
        max_events: Optional[int] = None,
        vacuum: bool = True
    ) -> Dict[str, Any]:
        """
        Prunes raw events older than `days` or exceeding `max_events`.
        Preserves cumulative metrics by rolling pruned data into `lifetime_aggregates`.
        """
        db_size_before = os.path.getsize(self.db_path) if os.path.exists(self.db_path) else 0

        where_clauses = []
        params = []

        if days is not None and days > 0:
            cutoff_time = utc_cutoff_iso(days=days)
            where_clauses.append("timestamp < ?")
            params.append(cutoff_time)

        if max_events is not None and max_events > 0:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET ?",
                    (max_events,)
                )
                row = cursor.fetchone()
                if row:
                    cutoff_id = row[0]
                    where_clauses.append("id <= ?")
                    params.append(cutoff_id)

        if not where_clauses:
            return {
                "pruned_events": 0,
                "db_size_before": db_size_before,
                "db_size_after": db_size_before
            }

        combined_where = " OR ".join(where_clauses)

        with self._get_connection() as conn:
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()

            # 1. Calculate aggregates for events to be pruned
            cursor.execute(f"""
                SELECT
                    COUNT(*) as cnt,
                    COALESCE(SUM(original_tokens), 0) as orig,
                    COALESCE(SUM(optimized_tokens), 0) as opt,
                    COALESCE(SUM(saved_tokens), 0) as saved,
                    COALESCE(SUM(est_usd_saved), 0.0) as usd,
                    COALESCE(SUM(CASE WHEN measurement = 'measured' THEN original_tokens ELSE 0 END), 0) as m_orig,
                    COALESCE(SUM(CASE WHEN measurement = 'measured' THEN saved_tokens ELSE 0 END), 0) as m_saved,
                    COALESCE(SUM(CASE WHEN measurement = 'measured' THEN est_usd_saved ELSE 0.0 END), 0.0) as m_usd,
                    COALESCE(SUM(CASE WHEN measurement = 'estimated' THEN original_tokens ELSE 0 END), 0) as e_orig,
                    COALESCE(SUM(CASE WHEN measurement = 'estimated' THEN saved_tokens ELSE 0 END), 0) as e_saved,
                    COALESCE(SUM(CASE WHEN measurement = 'estimated' THEN est_usd_saved ELSE 0.0 END), 0.0) as e_usd
                FROM events
                WHERE ({combined_where}) AND measurement <> 'invalid'
            """, params)
            agg_row = cursor.fetchone()
            prune_count = agg_row["cnt"] if agg_row else 0

            cursor.execute(
                f"SELECT COUNT(*) AS cnt FROM events WHERE {combined_where}", params
            )
            _all_row = cursor.fetchone()
            prune_count_all = int(_all_row["cnt"] or 0) if _all_row else 0

            if prune_count_all > 0:
                # 2. Breakdown of pruned events (with estimated share for the honesty split)
                cursor.execute(f"""
                    SELECT event_type, COUNT(*) as cnt, COALESCE(SUM(saved_tokens), 0) as saved,
                           COALESCE(SUM(CASE WHEN measurement = 'estimated' THEN saved_tokens ELSE 0 END), 0) as est_saved
                    FROM events
                    WHERE ({combined_where}) AND measurement <> 'invalid'
                    GROUP BY event_type
                """, params)
                pruned_breakdown = {
                    r["event_type"]: {"count": r["cnt"], "saved": r["saved"], "estimated_saved": r["est_saved"]}
                    for r in cursor.fetchall()
                }

                # 3. Fetch existing lifetime aggregates
                cursor.execute("SELECT * FROM lifetime_aggregates WHERE id = 1")
                life_row = cursor.fetchone()
                current_breakdown = json.loads(life_row["breakdown"] or "{}") if life_row else {}

                for ev_type, vals in pruned_breakdown.items():
                    if ev_type not in current_breakdown:
                        current_breakdown[ev_type] = {"count": 0, "saved": 0, "estimated_saved": 0}
                    else:
                        current_breakdown[ev_type] = dict(current_breakdown[ev_type])
                        current_breakdown[ev_type].setdefault("estimated_saved", 0)
                    current_breakdown[ev_type]["count"] += vals["count"]
                    current_breakdown[ev_type]["saved"] += vals["saved"]
                    current_breakdown[ev_type]["estimated_saved"] += vals["estimated_saved"]

                # Track how much of the pruned mass was already synced individually to Cloud
                last_synced_id = 0
                sync_state_path = os.path.join(os.path.dirname(self.db_path), "sync_state.json")
                if os.path.exists(sync_state_path):
                    try:
                        with open(sync_state_path, "r", encoding="utf-8") as sf:
                            sdata = json.load(sf)
                        if isinstance(sdata, dict):
                            last_synced_id = int(sdata.get("last_synced_event_id", 0) or 0)
                    except Exception:
                        last_synced_id = 0
                synced_orig, synced_saved, synced_usd = 0, 0, 0.0
                if last_synced_id > 0:
                    cursor.execute(f"""
                        SELECT
                            COALESCE(SUM(original_tokens), 0),
                            COALESCE(SUM(saved_tokens), 0),
                            COALESCE(SUM(est_usd_saved), 0.0)
                        FROM events
                        WHERE ({combined_where}) AND measurement <> 'invalid' AND id <= ?
                    """, [*params, last_synced_id])
                    s_row = cursor.fetchone()
                    if s_row:
                        synced_orig = int(s_row[0] or 0)
                        synced_saved = int(s_row[1] or 0)
                        synced_usd = float(s_row[2] or 0.0)

                # 4. Update lifetime_aggregates
                cursor.execute("""
                    UPDATE lifetime_aggregates SET
                        total_events = total_events + ?,
                        total_original_tokens = total_original_tokens + ?,
                        total_optimized_tokens = total_optimized_tokens + ?,
                        total_saved_tokens = total_saved_tokens + ?,
                        total_usd_saved = total_usd_saved + ?,
                        breakdown = ?,
                        pruned_synced_orig_tokens = COALESCE(pruned_synced_orig_tokens, 0) + ?,
                        pruned_synced_saved_tokens = COALESCE(pruned_synced_saved_tokens, 0) + ?,
                        pruned_synced_usd = COALESCE(pruned_synced_usd, 0.0) + ?,
                        measured_original_tokens = COALESCE(measured_original_tokens, 0) + ?,
                        measured_saved_tokens = COALESCE(measured_saved_tokens, 0) + ?,
                        measured_usd_saved = COALESCE(measured_usd_saved, 0.0) + ?,
                        estimated_original_tokens = COALESCE(estimated_original_tokens, 0) + ?,
                        estimated_saved_tokens = COALESCE(estimated_saved_tokens, 0) + ?,
                        estimated_usd_saved = COALESCE(estimated_usd_saved, 0.0) + ?
                    WHERE id = 1
                """, (
                    agg_row["cnt"], agg_row["orig"], agg_row["opt"],
                    agg_row["saved"], agg_row["usd"],
                    json.dumps(current_breakdown, ensure_ascii=False),
                    synced_orig, synced_saved, synced_usd,
                    agg_row["m_orig"], agg_row["m_saved"], agg_row["m_usd"],
                    agg_row["e_orig"], agg_row["e_saved"], agg_row["e_usd"],
                ))

                # 5. Delete pruned events
                cursor.execute(f"DELETE FROM events WHERE {combined_where}", params)

        cutoff_qd = local_day_key(45)
        cutoff_banner = int(time.time()) - 30 * 86400
        with self._get_connection() as conn:
            conn.execute("DELETE FROM quota_daily WHERE day_key < ?", (cutoff_qd,))
            try:
                conn.execute("DELETE FROM quota_banner_state WHERE updated_at < ?", (cutoff_banner,))
            except sqlite3.OperationalError:
                pass
            # Per-call spend rows follow the same retention as the events they
            # explain, with a hard cap for hosts that carry no timestamps.
            if days is not None and days > 0:
                cutoff_iso = utc_cutoff_iso(days=days)
                try:
                    conn.execute(
                        "DELETE FROM usage_turns WHERE ts <> '' AND ts < ?", (cutoff_iso,)
                    )
                except sqlite3.OperationalError:
                    pass
            try:
                conn.execute(
                    "DELETE FROM usage_turns WHERE id NOT IN "
                    "(SELECT id FROM usage_turns ORDER BY id DESC LIMIT 200000)"
                )
            except sqlite3.OperationalError:
                pass

        if vacuum and prune_count_all > 0:
            self.vacuum()

        db_size_after = os.path.getsize(self.db_path) if os.path.exists(self.db_path) else 0

        return {
            "pruned_events": prune_count_all,
            "db_size_before": db_size_before,
            "db_size_after": db_size_after
        }

    def vacuum(self):
        """Reclaims unused disk space by running VACUUM on SQLite."""
        # VACUUM wants the database to itself: an idle cached handle can hold a
        # read mark (and blocks the rewrite on Windows), so drop ours first.
        self.close()
        try:
            conn = sqlite3.connect(self.db_path, isolation_level=None)
            conn.execute("VACUUM")
            conn.close()
        except Exception:
            pass

    def reset(self):
        """Resets all metrics data."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM events")
            cursor.execute("DELETE FROM sessions")
            cursor.execute("""
                UPDATE lifetime_aggregates SET
                    total_events = 0,
                    total_original_tokens = 0,
                    total_optimized_tokens = 0,
                    total_saved_tokens = 0,
                    total_usd_saved = 0.0,
                    breakdown = '{}',
                    pruned_synced_orig_tokens = 0,
                    pruned_synced_saved_tokens = 0,
                    pruned_synced_usd = 0.0,
                    measured_original_tokens = 0,
                    measured_saved_tokens = 0,
                    measured_usd_saved = 0.0,
                    estimated_original_tokens = 0,
                    estimated_saved_tokens = 0,
                    estimated_usd_saved = 0.0
                WHERE id = 1
            """)
        self.vacuum()
