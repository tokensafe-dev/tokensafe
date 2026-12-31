"""
TokenSafe Telemetry Sync Engine.
Synchronizes local token optimization metrics from SQLite (data/metrics.db)
with TokenSafe Cloud Dashboard API.

Features:
- Zero external runtime dependencies (Python standard library only).
- Offline-safe with fast connection timeout (< 2.5s).
- Non-blocking asynchronous background sync support.
- Idempotent tracking of synced event IDs to prevent duplicate counting.
- Lifetime aggregate preservation for pruned historical events.
"""

import os
import sys
import json
import uuid
import time
import secrets
import hashlib
import sqlite3
from contextlib import closing
import threading
import subprocess
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime
from typing import Dict, Any, List, Optional, Tuple

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

from tokensafe.license_manager import LicenseManager
from tokensafe.metrics import resolve_measurement
from tokensafe.ssl_context import shared_ssl_context

from tokensafe.paths import resolve_data_dir


def _license_key_hash(license_key: str) -> str:
    """Short non-reversible id for a license key kept in sync_state."""
    return hashlib.sha256(str(license_key).strip().encode("utf-8")).hexdigest()[:16]


def mask_secret(value: str) -> str:
    """A secret reduced to what identifies it, never to what authorises it.

    License keys are `ts_live_…` or `TS2.<payload>.<signature>`: the head says
    which key is in use, the tail IS the credential. `telemetry --preview` shows
    the head and the length, so a user can confirm "my key, not someone else's"
    without the terminal (or a screenshot of it) carrying a usable key.
    """
    text = str(value or "")
    if not text:
        return ""
    head = text[:8] if len(text) > 12 else text[:4]
    return f"{head}…({len(text)} chars)"


def _format_event_row(row: Any, install_id: str) -> Dict[str, Any]:
    """One local metrics row, as the event object the server receives.

    Shared by `sync` and `preview` on purpose: a preview that formatted events
    its own way would lie exactly where a user looks to check what leaves the
    machine.
    """
    raw_ts = row["timestamp"]
    ts_int = int(time.time())
    if isinstance(raw_ts, (int, float)):
        ts_int = int(raw_ts)
    elif isinstance(raw_ts, str) and raw_ts.strip():
        try:
            ts_int = int(float(raw_ts.strip()))
        except ValueError:
            try:
                from tokensafe.timeutil import stored_ts_epoch

                epoch = stored_ts_epoch(raw_ts)
                ts_int = int(epoch) if epoch is not None else int(time.time())
            except Exception:
                ts_int = int(time.time())

    # Model attribution: event details win, then host-provided env
    # (AGY_MODEL / MODEL). No hardcoded default — hook-path events
    # genuinely don't know the model unless the host exposes it,
    # and an empty value renders as "—" instead of lying.
    model_name = os.environ.get("AGY_MODEL") or os.environ.get("MODEL") or ""
    # Agent attribution fills the landing feed's model column when
    # the model itself is unknown (details.agent is always present
    # on hook-recorded events).
    agent_name = ""
    if row["details"]:
        try:
            det = json.loads(row["details"]) if isinstance(row["details"], str) else row["details"]
            if isinstance(det, dict):
                if det.get("model"):
                    model_name = str(det["model"])
                agent_name = str(det.get("agent") or "")
        except Exception as _ts_exc:
            _ts_record_swallowed('telemetry_sync', _ts_exc)
    # MCP-server events carry no details.agent: the stdio process
    # never learns the host agent directly, but the MCP initialize
    # handshake already encodes it in the session id (mcp:<client>,
    # e.g. mcp:zcode). Mirror MetricsTracker._infer_agent so those
    # events land on the feed attributed instead of rendering "—".
    if not agent_name:
        sid = str(row["session_id"] or "")
        if sid.startswith("mcp:"):
            agent_name = sid[4:]
        elif sid == "mcp_session":
            agent_name = "mcp"
        elif sid == "proxy_session":
            agent_name = "proxy"

    return {
        "event_type": str(row["event_type"] or "PROMPT"),
        "original_tokens": int(row["original_tokens"] or 0),
        "saved_tokens": int(row["saved_tokens"] or 0),
        "usd_saved": float(row["est_usd_saved"] or 0.0),
        "model": model_name,
        "agent": agent_name,
        "timestamp": ts_int,
        "measurement": resolve_measurement(str(row["event_type"] or "PROMPT"), row["measurement"]),
        "client_event_id": f"ev:{install_id}:{int(row['id'])}",
        "client_version": _CLIENT_VERSION,
        "platform": _PLATFORM_TAG,
    }


DATA_DIR = resolve_data_dir()
METRICS_DB_PATH = os.environ.get("TOKENSAFE_DB_PATH") or os.path.join(DATA_DIR, "metrics.db")
SYNC_STATE_PATH = os.path.join(DATA_DIR, "sync_state.json")
SYNC_LOCK_PATH = os.path.join(DATA_DIR, ".sync.lock")
_DEFAULT_DATA_DIR = DATA_DIR
_DEFAULT_METRICS_DB_PATH = METRICS_DB_PATH
_DEFAULT_SYNC_STATE_PATH = SYNC_STATE_PATH
_DEFAULT_SYNC_LOCK_PATH = SYNC_LOCK_PATH

# Provenance stamped on every event. The API refreshes licenses.client_version /
# platform from the last event carrying them, so the admin seat row stops
# depending on a separate `version --check` run to notice an upgrade.
try:
    from tokensafe.version_checker import CURRENT_VERSION as _CLIENT_VERSION
