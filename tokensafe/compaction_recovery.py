"""Post-compaction recovery: re-orient the model after a host compaction.

Claude Code (and compatible hosts) emit ``PreCompact``/``PostCompact`` hooks;
other hosts only reveal the event as a prompt shrink in their transcript. Both
paths land here:

* ``mark_pending`` writes a short-lived per-session marker;
* ``build_digest`` reuses the history compactor's orientation digest, adds the
  project's standing decisions and ranked pointers to the dropped turns;
* ``consume_digest`` returns the digest once and clears the marker.

Two sizes share one renderer:

* ``budget="card"`` (what every hook injects) is the *post-compaction restore
  card*: header, a one-line resume instruction, goal/last state/next focus, up
  to two project decisions, the known-good run command and two pointer lines —
  all within ``CARD_MAX_CHARS`` (800 chars, ~200 tokens);
* ``budget="full"`` is the older, explicit-caller digest (1400 chars, five
  pointers) kept for CLI/backwards callers.

Full turns stay in the transcript and are expandable with
``tokensafe recall --id <session>:<index>``.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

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

# The injected restore card: ~200 tokens instead of the old 1.4 KB digest.
CARD_MAX_CHARS = 800
CARD_MAX_POINTERS = 2
CARD_DECISIONS = 2
CARD_DECISION_CHARS = 220
CARD_HEADER = "[TokenSafe Post-Compaction Restore]"
CARD_FIRST_LINE = (
    "Card for the next prompt: resume, do not re-read folded files unless named below."
)
DEFAULT_GOAL = "resume the current task"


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
    cwd: str = "",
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
            "cwd": str(cwd or ""),
            "pending_since_ms": int(time.time() * 1000),
        }
        write_text_atomic(_marker_path(session_id), json.dumps(payload) + "\n")
    except Exception as _ts_exc:
        _ts_record_swallowed('compaction_recovery', _ts_exc)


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
        except Exception as _ts_exc:
            _ts_record_swallowed('compaction_recovery', _ts_exc)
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
        if str(rec.get("type") or "").upper() == "CHECKPOINT":
            return rec
        if str(rec.get("type") or "") == "system" and str(rec.get("subtype") or "") == "compact_boundary":
            return rec
        if rec.get("compactMetadata") or rec.get("compact_metadata"):
            return rec
    return None


def _latest_checkpoint_step(transcript_path: str) -> Optional[int]:
    """Fast tail-first scan for the latest compaction boundary.

    Returns its step index, or its byte offset in the file when the host writes
    no step index. A line number would not do: it is counted from the start of
    the scanned tail, so it changes as the transcript grows.
    """
    if not transcript_path or not os.path.exists(transcript_path):
        return None
    tail_bytes = 131072
    try:
        size = os.path.getsize(transcript_path)
    except OSError:
        return None

    def _scan_lines(lines_iter: Iterable[bytes], offset: int = 0) -> Optional[int]:
        latest: Optional[int] = None
        for raw_bytes in lines_iter:
            idx = offset
            offset += len(raw_bytes)
            raw = raw_bytes.decode("utf-8", errors="replace").strip()
            if not raw:
                continue
            if '"CHECKPOINT"' not in raw and '"compact_boundary"' not in raw and '"compactMetadata"' not in raw and '"compact_metadata"' not in raw:
                continue
            try:
                rec = json.loads(raw)
            except Exception as _ts_exc:
                _ts_record_swallowed('compaction_recovery', _ts_exc)
                continue
            if not isinstance(rec, dict):
                continue
            rtype = str(rec.get("type") or "")
            if (
                rtype.upper() == "CHECKPOINT"
                or (rtype == "system" and str(rec.get("subtype") or "") == "compact_boundary")
                or rec.get("compactMetadata")
                or rec.get("compact_metadata")
            ):
                step_val = rec.get("step_index")
                try:
                    step_int = int(step_val) if step_val is not None else idx
                except (TypeError, ValueError):
                    step_int = idx
                if latest is None or step_int > latest:
                    latest = step_int
        return latest

    try:
        with open(transcript_path, "rb") as fh:
            if size > tail_bytes:
                fh.seek(-tail_bytes, os.SEEK_END)
                fh.readline()
            found = _scan_lines(fh, fh.tell())
        if found is not None or size <= tail_bytes:
            return found
        with open(transcript_path, "rb") as fh:
            return _scan_lines(fh)
    except OSError:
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

        read_order: List[str] = []
        edited_order: List[str] = []
        commands: List[str] = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            try:
                calls = _extract_step_tool_calls(rec)
            except Exception as _ts_exc:
                _ts_record_swallowed('compaction_recovery', _ts_exc)
                continue
            for name, args in calls:
                if name in _READ_TOOLS:
                    path = _arg_value(args, _PATH_KEYS)
                    if path:
                        b = os.path.basename(path)
                        if b in read_order:
                            read_order.remove(b)
                        read_order.append(b)
                elif name in _EDIT_TOOLS:
                    path = _arg_value(args, _PATH_KEYS)
                    if path:
                        b = os.path.basename(path)
                        if b in edited_order:
                            edited_order.remove(b)
                        edited_order.append(b)
                elif name in _COMMAND_TOOLS:
                    command = _arg_value(args, _COMMAND_KEYS)
                    if command:
                        head = command.split()[0] if command.split() else command
                        if head not in commands:
                            commands.append(head)
        read_files = set(read_order)
        edited_files = set(edited_order)
        _text, digest = HistoryCompactor.build_orientation_digest(
            list(records), read_files, edited_files, commands
        )
        if not isinstance(digest, dict):
            return {}
        merged_files = list(reversed(edited_order)) + [
            f for f in reversed(read_order) if f not in edited_files
        ]
        if merged_files:
            digest = dict(digest)
            digest["_files"] = merged_files[:6]
        return digest
    except Exception:
        return {}


def _snippet(text: str, limit: int = POINTER_CHARS) -> str:
    clean = " ".join((text or "").split())
    if len(clean) > limit:
        clean = clean[: limit - 1] + "…"
    return clean


def _project_root(records: Sequence[Dict[str, Any]], cwd: str = "") -> str:
    """Workspace root for project memory, derived the way the hooks record it.

    Hosts store ``cwd``/``workspacePaths`` on transcript records; an explicit
    ``cwd`` (hook payload or the session map) always wins when it exists.
    """
    candidates: List[str] = []
    if str(cwd or "").strip():
        candidates.append(str(cwd).strip())
    for rec in reversed(records):
        if not isinstance(rec, dict):
            continue
        if len(candidates) >= 8:
            break
        for key in ("cwd", "workspace", "workspacePath", "projectPath"):
            value = rec.get(key)
            if isinstance(value, str) and value.strip():
                candidates.append(value.strip())
                break
        for key in ("workspacePaths", "workspaces", "roots"):
            value = rec.get(key)
            if isinstance(value, list) and value and isinstance(value[0], str) and value[0].strip():
                candidates.append(value[0].strip())
                break
    for candidate in candidates:
        try:
            root = os.path.realpath(os.path.abspath(candidate))
        except Exception as _ts_exc:
            _ts_record_swallowed('compaction_recovery', _ts_exc)
            continue
        if os.path.isdir(root):
            return root
    return ""


def _normalized(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def _duplicates_goal(text: str, goal: str) -> bool:
    """A decision that merely restates the orientation goal adds no information."""
    norm_text, norm_goal = _normalized(text), _normalized(goal)
    if not norm_text or not norm_goal:
        return False
    if norm_text == norm_goal:
        return True
    if len(norm_text) < 24:
        return False
    return norm_text in norm_goal or norm_goal in norm_text


def _project_recall(root: str, query: str) -> Dict[str, Any]:
    """Ranked project memory for the card's root; empty on any failure."""
    if not root:
        return {}
    try:
        from tokensafe.project_memory import ProjectMemory

        return ProjectMemory(root).recall(query, limit=3)
    except Exception:
        return {}


