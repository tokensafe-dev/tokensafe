"""Automatic local cross-session handoff extraction and staleness-aware summary.

Extracts a bounded, secret-redacted handoff (goal, edited files with mtime
fingerprints, decisions, open TODOs, resolved errors) from a finished or
pre-compaction session transcript using pure Python stdlib heuristics.

Storage: ``~/.tokensafe/data/projects/<sha256(realpath(root))[:16]>/handoffs.json``
Nothing is ever written inside the workspace repository.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tokensafe.atomic_io import write_text_atomic
from tokensafe.paths import resolve_data_dir
from tokensafe.project_memory import ProjectMemory, _legacy_project_key, _redact, project_key

HANDOFF_SCHEMA_VERSION = 1
MAX_HANDOFFS = 15
MAX_FILES_EDITED = 10
MAX_DECISIONS_PER_HANDOFF = 3
MAX_TODOS_PER_HANDOFF = 3
MAX_ERRORS_PER_HANDOFF = 2
DEFAULT_STALE_DAYS = 7


def handoffs_path(root: str) -> str:
    return os.path.join(resolve_data_dir(), "projects", project_key(root), "handoffs.json")


def _empty() -> Dict[str, Any]:
    return {
        "version": HANDOFF_SCHEMA_VERSION,
        "updated_at": 0.0,
        "handoffs": [],
    }


def _load(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            return _empty()
    except (OSError, ValueError):
        return _empty()
    base = _empty()
    base["version"] = data.get("version", HANDOFF_SCHEMA_VERSION)
    base["updated_at"] = float(data.get("updated_at") or 0.0)
    handoffs = data.get("handoffs")
    base["handoffs"] = handoffs if isinstance(handoffs, list) else []
    return base


def _save(path: str, data: Dict[str, Any]) -> None:
    data["version"] = HANDOFF_SCHEMA_VERSION
    data["updated_at"] = time.time()
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _clip(text: str, limit: int) -> str:
    clean = _redact(" ".join(str(text or "").split()))
    if len(clean) > limit:
        return clean[: max(1, limit - 1)] + "…"
    return clean


def _read_git_head(root: str) -> str:
    """Best-effort short git HEAD SHA via .git files only (zero subprocesses)."""
    cur = os.path.realpath(os.path.abspath(root))
    for _ in range(5):
        git_dir = os.path.join(cur, ".git")
        if os.path.isfile(git_dir):
            try:
                with open(git_dir, "r", encoding="utf-8", errors="replace") as gf:
                    ptr = gf.readline().strip()
                if ptr.startswith("gitdir:"):
                    git_dir = os.path.abspath(os.path.join(cur, ptr.split(":", 1)[1].strip()))
            except OSError:
                return ""
        head_file = os.path.join(git_dir, "HEAD")
        if os.path.isfile(head_file):
            try:
                with open(head_file, "r", encoding="utf-8", errors="replace") as fh:
                    head = fh.readline().strip()
                if head.startswith("ref:"):
                    ref = head.split(":", 1)[1].strip()
                    ref_file = os.path.join(git_dir, *ref.split("/"))
                    if os.path.isfile(ref_file):
                        with open(ref_file, "r", encoding="utf-8", errors="replace") as rfh:
                            return rfh.readline().strip()[:12]
                    return ref.split("/")[-1][:32]
                return head[:12]
            except OSError:
                return ""
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ""


def _transcript_root(transcript_path: str) -> str:
    if not transcript_path:
        return ""
    try:
        from tokensafe.transcript_recall import _transcript_cwd

        return _transcript_cwd(transcript_path)
    except Exception:
        return ""


def _resolve_root(cwd: str, transcript_path: str) -> str:
    """The session transcript's own root wins over the hook argument."""
    for candidate in (_transcript_root(transcript_path), str(cwd or "").strip()):
        if not candidate:
            continue
        real = os.path.realpath(os.path.abspath(candidate))
        if os.path.isdir(real):
            return real
    return ""