except Exception:
    _CLIENT_VERSION = ""
try:
    import platform as _platform_mod
    _PLATFORM_TAG = f"{_platform_mod.system().lower()}-{_platform_mod.machine().lower()}"
except Exception:
    _PLATFORM_TAG = ""


def _data_dir() -> str:
    if DATA_DIR != _DEFAULT_DATA_DIR:
        return DATA_DIR
    return resolve_data_dir()


def _metrics_db_path() -> str:
    if METRICS_DB_PATH != _DEFAULT_METRICS_DB_PATH:
        return METRICS_DB_PATH
    explicit = os.environ.get("TOKENSAFE_DB_PATH", "").strip()
    if explicit:
        return explicit
    return os.path.join(_data_dir(), "metrics.db")


def _sync_state_path() -> str:
    if SYNC_STATE_PATH != _DEFAULT_SYNC_STATE_PATH:
        return SYNC_STATE_PATH
    return os.path.join(_data_dir(), "sync_state.json")


_ROLLUP_WATERMARK_KEYS = (
    "last_synced_rollup_tokens",
    "last_synced_rollup_orig",
    "last_synced_rollup_usd",
)


def _sync_meta_read(db_path: str, key: str) -> Optional[str]:
    """Reads a durable sync marker from the metrics DB (survives state-file loss)."""
    try:
        with closing(sqlite3.connect(db_path, timeout=5.0)) as conn:
            conn.execute("PRAGMA busy_timeout=3000")
            row = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
            return str(row[0]) if row and row[0] is not None else None
    except Exception:
        return None


def _sync_meta_write(db_path: str, values: Dict[str, Any]) -> None:
    """Persists durable sync markers next to the events they describe (best effort)."""
    if not values:
        return
    for _attempt in range(2):
        try:
            with closing(sqlite3.connect(db_path, timeout=5.0)) as conn:
                # The sync loop holds a read connection open while paging.
                conn.execute("PRAGMA busy_timeout=3000")
                conn.execute("CREATE TABLE IF NOT EXISTS sync_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                conn.executemany(
                    "INSERT INTO sync_meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    [(k, str(v)) for k, v in values.items()],
                )
                conn.commit()
            return
        except sqlite3.OperationalError:
            time.sleep(0.2)
        except Exception:
            return


def _sync_lock_path() -> str:
    if SYNC_LOCK_PATH != _DEFAULT_SYNC_LOCK_PATH:
        return SYNC_LOCK_PATH
    return os.path.join(_data_dir(), ".sync.lock")


def _get_cloud_url() -> str:
    from tokensafe.cloud_url import cloud_base_url
    return cloud_base_url()


def _telemetry_disabled() -> bool:
    """True when cloud telemetry is off — by env var or by `tokensafe telemetry off`.

    The env var is the CI/offline switch; the config key is what the CLI writes,
    so a user does not have to edit a shell profile (and a process started by a
    desktop app inherits no such profile at all). Either one disables sync."""
    if os.environ.get("TOKENSAFE_TELEMETRY_DISABLED", "").strip().lower() in ("1", "true", "yes"):
        return True
    try:
        from tokensafe.paths import resolve_data_dir
        with open(os.path.join(resolve_data_dir(), "config.json"), "r", encoding="utf-8") as handle:
            cfg = json.load(handle)
        if isinstance(cfg, dict):
            return str(cfg.get("telemetry_disabled") or "").strip().lower() in ("1", "true", "yes", "on")
    except Exception:
        return False
    return False


