"""Notes the proxy adds to a conversation, kept byte-stable on later turns.

The client never sees what the proxy added, so the next request carries the
original message again. A note sent once and then missing is an edit of the
history: the provider's prompt cache misses from that message on. Every note is
therefore appended to the end of the newest message, remembered, and appended
again to the same message on every later request.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List, Optional

from tokensafe.proxy_pkg.prompt_replay import (
    get_cached_prompt_replacement,
    put_cached_prompt_replacement,
)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str)
        )
    return ""


def message_keys(messages: List[Any]) -> List[str]:
    """Identity of every message that can carry a note; "" for the others.

    Tool results are known by call id, because their text may be folded later.
    The same prompt or a reused call id can occur twice, so the occurrence is
    part of the key."""
    seen: Counter = Counter()
    keys: List[str] = []
    for msg in messages:
        role = msg.get("role") if isinstance(msg, dict) else ""
        ident = ""
        if role == "tool":
            ident = str(msg.get("tool_call_id") or "")
        elif role == "user":
            ident = _text(msg.get("content"))
        if not ident:
            keys.append("")
            continue
        base = f"{role}\x00{ident}"
        keys.append(f"{base}\x00{seen[base]}")
        seen[base] += 1
    return keys


def added_text(before: Any, after: Any) -> str:
    """The suffix `after` carries on top of `before`, "" when it is not a suffix."""
    old, new = _text(before), _text(after)
    return new[len(old):] if new.startswith(old) else ""


def _append(msg: Dict[str, Any], note: str, stored: str = "") -> Dict[str, Any]:
    content = msg.get("content")
    if isinstance(content, list):
        last = content[-1] if content else None
        if stored and isinstance(last, dict) and last.get("text") == stored:
            # A second note joins the first one's block, as the replay sends them.
            return {**msg, "content": [*content[:-1], {**last, "text": stored + note}]}
        return {**msg, "content": [*content, {"type": "text", "text": note}]}
    return {**msg, "content": f"{content or ''}{note}"}


def append_note(messages: List[Any], note: str, key: str, scope: str) -> List[Any]:
    """Appends `note` to the last message and remembers it under `key`."""
    if not messages or not note:
        return messages
    stored = ""
    if key:
        stored = get_cached_prompt_replacement(key, scope=f"note|{scope}") or ""
        put_cached_prompt_replacement(key, stored + note, scope=f"note|{scope}")
    return [*messages[:-1], _append(messages[-1], note, stored)]


def replay_notes(messages: List[Any], keys: List[str], scope: str) -> List[Any]:
    """Appends the remembered notes to their messages; no-op where already there."""
    out: Optional[List[Any]] = None
    for index, key in enumerate(keys):
        note = get_cached_prompt_replacement(key, scope=f"note|{scope}") if key else None
        if not note or _text(messages[index].get("content")).endswith(note):
            continue
        out = list(messages) if out is None else out
        out[index] = _append(messages[index], note)
    return messages if out is None else out


def pinned_block(key: str, scope: str, build: Any, refresh: bool = False) -> List[str]:
    """`build()`'s blocks as first decided for this session, an empty decision included.

    The workspace caches behind the block refresh every minute; `refresh` is for
    a cold prompt cache, when a new text costs nothing."""
    cached = None if refresh else get_cached_prompt_replacement(key, scope=f"system|{scope}")
    if cached is None:
        cached = "\n".join(build()) or "\n"
        put_cached_prompt_replacement(key, cached, scope=f"system|{scope}")
    return [cached] if cached.strip() else []