def _collect_edited_files(records: Sequence[Dict[str, Any]], root: str) -> List[Dict[str, Any]]:
    try:
        from tokensafe.history_compactor import _EDIT_TOOLS, _extract_step_tool_calls, tool_edit_paths
    except Exception:
        return []

    seen: Dict[str, Dict[str, Any]] = {}
    root_real = os.path.realpath(root)
    for rec in records:
        if not isinstance(rec, dict):
            continue
        try:
            calls = _extract_step_tool_calls(rec)
        except Exception as _ts_exc:
            _ts_record_swallowed('session_handoff', _ts_exc)
            continue
        for name, args in calls:
            if name not in _EDIT_TOOLS:
                continue
            for raw_path in tool_edit_paths(args):
                abs_path = raw_path if os.path.isabs(raw_path) else os.path.join(root_real, raw_path)
                real_path = os.path.realpath(abs_path)
                if not os.path.isfile(real_path):
                    continue
                if real_path.startswith(root_real + os.sep):
                    rel_path = os.path.relpath(real_path, root_real)
                else:
                    rel_path = raw_path
                rel_path = _redact(rel_path)[:200]
                try:
                    mtime = os.path.getmtime(real_path)
                except OSError:
                    continue
                seen[rel_path] = {"path": rel_path, "mtime": mtime}

    items = list(seen.values())
    return items[-MAX_FILES_EDITED:]


_META_NOISE_PREFIXES = ("created at:", "completed at:", "step_index", "[{")


def _is_metadata_noise(text: str) -> bool:
    """True for tool-result metadata blobs (Created At / Completed At headers)."""
    head = str(text or "").lstrip()[:40].lower()
    return head.startswith(_META_NOISE_PREFIXES)


def _snippet_around(text: str, start: int, end: int, limit: int) -> str:
    """Window around a regex hit, not the head of a multi-KB tool blob."""
    window = 70
    left = max(0, start - window)
    right = min(len(text), end + window)
    piece = " ".join(text[left:right].split())
    if left > 0:
        piece = "..." + piece
    return _clip(piece, limit)


def _memory_worthy(text: str) -> bool:
    """Delegates to the one noise predicate shared with project memory."""
    from tokensafe.project_memory import is_noise_text

    return not is_noise_text(text)


def _extract_user_constraints(turns: Sequence[Any]) -> List[Dict[str, str]]:
    """The human's constraints — the only place a real "why" can come from.

    Assistant prose explains which shape was chosen; the user's rejection or
    rule is why it was chosen at all. One per session, stored verbatim.
    """
    from tokensafe.transcript_recall import _CONSTRAINT_RE

    found: List[Dict[str, str]] = []
    for turn in turns:
        if not getattr(turn, "is_constraint", False):
            continue
        text = " ".join(_user_request_text(str(getattr(turn, "text", "") or "")).split()).strip()
        if len(text.split()) < 5 or not _CONSTRAINT_RE.search(text):
            continue
        if not _memory_worthy(text):
            continue
        found.append({"text": _clip(text, 300), "id": str(getattr(turn, "key", "") or "")})
    return found[-1:]


def _user_request_text(text: str) -> str:
    """Antigravity wraps user input in <USER_REQUEST>; store the inner words only.

    The surrounding <ADDITIONAL_METADATA> block carries harness text that can
    match a constraint keyword without the human saying anything.
    """
    match = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.DOTALL | re.IGNORECASE)
    return match.group(1) if match else text


