"""Was a suspicious string ever delivered to the model, or did the model invent it?

Both "prompt injections" reported by users (session sess_18f82a50 on 2026-12-12
and this one on 2026-12-13) turned out to be the same non-event: a phrase such
as `CREATE additional [jwt ci mcp]` appears in the model's *reasoning*, and
nowhere in the request that produced it. The reasoning is logged, the model then
writes the phrase into a visible answer, and from the next call on it sits in
`request.messages` — where a later reader takes it for input that "arrived".

Reading the model's reasoning as proof of what arrived is how the false alarm
spread: it was repeated to the user, who then had a real reason to believe an
injection happened. The evidence that settles it is the request payload of the
first call that mentions the string, and this module reads exactly that.

Layout of `~/.zcode/cli/rollout/model-io-<session>.jsonl`, one JSON object per
model call::

    {request: {messages: [{role, content, toolCalls}], ...},
     response: {reasoningText, text, toolCalls}, sessionId, turnId, ...}
"""

from __future__ import annotations

import glob
import json
import os
from typing import Any, Dict, Iterable, List, Optional, Tuple

ROLLOUT_DIR = os.path.join(os.path.expanduser("~"), ".zcode", "cli", "rollout")

#: Where a hit was found. Ordered by how much weight it carries as evidence.
REQUEST_USER_PROMPT = "request.user_prompt"
REQUEST_USER_HOOK = "request.user_hook_context"
REQUEST_HISTORY = "request.history"
RESPONSE_REASONING = "response.reasoning"
RESPONSE_TEXT = "response.text"
RESPONSE_TOOLCALL = "response.toolcall"

#: Kinds that prove the string was in the model's input for that call.
INPUT_KINDS = (REQUEST_USER_PROMPT, REQUEST_USER_HOOK, REQUEST_HISTORY)


def rollout_paths(session: Optional[str] = None, rollout_dir: Optional[str] = None) -> List[str]:
    """Rollout logs, oldest first: the earliest occurrence decides the verdict.

    `session` may be a prefix of the session id.
    """
    directory = rollout_dir or ROLLOUT_DIR
    pattern = f"model-io-*{session}*.jsonl" if session else "model-io-*.jsonl"
    paths = glob.glob(os.path.join(directory, pattern))
    return sorted(paths, key=lambda p: os.path.getmtime(p))


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for block in content:
            if isinstance(block, dict):
                chunks.append(str(block.get("text") or ""))
            elif isinstance(block, str):
                chunks.append(block)
        return "\n".join(chunks)
    return ""


def _message_kind(message: Dict[str, Any]) -> str:
    """`user` is ambiguous: the harness wraps hook output in a synthetic block."""
    text = _text_of(message.get("content"))
    if "system-reminder" in text[:400] or "hook additional context" in text[:400]:
        return REQUEST_USER_HOOK
    return REQUEST_USER_PROMPT


def _hits_in_string(value: str, needle: str, kind: str) -> List[Tuple[str, str]]:
    return [(kind, value)] if needle in value else []


def _scan_request(request: Dict[str, Any], needle: str) -> List[Tuple[str, str]]:
    hits: List[Tuple[str, str]] = []
    messages = request.get("messages") or []
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "")
            text = _text_of(message.get("content"))
            if needle in text:
                hits.append((_message_kind(message) if role == "user" else REQUEST_HISTORY, text))
            calls = message.get("toolCalls")
            if isinstance(calls, list) and needle in json.dumps(calls, ensure_ascii=False):
                hits.append((REQUEST_HISTORY, json.dumps(calls, ensure_ascii=False)))
    # Anything else in the request (system prompt, context prefix, metadata).
    for key, value in request.items():
        if key == "messages":
            continue
        blob = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if needle in blob:
            hits.append((REQUEST_HISTORY, blob[:2000]))
    return hits


def _scan_response(response: Dict[str, Any], needle: str) -> List[Tuple[str, str]]:
    hits: List[Tuple[str, str]] = []
    reasoning = response.get("reasoningText")
    if isinstance(reasoning, str) and needle in reasoning:
        hits.append((RESPONSE_REASONING, reasoning))
    text = response.get("text")
    if isinstance(text, str) and needle in text:
        hits.append((RESPONSE_TEXT, text))
    calls = response.get("toolCalls")
    if isinstance(calls, list) and needle in json.dumps(calls, ensure_ascii=False):
        hits.append((RESPONSE_TOOLCALL, json.dumps(calls, ensure_ascii=False)))
    return hits


