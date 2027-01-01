"""Was a suspicious string delivered to the model, invented by it, or rewritten in flight?

Three reports of "prompt injection" turned out to have three different shapes:

* a phrase that first appears in `response.reasoning` with a clean request in
  the same call is the model's own invention;
* a phrase whose earliest copy sits in `request.messages` as an `assistant`
  turn is the model's output replayed as history -- input, but its author is
  the model, not the user;
* a phrase that first appears in the reasoning *while a local proxy sits
  between the client and the model* is unattributable: the rollout file logs
  `request` before the proxy rewrites the trailing user turn (prompt
  compaction, ingress staging), so the request row proves only what the client
  sent, not what the model was handed.

Reading any of these as proof of "what arrived" is how a false alarm spreads:
the model's reasoning is not an input log, and a client-side request row is
not the wire payload. This module answers with the earliest evidence it has
and names the layer when that evidence cannot settle authorship.

Layout of `~/.zcode/cli/rollout/model-io-<session>.jsonl`, one JSON object per
model call::

    {request: {messages: [{role, content, toolCalls}], ...},
     response: {reasoningText, text, toolCalls, headers}, sessionId, turnId, ...}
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
REQUEST_SYSTEM = "request.system"
#: Model output replayed as history (assistant text, tool calls/results). It was
#: in the request, but the model itself put it there on an earlier turn.
REQUEST_HISTORY = "request.history"
REQUEST_REPLAYED_REASONING = "request.replayed_reasoning"
RESPONSE_REASONING = "response.reasoning"
RESPONSE_TEXT = "response.text"
RESPONSE_TOOLCALL = "response.toolcall"

#: Kinds that prove the string was in the model's input for that call.
INPUT_KINDS = (REQUEST_USER_PROMPT, REQUEST_USER_HOOK, REQUEST_SYSTEM)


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


def _history_kind(message: Dict[str, Any]) -> str:
    """A non-user message in `request.messages` is replayed, not newly delivered.

    The model's own reasoning comes back as an `assistant` message with a
    `reasoning` block; a plain assistant turn and tool traffic are history too.
    None of it is evidence that someone injected the string on this call.
    """
    content = message.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "reasoning":
                return REQUEST_REPLAYED_REASONING
    return REQUEST_HISTORY


def _scan_request(request: Dict[str, Any], needle: str) -> List[Tuple[str, str]]:
    hits: List[Tuple[str, str]] = []
    messages = request.get("messages") or []
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "")
            if role == "system" or role == "developer":
                kind = REQUEST_SYSTEM
            elif role == "user":
                kind = _message_kind(message)
            else:
                kind = _history_kind(message)
            text = _text_of(message.get("content"))
            if needle in text:
                hits.append((kind, text))
            calls = message.get("toolCalls")
            if isinstance(calls, list) and needle in json.dumps(calls, ensure_ascii=False):
                hits.append((REQUEST_HISTORY, json.dumps(calls, ensure_ascii=False)))
    # Top-level system prompt is input; every other request field is metadata.
    for key, value in request.items():
        if key == "messages":
            continue
        blob = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if needle in blob:
            hits.append((REQUEST_SYSTEM if key == "system" else REQUEST_HISTORY, blob[:2000]))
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


def _proxy_rewrites(session_id: str) -> List[Dict[str, Any]]:
    """PROMPT events where the local proxy rewrote the trailing user turn.

    Only counters and the mode/action labels are read; prompt text is never
    touched. The proxy logs nothing as a full body by default, so this table is
    the one durable trace that a request changed after the client wrote its
    rollout line.
    """
    if not session_id:
        return []
    db = os.path.join(os.path.expanduser("~"), ".tokensafe", "data", "metrics.db")
    if not os.path.exists(db):
        return []
    needle = session_id[5:] if session_id.startswith("sess_") else session_id
    rows: List[Dict[str, Any]] = []
    try:
        import sqlite3

        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
        try:
            cursor = con.execute(
                "select timestamp, original_tokens, optimized_tokens, details from events "
                "where event_type='PROMPT' and session_id like ? and "
                "(details like '%proxy_replace%' or details like '%proxy_ingress%') "
                "order by id desc limit 5",
                (f"%{needle}%",),
            )
            for stamp, original, optimized, details in cursor.fetchall():
                entry: Dict[str, Any] = {
                    "timestamp": stamp,
                    "original_tokens": original,
                    "optimized_tokens": optimized,
                }
                try:
                    parsed = json.loads(details or "{}")
                except (ValueError, TypeError):
                    parsed = {}
                for key in ("mode", "action", "symbol"):
                    if parsed.get(key):
                        entry[key] = parsed[key]
                rows.append(entry)
        finally:
            con.close()
    except Exception:
        return []
    return rows


def _proxy_audit_path(explicit: Optional[str] = None, rollout_dir: Optional[str] = None) -> str:
    if explicit:
        return explicit
    env_path = os.environ.get("TOKENSAFE_PROXY_AUDIT_PATH", "").strip()
    if env_path:
        return env_path
    if rollout_dir is not None:
        return ""
    try:
        from tokensafe.paths import resolve_data_dir

        return os.path.join(resolve_data_dir(), "proxy_audit.jsonl")
    except Exception:
        return os.path.join(os.path.expanduser("~"), ".tokensafe", "data", "proxy_audit.jsonl")


def _proxy_audit_scan(
    needle: str,
    sessions: List[str],
    session_filter: Optional[str],
    audit_path: str,
) -> Tuple[bool, List[Dict[str, Any]], bool]:
    """Check outbound wire audit records in proxy_audit.jsonl for matching sessions.

    Returns (records with text exist, matches, records without text exist): only
    a record that kept its text can show that a string was not sent."""
    if not audit_path or not os.path.exists(audit_path):
        return False, [], False
    present = textless = False
    matches: List[Dict[str, Any]] = []
    targets = [s for s in sessions if s]
    if session_filter and session_filter not in targets:
        targets.append(session_filter)
    try:
        with open(audit_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except (ValueError, TypeError):
                    continue
                sid = str(rec.get("session_id") or "")
                if targets:
                    if not sid or not any((t == sid or t in sid or sid in t) for t in targets):
                        continue
                if "system" not in rec and "tail_user" not in rec:
                    textless = True
                    continue
                present = True
                for field in ("system", "tail_user"):
                    val = str(rec.get(field) or "")
                    if needle in val:
                        matches.append({
                            "ts": rec.get("ts") or "",
                            "session_id": sid,
                            "field": field,
                            "mutation_kinds": rec.get("mutation_kinds") or [],
                            "snippet": _snippet(val, needle),
                        })
                        if len(matches) >= 5:
                            return True, matches, textless
    except OSError:
        return False, [], False
    # One unsearchable request is enough to leave the string's absence unproven.
    return present and not textless, matches, textless


def inspect(
    needle: str,
    session: Optional[str] = None,
    rollout_dir: Optional[str] = None,
    max_calls: int = 5000,
    proxy_audit_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Trace one string through the rollout logs and proxy wire audit.

    The earliest verifiable occurrence settles authorship:
    - Confirmed on wire in proxy_audit.jsonl -> `proxy-rewritten`.
    - Direct user/hook/system input without unlogged proxy rewrite -> `delivered`.
    - First seen only in replayed `assistant`/tool history (`request.history` /
      `request.replayed_reasoning`) -> `inconclusive` (never `delivered`).
    - First seen in `response.reasoning` with a clean request (and wire audit
      if proxied) -> `model-invented`.
    """
    needle = str(needle or "").strip()
    report: Dict[str, Any] = {
        "needle": needle,
        "rollouts": [],
        "calls_scanned": 0,
        "occurrences": {},
        "first": None,
        "verdict": "absent",
        "via_proxy": False,
        "proxy_server": "",
        "sessions": [],
        "proxy_rewrites": [],
        "audit_present": False,
        "audit_matches": [],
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
                req = call.get("request") or {}
                hits = _scan_request(req, needle)
                hits += _scan_response(call.get("response") or {}, needle)
                hdrs = (call.get("response") or {}).get("headers") or {}
                server = str(hdrs.get("server") or hdrs.get("Server") or "")
                if server.startswith("BaseHTTP/"):
                    report["via_proxy"] = True
                    report["proxy_server"] = server
                sid = str(call.get("sessionId") or "")
                if sid and sid not in report["sessions"]:
                    report["sessions"].append(sid)
                is_tail = (
                    isinstance(req, dict)
                    and (req.get("messagesKind") == "tail" or int(req.get("messageOffset") or 0) > 0)
                )
                for kind, value in hits:
                    report["occurrences"][kind] = report["occurrences"].get(kind, 0) + 1
                    if report["first"] is None:
                        report["first"] = {
                            "file": os.path.basename(path),
                            "line": lineno,
                            "kind": kind,
                            "tail": is_tail,
                            "snippet": _snippet(value, needle),
                        }

    if rollout_dir is None:
        for sid in report["sessions"][:3]:
            room = 5 - len(report["proxy_rewrites"])
            if room <= 0:
                break
            report["proxy_rewrites"].extend(_proxy_rewrites(sid)[:room])
    audit_path = _proxy_audit_path(proxy_audit_path, rollout_dir=rollout_dir)
    audit_present, audit_matches, audit_textless = _proxy_audit_scan(needle, report["sessions"], session, audit_path)
    report["audit_present"] = audit_present
    report["audit_matches"] = audit_matches
    proxied = bool(report.get("via_proxy") or report["proxy_rewrites"] or audit_present or audit_textless)

    if audit_matches:
        first_hit = audit_matches[0]
        report["verdict"] = "proxy-rewritten"
        mut = ",".join(first_hit.get("mutation_kinds") or []) or "none"
        report["explanation"] = (
            f"Confirmed on the outbound proxy wire in proxy_audit.jsonl "
            f"(field={first_hit['field']}, mutations={mut}, ts={first_hit.get('ts', '?')}). "
            "The proxy delivered this text to the model after client rollout logging."
        )
        return report

    first = report["first"]
    if first is None:
        tail_note = " Outbound proxy wire audit also had no match." if audit_present else ""
        report["explanation"] = (
            "The string appears in no logged model call. Nothing delivered it to the model, "
            "and the model never said it: whoever reports it is quoting something outside "
            f"these logs.{tail_note}"
        )
        return report
    if first["kind"] in (REQUEST_HISTORY, REQUEST_REPLAYED_REASONING):
        report["verdict"] = "inconclusive"
        tail_note = (
            " The rollout starts mid-session (`messagesKind='tail'` / `messageOffset > 0`), "
            "so the original turn that produced it was truncated before line 1."
            if first.get("tail")
            else ""
        )
        if first["kind"] == REQUEST_REPLAYED_REASONING:
            report["explanation"] = (
                f"Earliest occurrence is already a replayed assistant reasoning block in "
                f"{first['file']} line {first['line']} ({first['kind']}), not new input.{tail_note}"
            )
        else:
            report["explanation"] = (
                f"Earliest occurrence is already inside replayed history ({first['kind']}, "
                f"{first['file']} line {first['line']}), not a user prompt or live reasoning; "
                f"cannot treat replayed history as `delivered`.{tail_note}"
            )
        return report
    if first["kind"] in INPUT_KINDS and (not proxied or audit_present):
        report["verdict"] = "delivered"
        report["explanation"] = (
            f"The string was in the model input of {first['file']} line {first['line']} "
            f"({first['kind']}): it reached the model before the model used it."
        )
        return report
    if proxied and not audit_present and first["kind"] in INPUT_KINDS + (RESPONSE_REASONING,):
        # The input arrives pre-rewritten: the rollout's `request` row is not
        # what the model was sent. Without wire audit coverage for this session,
        # a proxy in front of the model could have rewritten the payload in flight.
        where = (
            f"model input ({first['kind']}, {first['file']} line {first['line']})"
            if first["kind"] in INPUT_KINDS
            else f"the model's reasoning ({first['file']} line {first['line']})"
        )
        report["verdict"] = "proxy-rewritten"
        srv = report.get("proxy_server") or ""
        report["explanation"] = (
            f"The earliest copy is {where}, but a local HTTP proxy sits in front of the "
            "model"
            + (f" ({srv})" if srv else "")
            + ". It can rewrite requests after this rollout file logs `request`, and "
            + ("the wire audit does not keep prompt text (set TOKENSAFE_PROXY_AUDIT=full for the "
               "proxy to record it)" if audit_textless else "no wire audit entry was recorded for this call")
            + ", so authorship is unverified."
        )
        if report["proxy_rewrites"]:
            seen = "; ".join(
                f"{r.get('timestamp', '?')} {r.get('mode', '')} "
                f"{r.get('original_tokens', '?')}->{r.get('optimized_tokens', '?')} tokens"
                for r in report["proxy_rewrites"]
            )
            report["explanation"] += f" Logged rewrites: {seen}."
        return report
    if first["kind"] == RESPONSE_REASONING:
        report["verdict"] = "model-invented"
        wire_note = (
            " Wire audit (`proxy_audit.jsonl`) also confirmed the outbound proxy payload "
            "did not contain it."
            if audit_present
            else ""
        )
        report["explanation"] = (
            f"The earliest occurrence is the model's own reasoning "
            f"({first['file']} line {first['line']}), and the request of that same call "
            "does not contain it. The model produced the phrase itself; any later copy in "
            f"request.messages is that output replayed as history, not an injection.{wire_note}"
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