def _extract_highlights(turns: Sequence[Any]) -> Tuple[List[Dict[str, str]], List[Dict[str, str]], List[Dict[str, str]]]:
    from tokensafe.transcript_recall import _DECISION_RE, _ERROR_RE, _TODO_RE

    decisions: List[Dict[str, str]] = []
    todos: List[Dict[str, str]] = []
    resolved_errors: List[Dict[str, str]] = []

    seen_text: set = set()
    last_non_error_idx = -1
    for idx, turn in enumerate(turns):
        head = str(getattr(turn, "text", "") or "").strip()
        if head and _is_metadata_noise(head):
            continue
        if not getattr(turn, "is_error", False) and (head or getattr(turn, "tool_text", "")):
            last_non_error_idx = idx

    for idx, turn in enumerate(turns):
        text = str(getattr(turn, "text", "") or "").strip()
        tool_text = str(getattr(turn, "tool_text", "") or "").strip()
        key = str(getattr(turn, "key", "") or "")
        role = str(getattr(turn, "role", "") or "")
        prose = bool(text) and not _is_metadata_noise(text)

        # Decisions and TODOs are only trusted from assistant prose: tool results
        # and read file bodies match the same keywords (code says "chosen",
        # "Exception", "TODO") without stating anything about the session.
        if role == "assistant" and prose:
            if getattr(turn, "is_decision", False) and len(text) >= 20:
                hit = _DECISION_RE.search(text)
                snippet = _snippet_around(text, hit.start(), hit.end(), 140) if hit else _clip(text, 140)
                norm = snippet.lower()
                if norm not in seen_text:
                    seen_text.add(norm)
                    decisions.append({"text": snippet, "id": key})

            if getattr(turn, "is_todo", False) and len(text) >= 12:
                hit = _TODO_RE.search(text)
                snippet = _snippet_around(text, hit.start(), hit.end(), 140) if hit else _clip(text, 140)
                norm = snippet.lower()
                if norm not in seen_text:
                    seen_text.add(norm)
                    todos.append({"text": snippet, "id": key})

        if getattr(turn, "is_error", False) and idx < last_non_error_idx:
            raw_err = text if prose else tool_text
            if raw_err and not _is_metadata_noise(raw_err):
                hit = _ERROR_RE.search(raw_err)
                snippet = _snippet_around(raw_err, hit.start(), hit.end(), 120) if hit else _clip(raw_err, 120)
                norm = snippet.lower()
                if norm not in seen_text:
                    seen_text.add(norm)
                    resolved_errors.append({"text": snippet, "id": key})

    return (
        decisions[-MAX_DECISIONS_PER_HANDOFF:],
        todos[-MAX_TODOS_PER_HANDOFF:],
        resolved_errors[-MAX_ERRORS_PER_HANDOFF:],
    )


def extract_and_save(
    session_id: str,
    transcript_path: str,
    agent: str = "",
    cwd: str = "",
) -> Optional[Dict[str, Any]]:
    """Extract a compact session handoff from ``transcript_path`` and store it locally.

    Incremental by file size/mtime + record count so repeated Stop hooks skip
    unchanged transcripts in sub-millisecond time. Fail-open on I/O errors.
    """
    sid = str(session_id or "").strip()
    tp = str(transcript_path or "").strip()
    if not sid or not tp or not os.path.isfile(tp):
        return None

    root = _resolve_root(cwd, tp)
    if not root:
        return None

    try:
        st = os.stat(tp)
    except OSError:
        return None

    store_path = handoffs_path(root)
    data = _load(store_path)
    existing = next((h for h in data["handoffs"] if str(h.get("session_id") or "") == sid), None)
    if existing and (
        existing.get("source_mtime") == st.st_mtime
        and existing.get("source_size") == st.st_size
    ):
        return existing

    from tokensafe.compaction_recovery import _orientation
    from tokensafe.transcript_recall import read_records, turns_from_records

    records = read_records(tp)
    if not records:
        return None
    if existing and int(existing.get("record_count") or 0) == len(records):
        return existing

    turns = list(turns_from_records(records, tp, agent))
    if not turns:
        return None

    orientation = _orientation(records)
    first_user = next((t.text for t in turns if t.role == "user" and t.text), "")
    goal = _clip(orientation.get("active_goal") or first_user, 140)
    last_state = _clip(orientation.get("last_state") or "", 140)
    next_focus = _clip(orientation.get("next_focus") or "", 140)
    files_edited = _collect_edited_files(records, root)
    decisions, open_todos, resolved_errors = _extract_highlights(turns)
    constraints = _extract_user_constraints(turns)

    if not any((goal, files_edited, decisions, open_todos, next_focus)):
        return None

    prior_promoted = [
        str(text) for text in (existing or {}).get("promoted_constraints") or []
        if isinstance(text, str) and text.strip()
    ]

    handoff: Dict[str, Any] = {
        "session_id": sid,
        "agent": str(agent or "")[:32],
        "ts": time.time(),
        "cwd": root,
        "git_head": _read_git_head(root),
        "record_count": len(records),
        "turn_count": len(turns),
        "source_mtime": st.st_mtime,
        "source_size": st.st_size,
        "goal": goal,
        "last_state": last_state,
        "next_focus": next_focus,
        "files_edited": files_edited,
        "decisions": decisions,
        "open_todos": open_todos,
        "resolved_errors": resolved_errors,
        "promoted_constraints": prior_promoted,
    }

    try:
        from tokensafe.memory_guard import verify_literal_provenance

        mem = ProjectMemory(root)
        file_list = [str(item.get("path") or "") for item in files_edited[:5] if item.get("path")]
        source_texts = [t.text for t in turns if getattr(t, "text", "")] + [
            t.tool_text for t in turns if getattr(t, "tool_text", "")
        ]
        # A user constraint is a real "why": verbatim, one per session. A
        # growing transcript re-runs this extraction on every Stop, so a
        # constraint already promoted for this session is skipped — otherwise
        # every re-run counts as a fresh "repeat" in memory stats.
        promoted_norms = {" ".join(text.split()).lower() for text in prior_promoted}
        for item in constraints:
            norm = " ".join(item["text"].split()).lower()
            if norm in promoted_norms:
                continue
            mem.remember(
                "decision",
                item["text"],
                files=file_list,
                source="auto_stop",
                author="user",
                source_texts=source_texts,
            )
            prior_promoted.append(item["text"])
            promoted_norms.add(norm)
        handoff["promoted_constraints"] = prior_promoted
        # The agent's own reading is queued for confirmation, never auto-stored,
        # and must keep hard literals grounded in the session source texts.
        for item in [d for d in decisions if _memory_worthy(d["text"])][:1]:
            if source_texts and not verify_literal_provenance(item["text"], source_texts).get("ok"):
                continue
            mem.add_pending(item["text"], files=file_list, reason="assistant")
    except Exception as _ts_exc:
        _ts_record_swallowed('session_handoff', _ts_exc)

    kept = [h for h in data["handoffs"] if str(h.get("session_id") or "") != sid]
    kept.insert(0, handoff)
    del kept[MAX_HANDOFFS:]
    data["handoffs"] = kept
    _save(store_path, data)

    return handoff


