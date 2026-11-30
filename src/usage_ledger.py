"""Incremental output-usage ledger for host transcripts.

The Stop hook must stay cheap: a transcript grows every turn, so this module
reads only the bytes appended since the previous update and stores the running
totals plus the byte offset in the metrics DB.

Only provider-reported numbers are stored. Hosts whose transcripts carry no
usage object are not written here at all (their output stays "unknown" rather
than an estimate). Callers pass the host name explicitly; nothing is inferred
from the file name.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

from src.metrics import MetricsTracker

_CLAUDE_LIKE = frozenset({"claude", "claude_code", "claude-code", "kimi", "kimi_code"})


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _parse_zcode(line: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """ZCode `model-io-*.jsonl`: usage sits on the response object."""
    resp = line.get("response")
    if not isinstance(resp, dict):
        return None
    usage = resp.get("usage")
    if not isinstance(usage, dict):
        return None
    out = _int(usage.get("outputTokens") or usage.get("output_tokens"))
    inp = _int(usage.get("inputTokens") or usage.get("input_tokens"))
    cache = _int(usage.get("cacheReadTokens") or usage.get("cacheReadInputTokens"))
    if not (out or inp or cache):
        return None
    req = line.get("request") if isinstance(line.get("request"), dict) else {}
    return {
        "input": inp,
        "cache_read": cache,
        "output": out,
        "reasoning_chars": len(str(resp.get("reasoningText") or "")),
        "visible_chars": len(str(resp.get("text") or "")),
        "tool_calls": len(resp.get("toolCalls") or []),
        "model": str(line.get("model") or resp.get("model") or req.get("model") or ""),
    }


def _parse_claude_like(line: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Claude Code / Kimi transcript: usage on `message`, content blocks split
    visible text, thinking, and tool_use."""
    msg = line.get("message") if isinstance(line.get("message"), dict) else line
    if not isinstance(msg, dict):
        return None
    usage = msg.get("usage")
    if not isinstance(usage, dict):
        return None
    out = _int(usage.get("output_tokens"))
    inp = _int(usage.get("input_tokens"))
    cache = _int(usage.get("cache_read_input_tokens"))
    if not (out or inp or cache):
        return None
    reasoning = 0
    visible = 0
    tools = 0
    content = msg.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "thinking":
                reasoning += len(str(block.get("thinking") or ""))
            elif kind == "text":
                visible += len(str(block.get("text") or ""))
            elif kind in ("tool_use", "toolUse"):
                tools += 1
    return {
        "input": inp,
        "cache_read": cache,
        "output": out,
        "reasoning_chars": reasoning,
        "visible_chars": visible,
        "tool_calls": tools,
        "model": str(msg.get("model") or line.get("model") or ""),
    }


def _parser_for(agent: str):
    key = (agent or "").strip().lower()
    if key == "zcode":
        return _parse_zcode
    if key in _CLAUDE_LIKE:
        return _parse_claude_like
    return None


def update_from_transcript(
    transcript_path: str,
    agent: str,
    session_id: str,
    tracker: Optional[MetricsTracker] = None,
) -> Optional[Dict[str, Any]]:
    """Reads only the bytes appended since the last call and upserts totals.

    Idempotent: a second call with no new bytes leaves the counters untouched.
    Returns the updated row, or None when the host/source cannot report usage.
    """
    if not transcript_path or not session_id:
        return None
    parser = _parser_for(agent)
    if parser is None:
        return None
    try:
        size = os.path.getsize(transcript_path)
    except OSError:
        return None

    tracker = tracker or MetricsTracker()
    prev = tracker.get_usage_session(session_id) or {}
    offset = _int(prev.get("offset"))
    if size < offset:
        # Transcript was rotated or rewritten: start the counters over.
        offset = 0
        prev = {}

    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read()
    except OSError:
        return None

    # Only complete lines are consumed; a half-written tail is retried next time.
    last_newline = chunk.rfind(b"\n")
    if last_newline < 0:
        return None
    body = chunk[: last_newline + 1]
    new_offset = offset + last_newline + 1

    totals = {
        "llm_turns": _int(prev.get("llm_turns")),
        "tool_calls": _int(prev.get("tool_calls")),
        "input_tokens": _int(prev.get("input_tokens")),
        "cache_read_tokens": _int(prev.get("cache_read_tokens")),
        "output_tokens": _int(prev.get("output_tokens")),
        "reasoning_chars": _int(prev.get("reasoning_chars")),
        "visible_chars": _int(prev.get("visible_chars")),
    }
    model = str(prev.get("model") or "")

    for raw in body.splitlines():
        if not raw.strip():
            continue
        try:
            line = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(line, dict):
            continue
        parsed = parser(line)
        if not parsed:
            continue
        totals["llm_turns"] += 1
        totals["tool_calls"] += parsed["tool_calls"]
        totals["input_tokens"] += parsed["input"]
        totals["cache_read_tokens"] += parsed["cache_read"]
        totals["output_tokens"] += parsed["output"]
        totals["reasoning_chars"] += parsed["reasoning_chars"]
        totals["visible_chars"] += parsed["visible_chars"]
        if parsed["model"]:
            model = parsed["model"]

    tracker.upsert_usage(
        session_id=session_id,
        agent=agent,
        model=model,
        source="measured",
        llm_turns=totals["llm_turns"],
        tool_calls=totals["tool_calls"],
        input_tokens=totals["input_tokens"],
        cache_read_tokens=totals["cache_read_tokens"],
        output_tokens=totals["output_tokens"],
        reasoning_chars=totals["reasoning_chars"],
        visible_chars=totals["visible_chars"],
        offset=new_offset,
    )
    return {
        "session_id": session_id,
        "agent": agent,
        "model": model,
        "source": "measured",
        **totals,
        "offset": new_offset,
    }