def _decision_lines(
    recalled: Dict[str, Any],
    goal: str,
) -> tuple:
    """Up to two non-stale decision lines (manual first), total <= 220 chars."""
    lines: List[str] = []
    used = 0
    for entry in recalled.get("decisions") or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("kind") or "decision") != "decision":
            continue
        # recall() flags staleness for the entries it returns; trust it.
        if entry.get("stale"):
            continue
        text = " ".join(str(entry.get("text") or "").split())
        if not text or _duplicates_goal(text, goal):
            continue
        files = [str(item) for item in (entry.get("files") or []) if str(item or "").strip()][:3]
        line = f"- {text}" + (f" (files: {', '.join(files)})" if files else "")
        room = CARD_DECISION_CHARS - used
        if room <= 8:
            break
        if len(line) > room:
            line = line[: room - 1] + "…"
        lines.append(line)
        used += len(line) + 1
        if len(lines) >= CARD_DECISIONS:
            break
    return lines, len(lines)


def _pending_lines(recalled: Dict[str, Any], goal: str) -> List[str]:
    """Up to two open items (pending candidates / unresolved work), total <= 200 chars."""
    lines: List[str] = []
    used = 0
    for entry in recalled.get("pending") or []:
        if isinstance(entry, dict):
            text = " ".join(str(entry.get("text") or "").split())
        elif isinstance(entry, str):
            text = " ".join(entry.split())
        else:
            continue
        if not text or _duplicates_goal(text, goal):
            continue
        if any(text in seen for seen in lines):
            continue
        line = f"- Open: {text}"
        room = 200 - used
        if room <= 8:
            break
        if len(line) > room:
            line = line[: room - 1] + "…"
        lines.append(line)
        used += len(line) + 1
        if len(lines) >= 2:
            break
    return lines