def compile_resume_capsule(
    transcript_path: str,
    workspace_root: str = "",
    *,
    session_id: str = "layer1",
    agent: str = "",
    max_tokens: int = 1200,
) -> Optional[Dict[str, Any]]:
    """Compile a zero-loss Layer-1 Resume Capsule for clean session rollover.

    Captures goal, edited files (path+mtime), active decisions, unresolved errors,
    and open TODOs so a fresh session can resume at ~300-1200 tok instead of
    replaying 200k+ history on hosts without a proxy.
    """
    handoff = extract_and_save(session_id, transcript_path, agent=agent, cwd=workspace_root)
    if not handoff:
        return None
    lines: List[str] = ["[TokenSafe Auto-Handoff Capsule]"]
    if handoff.get("goal"):
        lines.append(f"Goal: {handoff['goal']}")
    if handoff.get("last_state"):
        lines.append(f"State: {handoff['last_state']}")
    if handoff.get("next_focus"):
        lines.append(f"Next: {handoff['next_focus']}")
    files = [str(f.get("path") or "") for f in (handoff.get("files_edited") or []) if isinstance(f, dict) and f.get("path")]
    if files:
        lines.append("Edited: " + ", ".join(files[:10]))
    for dec in (handoff.get("decisions") or [])[:MAX_DECISIONS_PER_HANDOFF]:
        txt = dec.get("text") if isinstance(dec, dict) else str(dec)
        if txt:
            lines.append(f"Decision: {_clip(txt, 140)}")
    for todo in (handoff.get("open_todos") or [])[:MAX_TODOS_PER_HANDOFF]:
        txt = todo.get("text") if isinstance(todo, dict) else str(todo)
        if txt:
            lines.append(f"TODO: {_clip(txt, 120)}")
    for err in (handoff.get("resolved_errors") or [])[:MAX_ERRORS_PER_HANDOFF]:
        txt = err.get("text") if isinstance(err, dict) else str(err)
        if txt:
            lines.append(f"PriorErr: {_clip(txt, 120)}")

    capsule_text = "\n".join(lines)
    char_cap = max(400, int(max_tokens) * 3)
    if len(capsule_text) > char_cap:
        capsule_text = capsule_text[: char_cap - 1].rstrip() + "…"
    return {
        "session_id": handoff.get("session_id"),
        "cwd": handoff.get("cwd"),
        "ts": handoff.get("ts"),
        "text": capsule_text,
        "approx_tokens": max(1, len(capsule_text) // 4),
    }


def latest_capsule_banner(
    root: str,
    *,
    max_age_seconds: float = 7200.0,
    max_chars: int = 1200,
    now: Optional[float] = None,
) -> str:
    """Return a compact fresh resume capsule for SessionStart (<2h old), or ''."""
    if not root or not os.path.isdir(root):
        return ""
    data = _load(handoffs_path(root))
    handoffs = data.get("handoffs") or []
    if not handoffs:
        return ""
    h = handoffs[0]
    ts = float(h.get("ts") or 0.0)
    cur = time.time() if now is None else now
    if not ts or (cur - ts) > max_age_seconds:
        return ""
    stale, _reason = is_handoff_stale(h, root, now=cur)
    if stale:
        return ""
    parts = ["[TokenSafe Auto-Handoff (fresh session resume)]"]
    if h.get("goal"):
        parts.append(f"Goal: {_clip(h['goal'], 120)}")
    if h.get("next_focus"):
        parts.append(f"Next: {_clip(h['next_focus'], 120)}")
    files = [str(f.get("path") or "") for f in (h.get("files_edited") or []) if isinstance(f, dict) and f.get("path")]
    if files:
        parts.append("Files: " + ", ".join(files[:6]))
    banner = " | ".join(parts)
    if len(banner) > max_chars:
        banner = banner[: max_chars - 1].rstrip() + "…"
    return banner


def is_handoff_stale(
    handoff: Dict[str, Any],
    root: str,
    max_age_days: int = DEFAULT_STALE_DAYS,
    now: Optional[float] = None,
) -> Tuple[bool, str]:
    """Return ``(is_stale, reason)`` when tracked files changed or handoff aged out."""
    ts = float(handoff.get("ts") or 0.0)
    current = time.time() if now is None else now
    if ts and (current - ts) > max_age_days * 86400:
        return True, "older"
    root_real = os.path.realpath(os.path.abspath(root or "."))
    for item in handoff.get("files_edited") or []:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("path") or "")
        recorded_mtime = float(item.get("mtime") or 0.0)
        if not rel or recorded_mtime <= 0.0:
            continue
        full = rel if os.path.isabs(rel) else os.path.join(root_real, rel)
        try:
            if os.path.getmtime(full) > recorded_mtime + 1.0:
                return True, "files modified"
        except OSError:
            continue
    return False, ""


