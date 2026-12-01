"""Post-compaction recovery: re-orient the model after a host compaction.

Claude Code (and compatible hosts) emit ``PreCompact``/``PostCompact`` hooks;
other hosts only reveal the event as a prompt shrink in their transcript. Both
paths land here:

* ``mark_pending`` writes a short-lived per-session marker;
* ``build_digest`` reuses the history compactor's orientation digest and adds
  ranked pointers to the turns the compaction dropped;
* ``consume_digest`` returns the digest once and clears the marker.

The digest is deliberately tiny (<= ~1.4 KB): five one-line pointers plus the
three-line orientation digest. Full turns stay in the transcript and are
expandable with ``tokensafe recall --id <session>:<index>``.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence

from tokensafe.paths import resolve_data_dir

MARKER_TTL_SECONDS = 900
DEFAULT_MAX_CHARS = 1400
MAX_POINTERS = 5
POINTER_CHARS = 130


def _marker_dir() -> str:
    return os.path.join(resolve_data_dir(), "compaction_pending")


def _marker_path(session_id: str) -> str:
    key = hashlib.sha256(str(session_id or "default").encode("utf-8")).hexdigest()[:16]
    return os.path.join(_marker_dir(), f"{key}.json")


def mark_pending(
    session_id: str,
    transcript_path: str = "",
    agent: str = "",
    reason: str = "",
) -> None:
    """Arm a one-shot recovery digest for the session (best-effort)."""
    if not session_id:
        return
    try:
        from tokensafe.atomic_io import write_text_atomic

        os.makedirs(_marker_dir(), exist_ok=True)
        payload = {
            "session_id": str(session_id),
            "transcript_path": str(transcript_path or ""),
            "agent": str(agent or ""),
            "reason": str(reason or ""),
            "pending_since_ms": int(time.time() * 1000),
        }
        write_text_atomic(_marker_path(session_id), json.dumps(payload) + "\n")
    except Exception:
        pass


def read_pending(session_id: str) -> Optional[Dict[str, Any]]:
    """Read a fresh marker without consuming it."""
    if not session_id:
        return None
    path = _marker_path(session_id)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    age = time.time() - (int(payload.get("pending_since_ms") or 0) / 1000.0)
    if age < 0 or age > MARKER_TTL_SECONDS:
        try:
            os.unlink(path)
        except OSError:
            pass
        return None
    return payload


def take_pending(session_id: str) -> Optional[Dict[str, Any]]:
    """Consume a fresh marker; a stale marker is discarded."""
    payload = read_pending(session_id)
    if payload is None:
        return None
    try:
        os.unlink(_marker_path(session_id))
    except OSError:
        pass
    return payload


def sweep_stale(now: Optional[float] = None) -> int:
    """Drop markers left behind by sessions that ended between Pre/PostCompact."""
    current = now if now is not None else time.time()
    removed = 0
    try:
        names = os.listdir(_marker_dir())
    except OSError:
        return 0
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(_marker_dir(), name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            age = current - (int(payload.get("pending_since_ms") or 0) / 1000.0)
            if age <= MARKER_TTL_SECONDS:
                continue
        except Exception:
            pass
        try:
            os.unlink(path)
            removed += 1
        except OSError:
            pass
    return removed


# ---------------------------------------------------------------------------
# digest
# ---------------------------------------------------------------------------


def _flatten_ids(value: Any) -> Iterable[str]:
    """Collect uuid/id strings from a preservedMessages-shaped value."""
    if isinstance(value, str):
        yield value
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _flatten_ids(item)
        return
    if isinstance(value, dict):
        for key in ("uuid", "id", "messageId", "message_id", "turn_id"):
            item = value.get(key)
            if isinstance(item, str) and item:
                yield item
        # The caller only passes preserved*-shaped values, so every nested
        # string/list is part of the preserved set (e.g. {"allUuids": [...]}).
        for item in value.values():
            yield from _flatten_ids(item)


def _boundary(records: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for rec in reversed(records):
        if not isinstance(rec, dict):
            continue
        if str(rec.get("type") or "") == "system" and str(rec.get("subtype") or "") == "compact_boundary":
            return rec
        if rec.get("compactMetadata") or rec.get("compact_metadata"):
            return rec
    return None


def _preserved_ids(boundary: Optional[Dict[str, Any]]) -> set:
    if not boundary:
        return set()
    ids: set = set()
    for key, value in boundary.items():
        if "preserved" in str(key).lower():
            ids.update(_flatten_ids(value))
    meta = boundary.get("compactMetadata") or boundary.get("compact_metadata") or {}
    if isinstance(meta, dict):
        for key, value in meta.items():
            if "preserved" in str(key).lower():
                ids.update(_flatten_ids(value))
    return ids


def _orientation(records: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    """Three-line orientation digest from the shared history compactor."""
    try:
        from tokensafe.history_compactor import (
            HistoryCompactor,
            _COMMAND_KEYS,
            _COMMAND_TOOLS,
            _EDIT_TOOLS,
            _PATH_KEYS,
            _READ_TOOLS,
            _arg_value,
            _extract_step_tool_calls,
        )

        read_files, edited_files, commands = set(), set(), []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            try:
                calls = _extract_step_tool_calls(rec)
            except Exception:
                continue
            for name, args in calls:
                if name in _READ_TOOLS:
                    path = _arg_value(args, _PATH_KEYS)
                    if path:
                        read_files.add(os.path.basename(path))
                elif name in _EDIT_TOOLS:
                    path = _arg_value(args, _PATH_KEYS)
                    if path:
                        edited_files.add(os.path.basename(path))
                elif name in _COMMAND_TOOLS:
                    command = _arg_value(args, _COMMAND_KEYS)
                    if command:
                        head = command.split()[0] if command.split() else command
                        if head not in commands:
                            commands.append(head)
        _text, digest = HistoryCompactor.build_orientation_digest(
            list(records), read_files, edited_files, commands
        )
        return digest if isinstance(digest, dict) else {}
    except Exception:
        return {}


def _snippet(text: str, limit: int = POINTER_CHARS) -> str:
    clean = " ".join((text or "").split())
    if len(clean) > limit:
        clean = clean[: limit - 1] + "…"
    return clean


def build_digest(
    transcript_path: str,
    agent: str = "",
    max_chars: int = DEFAULT_MAX_CHARS,
) -> Optional[str]:
    """Orientation digest + pointers to the turns the last compaction dropped."""
    if not transcript_path or not os.path.exists(transcript_path):
        return None
    from tokensafe.transcript_recall import read_records, rank_turns, turns_from_records

    try:
        records = read_records(transcript_path)
    except Exception:
        return None
    if not records:
        return None

    boundary = _boundary(records)
    preserved = _preserved_ids(boundary)
    boundary_index = int((boundary or {}).get("_record_index") or len(records))
    turns = list(turns_from_records(records, transcript_path, agent))
    if not turns:
        return None

    if boundary is not None:
        candidates = [
            turn for turn in turns
            if turn.record_index < boundary_index
            and (not turn.uuid or turn.uuid not in preserved)
            and turn.key not in preserved
        ][-200:]
    else:
        candidates = turns[-40:]

    orientation = _orientation(records)
    goal = str(orientation.get("active_goal") or "")
    focus = str(orientation.get("next_focus") or "")
    last_user = ""
    first_user = ""
    for turn in turns:
        if turn.role == "user" and turn.text:
            first_user = turn.text
            break
    for turn in reversed(turns):
        if turn.role == "user" and turn.text:
            last_user = turn.text
            break
    # Both the original task and the newest instruction are query terms: the
    # compaction usually drops the earlier goal, which is exactly what must
    # survive.
    query = " ".join(part for part in (goal, focus, first_user[:400], last_user[:400]) if part)

    ranked = rank_turns(query, candidates, limit=MAX_POINTERS) if candidates else []
    lines: List[str] = ["[TokenSafe Post-Compaction Recovery]"]
    if orientation:
        lines.append(f"Goal: {goal or 'resume the current task'}")
        lines.append(f"Last state: {orientation.get('last_state') or 'previous turns folded'}")
        lines.append(f"Next focus: {focus or 'continue without re-reading folded files'}")
    if ranked:
        lines.append("Dropped context (expand one with tokensafe recall --id <session>:<index>):")
        for _score, turn in ranked:
            line = f"- [{turn.role} #{turn.index}] {_snippet(turn.text or turn.tool_text)} (id {turn.key})"
            if sum(len(part) + 1 for part in lines) + len(line) > max_chars - 40:
                break
            lines.append(line)
    elif not orientation:
        return None
    return "\n".join(lines)[:max_chars]


def consume_digest(
    session_id: str,
    transcript_path: str = "",
    agent: str = "",
) -> Optional[str]:
    """Build the digest for a pending compaction once, then clear the marker."""
    marker = take_pending(session_id)
    if marker is None:
        # One-shot: a PostCompact that repeats (or fires without PreCompact)
        # must not re-inject the same pointers every turn.
        return None
    path = str(marker.get("transcript_path") or transcript_path or "")
    if not path:
        return None
    digest = build_digest(path, str((marker or {}).get("agent") or agent or ""))
    if digest:
        try:
            from tokensafe.metrics import MetricsTracker

            tracker = MetricsTracker()
            tracker.record_event(
                session_id=session_id,
                event_type="COMPACTION_RECOVERY",
                original_tokens=0,
                optimized_tokens=0,
                details={
                    "agent": (marker or {}).get("agent") or agent,
                    "reason": (marker or {}).get("reason") or "",
                    "chars": len(digest),
                },
            )
        except Exception:
            pass
    return digest