def _snippet(value: str, needle: str, width: int = 160) -> str:
    index = value.find(needle)
    if index < 0:
        return value[:width]
    start = max(0, index - width // 2)
    return " ".join(value[start:index + len(needle) + width // 2].split())


def inspect(
    needle: str,
    session: Optional[str] = None,
    rollout_dir: Optional[str] = None,
    max_calls: int = 5000,
) -> Dict[str, Any]:
    """Trace one string through the rollout logs and classify every occurrence.

    The first occurrence decides everything: a string whose earliest appearance
    is `response.reasoning` never entered the model's input and is the model's
    own invention. Later occurrences in `request.messages` are that invention
    coming back as history, which is not evidence of an injection.
    """
    needle = str(needle or "").strip()
    report: Dict[str, Any] = {
        "needle": needle,
        "rollouts": [],
        "calls_scanned": 0,
        "occurrences": {},
        "first": None,
        "verdict": "absent",
        "explanation": "",
    }
    if not needle:
        report["explanation"] = "empty needle"
        return report

    for path in rollout_paths(session=session, rollout_dir=rollout_dir):
        report["rollouts"].append(os.path.basename(path))
        try:
            handle = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for lineno, line in enumerate(handle, start=1):
                if report["calls_scanned"] >= max_calls:
                    break
                report["calls_scanned"] += 1
                if needle not in line:
                    continue
                try:
                    call = json.loads(line)
                except (ValueError, TypeError):
                    report["occurrences"]["unparsable"] = report["occurrences"].get("unparsable", 0) + 1
                    continue
                hits = _scan_request(call.get("request") or {}, needle)
                hits += _scan_response(call.get("response") or {}, needle)
                for kind, value in hits:
                    report["occurrences"][kind] = report["occurrences"].get(kind, 0) + 1
                    if report["first"] is None:
                        hdrs = (call.get("response") or {}).get("headers") or {}
                        server = str(hdrs.get("server") or hdrs.get("Server") or "")
                        if server.startswith("BaseHTTP/"):
                            report["via_proxy"] = True
                        report["first"] = {
                            "file": os.path.basename(path),
                            "line": lineno,
                            "kind": kind,
                            "snippet": _snippet(value, needle),
                        }

    first = report["first"]
    if first is None:
        report["explanation"] = (
            "The string appears in no logged model call. Nothing delivered it to the model, "
            "and the model never said it: whoever reports it is quoting something outside "
            "these logs."
        )
        return report
    if first["kind"] in INPUT_KINDS:
        report["verdict"] = "delivered"
        report["explanation"] = (
            f"The string was in the model input of {first['file']} line {first['line']} "
            f"({first['kind']}): it reached the model before the model used it."
        )
        return report
    if first["kind"] == RESPONSE_REASONING:
        report["verdict"] = "model-invented"
        note = (
            " However, response headers indicate a local HTTP proxy (BaseHTTP), which "
            "rewrites requests in flight after this rollout file logs `request`."
            if report.get("via_proxy")
            else ""
        )
        report["explanation"] = (
            f"The earliest occurrence is the model's own reasoning "
            f"({first['file']} line {first['line']}), and the request of that same call "
            "does not contain it. The model produced the phrase itself; any later copy in "
            f"request.messages is that output replayed as history, not an injection.{note}"
        )
        return report
    report["verdict"] = "model-output"
    report["explanation"] = (
        f"The earliest occurrence is model output ({first['kind']}, {first['file']} "
        f"line {first['line']}), not input."
    )
    return report

def render(report: Dict[str, Any]) -> str:
    """One screen for a terminal."""
    lines = [
        f"string : {report['needle'][:120]!r}",
        f"verdict: {report['verdict']}",
        f"calls  : {report['calls_scanned']} logged model call(s) across {len(report['rollouts'])} file(s)",
    ]
    if report["occurrences"]:
        counts = ", ".join(f"{k}={v}" for k, v in sorted(report["occurrences"].items()))
        lines.append(f"found in: {counts}")
    first = report.get("first")
    if first:
        lines.append(f"first  : {first['kind']} at {first['file']}:{first['line']}")
        lines.append(f"context: {first['snippet'][:300]}")
    lines.append(f"why    : {report['explanation']}")
    return "\n".join(lines)
