"""Shared Context Bus — step 1: a per-project, machine-local fact stream.

``project_memory.ProjectMemory`` already keeps durable decisions per project on
disk, shared by every agent on this machine. What it does not carry is the
*in-flight* signal: "another session/subagent just changed these files", "this
endpoint was verified against the live runtime", "the failing command is X".
Those facts go stale, so they belong on a bus with a TTL, not in long-term
memory.

Storage: ``~/.tokensafe/data/projects/<sha256(realpath(root))[:16]>/context_bus.jsonl``
— one JSON object per line, append-only, pruned on write (expired entries and a
hard cap of ``MAX_ENTRIES``), text redacted through ``secret_redactor`` and
truncated to ``MAX_TEXT_CHARS``. Machine-local by construction: nothing is ever
written into the workspace, so the bus cannot leak through a commit.

Step 1 scope: publish/read/digest primitives plus wiring into
``session_context(action='remember'|'recall')`` so any agent session in the same
workspace sees what the others recorded. Cross-agent hooks (SessionStart /
SubagentStart digest injection) build on this in step 2.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional

from tokensafe.atomic_io import write_text_atomic
from tokensafe.paths import resolve_data_dir

BUS_SCHEMA_VERSION = 1
BUS_FILENAME = "context_bus.jsonl"
MAX_ENTRIES = 200
MAX_TEXT_CHARS = 400
MAX_FILES = 10
DEFAULT_TTL_SECONDS = 12 * 3600
_KINDS = ("decision", "note", "preference", "change", "verify")


def _project_key(root: str) -> str:
    import hashlib

    return hashlib.sha256(os.path.realpath(os.path.abspath(root or ".")).encode("utf-8")).hexdigest()[:16]


def bus_path(root: str) -> str:
    return os.path.join(resolve_data_dir(), "projects", _project_key(root), BUS_FILENAME)


def _redact(text: str) -> str:
    try:
        from tokensafe.secret_redactor import SecretRedactor

        cleaned, _count, _kinds = SecretRedactor.redact_text(text)
        return cleaned
    except Exception:
        return text


def _read_lines(path: str) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    entries.append(item)
    except OSError:
        return []
    return entries


def _prune(entries: List[Dict[str, Any]], now: float) -> List[Dict[str, Any]]:
    live = [e for e in entries if float(e.get("expires_at") or 0) > now]
    if len(live) > MAX_ENTRIES:
        live = live[-MAX_ENTRIES:]
    return live


def _write_lines(path: str, entries: List[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    body = "".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n" for e in entries)
    write_text_atomic(path, body)


def publish(
    root: str,
    text: str,
    *,
    kind: str = "note",
    author: str = "agent",
    session_id: str = "",
    files: Optional[List[str]] = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Append one bounded fact to the project's bus; returns the stored entry.

    Empty text stores nothing and returns ``None``. ``kind`` outside the known
    set falls back to ``note``.
    """
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return None
    clean = _redact(clean)
    if len(clean) > MAX_TEXT_CHARS:
        clean = clean[: MAX_TEXT_CHARS - 1].rstrip() + "…"
    kind_norm = str(kind or "").strip().lower()
    if kind_norm not in _KINDS:
        kind_norm = "note"
    rel_files: List[str] = []
    if isinstance(files, list):
        for f in files[:MAX_FILES]:
            s = str(f or "").strip()
            if s:
                rel_files.append(s)
    ts = float(now if now is not None else time.time())
    entry: Dict[str, Any] = {
        "version": BUS_SCHEMA_VERSION,
        "id": uuid.uuid4().hex[:12],
        "ts": ts,
        "expires_at": ts + max(60, int(ttl_seconds or DEFAULT_TTL_SECONDS)),
        "kind": kind_norm,
        "author": str(author or "agent")[:32],
        "session_id": str(session_id or "")[:64],
        "text": clean,
        "files": rel_files,
    }
    path = bus_path(root)
    entries = _prune(_read_lines(path), ts)
    entries.append(entry)
    _write_lines(path, entries)
    return entry


def recent(
    root: str,
    *,
    limit: int = 10,
    query: str = "",
    exclude_session: str = "",
    now: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Live entries for this project, newest first, optionally filtered by query."""
    ts = float(now if now is not None else time.time())
    q = str(query or "").strip().lower()
    ex = str(exclude_session or "").strip()
    out: List[Dict[str, Any]] = []
    for e in reversed(_prune(_read_lines(bus_path(root)), ts)):
        if ex and str(e.get("session_id") or "") == ex:
            continue
        if q:
            hay = " ".join([str(e.get("text") or ""), str(e.get("kind") or ""), " ".join(e.get("files") or [])]).lower()
            if q not in hay:
                continue
        out.append(e)
        if len(out) >= max(1, int(limit or 10)):
            break
    return out


def digest(
    root: str,
    *,
    limit: int = 5,
    exclude_session: str = "",
    now: Optional[float] = None,
) -> str:
    """One-line-per-entry digest for briefs; empty string when the bus is quiet."""
    entries = recent(root, limit=limit, exclude_session=exclude_session, now=now)
    if not entries:
        return ""
    lines = []
    for e in entries:
        files = ", ".join(e.get("files") or [])
        suffix = f" ({files})" if files else ""
        lines.append(f"- [{e.get('kind')}] {e.get('author') or 'agent'}: {e.get('text')}{suffix}")
    return "\n".join(lines)
