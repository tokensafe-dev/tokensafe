"""Thinking blocks that are valid only in the conversation they were written in.

From Claude Opus 5.5, Sonnet 5.5, Haiku 5.5 and Fable 5.1 on, the signature of a
thinking block also covers the system prompt, the tools and every message before
it. A request that replays the block after an edit of any of those is refused
with a 400. Blocks may be left out from the front of the history, never from the
middle. So history is rewritten for these models only together with leaving out
the thinking that was written before the rewrite, and from then on every time.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

_BOUND = re.compile(r"claude-(?:(opus|sonnet|haiku)|(?:fable|mythos))-(\d+)(?:[-.](\d{1,2}))?(?!\d)")
_THINKING = ("thinking", "redacted_thinking")
REFUSAL = b"bound to a different conversation"


def binds_thinking(model: str) -> bool:
    match = _BOUND.search((model or "").lower())
    if not match:
        return False
    version = (int(match.group(2)), int(match.group(3) or 0))
    return version >= ((5, 5) if match.group(1) else (5, 1))


def _is_thinking(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") in _THINKING


def has_thinking(messages: List[Any]) -> bool:
    return any(
        isinstance(m, dict) and (m.get("_tokensafe_thinking") or any(map(_is_thinking, m.get("_tokensafe_verbatim") or [])))
        for m in messages
    )


def without_thinking(messages: List[Any], upto: int) -> List[Any]:
    """The conversation without the thinking of its first `upto` messages."""
    out: List[Any] = []
    for index, msg in enumerate(messages):
        if index < upto and isinstance(msg, dict) and has_thinking([msg]):
            msg = {k: v for k, v in msg.items() if k != "_tokensafe_thinking"}
            if "_tokensafe_verbatim" in msg:
                msg["_tokensafe_verbatim"] = [b for b in msg["_tokensafe_verbatim"] if not _is_thinking(b)]
            if not (msg.get("_tokensafe_verbatim") or msg.get("content") or msg.get("tool_calls")):
                continue
        out.append(msg)
    return out


def strip_request(payload: Dict[str, Any]) -> bool:
    """Leaves every thinking block out of an Anthropic request; True when there was one."""
    found, out = False, []
    for msg in payload.get("messages") or []:
        content = msg.get("content")
        if isinstance(content, list) and any(map(_is_thinking, content)):
            found = True
            msg = {**msg, "content": [b for b in content if not _is_thinking(b)]}
            if not msg["content"]:
                continue
        out.append(msg)
    payload["messages"] = out
    return found