def latest_handoff(root: str, exclude_session: str = "") -> Optional[Dict[str, Any]]:
    path = handoffs_path(root)
    if not os.path.isfile(path):
        legacy = os.path.join(resolve_data_dir(), "projects", _legacy_project_key(root), "handoffs.json")
        if legacy == path or not os.path.isfile(legacy):
            return None
        path = legacy
    data = _load(path)
    for item in data["handoffs"]:
        if not isinstance(item, dict):
            continue
        if exclude_session and str(item.get("session_id") or "") == exclude_session:
            continue
        return item
    return None

def _format_age(ts: float, now: Optional[float] = None) -> str:
    if not ts:
        return "recent"
    delta = max(0.0, (time.time() if now is None else now) - ts)
    if delta < 3600:
        mins = max(1, int(delta // 60))
        return f"{mins}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


def handoff_summary(
    root: str,
    max_chars: int = 350,
    exclude_session: str = "",
) -> str:
    """Cheap read for SessionStart/session_brief; never creates handoffs.json."""
    try:
        handoff = latest_handoff(root, exclude_session=exclude_session)
    except Exception:
        return ""
    if not handoff:
        return ""

    stale, reason = is_handoff_stale(handoff, root)
    age = _format_age(float(handoff.get("ts") or 0.0))
    tag = f"{age}, {reason}" if stale else age

    parts: List[str] = []
    goal = str(handoff.get("goal") or "").strip()
    if goal:
        parts.append(f"goal: {goal[:100]}")
    files = [
        os.path.basename(str(item.get("path") or ""))
        for item in (handoff.get("files_edited") or [])[:4]
        if isinstance(item, dict) and item.get("path")
    ]
    if files:
        parts.append("files: " + ", ".join(files))
    todos = handoff.get("open_todos") or []
    if todos and isinstance(todos[-1], dict):
        todo = todos[-1]
        tid = f" (id {todo['id']})" if todo.get("id") else ""
        parts.append(f"open TODO: {str(todo.get('text') or '')[:90]}{tid}")
    elif handoff.get("next_focus"):
        parts.append(f"focus: {str(handoff['next_focus'])[:90]}")

    if not parts:
        return ""
    line = f"Last session ({tag}): " + "; ".join(parts)
    if len(line) > max_chars:
        return line[: max(1, max_chars - 1)] + "…"
    return line


def _resume_card_seen_path(session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(session_id or ""))[:120]
    return os.path.join(resolve_data_dir(), "resume_cards", f"{safe}.seen")


def resume_card(
    root: str,
    max_chars: int = 700,
    exclude_session: str = "",
) -> str:
    """Compact multi-line resume card for a fresh session in a known project.

    The single-line ``handoff_summary`` rides inside the routing brief; this
    card is the fuller start-of-session orientation an agent needs after a gap
    (goal, files, standing directives, open TODOs, known-good command) while
    staying inside one response budget. Returns "" when there is no handoff
    and no project memory — a brand-new project stays silent.
    """
    try:
        handoff = latest_handoff(root, exclude_session=exclude_session)
    except Exception:
        handoff = None
    try:
        from tokensafe.project_memory import ProjectMemory

        recalled = ProjectMemory(root).recall("", limit=6)
    except Exception:
        recalled = {}
    if not handoff and not (recalled.get("decisions") or recalled.get("pending") or recalled.get("preferences")):
        return ""

    lines: List[str] = ["[TokenSafe Resume Card] ", "Fresh session on a project with prior work: start from this card, expand only what you need."]
    if handoff:
        stale, reason = is_handoff_stale(handoff, root)
        tag = f"{_format_age(float(handoff.get('ts') or 0.0))}, {reason}" if stale else _format_age(float(handoff.get('ts') or 0.0))
        lines[0] = f"[TokenSafe Resume Card] Last session {tag}"
        goal = " ".join(str(handoff.get("goal") or "").split())
        if goal:
            lines.append(f"Goal: {goal[:120]}")
        state = " ".join(str(handoff.get("last_state") or "").split())
        if state:
            lines.append(f"Last state: {state[:120]}")
        files = []
        for item in (handoff.get("files_edited") or [])[:5]:
            if isinstance(item, dict) and item.get("path"):
                files.append(os.path.basename(str(item["path"])))
        if files:
            lines.append("Files edited: " + ", ".join(files))
        todos = [t for t in (handoff.get("open_todos") or []) if isinstance(t, dict)]
        for todo in todos[-2:]:
            text = " ".join(str(todo.get("text") or "").split())
            if text:
                tid = f" (id {todo['id']})" if todo.get("id") else ""
                lines.append(f"Open TODO: {text[:90]}{tid}")
        focus = " ".join(str(handoff.get("next_focus") or "").split())
        if focus and not todos:
            lines.append(f"Next focus: {focus[:90]}")
    from tokensafe.memory_guard import resolve_trust_ring

    u_directives: List[str] = []
    ref_notes: List[str] = []
    for entry in recalled.get("decisions") or []:
        if not isinstance(entry, dict) or entry.get("stale"):
            continue
        if entry.get("status", "active") == "superseded":
            continue
        text = " ".join(str(entry.get("text") or "").split())
        if not text:
            continue
        ring = str(entry.get("trust_ring") or "").strip().upper() or resolve_trust_ring(
            str(entry.get("author") or ""), str(entry.get("source") or ""),
        )
        if ring == "U":
            if text not in u_directives and len(u_directives) < 2:
                u_directives.append(text[:110])
        else:
            if text not in ref_notes and len(ref_notes) < 2:
                ref_notes.append(text[:110])
    if u_directives:
        lines.append("Standing decisions: " + "; ".join(u_directives))
    if ref_notes:
        lines.append("Reference notes [T/A]: " + "; ".join(ref_notes))
    prefs = recalled.get("preferences") if isinstance(recalled.get("preferences"), dict) else {}
    if prefs:
        lines.append("Preferences: " + ", ".join(f"{k}={v}" for k, v in list(prefs.items())[:2])[:120])
    pending = recalled.get("pending") or []
    if pending:
        lines.append(f"Memory pending: {len(pending)} candidate(s) — tokensafe memory confirm <id>")
    preferred = recalled.get("preferred") if isinstance(recalled.get("preferred"), dict) else {}
    cmd = str(preferred.get("test") or preferred.get("build") or "")
    if cmd:
        lines.append(f"Known-good command: {cmd[:120]}")
    card = "\n".join(lines)
    if len(card) > max_chars:
        card = card[: max(1, max_chars - 1)].rstrip() + "…"
    return card


def resume_card_for_session(
    session_id: str,
    root: str,
    source: str = "",
    max_chars: int = 700,
) -> str:
    """Resume card for a SessionStart hook, one-shot per session.

    Only a fresh start (startup/resume/clear) in a project directory gets it:
    after a compaction the restore card already carries the orientation, and
    an unknown cwd is not a project worth resuming into.
    """
    if (source or "").strip().lower() not in ("startup", "resume", "clear", ""):
        return ""
    if not root or not os.path.isdir(root):
        return ""
    seen_path = _resume_card_seen_path(session_id or root)
    if session_id and os.path.exists(seen_path):
        return ""
    card = resume_card(root, max_chars=max_chars, exclude_session=session_id)
    if not card:
        return ""
    if session_id:
        try:
            os.makedirs(os.path.dirname(seen_path), exist_ok=True)
            with open(seen_path, "w", encoding="utf-8") as handle:
                handle.write(str(time.time()))
        except OSError:
            pass
    return card


def build_subagent_capsule(root: str, session_id: str = "", max_tokens: int = 600) -> Dict[str, Any]:
    """Build a compact <=600-token Subagent Handoff Capsule for the active session.

    Carries root, git HEAD, recently seen files (with versions), top project
    memory decisions, and latest handoff errors so spawned subagents do not
    re-scan the repository from scratch.
    """
    from tokensafe.tokenizer import count_tokens
    norm_root = os.path.realpath(os.path.abspath(root)) if root else ""
    capsule: Dict[str, Any] = {
        "root": norm_root,
        "git_head": _read_git_head(norm_root) if norm_root else "",
        "session_id": str(session_id or ""),
        "decisions": [],
        "recent_files": [],
        "edited_files": [],
        "open_errors": [],
    }
    if norm_root:
        try:
            mem = ProjectMemory(norm_root)
            recalled = mem.recall("", limit=5)
            capsule["decisions"] = [
                _clip(e.get("text", ""), 140)
                for e in (recalled.get("decisions") or [])[:5]
                if isinstance(e, dict) and e.get("text")
            ]
        except Exception:
            pass
        try:
            hdata = _load(handoffs_path(norm_root))
            latest = (hdata.get("handoffs") or [None])[0]
            if isinstance(latest, dict):
                capsule["edited_files"] = list(latest.get("files_edited") or [])[:8]
                _raw_errs = latest.get("open_todos") or latest.get("errors") or []
                capsule["open_errors"] = [
                    _clip(e.get("text") if isinstance(e, dict) else e, 140)
                    for e in _raw_errs[:3]
                ]
        except Exception:
            pass
    try:
        from tokensafe.file_state import _load_state
        fs = _load_state()
        items = []
        for path, meta in fs.items():
            if not isinstance(meta, dict):
                continue
            _nr_prefix = norm_root.rstrip(os.sep) + os.sep if norm_root else ""
            if _nr_prefix and not (str(path) == norm_root or str(path).startswith(_nr_prefix)):
                continue
            items.append((float(meta.get("ts") or 0), os.path.relpath(path, norm_root) if norm_root else path, str(meta.get("sha") or "")[:12]))
        items.sort(reverse=True)
        capsule["recent_files"] = [{"path": p, "ver": sha} for _, p, sha in items[:8]]
    except Exception:
        pass

    # Strictly enforce max_tokens cap
    while count_tokens(json.dumps(capsule, ensure_ascii=False)) > max_tokens:
        if len(capsule["recent_files"]) > 2:
            capsule["recent_files"].pop()
        elif len(capsule["decisions"]) > 1:
            capsule["decisions"].pop()
        elif capsule["open_errors"]:
            capsule["open_errors"].pop()
        elif len(capsule["edited_files"]) > 1:
            capsule["edited_files"].pop()
        else:
            break
    return capsule
