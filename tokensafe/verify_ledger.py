"""Unified Verification Ledger shared by OUMV verify, edit_tools, and Review Gatekeeper.

Stores per-workspace verification verdicts in ``~/.tokensafe/verify/<ws_id>.jsonl``
(zero repo footprint) instead of piggybacking on the global telemetry ``events``
table. Every record is scoped by canonical ``repo_root``, exact normalized
``rel_path``, and ``content_sha256`` so:

* Different files sharing a basename (e.g. ``src/a/index.ts`` vs ``src/b/index.ts``)
  never contaminate each other.
* Different repositories on the same machine never leak verdicts into each other.
* Editing a file invalidates prior passes immediately via SHA-256 mismatch
  (no reliance on 1-second filesystem mtime granularity).
* Unchanged files can safely reuse fresh verification verdicts.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from tokensafe.error_telemetry import record_swallowed

_LOCK = threading.Lock()
_MAX_ENTRIES = 500
_PRUNE_TRIGGER = 600


def _verify_dir() -> str:
    override = os.environ.get("TOKENSAFE_VERIFY_LEDGER_DIR", "").strip()
    if override:
        return override
    try:
        from tokensafe.paths import resolve_data_dir
        return os.path.join(resolve_data_dir(), "verify")
    except Exception:
        return os.path.join(os.path.expanduser("~"), ".tokensafe", "verify")


def _norm_root(workspace: str) -> str:
    return os.path.realpath(os.path.abspath(workspace or "."))


def _drop_dot_slash(path: str) -> str:
    """`./src/a.ts` -> `src/a.ts`; `.github/x.yml` and `../x` keep their dots."""
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:].lstrip("/")
    return path


def _norm_rel(path: str, repo_root: str) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    # Preserve HTTP route targets verbatim (e.g. "GET /api/orders").
    if " " in raw and raw.split(" ", 1)[0].isupper() and "/" in raw:
        return raw
    if os.path.isabs(raw):
        try:
            rel = os.path.relpath(os.path.realpath(raw), repo_root)
            if not rel.startswith(".."):
                return _drop_dot_slash(rel)
        except ValueError:
            pass
    return _drop_dot_slash(raw)


def _ws_ledger_path(repo_root: str) -> str:
    digest = hashlib.sha256(repo_root.encode("utf-8")).hexdigest()[:16]
    return os.path.join(_verify_dir(), f"{digest}.jsonl")


def file_sha256(abs_path: str) -> str:
    """Return SHA-256 hex digest of file bytes, or empty string if unreadable."""
    try:
        if not abs_path or not os.path.isfile(abs_path):
            return ""
        h = hashlib.sha256()
        with open(abs_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def _parse_ts(ts: Any) -> float:
    if not ts:
        return 0.0
    try:
        raw = str(ts).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return float(dt.timestamp())
    except Exception:
        return 0.0


def _read_entries(path: str) -> List[Dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    out: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        out.append(obj)
                except ValueError:
                    continue
    except OSError as exc:
        record_swallowed("verify_ledger", exc, context="read_entries")
    return out


def _write_entries_atomic(path: str, entries: List[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    data = "\n".join(json.dumps(e, ensure_ascii=False) for e in entries)
    if data:
        data += "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, path)


def record_verification(
    workspace: str,
    *,
    rel_path: str = "",
    target: str = "",
    passed: bool,
    live: bool,
    mode: str = "",
    role: str = "",
    source: str = "oumv",
    status: str = "",
    status_code: Optional[int] = None,
    rolled_back: bool = False,
    content_sha: Optional[str] = None,
    summary: str = "",
) -> Optional[Dict[str, Any]]:
    """Append a verification verdict to the workspace ledger (best-effort)."""
    try:
        repo_root = _norm_root(workspace)
        norm_rel = _norm_rel(rel_path, repo_root)
        norm_target = _norm_rel(target, repo_root) if target else norm_rel
        if not norm_rel and not norm_target:
            return None
        if content_sha is None and norm_rel and not (" " in norm_rel and "/" in norm_rel):
            abs_p = os.path.join(repo_root, norm_rel)
            content_sha = file_sha256(abs_p)
        eff_mode = mode or ("live" if live else "static")
        eff_status = status or ("PASSED" if passed else "FAILED")
        entry: Dict[str, Any] = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "repo_root": repo_root,
            "rel_path": norm_rel,
            "target": norm_target[:200],
            "passed": bool(passed),
            "live": bool(live),
            "mode": eff_mode,
            "status": eff_status,
            "role": str(role or ""),
            "source": str(source or "oumv"),
            "content_sha256": str(content_sha or ""),
        }
        if status_code is not None:
            entry["statusCode"] = status_code
        if rolled_back:
            entry["rolledBack"] = True
        if summary:
            entry["summary"] = str(summary)[:200]

        path = _ws_ledger_path(repo_root)
        with _LOCK:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
            finally:
                os.close(fd)
            # Bounded compaction so long-lived workspaces never grow unbounded.
            if os.path.getsize(path) > 512 * 1024:
                existing = _read_entries(path)
                if len(existing) > _PRUNE_TRIGGER:
                    _write_entries_atomic(path, existing[-_MAX_ENTRIES:])
        return entry
    except Exception as exc:
        record_swallowed("verify_ledger", exc, context="record_verification")
        return None


def _entry_matches_target(entry: Dict[str, Any], norm_target: str) -> bool:
    """Strict match: exact normalized rel_path or target. NEVER basename-only."""
    ev_rel = _drop_dot_slash(str(entry.get("rel_path") or ""))
    ev_tgt = _drop_dot_slash(str(entry.get("target") or ""))
    if not norm_target:
        return False
    if ev_rel and ev_rel == norm_target:
        return True
    if ev_tgt and ev_tgt == norm_target:
        return True
    return False


def lookup_latest(
    workspace: str,
    targets: Sequence[str],
    *,
    max_age_sec: float = 24 * 3600.0,
    require_live: bool = True,
) -> Dict[str, Dict[str, Any]]:
    """Return latest fresh, byte-matching verification record per target."""
    if not targets:
        return {}
    repo_root = _norm_root(workspace)
    path = _ws_ledger_path(repo_root)
    with _LOCK:
        entries = _read_entries(path)
    if not entries:
        return {}

    now = time.time()
    norm_map = {_norm_rel(t, repo_root): t for t in targets if t}
    sha_cache: Dict[str, str] = {}
    mtime_cache: Dict[str, float] = {}
    for norm, orig in norm_map.items():
        abs_p = orig if os.path.isabs(orig) else os.path.join(repo_root, norm)
        sha_cache[norm] = file_sha256(abs_p)
        try:
            mtime_cache[norm] = os.path.getmtime(abs_p)
        except OSError:
            mtime_cache[norm] = 0.0

    found: Dict[str, Dict[str, Any]] = {}
    for entry in reversed(entries):
        if len(found) == len(norm_map):
            break
        if entry.get("repo_root") and os.path.realpath(str(entry["repo_root"])) != repo_root:
            continue
        if require_live and not entry.get("live"):
            continue
        ev_ts = _parse_ts(entry.get("timestamp"))
        if ev_ts <= 0 or (now - ev_ts) > max_age_sec:
            continue
        for norm, orig in norm_map.items():
            if orig in found:
                continue
            if not _entry_matches_target(entry, norm):
                continue
            rec_sha = str(entry.get("content_sha256") or "")
            cur_sha = sha_cache.get(norm, "")
            if rec_sha and cur_sha:
                if rec_sha != cur_sha:
                    # File bytes changed since verification -> stale.
                    continue
            elif mtime_cache.get(norm, 0.0) and ev_ts + 1.0 < mtime_cache[norm]:
                continue
            result: Dict[str, Any] = {
                "status": str(entry.get("status") or ("PASSED" if entry.get("passed") else "FAILED")),
                "mode": "recorded",
                "target": str(entry.get("target") or norm),
                "passed": bool(entry.get("passed") is True),
                "timestamp": str(entry.get("timestamp") or ""),
                "source": "verify_ledger",
            }
            if entry.get("statusCode") is not None:
                result["statusCode"] = entry["statusCode"]
            if entry.get("rolledBack"):
                result["rolledBack"] = True
            if rec_sha:
                result["content_sha256"] = rec_sha
            found[orig] = result
    return found


def lookup_cached_verdict(
    workspace: str,
    target_path: str,
    *,
    max_age_sec: float = 3600.0,
    require_live: bool = True,
) -> Optional[Dict[str, Any]]:
    """Return a reusable fresh verdict for one unchanged file, or None."""
    if not target_path:
        return None
    hits = lookup_latest(
        workspace,
        [target_path],
        max_age_sec=max_age_sec,
        require_live=require_live,
    )
    return hits.get(target_path)
