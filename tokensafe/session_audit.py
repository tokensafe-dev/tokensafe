"""Read-only self-audit of recent local TokenSafe sessions and proxy logs."""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Any, Dict, List, Optional

from tokensafe import error_telemetry
from tokensafe.paths import resolve_data_dir
from tokensafe.timeutil import utc_cutoff_iso

_MAX_LOG_BYTES = 512 * 1024
_HTTP_STATUS_RE = re.compile(r"->\s*([45]\d{2})\b")
_LOG_TS_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\b")
_CLIENT_DISCONNECT_RE = re.compile(
    r"(BrokenPipeError|ConnectionResetError|ConnectionAbortedError|client disconnected|client closed)",
    re.IGNORECASE,
)
_MCP_EVENT_TYPES = (
    "AST_SLICE",
    "SCOPED_SEARCH",
    "BATCH_EDIT",
    "SMART_READ",
    "TOOL_CALL",
    "REPO_MAP",
    "OUMV",
)


def _scan_metrics_db(db_path: str, days: int) -> Dict[str, Any]:
    """Read diagnostic event counts from metrics.db without mutating it."""
    stats: Dict[str, Any] = {
        "present": False,
        "unknown_tool": 0,
        "parse_drop": 0,
        "stuck_breaker": 0,
        "secret_redact": 0,
        "mcp_total": 0,
        "unbound_mcp": 0,
    }
    if not db_path or not os.path.isfile(db_path):
        return stats
    stats["present"] = True
    cutoff = utc_cutoff_iso(days=max(1, int(days)))
    uri = f"file:{db_path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        return stats
    try:
        cur = conn.cursor()
        for col, ev_type in (
            ("unknown_tool", "UNKNOWN_TOOL"),
            ("parse_drop", "PARSE_DROP"),
            ("stuck_breaker", "STUCK_BREAKER"),
            ("secret_redact", "SECRET_REDACT"),
        ):
            row = cur.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = ? AND timestamp >= ?",
                (ev_type, cutoff),
            ).fetchone()
            stats[col] = int(row[0] if row else 0)
        placeholders = ",".join("?" for _ in _MCP_EVENT_TYPES)
        row_total = cur.execute(
            f"SELECT COUNT(*) FROM events WHERE event_type IN ({placeholders}) AND timestamp >= ?",
            (*_MCP_EVENT_TYPES, cutoff),
        ).fetchone()
        row_unbound = cur.execute(
            f"SELECT COUNT(*) FROM events WHERE event_type IN ({placeholders}) "
            "AND (conversation_id IS NULL OR conversation_id = '') AND timestamp >= ?",
            (*_MCP_EVENT_TYPES, cutoff),
        ).fetchone()
        stats["mcp_total"] = int(row_total[0] if row_total else 0)
        stats["unbound_mcp"] = int(row_unbound[0] if row_unbound else 0)
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return stats


def _scan_proxy_log_signals(proxy_log_path: str, days: int = 7) -> Dict[str, Any]:
    """Count recent HTTP 4xx/5xx errors and client disconnects in proxy.log without returning line text."""
    counts: Dict[str, int] = {}
    disconnects = 0
    if not proxy_log_path or not os.path.isfile(proxy_log_path):
        return {"http_errors": counts, "client_disconnects": disconnects}
    try:
        size = os.path.getsize(proxy_log_path)
        with open(proxy_log_path, "rb") as fh:
            if size > _MAX_LOG_BYTES:
                fh.seek(size - _MAX_LOG_BYTES)
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return {"http_errors": counts, "client_disconnects": disconnects}
    cutoff = utc_cutoff_iso(days=max(1, int(days)))
    for line in text.splitlines():
        ts_match = _LOG_TS_RE.search(line)
        if ts_match and ts_match.group(1) < cutoff:
            continue
        if _CLIENT_DISCONNECT_RE.search(line):
            disconnects += 1
            continue
        match = _HTTP_STATUS_RE.search(line)
        if match:
            code = match.group(1)
            counts[code] = counts.get(code, 0) + 1
    return {"http_errors": dict(sorted(counts.items())), "client_disconnects": disconnects}


def _load_swallowed_summary(data_dir: str, *, allow_memory: bool = True) -> Dict[str, Any]:
    """Load swallowed error counters scoped to data_dir."""
    snap_path = os.path.join(data_dir, "swallowed_errors.json")
    if os.path.isfile(snap_path):
        import json

        try:
            with open(snap_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict) and isinstance(raw.get("counts"), dict):
                counts = {str(k): int(v) for k, v in raw["counts"].items() if int(v or 0) > 0}
                return {"total": sum(counts.values()), "counts": counts}
        except (OSError, ValueError, TypeError):
            return {"total": 0, "counts": {}}
    if not allow_memory:
        return {"total": 0, "counts": {}}
    return error_telemetry.get_summary(include_disk=False, limit=10)


