"""Subagent delegation: fold the child's rollout into a digest for the parent.

A delegated task returns a report, and the orchestrator then re-reads the same
files to "check" — the burn audit measured 3.0M dead tokens from exactly that
loop. The child's rollout is already on disk (Claude writes
``<project>/<session>/subagents/*.jsonl``), so the hook folds it into a State
Ledger, names the files it already read, and seeds the content cache so a
repeat read costs no slicing.

Honesty: the parent never received the child's tool payloads, so this module
seeds the *content* layer only. It never marks those bytes as delivered, and a
pointer is therefore not offered — the model is told to skip the read, not told
it already has the text.
"""

import json
import os
import time
from typing import Any, Dict, List, Optional

_MAX_DIGEST_CHARS = 1200
_MAX_SEED_FILES = 20
_CHILD_TTL_SECONDS = 15 * 60
_READ_TOOL_NAMES = {"read", "read_file", "view_file", "smart_read_file", "readfile", "cat"}
_AGENT_TOOL_NAMES = {"task", "agent", "subagent", "dispatch_agent", "delegate", "spawn_agent"}


def digest_path(session_id: str) -> str:
    from tokensafe.paths import resolve_data_dir
    import hashlib

    digest = hashlib.sha256(str(session_id or "").encode("utf-8")).hexdigest()[:16]
    return os.path.join(resolve_data_dir(), "subagent_digests", f"{digest}.json")


def _session_id(payload: Dict[str, Any]) -> str:
    for key in ("conversationId", "conversation_id", "session_id", "sessionId"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "default_session"


def _transcript_path(payload: Dict[str, Any]) -> str:
    for key in ("transcriptPath", "transcript_path"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _tool_name(payload: Dict[str, Any]) -> str:
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    for value in (tool_call.get("name"), payload.get("tool_name"), payload.get("toolName")):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def is_agent_tool(tool_name: str) -> bool:
    name = str(tool_name or "").strip().lower()
    if not name:
        return False
    return name in _AGENT_TOOL_NAMES or name.startswith("subagent") or name.startswith("task_")


def find_child_transcript(parent_transcript: str) -> Optional[str]:
    """Newest subagent rollout owned by the parent's session, if any."""
    parent = str(parent_transcript or "").strip()
    if not parent or not os.path.isfile(parent):
        return None
    base = os.path.splitext(os.path.abspath(parent))[0]
    candidates: List[str] = []
    for root in (os.path.join(base, "subagents"), os.path.join(os.path.dirname(os.path.abspath(parent)), "subagents")):
        if not os.path.isdir(root):
            continue
        try:
            for name in os.listdir(root):
                if name.endswith(".jsonl"):
                    candidates.append(os.path.join(root, name))
        except OSError:
            continue
    if not candidates:
        return None
    newest = max(candidates, key=lambda p: os.path.getmtime(p))
    try:
        if time.time() - os.path.getmtime(newest) > _CHILD_TTL_SECONDS:
            return None
    except OSError:
        return None
    return newest


def _iter_jsonl(path: str):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except Exception:
                    continue
    except OSError:
        return


def extract_read_files(child_transcript: str) -> List[str]:
    """Absolute paths the child received in full (read-tool inputs), capped."""
    seen: List[str] = []
    for entry in _iter_jsonl(child_transcript):
        if not isinstance(entry, dict):
            continue
        message = entry.get("message") if isinstance(entry.get("message"), dict) else entry
        blocks = message.get("content") if isinstance(message.get("content"), list) else []
        tool_calls = message.get("tool_calls") if isinstance(message.get("tool_calls"), list) else []
        tool_call = message.get("toolCall") if isinstance(message.get("toolCall"), dict) else {}
        if tool_call:
            tool_calls = [tool_call]
        for block in list(blocks) + list(tool_calls):
            if not isinstance(block, dict):
                continue
            name = str(block.get("name") or block.get("tool_name") or "").strip().lower()
            args = block.get("input") if isinstance(block.get("input"), dict) else (
                block.get("args") if isinstance(block.get("args"), dict) else {}
            )
            if name not in _READ_TOOL_NAMES or not isinstance(args, dict):
                continue
            for key in ("file_path", "path", "FilePath", "TargetFile"):
                value = args.get(key)
                if isinstance(value, str) and value.strip():
                    candidate = os.path.abspath(value.strip())
                    if candidate not in seen:
                        seen.append(candidate)
                    break
            if len(seen) >= _MAX_SEED_FILES:
                return seen
    return seen


def build_digest(child_transcript: str) -> Dict[str, Any]:
    """Folds the child rollout into a State Ledger plus the files it read."""
    digest = ""
    try:
        from tokensafe.history_compactor import HistoryCompactor

        ledger, _orig, _folded, _stats = HistoryCompactor.fold_transcript(child_transcript, 3)
        digest = str(ledger or "").strip()
    except Exception:
        digest = ""
    if len(digest) > _MAX_DIGEST_CHARS:
        digest = digest[:_MAX_DIGEST_CHARS].rstrip() + " ..."
    return {
        "digest": digest,
        "files": extract_read_files(child_transcript),
        "child": os.path.basename(child_transcript),
        "created_at": int(time.time()),
    }


def _write_atomic(path: str, text: str) -> None:
    from tokensafe.atomic_io import write_text_atomic

    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_text_atomic(path, text)


def remember(session_id: str, digest: Dict[str, Any]) -> None:
    if not digest.get("digest") and not digest.get("files"):
        return
    try:
        _write_atomic(digest_path(session_id), json.dumps(digest, ensure_ascii=False))
    except Exception:
        pass


def take(session_id: str) -> Optional[Dict[str, Any]]:
    """Returns the pending digest and consumes it (one injection per delegation)."""
    path = digest_path(session_id)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        return None
    try:
        os.unlink(path)
    except Exception:
        pass
    if not isinstance(data, dict):
        return None
    return data


def seed_cache(session_id: str, files: List[str], tracker: Any = None) -> int:
    """Caches the child's full reads under the parent session (content only)."""
    if not files:
        return 0
    try:
        from tokensafe.agent_firewall import AgentFirewall

        seeded = 0
        for path in files[:_MAX_SEED_FILES]:
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    content = handle.read(AgentFirewall._MAX_CONTENT_CHARS + 1)
            except OSError:
                continue
            if not content or len(content) > AgentFirewall._MAX_CONTENT_CHARS:
                continue
            AgentFirewall.record_cache(
                session_id=session_id,
                file_path=path,
                content=content,
                symbol="",
                tracker=tracker,
            )
            seeded += 1
        return seeded
    except Exception:
        return 0


def record_from_hook(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Hook entry point: called once a delegated tool call returns."""
    if not isinstance(payload, dict) or not is_agent_tool(_tool_name(payload)):
        return None
    session_id = _session_id(payload)
    child = find_child_transcript(_transcript_path(payload))
    if not child:
        return None
    digest = build_digest(child)
    remember(session_id, digest)
    seed_cache(session_id, digest.get("files") or [])
    return digest


def render(digest: Dict[str, Any]) -> str:
    """The text injected into the parent's next turn."""
    lines: List[str] = ["🧩 **Delegation result** (from the subagent's own rollout):"]
    body = str(digest.get("digest") or "").strip()
    if body:
        lines.append(body)
    files = [os.path.basename(path) for path in (digest.get("files") or [])][:12]
    if files:
        lines.append(
            "Already read by the subagent — do not re-read unless you need a full body: "
            + ", ".join(files)
        )
    lines.append("If the digest answers the question, continue; do not re-run the subagent's work.")
    return "\n".join(lines)
