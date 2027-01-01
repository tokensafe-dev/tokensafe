"""Transcript recall: search prior agent sessions for answers and decisions.

The index is built on demand from the host transcript files the engine already
discovers (``transcript_analyzer.discover_transcript_paths``). Nothing is copied
into a new database: a query streams the newest in-scope files, normalizes them
with the same extractors the history compactor uses, ranks turns with a small
stdlib BM25F, and renders a bounded pointer list.

Privacy: transcripts never leave the machine; snippets pass through the same
secret redactor the project memory uses.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import hashlib
import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from tokensafe.paths import resolve_data_dir

MAX_FILES = 24
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TURNS = 6000
DEFAULT_LIMIT = 10
DEFAULT_BUDGET = 6000
SNIPPET_CHARS = 260
MAX_SESSIONS_STATE = 200

_STOPWORDS = {
    "the", "and", "for", "that", "with", "was", "were", "has", "have", "had",
    "this", "from", "but", "not", "you", "your", "are", "what", "when", "where",
    "how", "why", "did", "does", "can", "could", "should", "would", "there",
    "their", "then", "than", "into", "over", "under", "about", "after", "before",
    "use", "using", "used", "file", "files", "code", "line", "lines",
    "session", "sessions", "log", "logs", "give", "show", "me", "please",
    "my", "get", "all", "new", "changes", "check", "fix", "help", "run",
    "make", "tell", "find", "need", "want", "list", "dump", "export",
    "не", "мы", "вы", "он", "она", "они", "что", "как", "это", "для", "или",
    "при", "без", "под", "над", "про", "все", "всё", "так", "уже", "ещё",
    "еще", "надо", "нужно", "можно", "должны", "сами", "есть", "был", "была",
    "были", "будет", "если", "когда", "почему", "где", "кто", "какой", "какая",
    "какие", "посмотри", "покажи", "исправь", "сделай", "проверь", "логи",
    "сессии", "ошибки", "особенно", "вернула", "команда", "ответ", "другие",
    "тут", "там", "вот", "да", "нет", "давай",
}

_ERROR_RE = re.compile(r"\b(traceback|assertionerror|exception|error|failed|failure|panic|fatal)\b", re.IGNORECASE)
_DECISION_RE = re.compile(r"\b(decided|decision|chose|chosen|opted|instead of|approach|trade.?off|root cause)\b", re.IGNORECASE)
_TODO_RE = re.compile(r"\b(todo|next step|pending|remaining|follow.?up|left to do|unresolved)\b", re.IGNORECASE)
_CONSTRAINT_RE = re.compile(
    r"(?:\bне (?:надо|будем|используем|делаем|нужно)\b|\bвместо\b|"
    r"\bрешили\b|\bделаем так\b|\bотказались\b|\binstead of\b|"
    r"\bdo not\b|\bdon'?t use\b|\bwe decided\b|\bwe chose\b|\blet'?s not\b|"
    r"\bnever use\b|\brather than\b)",
    re.IGNORECASE,
)
_TOOL_RESULT_TYPES = (
    "tool_result",
    "tool_response",
    "function_response",
    "tool-output",
    "tool_output",
)
_NOISE_RE = re.compile(r"(system-reminder|system_message|task-notification|local-command-caveat|protocolVersion|not actually sent by the user|resuming from a compaction)", re.IGNORECASE)
_META_NOISE_RE = re.compile(r"^\s*(created at:|completed at:|step_index|[\[{])", re.IGNORECASE)
_USER_ROLES = ("user", "human", "user_input", "user_explicit", "user_request")
_ASSISTANT_ROLES = ("assistant", "ai", "model", "planner_response", "model_response")
_TOKEN_RE = re.compile(r"[a-z0-9\u0400-\u04ff][a-z0-9\u0400-\u04ff._/+#@-]*")


def _session_id_for_path(path: str) -> str:
    """Return the logical session/conversation ID for a transcript path.

    Antigravity stores logs at ``.../<conv-uuid>/.system_generated/logs/transcript_full.jsonl``;
    use the conversation UUID instead of ``transcript_full``.
    """
    stem = os.path.splitext(os.path.basename(path))[0]
    if stem in ("transcript", "transcript_full"):
        logs_dir = os.path.dirname(os.path.abspath(path))
        sysgen_dir = os.path.dirname(logs_dir)
        if os.path.basename(logs_dir) == "logs" and os.path.basename(sysgen_dir) == ".system_generated":
            conv_dir = os.path.basename(os.path.dirname(sysgen_dir))
            if conv_dir:
                return conv_dir
    return stem or "session"


@dataclass
class Turn:
    key: str
    session: str
    index: int
    role: str
    text: str
    tool_text: str = ""
    ts: str = ""
    agent: str = ""
    path: str = ""
    record_index: int = 0
    is_error: bool = False
    is_decision: bool = False
    is_todo: bool = False
    is_constraint: bool = False
    has_tool_result: bool = False
    uuid: str = ""

    def searchable(self) -> str:
        return f"{self.text}\n{self.tool_text}"


# ---------------------------------------------------------------------------
# session -> transcript persistence
# ---------------------------------------------------------------------------


def _state_path() -> str:
    return os.path.join(resolve_data_dir(), "session_paths.json")


def _load_state() -> Dict[str, Dict[str, Any]]:
    path = _state_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def remember_session(session_id: str, transcript_path: str, agent: str = "", cwd: str = "") -> None:
    """Remember which transcript belongs to a hook session (best-effort)."""
    sid = str(session_id or "").strip()
    path = str(transcript_path or "").strip()
    if not sid or not path:
        return
    try:
        from tokensafe.atomic_io import write_text_atomic

        state = _load_state()
        state[sid] = {
            "path": path,
            "agent": agent,
            "cwd": cwd or os.getcwd(),
            "updated_at": int(time.time()),
        }
        if len(state) > MAX_SESSIONS_STATE:
            newest = sorted(state.items(), key=lambda kv: int(kv[1].get("updated_at") or 0), reverse=True)
            state = dict(newest[:MAX_SESSIONS_STATE])
        write_text_atomic(_state_path(), json.dumps(state, indent=2, ensure_ascii=False) + "\n")
    except Exception as _ts_exc:
        _ts_record_swallowed('transcript_recall', _ts_exc)


def lookup_session(session_id: str) -> Optional[Dict[str, Any]]:
    if not session_id:
        return None
    info = _load_state().get(str(session_id))
    if not isinstance(info, dict):
        return None
    path = str(info.get("path") or "")
    if not path or not os.path.exists(path):
        return None
    return info


# ---------------------------------------------------------------------------
# host compaction
# ---------------------------------------------------------------------------

_BOUNDARY_MARKS = (
    b'"compact_boundary"', b'"compactMetadata"', b'"compact_metadata"',  # Claude Code
    b'"compacted"',  # Codex
    b'"CHECKPOINT"',  # Antigravity
)
_MAX_COMPACTION_STATES = 200
_COMPACTION_LOCK = threading.Lock()
# conversation -> {transcript file: bytes already checked}
_COMPACTION_SEEN: Dict[str, Dict[str, int]] = {}


def _compaction_state_path() -> str:
    return os.path.join(resolve_data_dir(), "compaction_seen.json")


def _load_compaction_state() -> Dict[str, Any]:
    try:
        with open(_compaction_state_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_boundary(raw: bytes) -> bool:
    if not any(mark in raw for mark in _BOUNDARY_MARKS):
        return False
    # A transcript also quotes other transcripts; only a top-level field counts.
    try:
        rec = json.loads(raw)
    except ValueError:
        return False
    return isinstance(rec, dict) and (
        rec.get("subtype") == "compact_boundary"
        or bool(rec.get("compactMetadata") or rec.get("compact_metadata"))
        or rec.get("type") in ("compacted", "CHECKPOINT")
    )


def _scan_for_boundary(path: str, start: int) -> Tuple[bool, int]:
    """(boundary found, offset of the first unchecked byte) from `start` on."""
    found, offset = False, start
    with open(path, "rb") as fh:
        fh.seek(start)
        for raw in fh:
            if not raw.endswith(b"\n"):
                break  # still being written; checked next time
            offset += len(raw)
            found = found or _is_boundary(raw)
    return found, offset


def context_was_replaced(session_id: str) -> bool:
    """True when earlier tool results may have left this conversation's context.

    The transcript is the one signal every host with hooks leaves, and only the
    bytes added since the last call are read. A Claude Code subagent whose hook
    registered its own window is a conversation of its own. One that did not
    shares the parent's session id, so its transcript is followed too: a new one
    is a context that has seen nothing. A conversation met for the first time also
    answers True, which costs nothing when nothing was delivered yet.
    """
    main = str((lookup_session(session_id) or {}).get("path") or "")
    if not main:
        return False
    files = [main]
    try:
        with os.scandir(os.path.join(os.path.splitext(main)[0], "subagents")) as entries:
            files.extend(sorted(
                e.path for e in entries
                if e.name.endswith(".jsonl")
                and not lookup_session(f"{session_id}:subagent:{e.name[:-len('.jsonl')].removeprefix('agent-')}")
            ))
    except OSError:
        pass
    with _COMPACTION_LOCK:
        seen = _COMPACTION_SEEN.get(session_id)
        if seen is None:
            stored = _load_compaction_state().get(session_id)
            seen = dict(stored["files"]) if isinstance(stored, dict) and isinstance(stored.get("files"), dict) else {}
        replaced = main not in seen
        now: Dict[str, int] = {}
        for path in files:
            try:
                size = os.path.getsize(path)
                before = seen.get(path)
                if before is None:
                    # Everything in it predates this check, and is forgotten with it.
                    replaced, now[path] = True, size
                elif size < before:
                    replaced, now[path] = True, size  # rewritten in place
                elif size > before:
                    found, now[path] = _scan_for_boundary(path, before)
                    replaced = replaced or found
                else:
                    now[path] = before
            except OSError:
                continue
        _COMPACTION_SEEN[session_id] = now
        while len(_COMPACTION_SEEN) > _MAX_COMPACTION_STATES:
            _COMPACTION_SEEN.pop(next(iter(_COMPACTION_SEEN)))
        if replaced:
            # Saved only when something was forgotten: after a restart the rest
            # is simply checked again.
            try:
                from tokensafe.atomic_io import write_text_atomic

                state = _load_compaction_state()
                state[session_id] = {"files": now, "updated_at": int(time.time())}
                newest = sorted(state.items(), key=lambda kv: int((kv[1] or {}).get("updated_at") or 0), reverse=True)
                write_text_atomic(_compaction_state_path(), json.dumps(dict(newest[:_MAX_COMPACTION_STATES])))
            except Exception as _ts_exc:
                _ts_record_swallowed('transcript_recall', _ts_exc)
    return replaced


# ---------------------------------------------------------------------------
# record / turn extraction
# ---------------------------------------------------------------------------


def _read_lines(path: str, max_bytes: int = MAX_FILE_BYTES) -> List[str]:
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    try:
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # drop the partial first line
            body = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    return body.splitlines()


def read_records(path: str, max_bytes: int = MAX_FILE_BYTES) -> List[Dict[str, Any]]:
    """JSONL records carrying their stable line index (for compaction boundaries)."""
    records: List[Dict[str, Any]] = []
    for idx, raw in enumerate(_read_lines(path, max_bytes)):
        if not raw.strip():
            continue
        try:
            parsed = json.loads(raw)
        except Exception as _ts_exc:
            _ts_record_swallowed('transcript_recall', _ts_exc)
            continue
        if isinstance(parsed, dict):
            parsed.setdefault("_record_index", idx)
            records.append(parsed)
    return records


def _block_text_local(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: List[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "")
        if btype in ("text", "thinking", "reasoning"):
            text = block.get("text") or block.get("thinking")
            if isinstance(text, str) and text:
                parts.append(text)
        elif btype == "tool_result":
            nested = _block_text_local(block.get("content"))
            if nested:
                parts.append(nested)
    return " ".join(parts)


def _tool_summary(calls: Iterable[Tuple[str, Dict[str, Any]]]) -> str:
    out: List[str] = []
    for name, args in calls:
        if not isinstance(args, dict):
            args = {}
        detail = ""
        for key in ("file_path", "path", "command", "pattern", "query", "target", "url"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                detail = value.strip().replace("\n", " ")[:120]
                break
        out.append(f"{name}({detail})" if detail else str(name))
    return " ".join(out)[:400]


def _timestamp(rec: Dict[str, Any]) -> str:
    for key in ("timestamp", "created_at", "createdAt", "startedAt", "time"):
        value = rec.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
    for key in ("timestamp", "created_at"):
        value = msg.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _role(rec: Dict[str, Any]) -> str:
    msg = rec.get("message") if isinstance(rec.get("message"), dict) else rec
    role = str(
        msg.get("role") or rec.get("role") or rec.get("source") or rec.get("type") or ""
    ).strip().lower()
    if role in _USER_ROLES:
        return "user"
    if role in _ASSISTANT_ROLES:
        return "assistant"
    payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
    prole = str(payload.get("role") or payload.get("type") or "").strip().lower()
    if prole in _USER_ROLES:
        return "user"
    return "assistant"


def _record_text(rec: Dict[str, Any]) -> Tuple[str, List[Tuple[str, Dict[str, Any]]], str]:
    """(text, tool_calls, user_prompt) for every supported transcript schema."""
    from tokensafe.history_compactor import _extract_step_text, _extract_step_tool_calls

    if rec.get("type") == "model_io":
        try:
            from tokensafe.history_compactor import _model_io_parts

            text, calls, prompt = _model_io_parts(rec)
            return text, calls, prompt
        except Exception as _ts_exc:
            _ts_record_swallowed('transcript_recall', _ts_exc)
    text = _extract_step_text(rec)
    try:
        calls = _extract_step_tool_calls(rec)
    except Exception:
        calls = []
    return text, calls, ""


def iter_turns(path: str, agent: str = "", max_turns: int = MAX_TURNS) -> Iterator[Turn]:
    """Yield normalized turns from one transcript file."""
    yield from turns_from_records(read_records(path), path, agent, max_turns)


def _has_tool_result(rec: Dict[str, Any]) -> bool:
    """True when the record carries tool output rather than a human message.

    Claude-style transcripts mark tool results with ``role: "user"``, so without
    this check a log excerpt would look like a user constraint.
    """
    if str(rec.get("type") or "").strip().lower() in _TOOL_RESULT_TYPES:
        return True
    for key in ("tool_result", "tool_response", "function_response"):
        if rec.get(key):
            return True
    message = rec.get("message") if isinstance(rec.get("message"), dict) else {}
    for holder in (message, rec):
        content = holder.get("content")
        for item in content if isinstance(content, list) else []:
            if isinstance(item, dict):
                kind = str(item.get("type") or item.get("kind") or "").strip().lower()
                if kind in _TOOL_RESULT_TYPES:
                    return True
    parts = rec.get("parts")
    if isinstance(parts, list):
        for item in parts:
            if isinstance(item, dict):
                kind = str(item.get("type") or item.get("kind") or "").strip().lower()
                if kind in _TOOL_RESULT_TYPES:
                    return True
    return False


def turns_from_records(
    records: Sequence[Dict[str, Any]],
    path: str,
    agent: str = "",
    max_turns: int = MAX_TURNS,
) -> Iterator[Turn]:
    """Yield normalized turns from already-parsed JSONL records."""
    from tokensafe.history_compactor import _is_injected_prompt

    session = _session_id_for_path(path)
    produced = 0
    for rec in records:
        text, calls, prompt = _record_text(rec)
        if rec.get("type") == "model_io" and prompt:
            # A model_io record is one provider call: the prompt leads the text
            # but the assistant answer in the same record is the produced prose.
            response = rec.get("response") if isinstance(rec.get("response"), dict) else {}
            answer = response.get("text")
            role = "assistant" if isinstance(answer, str) and answer.strip() else "user"
        else:
            role = _role(rec)
        text = (text or "").strip()
        tool_text = _tool_summary(calls)
        if not text and not tool_text:
            continue
        if text and _is_injected_prompt(text):
            continue
        if _NOISE_RE.search(text[:400]):
            continue
        blob = f"{text}\n{tool_text}"
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        uuid = str(rec.get("uuid") or msg.get("id") or "").strip()
        # Decision/TODO keywords only count in assistant prose: tool results and
        # read file bodies match the same words without saying anything.
        prose = bool(text) and not _META_NOISE_RE.match(text[:48])
        assistant = role == "assistant"
        has_tool_result = _has_tool_result(rec)
        is_constraint = bool(
            role == "user"
            and prose
            and not has_tool_result
            and len(text.split()) >= 5
            and _CONSTRAINT_RE.search(text)
        )
        turn = Turn(
            key=f"{session}:{produced}",
            session=session,
            index=produced,
            role=role,
            text=text,
            tool_text=tool_text,
            ts=_timestamp(rec),
            agent=agent,
            path=path,
            record_index=int(rec.get("_record_index") or 0),
            is_error=bool(_ERROR_RE.search(blob)),
            is_decision=bool(assistant and prose and _DECISION_RE.search(text)),
            is_todo=bool(assistant and prose and _TODO_RE.search(text)),
            is_constraint=is_constraint,
            has_tool_result=has_tool_result,
            uuid=uuid,
        )
        produced += 1
        yield turn
        if produced >= max_turns:
            return


# ---------------------------------------------------------------------------
# ranking
# ---------------------------------------------------------------------------


def tokenize(text: str) -> List[str]:
    return [t for t in _TOKEN_RE.findall((text or "").lower()) if len(t) > 1 and t not in _STOPWORDS]


def _bm25_terms(query_tokens: Sequence[str], docs: Sequence[Sequence[str]]) -> Dict[str, float]:
    if not query_tokens:
        return {}
    n = max(1, len(docs))
    avgdl = sum(len(d) for d in docs) / n or 1.0
    df: Dict[str, int] = {}
    for doc in docs:
        for term in set(doc):
            df[term] = df.get(term, 0) + 1
    idf = {term: math.log(1.0 + (n - df[term] + 0.5) / (df[term] + 0.5)) for term in df}
    return idf


def rank_turns(query: str, turns: Sequence[Turn], limit: int = DEFAULT_LIMIT) -> List[Tuple[float, Turn]]:
    """BM25F over text+tool fields with category boosts and recency tie-breaks."""
    query_tokens = tokenize(query)
    docs = [tokenize(t.text) + tokenize(t.tool_text) for t in turns]
    idf = _bm25_terms(query_tokens, docs)
    k1, b = 1.2, 0.75
    avgdl = (sum(len(d) for d in docs) / len(docs)) if docs else 1.0
    scored: List[Tuple[float, Turn]] = []
    for turn, doc in zip(turns, docs):
        counts: Dict[str, int] = {}
        for term in doc:
            counts[term] = counts.get(term, 0) + 1
        score = 0.0
        for term in query_tokens:
            tf = counts.get(term, 0)
            if not tf:
                continue
            denom = tf + k1 * (1 - b + b * (len(doc) / (avgdl or 1.0)))
            score += idf.get(term, 0.0) * (tf * (k1 + 1)) / (denom or 1.0)
        if not query_tokens:
            score = 1.0
        if turn.is_error:
            score *= 1.5
        if turn.is_decision:
            score *= 1.3
        if turn.is_todo:
            score *= 1.2
        if score <= 0:
            continue
        scored.append((score, turn))
    if not query_tokens:
        # No query: newest actionable turns first.
        scored.sort(key=lambda pair: (pair[1].is_error, pair[1].is_decision, pair[1].record_index), reverse=True)
    else:
        scored.sort(key=lambda pair: (pair[0], pair[1].record_index), reverse=True)
    return scored[: max(1, limit)]


# ---------------------------------------------------------------------------
# discovery / scope
# ---------------------------------------------------------------------------


def _project_slug(cwd: str) -> str:
    return str(cwd or "").rstrip("/").replace("/", "-").replace("\\", "-")


def _session_cwd_map() -> Dict[str, str]:
    """realpath(transcript) -> cwd as recorded by ``remember_session``."""
    mapping: Dict[str, str] = {}
    try:
        state = _load_state()
    except Exception:
        return mapping
    for info in state.values():
        if not isinstance(info, dict):
            continue
        path = str(info.get("path") or "")
        cwd = str(info.get("cwd") or "")
        if path and cwd:
            mapping[os.path.realpath(path)] = cwd
    return mapping


def _transcript_cwd(path: str, state: Optional[Dict[str, Any]] = None) -> str:
    """Project cwd recorded in the transcript, or mapped from its session id.

    ZCode rollouts carry no ``cwd`` field at all; they do carry ``sessionId``,
    and the hooks already persist session -> cwd in ``session_paths.json``.
    """
    state = _load_state() if state is None else state
    for rec in read_records(path, max_bytes=256 * 1024)[:120]:
        value = rec.get("cwd") or rec.get("workspace") or rec.get("project_path")
        if isinstance(value, str) and value.strip():
            return value.strip()
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        value = payload.get("cwd")
        if isinstance(value, str) and value.strip():
            return value.strip()
        sid = rec.get("sessionId") or rec.get("session_id")
        if isinstance(sid, str) and sid.strip():
            info = state.get(sid.strip())
            if isinstance(info, dict) and str(info.get("cwd") or "").strip():
                return str(info["cwd"]).strip()
    return ""


def _matches_project(
    path: str,
    cwd: str,
    cwd_map: Optional[Dict[str, str]] = None,
) -> bool:
    cwd = os.path.realpath(str(cwd or ""))
    if not cwd or cwd == os.path.sep:
        return True
    recorded = _transcript_cwd(path)
    if recorded:
        return os.path.realpath(recorded) == cwd
    mapped = (cwd_map or {}).get(os.path.realpath(path))
    if mapped:
        return os.path.realpath(mapped) == cwd
    slug = _project_slug(cwd)
    return bool(slug) and slug in os.path.realpath(path).replace(os.path.sep, "-")


def discover(scope: str, cwd: str, session_id: str, transcript_path: str) -> List[Tuple[str, str]]:
    """Resolve the (agent, path) list a scope refers to."""
    scope = (scope or "project").lower()
    if transcript_path and os.path.exists(transcript_path):
        from tokensafe.transcript_analyzer import _detect_agent_from_path

        return [(_detect_agent_from_path(transcript_path), transcript_path)]
    if scope == "this":
        info = lookup_session(session_id)
        if info:
            return [(str(info.get("agent") or ""), str(info.get("path") or ""))]
        return []
    from tokensafe.transcript_analyzer import discover_transcript_paths

    entries = discover_transcript_paths(limit=MAX_FILES)
    cwd_map = _session_cwd_map()
    if scope == "all":
        return [(agent, path) for agent, path, _mtime in entries[:MAX_FILES]]
    matched = [(agent, path) for agent, path, _mtime in entries if _matches_project(path, cwd, cwd_map)]
    if not matched and scope == "project":
        # A project with no recorded cwd still gets the newest transcripts.
        matched = [(agent, path) for agent, path, _mtime in entries[: min(6, len(entries))]]
    return matched[:MAX_FILES]


# ---------------------------------------------------------------------------
# search / render
# ---------------------------------------------------------------------------


def _redact(text: str) -> str:
    try:
        from tokensafe.project_memory import _redact as redact

        return redact(text)
    except Exception:
        return text


_TS_NOISE_BLOCK_RE = re.compile(
    r"(?://|#)\s*\[TOCP PREFETCHED DEPENDENCIES.*?(?://|#)\s*\[End Prefetched Signatures\]\s*",
    re.DOTALL,
)
_TS_NOISE_LINE_RE = re.compile(
    r"(?://|#)\s*\[TOCP [^\]]+\]|⚡\s*\*\*TokenSafe\*\*:.*$"
    r"|^Created At:[^\n]*$|^Completed At:[^\n]*$|^Showing lines \d+-\d+ of \d+\s*$",
    re.MULTILINE,
)
_RAW_TOOL_OUTPUT_RE = re.compile(
    r"^\s*(?:Created At:|Completed At:|Showing lines \d+-\d+ of \d+|Command exited with code \d+)"
)

_WRAPPER_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>",
    re.DOTALL | re.IGNORECASE,
)
_WRAPPER_TAG_RE = re.compile(r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|CONTEXT_SUMMARY)>", re.IGNORECASE)


def _strip_tokensafe_noise(text: str) -> str:
    cleaned = _TS_NOISE_BLOCK_RE.sub(" ", text or "")
    cleaned = _WRAPPER_BLOCK_RE.sub(" ", cleaned)
    cleaned = _WRAPPER_TAG_RE.sub(" ", cleaned)
    cleaned = _TS_NOISE_LINE_RE.sub(" ", cleaned)
    return cleaned

def _snippet(text: str, limit: int = SNIPPET_CHARS) -> str:
    clean = _strip_tokensafe_noise(text)
    clean = " ".join(clean.split())
    clean = _redact(clean)
    return clean[: limit - 1] + "…" if len(clean) > limit else clean


def _since_ok(ts: str, since: str, until: str) -> bool:
    if not since and not until:
        return True
    if not ts:
        return False
    try:
        from datetime import datetime

        value = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return True
    try:
        low = datetime.fromisoformat(since.replace("Z", "+00:00")) if since else None
        high = datetime.fromisoformat(until.replace("Z", "+00:00")) if until else None
    except Exception:
        return True
    try:
        if low and value < low:
            return False
        if high and value > high:
            return False
    except TypeError:
        return True
    return True


def _dedupe_transcript_pairs(entries: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """Prefer transcript_full.jsonl over compact transcript.jsonl in the same folder."""
    has_full = {
        os.path.normcase(os.path.dirname(os.path.abspath(p)))
        for _a, p in entries
        if os.path.basename(p).lower() == "transcript_full.jsonl"
    }
    out: List[Tuple[str, str]] = []
    for agent, path in entries:
        base = os.path.basename(path).lower()
        parent = os.path.normcase(os.path.dirname(os.path.abspath(path)))
        if base == "transcript.jsonl" and parent in has_full:
            continue
        out.append((agent, path))
    return out

def search(
    query: str = "",
    scope: str = "project",
    cwd: str = "",
    session_id: str = "",
    transcript_path: str = "",
    since: str = "",
    until: str = "",
    limit: int = DEFAULT_LIMIT,
    budget_chars: int = DEFAULT_BUDGET,
    exclude_current: bool = True,
) -> Dict[str, Any]:
    """Rank turns from the selected transcripts and render a bounded result."""
    limit = max(1, min(int(limit or DEFAULT_LIMIT), 50))
    paths = _dedupe_transcript_pairs(discover(scope, cwd, session_id, transcript_path))
    if exclude_current and scope != "this" and session_id:
        sid_norm = session_id.strip().lower()
        current_info = lookup_session(session_id)
        current_path = str((current_info or {}).get("path") or "")
        current_dir = (
            os.path.normcase(os.path.dirname(os.path.abspath(current_path)))
            if current_path
            else ""
        )
        filtered: List[Tuple[str, str]] = []
        for agent, path in paths:
            p_norm = path.replace("\\", "/").lower()
            p_dir = os.path.normcase(os.path.dirname(os.path.abspath(path)))
            if sid_norm and sid_norm in p_norm:
                continue
            if current_dir and p_dir == current_dir and os.path.basename(path).lower().startswith("transcript"):
                continue
            filtered.append((agent, path))
        paths = filtered
    turns: List[Turn] = []
    seen: set = set()
    seen_turn_keys: set = set()
    for agent, path in paths:
        p_dir = os.path.normcase(os.path.dirname(os.path.abspath(path)))
        for turn in iter_turns(path, agent):
            if not _since_ok(turn.ts, since, until):
                continue
            t_key = (p_dir, turn.index, turn.role, turn.ts)
            if t_key in seen_turn_keys:
                continue
            seen_turn_keys.add(t_key)
            digest = hashlib.sha1(turn.searchable().encode("utf-8", "replace")).hexdigest()
            if digest in seen:
                continue
            seen.add(digest)
            turns.append(turn)
    if not turns:
        return {
            "query": query,
            "scope": scope,
            "files": len(paths),
            "results": [],
            "text": "[TS recall] no transcripts matched the requested scope.",
        }
    ranked = rank_turns(query, turns, limit=limit)
    results: List[Dict[str, Any]] = []
    total = 0
    for score, turn in ranked:
        item = {
            "id": turn.key,
            "session": turn.session,
            "index": turn.index,
            "role": turn.role,
            "ts": turn.ts,
            "score": round(score, 2),
            "snippet": _snippet(turn.text or turn.tool_text),
            "tools": turn.tool_text[:200],
            "agent": turn.agent,
            "path": turn.path,
        }
        size = len(item["snippet"]) + len(item["tools"]) + 80
        if total + size > budget_chars and results:
            break
        total += size
        results.append(item)
    lines = [
        f"[TS recall] {len(results)} result(s) · scope={scope} · files={len(paths)} · query={query!r}",
    ]
    for idx, item in enumerate(results, 1):
        stamp = f" {item['ts']}" if item["ts"] else ""
        tools = f" · tools: {item['tools']}" if item["tools"] else ""
        lines.append(
            f"{idx}. [{item['session']}#{item['index']} {item['role']}{stamp}] (score {item['score']})\n"
            f"   {item['snippet']}{tools}\n"
            f"   id: {item['id']}"
        )
    return {
        "query": query,
        "scope": scope,
        "files": len(paths),
        "results": results,
        "text": "\n".join(lines)[: max(1000, budget_chars + 800)],
    }


def drill_down(
    turn_id: str,
    scope: str = "all",
    cwd: str = "",
    session_id: str = "",
    transcript_path: str = "",
) -> Dict[str, Any]:
    """Return one full turn for a ``session:index`` id from ``search``."""
    raw = str(turn_id or "").strip()
    if ":" not in raw:
        return {"ok": False, "reason": "id must be <session>:<index>"}
    session, _, index_text = raw.rpartition(":")
    try:
        wanted = int(index_text)
    except ValueError:
        return {"ok": False, "reason": "index must be an integer"}
    for agent, path in discover(scope, cwd, session_id, transcript_path):
        if _session_id_for_path(path) != session and os.path.splitext(os.path.basename(path))[0] != session:
            continue
        for turn in iter_turns(path, agent):
            if turn.index == wanted:
                return {
                    "ok": True,
                    "id": turn.key,
                    "role": turn.role,
                    "ts": turn.ts,
                    "text": _redact(turn.text),
                    "tools": turn.tool_text,
                    "path": path,
                }
    return {"ok": False, "reason": f"turn {raw} not found in discovered transcripts"}


def _turn_is_older(ts: str, max_age_days: int = 14) -> bool:
    if not ts:
        return False
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_sec = (datetime.now(timezone.utc) - dt).total_seconds()
        return age_sec > max_age_days * 86400
    except Exception:
        return False


def _match_for_prompt_with_score(
    query: str,
    cwd: str = "",
    session_id: str = "",
    exclude_transcript: str = "",
    max_files: int = 8,
    time_budget_ms: int = 120,
    min_score: float = 3.0,
    limit: int = 2,
    max_chars: int = 450,
) -> Tuple[Optional[str], float]:
    """Internal match helper returning ``(rendered_block_or_none, top_score)``."""
    if len(tokenize(query)) < 3:
        return None, 0.0
    cwd_real = os.path.realpath(str(cwd or "")) if cwd else ""
    if not cwd_real or cwd_real == os.path.sep:
        return None, 0.0

    try:
        from tokensafe.transcript_analyzer import discover_transcript_paths

        entries = discover_transcript_paths(limit=max(MAX_FILES, max_files * 3))
    except Exception:
        return None, 0.0

    excl_real = os.path.realpath(exclude_transcript) if exclude_transcript else ""
    sid_clean = str(session_id or "").strip()
    deadline = time.monotonic() + max(0.01, time_budget_ms / 1000.0)
    cwd_map = _session_cwd_map()

    candidate_paths: List[Tuple[str, str]] = []
    for agent, path, _mtime in entries:
        if excl_real and os.path.realpath(path) == excl_real:
            continue
        if sid_clean and _session_id_for_path(path) == sid_clean:
            continue
        if not _matches_project(path, cwd_real, cwd_map):
            continue
        candidate_paths.append((agent, path))
        if len(candidate_paths) >= max_files:
            break
        if time.monotonic() > deadline:
            break
    if not candidate_paths:
        return None, 0.0

    turns: List[Turn] = []
    seen: set = set()
    for agent, path in candidate_paths:
        if time.monotonic() > deadline and turns:
            break
        for turn in iter_turns(path, agent, max_turns=400):
            digest = hashlib.sha1(turn.searchable().encode("utf-8", "replace")).hexdigest()
            if digest in seen:
                continue
            seen.add(digest)
            turns.append(turn)
    if not turns:
        return None, 0.0

    # Skip turns whose body is purely raw tool-output metadata mislabeled as assistant.
    clean_turns = [
        t for t in turns
        if not (_RAW_TOOL_OUTPUT_RE.match(t.text or "") and (t.role or "") == "assistant")
    ]
    if not clean_turns:
        return None, 0.0
    ranked = rank_turns(query, clean_turns, limit=max(1, limit * 3))
    unique_q = set(tokenize(query))
    if len(unique_q) >= 2:
        min_overlap = min(4, (len(unique_q) // 2) + 1)
        filtered = []
        for score, turn in ranked:
            turn_tokens = set(tokenize(f"{turn.text} {turn.tool_text}"))
            if len(unique_q & turn_tokens) >= min_overlap:
                filtered.append((score, turn))
        ranked = filtered
    top_score = float(ranked[0][0]) if ranked else 0.0
    above_gate = [(score, turn) for score, turn in ranked if score >= min_score]
    if not above_gate:
        return None, top_score
    try:
        from tokensafe.memory_ranker import diversify_greedy

        hits = diversify_greedy(
            above_gate,
            limit=limit,
            group_fn=lambda t: str(getattr(t, "session", "") or ""),
            tokens_fn=lambda t: set(tokenize(f"{t.text} {t.tool_text}")),
            max_per_group=2,
        )
    except Exception:
        hits = above_gate[:limit]
    if not hits:
        return None, top_score

    lines: List[str] = ["[TokenSafe Prior Session Match]"]
    for _score, turn in hits:
        snip = _snippet(turn.text or turn.tool_text, limit=130)
        if not snip.strip():
            continue
        age_tag = ", older" if _turn_is_older(turn.ts) else ""
        line = (
            f"- [{turn.session}#{turn.index} {turn.role}{age_tag}] {snip} "
            f"(expand: session_context(action='recall_transcript', id='{turn.key}'))"
        )
        if sum(len(part) + 1 for part in lines) + len(line) > max_chars:
            if len(lines) == 1:
                budget = max(40, max_chars - len(lines[0]) - 2)
                lines.append(line[: budget - 1] + "…")
            break
        lines.append(line)
    rendered = "\n".join(lines) if len(lines) > 1 else None
    return rendered, top_score


def match_for_prompt(
    query: str,
    cwd: str = "",
    session_id: str = "",
    exclude_transcript: str = "",
    max_files: int = 8,
    time_budget_ms: int = 120,
    min_score: float = 3.0,
    limit: int = 2,
    max_chars: int = 450,
    _score_out: Optional[List[float]] = None,
) -> Optional[str]:
    """Return a compact prior-session pointer block for a first user prompt.

    Enforces strict project scoping (never falls back to unrelated workspaces),
    excludes the active session/transcript, and respects ``time_budget_ms``.
    """
    hit, top_score = _match_for_prompt_with_score(
        query=query,
        cwd=cwd,
        session_id=session_id,
        exclude_transcript=exclude_transcript,
        max_files=max_files,
        time_budget_ms=time_budget_ms,
        min_score=min_score,
        limit=limit,
        max_chars=max_chars,
    )
    if _score_out is not None:
        _score_out.append(top_score)
    return hit


def maybe_match_first_prompt(
    tracker: Any,
    session_id: str,
    prompt: str,
    cwd: str,
    transcript_path: str = "",
    already_checked: Optional[bool] = None,
) -> Optional[str]:
    """One-shot per-session prior-session match for UserPromptSubmit / PreInvocation."""
    if already_checked:
        return None
    sid = str(session_id or "").strip()
    if not sid or not str(prompt or "").strip() or len(tokenize(prompt)) < 3:
        return None
    try:
        if tracker is None:
            from tokensafe.metrics import MetricsTracker
            tracker = MetricsTracker()
        if already_checked is None and tracker.get_last_event(sid, "PRIOR_CONTEXT_INJECTED"):
            return None
    except Exception:
        return None
    scores: List[float] = []
    hit = match_for_prompt(
        query=prompt,
        cwd=cwd,
        session_id=sid,
        exclude_transcript=transcript_path,
        _score_out=scores,
    )
    top_score = float(scores[0]) if scores else 0.0
    try:
        tracker.record_event(
            session_id=sid,
            event_type="PRIOR_CONTEXT_INJECTED",
            original_tokens=0,
            optimized_tokens=0,
            details={
                "matched": bool(hit),
                "zero_inject": not bool(hit),
                "top_score": round(top_score, 4),
            },
        )
    except Exception as _ts_exc:
        _ts_record_swallowed('transcript_recall', _ts_exc)
    return hit