def _run_line(recalled: Dict[str, Any]) -> str:
    """The known-good test/build command, one line."""
    preferred = recalled.get("preferred") if isinstance(recalled.get("preferred"), dict) else {}
    command = str((preferred or {}).get("test") or (preferred or {}).get("build") or "")
    if not command:
        for entry in recalled.get("commands") or []:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("kind") or "") in ("test", "build") and int(entry.get("ok") or 0) > 0:
                command = str(entry.get("cmd") or "")
                if command:
                    break
    command = " ".join(command.split())[:120]
    return f"Run: {command}" if command else ""


def _build_digest(
    transcript_path: str,
    agent: str = "",
    max_chars: int = DEFAULT_MAX_CHARS,
    budget: str = "full",
    cwd: str = "",
) -> Optional[tuple]:
    """``(text, stats)`` for the recovery digest, or None when there is nothing.

    ``budget="card"`` is the hook-injected restore card; ``"full"`` keeps the
    older explicit-caller shape (wider char budget, five pointers).
    """
    card = str(budget or "").strip().lower() == "card"
    if card:
        max_chars = min(max(1, int(max_chars or CARD_MAX_CHARS)), CARD_MAX_CHARS)
    pointer_limit = CARD_MAX_POINTERS if card else MAX_POINTERS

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
    if boundary is None and not orientation:
        # No compaction event and no orientation to restore: nothing to say.
        return None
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

    ranked = rank_turns(query, candidates, limit=pointer_limit) if candidates else []
    if not orientation and not ranked:
        return None

    root = _project_root(records, cwd)
    recalled = _project_recall(root, query)
    decision_lines, decisions_count = _decision_lines(recalled, goal)
    run_line = _run_line(recalled)

    lines: List[str] = [CARD_HEADER, CARD_FIRST_LINE]
    if orientation:
        lines.append(f"Goal: {goal or DEFAULT_GOAL}")
        lines.append(f"Last state: {orientation.get('last_state') or 'previous turns folded'}")
        lines.append(f"Next focus: {focus or 'continue without re-reading folded files'}")
        known_files = orientation.get("_files") or []
        if known_files:
            files_line = f"Files already read/edited: {', '.join(known_files[:6])}"
            if sum(len(p) + 1 for p in lines) + len(files_line) + 1 <= max_chars - 120:
                lines.append(files_line)
    lines.extend(decision_lines)
    lines.extend(_pending_lines(recalled, goal))
    if run_line:
        lines.append(run_line)

    pointers = 0
    if ranked:
        norm_goal = " ".join((goal or "").split()).lower()
        filtered_ranked = []
        for _score, turn in ranked:
            norm_turn = " ".join(str(turn.text or turn.tool_text or "").split()).lower()
            if norm_goal and len(norm_goal) >= 16 and norm_goal in norm_turn:
                continue
            filtered_ranked.append((_score, turn))
        if filtered_ranked:
            lines.append("Dropped context (expand one with tokensafe recall --id <session>:<index>):")
            used = sum(len(part) + 1 for part in lines)
            for _score, turn in filtered_ranked[:pointer_limit]:
                line = f"- [{turn.role} #{turn.index}] {_snippet(turn.text or turn.tool_text)} (id {turn.key})"
                if used + len(line) + 1 > max_chars:
                    break
                lines.append(line)
                used += len(line) + 1
                pointers += 1
    text = "\n".join(lines)[:max_chars]
    return text, {
        "decisions": decisions_count,
        "pointers": pointers,
        "root": root,
        "goal": goal,
        "budget": "card" if card else "full",
    }