def _build_findings(
    db: Dict[str, Any],
    swallowed: Dict[str, Any],
    http_errors: Dict[str, int],
    client_disconnects: int = 0,
) -> List[Dict[str, Any]]:
    """Build prioritized audit findings from collected signals."""
    findings: List[Dict[str, Any]] = []
    if db["unknown_tool"]:
        findings.append({
            "severity": "high",
            "code": "UNKNOWN_TOOL",
            "count": db["unknown_tool"],
            "summary": f"{db['unknown_tool']} unknown MCP tool call(s) recorded",
            "fix": "Run `tokensafe doctor --fix` and restart your IDE to sync MCP tool definitions.",
        })
    if db["unbound_mcp"]:
        findings.append({
            "severity": "medium",
            "code": "UNBOUND_MCP_CALLS",
            "count": db["unbound_mcp"],
            "summary": f"{db['unbound_mcp']} of {db['mcp_total']} MCP event(s) lacked conversation_id binding",
            "fix": "Run `tokensafe doctor --fix` so PreToolUse captures call_mcp_tool markers.",
        })
    if db["parse_drop"]:
        findings.append({
            "severity": "medium",
            "code": "PARSE_DROP",
            "count": db["parse_drop"],
            "summary": f"{db['parse_drop']} malformed/empty edit payload(s) dropped by host parser",
            "fix": "Prefer smaller single-hunk apply_edits calls or start_line/end_line ranges.",
        })
    if http_errors:
        total_http = sum(http_errors.values())
        has_server_or_400 = any(c == "400" or c.startswith("5") for c in http_errors)
        codes_str = ", ".join(f"{k}:{v}" for k, v in http_errors.items())
        findings.append({
            "severity": "high" if has_server_or_400 else "medium",
            "code": "UPSTREAM_HTTP_ERRORS",
            "count": total_http,
            "summary": f"Proxy logged {total_http} HTTP 4xx/5xx error(s) ({codes_str})",
            "fix": "Inspect `tokensafe proxy status` and check provider payload compatibility.",
        })
    if swallowed.get("total"):
        top = ", ".join(f"{k}:{v}" for k, v in list((swallowed.get("counts") or {}).items())[:4])
        findings.append({
            "severity": "low",
            "code": "SWALLOWED_ERRORS",
            "count": int(swallowed["total"]),
            "summary": f"{swallowed['total']} swallowed subsystem exception(s) ({top})",
            "fix": "Review subsystem logs before cutting a release.",
        })
    if client_disconnects:
        findings.append({
            "severity": "low",
            "code": "CLIENT_DISCONNECTS",
            "count": client_disconnects,
            "summary": f"{client_disconnects} client disconnect(s) (BrokenPipe/ConnectionReset)",
            "fix": "Informational: client closed the connection before the response completed.",
        })
    if db["stuck_breaker"]:
        findings.append({
            "severity": "low",
            "code": "STUCK_BREAKER",
            "count": db["stuck_breaker"],
            "summary": f"{db['stuck_breaker']} loop-breaker advisory event(s) triggered",
            "fix": "Informational: agent repeated reads or errors.",
        })
    return findings


def audit_recent_sessions(
    days: int = 7,
    *,
    data_dir: Optional[str] = None,
    db_path: Optional[str] = None,
    proxy_audit_path: Optional[str] = None,
    proxy_log_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Audit recent local TokenSafe metrics, swallowed errors, and proxy HTTP error statuses."""
    base_dir = data_dir or resolve_data_dir()
    eff_db = db_path or os.path.join(base_dir, "metrics.db")
    eff_log = proxy_log_path or os.path.join(base_dir, "proxy.log")
    db = _scan_metrics_db(eff_db, days)
    swallowed = _load_swallowed_summary(base_dir, allow_memory=data_dir is None)
    proxy_signals = _scan_proxy_log_signals(eff_log, days=days)
    http_errors = dict(proxy_signals["http_errors"])
    client_disconnects = int(proxy_signals["client_disconnects"])
    if proxy_audit_path and os.path.isfile(proxy_audit_path):
        audit_signals = _scan_proxy_log_signals(proxy_audit_path, days=days)
        for code, count in audit_signals["http_errors"].items():
            http_errors[code] = http_errors.get(code, 0) + count
        http_errors = dict(sorted(http_errors.items()))
        client_disconnects += int(audit_signals["client_disconnects"])
    findings = _build_findings(db, swallowed, http_errors, client_disconnects=client_disconnects)
    if any(f["severity"] == "high" for f in findings):
        status = "issues"
    elif findings:
        status = "warn"
    else:
        status = "clean"
    return {
        "days": max(1, int(days)),
        "status": status,
        "ok": status == "clean",
        "metrics": db,
        "http_errors": http_errors,
        "client_disconnects": client_disconnects,
        "swallowed_errors": {"total": int(swallowed.get("total") or 0), "counts": dict(swallowed.get("counts") or {})},
        "findings": findings,
    }


def render_session_audit(report: Dict[str, Any]) -> str:
    """Format a session audit report dictionary as readable terminal text."""
    lines = [
        f"Recent Session Audit ({report.get('days', 7)}d): {str(report.get('status', 'clean')).upper()}",
    ]
    findings = report.get("findings") or []
    if not findings:
        lines.append("  OK: no unknown tools, unbound MCP calls, parse drops, HTTP 4xx/5xx, or swallowed errors found.")
        return "\n".join(lines)
    for item in findings:
        lines.append(f"  [{item['severity'].upper()}] {item['code']} ({item['count']}): {item['summary']}")
        lines.append(f"    Fix: {item['fix']}")
    return "\n".join(lines)
