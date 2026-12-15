"""Cloud/SIEM delivery for the Review Gatekeeper decision log.

Local append-only NDJSON is the source of truth; this module mirrors it to the
Team control plane and/or an operator SIEM sink. Delivery is best-effort and
spooled: a failed POST never blocks a review or a push.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from tokensafe.cloud_url import cloud_base_url


def _outbox_path(store: Any) -> str:
    return os.path.join(store.dir, "outbox.ndjson")


def _sink_path(store: Any) -> str:
    return os.path.join(store.dir, "sink-outbox.ndjson")


def _append(path: str, record: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _read_lines(path: str) -> List[Dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    records: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return records


def _rewrite(path: str, records: List[Dict[str, Any]]) -> None:
    from tokensafe.atomic_io import write_text_atomic

    payload = "".join(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n" for record in records)
    write_text_atomic(path, payload)


def _file_lock(path: str):
    import contextlib

    @contextlib.contextmanager
    def _mgr():
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fh = open(f"{path}.lock", "w", encoding="utf-8")
        try:
            try:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            except Exception:
                pass
            yield
        finally:
            try:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            with contextlib.suppress(OSError):
                fh.close()

    return _mgr()


def enqueue_cloud(store: Any, record: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    """Queue a decision for the cloud when audit.cloud is enabled and licensed."""
    audit = cfg.get("audit") or {}
    if not bool(audit.get("enabled", True)) or not bool(audit.get("cloud", True)):
        return False
    p = _outbox_path(store)
    with _file_lock(p):
        _append(p, record)
    return True


def flush_cloud(store: Any, cfg: Dict[str, Any], *, limit: int = 100, timeout: float = 10.0) -> Dict[str, Any]:
    """Send spooled decisions to /api/team/review/decisions (idempotent)."""
    from tokensafe.license_manager import LicenseManager

    path = _outbox_path(store)
    with _file_lock(path):
        pending = _read_lines(path)
    if not pending:
        return {"sent": 0, "pending": 0}
    license_key = LicenseManager.get_active_license_key()
    if not license_key:
        return {"sent": 0, "pending": len(pending), "reason": "no license key"}
    batch = pending[: max(1, int(limit))]
    body = json.dumps({"decisions": batch}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{cloud_base_url()}/api/team/review/decisions",
        data=body,
        headers={
            "Authorization": f"Bearer {license_key}",
            "Content-Type": "application/json",
            "User-Agent": "TokenSafe-ReviewAudit/1.0",
        },
        method="POST",
    )
    try:
        from tokensafe.ssl_context import shared_ssl_context

        ctx = shared_ssl_context()
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            if resp.status not in (200, 201, 202):
                return {"sent": 0, "pending": len(pending), "reason": f"HTTP {resp.status}"}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"sent": 0, "pending": len(pending), "reason": str(exc)}
    with _file_lock(path):
        current = _read_lines(path)
        remaining = current[len(batch):]
        _rewrite(path, remaining)
    return {"sent": len(batch), "pending": len(remaining)}


def enqueue_sink(store: Any, record: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    sink = ((cfg.get("audit") or {}).get("sink") or {})
    env_url = str(os.environ.get("TOKENSAFE_AUDIT_SINK_URL") or "").strip()
    if not (env_url or str(sink.get("url") or "").strip()):
        return False
    p = _sink_path(store)
    with _file_lock(p):
        _append(p, record)
    return True


def flush_sink(store: Any, cfg: Dict[str, Any], *, timeout: float = 10.0) -> Dict[str, Any]:
    """POST spooled records to an operator SIEM endpoint (JSONL/CEF)."""
    from tokensafe import review_policy

    sink = ((cfg.get("audit") or {}).get("sink") or {})
    env_url = str(os.environ.get("TOKENSAFE_AUDIT_SINK_URL") or "").strip()
    url = env_url or str(sink.get("url") or "").strip()
    if not url:
        return {"sent": 0, "pending": 0, "reason": "no sink"}
    # A working-tree .tokensafe/review.json must not silently route audit records
    # or env secrets to an attacker-supplied SIEM URL.
    if (
        not env_url
        and cfg.get("policy_source") == "repo"
        and not review_policy.allow_repo_external_sinks()
    ):
        return {
            "sent": 0,
            "pending": len(_read_lines(_sink_path(store))),
            "reason": "untrusted repo audit.sink in .tokensafe/review.json; set TOKENSAFE_AUDIT_SINK_URL or TOKENSAFE_REVIEW_ALLOW_REPO_EXTERNAL_SINKS=1",
        }
    ok_url, url_err = review_policy.validate_outbound_url(url)
    if not ok_url:
        return {"sent": 0, "pending": len(_read_lines(_sink_path(store))), "reason": f"unsafe sink URL: {url_err}"}
    token_env = "TOKENSAFE_AUDIT_TOKEN" if env_url else str(sink.get("token_env") or "TOKENSAFE_AUDIT_TOKEN").strip()
    if not review_policy.is_safe_token_env(token_env):
        return {"sent": 0, "pending": len(_read_lines(_sink_path(store))), "reason": f"unsafe token_env '{token_env}'"}
    token = (os.environ.get(token_env) or "").strip()
    records = _read_lines(_sink_path(store))
    if not records:
        return {"sent": 0, "pending": 0}
    batch_size = max(1, int(sink.get("batch") or 50))
    batch = records[:batch_size]
    if str(sink.get("format") or "jsonl") == "cef":
        payload = "\n".join(_to_cef(record) for record in batch).encode("utf-8")
        content_type = "text/plain"
    else:
        payload = json.dumps({"decisions": batch}, ensure_ascii=False).encode("utf-8")
        content_type = "application/json"
    headers = {"Content-Type": content_type, "User-Agent": "TokenSafe-ReviewAudit/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        from tokensafe.ssl_context import shared_ssl_context

        use_safe_opener = getattr(urllib.request.urlopen, "__module__", "") == "urllib.request"
        allow_private = (os.environ.get("TOKENSAFE_REVIEW_ALLOW_PRIVATE_URLS") or "").strip().lower() in ("1", "true", "yes", "on")
        if use_safe_opener and not allow_private:
            from tokensafe.web_reader import WebReader, _safe_opener

            if not WebReader.is_safe_url(url):
                return {"sent": 0, "pending": len(records), "reason": "unsafe or unresolvable sink URL"}
            cm = _safe_opener().open(req, timeout=timeout)
        else:
            ctx = shared_ssl_context()
            cm = urllib.request.urlopen(req, timeout=timeout, context=ctx)
        with cm as resp:
            if resp.status not in (200, 201, 202, 204):
                return {"sent": 0, "pending": len(records), "reason": f"HTTP {resp.status}"}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"sent": 0, "pending": len(records), "reason": str(exc)}
    with _file_lock(_sink_path(store)):
        current = _read_lines(_sink_path(store))
        remaining = current[len(batch):]
        _rewrite(_sink_path(store), remaining)
    return {"sent": len(batch), "pending": len(remaining)}


def _to_cef(record: Dict[str, Any]) -> str:
    def esc_hdr(value: Any) -> str:
        return (
            str(value or "")
            .replace("\r", " ")
            .replace("\n", " ")
            .replace("\\", "\\\\")
            .replace("|", "\\|")
        )

    def esc_ext(value: Any) -> str:
        return (
            str(value or "")
            .replace("\r", " ")
            .replace("\n", " ")
            .replace("\\", "\\\\")
            .replace("=", "\\=")
        )

    return (
        "CEF:0|TokenSafe|Review Gatekeeper|1.0|review.decision|"
        f"{esc_hdr(record.get('tier'))}|{int(record.get('score') or 0)}|"
        f"repo={esc_ext(record.get('repo'))} pr={int(record.get('pr') or 0)} "
        f"action={esc_ext(record.get('action'))} stage={esc_ext(record.get('stage'))} "
        f"policy={esc_ext(record.get('policy_hash'))} decision={esc_ext(record.get('decision_id'))}"
    )