class TelemetrySync:
    """Manages secure telemetry synchronization between local metrics and cloud dashboard."""

    _sync_lock = threading.Lock()
    _last_bg_sync_time = 0.0

    @classmethod
    def get_state(cls) -> Dict[str, Any]:
        """Loads sync cursor state, overlaying durable watermarks from the metrics DB.

        sync_state.json is easy to lose (fresh data dir, manual cleanup), and losing it
        makes the client replay its whole lifetime rollup, which the server cannot tell
        apart from real usage. The metrics DB survives, so the larger watermark wins.
        """
        state_path = _sync_state_path()
        state: Dict[str, Any] = {
            "last_synced_event_id": 0,
            "last_synced_at": 0,
            "total_synced_events": 0,
            "lifetime_rollup_synced": False,
        }
        if os.path.exists(state_path):
            try:
                with open(state_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    state.update(loaded)
            except Exception as _ts_exc:
                _ts_record_swallowed('telemetry_sync', _ts_exc)

        db_path = _metrics_db_path()
        durable_rollup = False
        for key in _ROLLUP_WATERMARK_KEYS:
            raw = _sync_meta_read(db_path, key)
            if raw is None:
                continue
            try:
                durable = float(raw) if key.endswith("_usd") else int(float(raw))
            except (TypeError, ValueError):
                continue
            if durable > 0:
                durable_rollup = True
            current = state.get(key)
            try:
                current_val: Optional[float] = (
                    float(current) if key.endswith("_usd") else int(float(current))
                ) if current is not None else None
            except (TypeError, ValueError):
                current_val = None
            if current_val is None or durable > current_val:
                state[key] = durable
        if durable_rollup:
            state["lifetime_rollup_synced"] = True
        # Durable event cursor: a lost sync_state.json must not replay every event.
        raw_cursor = _sync_meta_read(db_path, "last_synced_event_id")
        try:
            durable_cursor = int(raw_cursor) if raw_cursor is not None else 0
        except (TypeError, ValueError):
            durable_cursor = 0
        try:
            json_cursor = int(state.get("last_synced_event_id", 0) or 0)
        except (TypeError, ValueError):
            json_cursor = 0
        state["last_synced_event_id"] = max(json_cursor, durable_cursor)
        return state

    @classmethod
    def save_state(cls, state: Dict[str, Any]):
        """Persists sync cursor state atomically."""
        state_path = _sync_state_path()
        os.makedirs(os.path.dirname(state_path) or ".", exist_ok=True)
        try:
            tmp_path = f"{state_path}.tmp.{os.getpid()}.{threading.get_ident()}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2)
            os.replace(tmp_path, state_path)
        except Exception as _ts_exc:
            _ts_record_swallowed('telemetry_sync', _ts_exc)

    @classmethod
    def get_sync_status(cls) -> Dict[str, Any]:
        """Returns statistics on local events, synced events, and pending sync count."""
        state = cls.get_state()
        last_id = state.get("last_synced_event_id", 0)

        total_local = 0
        pending = 0
        db_path = _metrics_db_path()
        if os.path.exists(db_path):
            try:
                with closing(sqlite3.connect(db_path, timeout=5.0)) as conn:
                    c = conn.cursor()
                    row = c.execute("SELECT COUNT(*) FROM events").fetchone()
                    total_local = row[0] if row else 0
                    row_pending = c.execute("SELECT COUNT(*) FROM events WHERE id > ?", (last_id,)).fetchone()
                    pending = row_pending[0] if row_pending else 0
            except Exception as _ts_exc:
                _ts_record_swallowed('telemetry_sync', _ts_exc)

        return {
            "total_local_events": total_local,
            "last_synced_event_id": last_id,
            "pending_events": pending,
            "last_synced_at": state.get("last_synced_at", 0),
            "total_synced_events": state.get("total_synced_events", 0),
            "consecutive_failures": int(state.get("consecutive_failures", 0) or 0),
            "last_attempt_at": state.get("last_attempt_at", 0),
            "last_error": state.get("last_error", ""),
            "license_state": state.get("license_state", "unknown")
        }

    @classmethod
    def _resolve_identity(
        cls,
        license_key: Optional[str],
        email: Optional[str],
        allow_renewal: bool = True,
    ) -> Tuple[str, str, str, str]:
        """Who the next batch would be attributed to, and as what.

        Shared by `sync` and `preview`: attribution is the only part of the
        request a user cannot read off the events themselves, so a preview
        that decided it its own way would misreport the one thing it exists to
        report. `allow_renewal` is off for preview — looking must not spend a
        network round-trip renewing a license.
        """
        active_key = license_key or LicenseManager.get_active_license_key()

        # Silent license renewal: if device has a device_token and license expires in < 7 days (or expired), refresh
        if allow_renewal:
            try:
                dev_tok = LicenseManager.get_device_token()
                if dev_tok:
                    _, active_lic = LicenseManager.get_active_license()
                    exp_ts = int(active_lic.get("expires_at") or 0)
                    if not active_key or (exp_ts and (exp_ts - time.time()) < 7 * 86400):
                        refreshed, _ = LicenseManager.refresh_device_license()
                        if refreshed:
                            active_key = LicenseManager.get_active_license_key()
            except Exception as _ts_exc:
                _ts_record_swallowed('telemetry_sync', _ts_exc)

        target_email = (email or "").strip().lower()
        license_state = "active" if active_key else "anonymous"
        blocked_hash = str(cls.get_state().get("license_blocked_hash") or "")
        if (active_key and not active_key.startswith("ts_live_")
                and blocked_hash and blocked_hash == _license_key_hash(active_key)):
            # The server already rejected this exact key (revoked, deleted or
            # expired). Keep the data flowing anonymously instead of retrying
            # a dead credential forever.
            active_key = "expired"
            license_state = "invalid"
            target_email = ""
        elif active_key and not active_key.startswith("ts_live_"):
            is_valid, payload, _ = LicenseManager.validate_license(active_key)
            if not is_valid:
                # An expired/corrupted key cannot prove an identity, but the
                # usage is real. Sync it into the anonymous expired bucket
                # (never community: that skews published stats and team
                # attribution) so nothing piles up on the device.
                active_key = "expired"
                license_state = "invalid"
                target_email = ""
            elif not target_email:
                target_email = str(payload.get("email", "")).strip().lower()

        # Community is the home of installs that never had a license.
        if not active_key:
            active_key = "community"
            license_state = "community"
            if not target_email:
                target_email = "community@tokensafe.dev"
        return active_key, target_email, license_state, blocked_hash

    @classmethod
    def preview(
        cls,
        cloud_url: Optional[str] = None,
        license_key: Optional[str] = None,
        sample: int = 3,
    ) -> Dict[str, Any]:
        """The next request, composed but never sent.

        Same rows, same field mapping (`_format_event_row`) and same attribution
        rules (`_resolve_identity`) as `sync`, so the preview cannot drift from
        the code that actually uploads. Secrets are masked: a preview that
        printed a usable license key would leak the credential it exists to
        explain.

        `sync` moves its cursor only after the server acknowledges a batch, so
        reading here cannot make the next sync skip events.
        """
        base_url = (cloud_url or _get_cloud_url()).rstrip("/")
        target_url = f"{base_url}/api/telemetry/sync" if base_url else ""
        out: Dict[str, Any] = {
            "enabled": not _telemetry_disabled(),
            "configured": bool(base_url),
            "url": target_url,
            "method": "POST",
        }
        if not base_url:
            out["message"] = "No cloud endpoint is configured: nothing would be sent."
            return out
        if not out["enabled"]:
            out["message"] = "Telemetry is switched off: nothing would be sent."
            return out

        active_key, target_email, license_state, _blocked = cls._resolve_identity(
            license_key, None, allow_renewal=False
        )
        db_path = _metrics_db_path()
        has_db = os.path.exists(db_path)
        last_id = int(cls.get_state().get("last_synced_event_id", 0) or 0)
        rows: List[Any] = []
        db_error = ""
        if has_db:
            try:
                # Read-only URI: a preview must not create, migrate or lock the
                # database it is describing.
                from pathlib import Path as _Path
                _db_uri = _Path(db_path).resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(_db_uri, uri=True, timeout=5.0)) as conn:
                    conn.row_factory = sqlite3.Row
                    cur = conn.cursor()
                    limit = max(1, int(sample))
                    try:
                        rows = cur.execute(
                            "SELECT id, timestamp, event_type, original_tokens, saved_tokens, est_usd_saved, session_id, details, measurement "
                            "FROM events WHERE id > ? ORDER BY id ASC LIMIT ?",
                            (last_id, limit)
                        ).fetchall()
                    except sqlite3.OperationalError:
                        # A database that has not recorded anything yet has no
                        # events table: that is "nothing pending", not an error.
                        try:
                            rows = cur.execute(
                                "SELECT id, timestamp, event_type, original_tokens, saved_tokens, est_usd_saved, session_id, details, "
                                "NULL as measurement FROM events WHERE id > ? ORDER BY id ASC LIMIT ?",
                                (last_id, limit)
                            ).fetchall()
                        except sqlite3.OperationalError:
                            rows = []
            except Exception as exc:
                db_error = str(exc)

        # An install with no id yet gets one minted on the first real sync: say
        # so instead of printing a key that will not be the one sent.
        install_id = (_sync_meta_read(db_path, "install_id") or "") if has_db else ""
        events = [_format_event_row(row, install_id or "<new install id>") for row in rows]
        machine_fp = ""
        try:
            if os.environ.get("TOKENSAFE_TELEMETRY_DISABLED") not in ("1", "true", "yes"):
                machine_fp = LicenseManager.get_machine_fingerprint()
        except Exception:
            machine_fp = ""
        body: Dict[str, Any] = {
            "email": target_email,
            "license_key": mask_secret(active_key),
            "events": events,
        }
        if machine_fp:
            body["machine_fp"] = mask_secret(machine_fp)
            if active_key in ("community", "expired"):
                body["machine_id"] = mask_secret(machine_fp)
                body["monthly_measured_saved"] = "<local measurement>"
        out.update({
            "headers": {
                "Content-Type": "application/json",
                "User-Agent": f"TokenSafe-Sync/{_CLIENT_VERSION}",
                "Authorization": f"Bearer {mask_secret(active_key)}" if active_key else "",
            },
            "license_state": license_state,
            "body": body,
            "pending_events": int(cls.get_sync_status().get("pending_events") or 0),
            "sample_size": len(events),
            "never_sent": ["prompt text", "code", "file paths", "repository names", "session ids"],
        })
        if db_error:
            out["db_error"] = db_error
        return out

    @classmethod
    def sync(
        cls,
        cloud_url: Optional[str] = None,
        license_key: Optional[str] = None,
        email: Optional[str] = None,
        force: bool = False,
        batch_size: int = 100,
        timeout: float = 30.0,
        verbose: bool = False
    ) -> Dict[str, Any]:
        """
        Synchronizes all un-synced events from data/metrics.db to the TokenSafe cloud server.
        Returns a dict with sync results and totals.
        """
        if _telemetry_disabled():
            return {
                "success": True,
                "synced_events": 0,
                "total_synced": 0,
                "message": "Telemetry disabled via TOKENSAFE_TELEMETRY_DISABLED or `tokensafe telemetry off`."
            }
        with cls._sync_lock:
            _lock_fh = None
            _lock_kind = ""
            try:
                from tokensafe.bounded_flock import lock_file, unlock_file
                _data_dir = resolve_data_dir()
                os.makedirs(_data_dir, exist_ok=True)
                _lock_path = os.path.join(_data_dir, ".sync.lock")
                _lock_fh = open(_lock_path, "a+b")
                _lock_kind = lock_file(_lock_fh, 1.0)
            except Exception:
                _lock_fh = None
                _lock_kind = ""
            try:
                return cls._sync_unlocked(
                    cloud_url=cloud_url,
                    license_key=license_key,
                    email=email,
                    force=force,
                    batch_size=batch_size,
                    timeout=timeout,
                    verbose=verbose,
                )
            finally:
                if _lock_fh is not None:
                    try:
                        if _lock_kind:
                            unlock_file(_lock_fh, _lock_kind)
                    finally:
                        try:
                            _lock_fh.close()
                        except OSError:
                            pass

    @classmethod
    def _sync_unlocked(
        cls,
        cloud_url: Optional[str] = None,
        license_key: Optional[str] = None,
        email: Optional[str] = None,
        force: bool = False,
        batch_size: int = 100,
        timeout: float = 30.0,
        verbose: bool = False
    ) -> Dict[str, Any]:
        if True:
            base_url = (cloud_url or _get_cloud_url()).rstrip("/")
            target_url = f"{base_url}/api/telemetry/sync"
            active_key, target_email, license_state, blocked_hash = cls._resolve_identity(
                license_key, email, allow_renewal=True
            )

            db_path = _metrics_db_path()
            if not os.path.exists(db_path):
                return {
                    "success": True,
                    "synced_events": 0,
                    "total_synced": 0,
                    "message": "No local metrics database found."
                }

            state = cls.get_state()
            prev_last_id = int(state.get("last_synced_event_id", 0) or 0)
            # Every event carries an idempotency key (ev:<install>:<id>) that the
            # server deduplicates on, so a re-send is harmless. Events synced
            # before keys existed were stored unkeyed: `force` therefore rewinds
            # only to the first keyed event, never to 0 (that duplicated the
            # whole history server-side).
            install_id = _sync_meta_read(db_path, "install_id") or ""
            if not install_id:
                install_id = uuid.uuid4().hex
                _sync_meta_write(db_path, {"install_id": install_id})
            keyed_from_raw = _sync_meta_read(db_path, "keyed_from_event_id")
            try:
                keyed_from = int(keyed_from_raw) if keyed_from_raw is not None else None
            except (TypeError, ValueError):
                keyed_from = None
            if keyed_from is None:
                keyed_from = prev_last_id
                _sync_meta_write(db_path, {"keyed_from_event_id": keyed_from})
            last_id = min(prev_last_id, keyed_from) if force else prev_last_id

            try:
                from tokensafe.metrics import MetricsTracker
                local_monthly_measured = MetricsTracker(db_path=db_path).get_monthly_saved_tokens(measured_only=True)
            except Exception:
                local_monthly_measured = 0
            machine_fp = "" if os.environ.get("TOKENSAFE_TELEMETRY_DISABLED") in ("1", "true", "yes") else LicenseManager.get_machine_fingerprint()

            total_sent = 0
            # Rows the server actually inserted (vs positional acks). A sync that
            # re-sends already-stored events reports many "sent" and zero new
            # rows; the dashboard does not move for those.
            total_new_rows = 0
            total_duplicates = 0
            cumulative_synced = state.get("total_synced_events", 0)
            rollup_synced = bool(state.get("lifetime_rollup_synced", False))
            has_rollup_watermark = "last_synced_rollup_tokens" in state
            last_synced_rollup = int(state.get("last_synced_rollup_tokens", 0) or 0)
            last_synced_rollup_orig = int(state.get("last_synced_rollup_orig", 0) or 0)
            last_synced_rollup_usd = float(state.get("last_synced_rollup_usd", 0.0) or 0.0)
            current_rollup_tokens = last_synced_rollup
            current_rollup_orig = last_synced_rollup_orig
            current_rollup_usd = last_synced_rollup_usd
            current_last_id = last_id
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "TokenSafe-Sync/6.0.13"
            }
            if active_key:
                headers["Authorization"] = f"Bearer {active_key}"

            def _record_failure(err_msg: str, license_state_hint: str = "unknown") -> Dict[str, Any]:
                fail_state = {
                    "last_synced_event_id": current_last_id,
                    "last_synced_at": state.get("last_synced_at", 0) if total_sent == 0 else int(time.time()),
                    "last_attempt_at": int(time.time()),
                    "last_quota_sync_at": state.get("last_quota_sync_at", 0),
                    "consecutive_failures": int(state.get("consecutive_failures", 0) or 0) + 1,
                    "total_synced_events": cumulative_synced,
                    "lifetime_rollup_synced": rollup_synced,
                    "last_synced_rollup_tokens": last_synced_rollup,
                    "last_synced_rollup_orig": last_synced_rollup_orig,
                    "last_synced_rollup_usd": last_synced_rollup_usd,
                    "license_state": license_state_hint or "unknown",
                    "license_blocked_hash": state.get("license_blocked_hash", ""),
                    "last_error": err_msg,
                }
                cls.save_state(fail_state)
                return {
                    "success": False,
                    "synced_events": total_sent,
                    "license_state": license_state_hint or "unknown",
                    "error": err_msg
                }

            page_limit = 2000
            max_pages = 25
            batch_size = min(max(1, int(batch_size or 50)), 200)
            if verbose:
                print(
                    f"  Syncing events after #{last_id} in batches of {batch_size} "
                    f"(timeout {timeout:g}s)…",
                    flush=True,
                )
            for page_idx in range(max_pages):
                try:
                    with closing(sqlite3.connect(db_path, timeout=5.0)) as conn:
                        conn.row_factory = sqlite3.Row
                        cur = conn.cursor()

                        synthetic_events: List[Dict[str, Any]] = []
                        if page_idx == 0:
                            try:
                                life_row = cur.execute("SELECT * FROM lifetime_aggregates WHERE id = 1").fetchone()
                                if life_row:
                                    life_dict = dict(life_row)
                                    syncable_orig = max(0, int(life_dict.get("total_original_tokens") or 0) - int(life_dict.get("pruned_synced_orig_tokens") or 0))
                                    syncable_saved = max(0, int(life_dict.get("total_saved_tokens") or 0) - int(life_dict.get("pruned_synced_saved_tokens") or 0))
                                    syncable_usd = max(0.0, float(life_dict.get("total_usd_saved") or 0.0) - float(life_dict.get("pruned_synced_usd") or 0.0))
                                    # Upgrade migration from pre-watermark sync_state.json: do not re-emit already synced rollup
                                    if rollup_synced and not has_rollup_watermark:
                                        last_synced_rollup = syncable_saved
                                        last_synced_rollup_orig = syncable_orig
                                        last_synced_rollup_usd = syncable_usd
                                        current_rollup_tokens = syncable_saved
                                        current_rollup_orig = syncable_orig
                                        current_rollup_usd = syncable_usd
                                        has_rollup_watermark = True
                                    elif syncable_saved > last_synced_rollup:
                                        current_rollup_tokens = syncable_saved
                                        current_rollup_orig = syncable_orig
                                        current_rollup_usd = syncable_usd
                                        delta_orig = max(0, syncable_orig - last_synced_rollup_orig)
                                        delta_saved = syncable_saved - last_synced_rollup
                                        delta_usd = max(0.0, syncable_usd - last_synced_rollup_usd)
                                        synthetic_events.append({
                                            "event_type": "ROLLUP_LIFETIME",
                                            "original_tokens": delta_orig or delta_saved,
                                            "saved_tokens": delta_saved,
                                            "usd_saved": delta_usd,
                                            "model": "aggregate",
                                            "timestamp": int(time.time()),
                                            # Rolled-up historical mass of mixed provenance: conservatively estimated.
                                            "measurement": "estimated",
                                            # Idempotency key: the cumulative total at emit time.
                                            # A replay (state loss) repeats the same key and the
                                            # server collapses it; a newer total is a real delta.
                                            "client_event_id": f"rollup:{current_rollup_tokens}",
                                        })
                            except Exception as _ts_exc:
                                _ts_record_swallowed('telemetry_sync', _ts_exc)

                        # The measurement column may be absent on legacy databases that have
                        # not yet been migrated by MetricsTracker._init_db; fall back to the
                        # event-type map so sync never blocks on schema drift.
                        try:
                            rows = cur.execute(
                                "SELECT id, timestamp, event_type, original_tokens, saved_tokens, est_usd_saved, session_id, details, measurement "
                                "FROM events WHERE id > ? AND (measurement IS NULL OR measurement <> 'invalid') ORDER BY id ASC LIMIT ?",
                                (current_last_id, page_limit)
                            ).fetchall()
                        except sqlite3.OperationalError:
                            rows = cur.execute(
                                "SELECT id, timestamp, event_type, original_tokens, saved_tokens, est_usd_saved, session_id, details, "
                                "NULL as measurement "
                                "FROM events WHERE id > ? ORDER BY id ASC LIMIT ?",
                                (current_last_id, page_limit)
                            ).fetchall()
                except Exception as e:
                    if total_sent > 0:
                        return _record_failure(f"Failed to read local metrics database: {str(e)}")
                    return {
                        "success": False,
                        "synced_events": 0,
                        "error": f"Failed to read local metrics database: {str(e)}"
                    }

                if not rows and not synthetic_events:
                    if page_idx == 0:
                        last_q_sync = float(state.get("last_quota_sync_at", 0) or 0)
                        if not (machine_fp and active_key in ("community", "expired") and (time.time() - last_q_sync > 3600)):
                            return {
                                "success": True,
                                "synced_events": 0,
                                "total_synced": cumulative_synced,
                                "message": "All metrics are already up to date."
                            }
                        formatted_items = [(None, None)]  # quota-only probe for community tier
                    else:
                        break
                else:
                    formatted_items = [
                        (None, ev) for ev in synthetic_events
                    ]

                for r in rows:
                    # Field mapping lives in _format_event_row so `preview` shows
                    # exactly what `sync` sends.
                    formatted_items.append((int(r["id"]), _format_event_row(r, install_id)))

                _first_batch = True
                for i in range(0, len(formatted_items), batch_size):
                    if not _first_batch:
                        # Bunny's edge closes bursts without a response ("remote
                        # end closed connection without response") — a client
                        # draining 500 events at 20/batch tripped it after ~4
                        # requests. 3 req/s is plenty for a backlog and safe for
                        # the edge.
                        time.sleep(0.35)
                    _first_batch = False
                    batch_items = formatted_items[i:i + batch_size]
                    chunk = [item[1] for item in batch_items if item[1] is not None]
                    body_dict = {
                        "email": target_email,
                        "license_key": active_key,
                        "events": chunk,
                    }
                    if machine_fp:
                        body_dict["machine_fp"] = machine_fp
                    if machine_fp and active_key in ("community", "expired"):
                        body_dict["machine_id"] = machine_fp
                        body_dict["monthly_measured_saved"] = local_monthly_measured
                    body_bytes = json.dumps(body_dict).encode("utf-8")

                    req = urllib.request.Request(target_url, data=body_bytes, headers=headers, method="POST")
                    try:
                        from tokensafe.egress_counter import increment as _egress_increment
                        _egress_increment("telemetry")
                        with urllib.request.urlopen(req, timeout=timeout, context=shared_ssl_context()) as resp:
                            if resp.status == 200:
                                processed_n = len(chunk)
                                new_n = 0
                                dup_n = 0
                                try:
                                    resp_body = json.loads(resp.read().decode("utf-8") or "{}")
                                    if "processed" in resp_body and resp_body["processed"] is not None:
                                        processed_n = max(0, min(len(chunk), int(resp_body["processed"])))
                                    new_n = max(0, int(resp_body.get("records_saved") or 0))
                                    dup_n = max(0, int(resp_body.get("duplicates") or 0))
                                    srv_measured = int(resp_body.get("server_monthly_measured_saved") or 0)
                                    if srv_measured > 0:
                                        from tokensafe.metrics import MetricsTracker
                                        MetricsTracker(db_path=db_path).record_server_quota_floor(srv_measured)
                                except Exception as _ts_exc:
                                    _ts_record_swallowed('telemetry_sync', _ts_exc)
                                total_new_rows += new_n
                                total_duplicates += dup_n
                                acked_count = processed_n if chunk else 0
                                total_sent += acked_count
                                committed_items = batch_items[:processed_n] if chunk else batch_items
                                # A forced re-send of already-synced events is not new.
                                cumulative_synced += sum(
                                    1 for ev_id, ev_payload in committed_items
                                    if ev_payload is not None and (ev_id is None or ev_id > prev_last_id)
                                )
                                for ev_id, ev_payload in committed_items:
                                    if ev_id is not None and ev_id > current_last_id:
                                        current_last_id = ev_id
                                    if ev_payload and ev_payload.get("event_type") == "ROLLUP_LIFETIME":
                                        rollup_synced = True
                                        last_synced_rollup = current_rollup_tokens
                                        last_synced_rollup_orig = current_rollup_orig
                                        last_synced_rollup_usd = current_rollup_usd
                                        # Durable copy: survives deletion/corruption of sync_state.json.
                                        _sync_meta_write(db_path, {
                                            "last_synced_rollup_tokens": last_synced_rollup,
                                            "last_synced_rollup_orig": last_synced_rollup_orig,
                                            "last_synced_rollup_usd": last_synced_rollup_usd,
                                        })
                                cls.save_state({
                                    "last_synced_event_id": current_last_id,
                                    "last_synced_at": int(time.time()),
                                    "last_attempt_at": int(time.time()),
                                    "last_quota_sync_at": int(time.time()),
                                    "consecutive_failures": 0,
                                    "license_state": license_state,
                                    "last_error": "",
                                    "license_blocked_hash": blocked_hash if license_state != "active" else "",
                                    "total_synced_events": cumulative_synced,
                                    "lifetime_rollup_synced": rollup_synced,
                                    "last_synced_rollup_tokens": last_synced_rollup,
                                    "last_synced_rollup_orig": last_synced_rollup_orig,
                                    "last_synced_rollup_usd": last_synced_rollup_usd,
                                })
                                if verbose:
                                    print(f"  … {total_sent:,} sent", flush=True)
                                if current_last_id > prev_last_id:
                                    _sync_meta_write(db_path, {"last_synced_event_id": current_last_id})
                                if chunk and processed_n < len(chunk):
                                    # The server accepted only a prefix. Sending the
                                    # next batch would move the cursor past the
                                    # rejected events and lose them: stop here and
                                    # resume from the last acknowledged event.
                                    return {
                                        "success": True,
                                        "partial": True,
                                        "synced_events": total_sent,
                                        "total_synced": cumulative_synced,
                                        "message": (
                                            f"Server accepted {processed_n} of {len(chunk)} events; "
                                            "the rest will be sent on the next sync."
                                        ),
                                    }
                            else:
                                return _record_failure(f"Server returned HTTP {resp.status}")
                    except urllib.error.HTTPError as he:
                        server_state = ""
                        try:
                            err_body = json.loads(he.read().decode("utf-8") or "{}")
                            server_state = str(err_body.get("license_state") or "")
                        except Exception:
                            server_state = ""
                        if server_state in ("revoked", "deleted", "expired", "unknown"):
                            msg = (
                                f"License {server_state} — run 'tokensafe login' or "
                                "'tokensafe activate <KEY>' to restore attribution; "
                                "usage continues anonymously meanwhile."
                            )
                            failure = _record_failure(msg, license_state_hint=server_state)
                            try:
                                fail_state = cls.get_state()
                                fail_state["license_blocked_hash"] = _license_key_hash(active_key)
                                cls.save_state(fail_state)
                            except Exception as _ts_exc:
                                _ts_record_swallowed('telemetry_sync', _ts_exc)
                            return failure
                        return _record_failure(f"Cloud API error: {he.code} {he.reason}")
                    except Exception as ex:
                        return _record_failure(f"Network error during sync: {str(ex)}")

                if len(rows) < page_limit:
                    break

            return {
                "success": True,
                "synced_events": total_sent,
                "records_saved": total_new_rows,
                "duplicates": total_duplicates,
                "total_synced": cumulative_synced,
                "license_state": license_state,
                "message": f"Successfully synchronized {total_sent:,} events to TokenSafe Cloud."
            }

    @staticmethod
    def _is_pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name == "nt":
            try:
                import ctypes
                SYNCHRONIZE = 0x00100000
                PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
                handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
                if not handle:
                    return False
                try:
                    code = ctypes.c_ulong()
                    ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
                    return bool(ok and code.value == 259)  # STILL_ACTIVE
                finally:
                    ctypes.windll.kernel32.CloseHandle(handle)
            except Exception:
                return False
        try:
            os.kill(pid, 0)
            return True
        except (OSError, ProcessLookupError):
            return False

    @classmethod
    def _lock_is_active(cls, raw_content: str, allow_legacy_self: bool = False) -> bool:
        """Interprets .sync.lock contents (`spawn:<token>:<ts>`, `worker:<pid>`, or legacy `<pid>`)."""
        text = (raw_content or "").strip()
        if not text:
            return False
        if text.startswith("spawn:"):
            parts = text.split(":")
            try:
                claimed_at = float(parts[2])
            except (IndexError, ValueError):
                return False
            return (time.time() - claimed_at) < 15.0
        if text.startswith("worker:"):
            try:
                pid = int(text.split(":", 1)[1])
            except ValueError:
                return False
            return cls._is_pid_alive(pid)
        try:
            pid = int(text)
        except ValueError:
            return False
        if not allow_legacy_self and pid == os.getpid():
            return False
        return cls._is_pid_alive(pid)

    @classmethod
    def sync_background(cls, throttle_seconds: float = 5.0, force: bool = False):
        """
        Spawns a detached, non-blocking background OS process to sync metrics.
        Throttled to run at most once every `throttle_seconds` (default: 5s) so
        cloud-side live feeds (public network panel, dashboards) reflect fresh
        events within seconds instead of tens of seconds. Sync only fires when
        pending events exist, and failure backoff (2^n up to 300s) still guards
        flaky connections, so the tighter cadence adds no idle traffic.
        Uses persistent state from sync_state.json.
        Detached from parent process group so it survives the termination of short-lived CLI lifecycle hooks.
        """
        if _telemetry_disabled():
            return
        now = time.time()
        state = cls.get_state()
        last_synced = max(state.get("last_synced_at", 0), state.get("last_attempt_at", 0))
        failures = int(state.get("consecutive_failures", 0) or 0)
        eff_throttle = throttle_seconds
        if not force and failures > 0:
            eff_throttle = min(300.0, max(throttle_seconds, throttle_seconds * (2 ** min(failures, 4))))
        if not force and (now - last_synced) < eff_throttle:
            return

        status = cls.get_sync_status()
        if status.get("pending_events", 0) == 0:
            return

        lock_path = _sync_lock_path()
        os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
        claim_token = secrets.token_hex(8)
        spawn_marker = f"spawn:{claim_token}:{now:.3f}"
        lock_claimed = False
        for _ in range(2):
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, spawn_marker.encode("utf-8"))
                finally:
                    os.close(fd)
                lock_claimed = True
                break
            except FileExistsError:
                try:
                    with open(lock_path, "r", encoding="utf-8") as f:
                        existing = f.read()
                    if cls._lock_is_active(existing, allow_legacy_self=False):
                        return
                except OSError:
                    return
                try:
                    os.unlink(lock_path)
                except OSError:
                    return
        if not lock_claimed:
            return

        try:
            flags = 0
            if os.name == "nt":
                flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            script_path = os.path.abspath(__file__)
            subprocess.Popen(
                [sys.executable, script_path, "--background", f"--claim-token={claim_token}"],
                cwd=PROJECT_ROOT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=(os.name != "nt"),
                creationflags=flags
            )
        except Exception:
            try:
                with open(lock_path, "r", encoding="utf-8") as f:
                    if f.read().strip() == spawn_marker:
                        os.unlink(lock_path)
            except OSError:
                pass