def build_digest(
    transcript_path: str,
    agent: str = "",
    max_chars: int = DEFAULT_MAX_CHARS,
    budget: str = "full",
    cwd: str = "",
) -> Optional[str]:
    """Orientation + project decisions + pointers to the turns the compaction dropped.

    Old positional callers (``build_digest(path, agent, max_chars)``) keep the
    full 1400-char shape; hooks call with ``budget="card"`` for the 800-char
    restore card.
    """
    built = _build_digest(
        transcript_path, agent=agent, max_chars=max_chars, budget=budget, cwd=cwd
    )
    return built[0] if built else None


def _served_state(session_id: str) -> Dict[str, Any]:
    """What the last card knew: newest boundary seen, and whether it went out
    before the host had written the boundary of its own compaction."""
    from tokensafe.metrics import MetricsTracker

    tracker = MetricsTracker()
    state: Dict[str, Any] = {"step": None, "awaiting": False, "served_ms": 0}
    card_id = seen_id = 0
    for kind in ("COMPACTION_RECOVERY", "COMPACTION_BOUNDARY"):
        rec = tracker.get_last_event(session_id, kind)
        if not isinstance(rec, dict):
            continue
        details = rec.get("details") or {}
        if isinstance(details, str):
            details = json.loads(details)
        step = details.get("boundary_step")
        if step is not None:
            state["step"] = max(int(step), int(state["step"] or 0))
        if kind == "COMPACTION_RECOVERY":
            card_id = int(rec.get("id") or 0)
            state["awaiting"] = bool(details.get("awaiting_boundary"))
            state["served_ms"] = int(details.get("served_ms") or 0)
        else:
            seen_id = int(rec.get("id") or 0)
    if seen_id > card_id:
        state["awaiting"] = False
    return state


def consume_digest(
    session_id: str,
    transcript_path: str = "",
    agent: str = "",
    cwd: str = "",
) -> Optional[str]:
    """Build the restore card for a pending compaction once, then clear the marker."""
    marker = take_pending(session_id)
    path = str((marker or {}).get("transcript_path") or transcript_path or "")
    cp_step = _latest_checkpoint_step(path) if path else None
    if marker is None and (cp_step is None or not session_id):
        return None
    served: Dict[str, Any] = {}
    if session_id:
        try:
            served = _served_state(session_id)
        except Exception as _ts_exc:
            _ts_record_swallowed('compaction_recovery', _ts_exc)
    if (marker is None or marker.get("reason") == "context_drop"):
        prev_step = served.get("step")
        if cp_step is not None and prev_step is not None and int(prev_step) >= int(cp_step):
            return None
        if served.get("awaiting"):
            # The card went out before the host wrote this boundary, or before the
            # smaller prompt was measured: same compaction, already restored.
            if cp_step is not None:
                try:
                    from tokensafe.metrics import MetricsTracker

                    MetricsTracker().record_event(
                        session_id=session_id,
                        event_type="COMPACTION_BOUNDARY",
                        original_tokens=0,
                        optimized_tokens=0,
                        details={"boundary_step": int(cp_step)},
                    )
                except Exception as _ts_exc:
                    _ts_record_swallowed('compaction_recovery', _ts_exc)
                return None
            if time.time() * 1000 - int(served.get("served_ms") or 0) <= MARKER_TTL_SECONDS * 1000:
                return None
    if not path:
        return None
    root = str(cwd or (marker or {}).get("cwd") or "")
    if not root:
        # Every hook path calls remember_session(..., cwd) before this point.
        try:
            from tokensafe.transcript_recall import lookup_session

            info = lookup_session(session_id) or {}
            root = str(info.get("cwd") or "")
        except Exception:
            root = ""
    built = _build_digest(path, agent=str((marker or {}).get("agent") or agent or ""), budget="card", cwd=root)
    if not built:
        return None
    digest, stats = built
    if not digest:
        return None
    try:
        from tokensafe.metrics import MetricsTracker

        tracker = MetricsTracker()
        details: Dict[str, Any] = {
            "agent": (marker or {}).get("agent") or agent,
            "reason": (marker or {}).get("reason") or ("checkpoint" if marker is None else ""),
            "chars": len(digest),
            "decisions": int(stats.get("decisions") or 0),
            "tokens_est": len(digest) // 4,
            "served_ms": int(time.time() * 1000),
            "awaiting_boundary": cp_step is None or int(served.get("step") or -1) >= int(cp_step),
        }
        if cp_step is not None:
            details["boundary_step"] = int(cp_step)
        tracker.record_event(
            session_id=session_id,
            event_type="COMPACTION_RECOVERY",
            original_tokens=0,
            optimized_tokens=0,
            details=details,
        )
    except Exception as _ts_exc:
        _ts_record_swallowed('compaction_recovery', _ts_exc)
    return digest