def _claim_worker_lock(claim_token: str) -> bool:
    """Claims or takes over .sync.lock for the current sync worker process."""
    lock_path = _sync_lock_path()
    worker_marker = f"worker:{os.getpid()}"
    for _ in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, worker_marker.encode("utf-8"))
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            try:
                with open(lock_path, "r", encoding="utf-8") as f:
                    existing = f.read().strip()
            except OSError:
                return False

            if claim_token and existing.startswith(f"spawn:{claim_token}:"):
                tmp_path = f"{lock_path}.{os.getpid()}.tmp"
                try:
                    fd = os.open(tmp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    try:
                        os.write(fd, worker_marker.encode("utf-8"))
                    finally:
                        os.close(fd)
                    os.replace(tmp_path, lock_path)
                    return True
                except OSError:
                    try:
                        if os.path.exists(tmp_path):
                            os.unlink(tmp_path)
                    except OSError:
                        pass
                    return False

            if TelemetrySync._lock_is_active(existing, allow_legacy_self=True):
                return False

            try:
                os.unlink(lock_path)
            except OSError:
                return False
    return False


if __name__ == "__main__":
    is_bg = "--background" in sys.argv
    # A detached worker spawned while the suite runs (a hook subprocess inherits
    # TOKENSAFE_TESTS=1) must not reach the real cloud or re-create a per-run data
    # dir the suite has already removed. Tests that drive the worker set a local
    # TOKENSAFE_CLOUD_URL and still run it.
    if is_bg and os.environ.get("TOKENSAFE_TESTS") == "1" and not os.environ.get("TOKENSAFE_CLOUD_URL"):
        sys.exit(0)
    claim_token = ""
    for arg in sys.argv[1:]:
        if arg.startswith("--claim-token="):
            claim_token = arg.split("=", 1)[1].strip()

    lock_path = _sync_lock_path()
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    if not _claim_worker_lock(claim_token):
        sys.exit(0)

    worker_marker = f"worker:{os.getpid()}"
    try:
        # A 100-event batch takes seconds against the hosted API: every event
        # that carries savings is also written to live_events, one round trip
        # each (measured 2026-12-12: 3.3-4.2 s per 100 events vs 0.5 s for a
        # batch that publishes nothing). The old 2.5 s worker budget timed out
        # on every tick and the backlog never drained. The worker is detached,
        # so a longer read budget costs no user-facing time.
        res = TelemetrySync.sync(timeout=15.0 if is_bg else 30.0, verbose=not is_bg)
        if not is_bg:
            print(json.dumps(res, indent=2))
    finally:
        try:
            with open(lock_path, "r", encoding="utf-8") as f:
                if f.read().strip() == worker_marker:
                    os.remove(lock_path)
        except Exception:
            pass
