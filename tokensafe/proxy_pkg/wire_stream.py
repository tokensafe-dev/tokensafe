"""SSE-side half of the wire guard: screen streamed tool calls before the client sees them.

A tool call is only knowable once its arguments stop streaming, so the events
carrying a tool call are held back (per call index) until the call completes
(or the stream ends / 64 KiB is exceeded), then screened with the same
wire_guard.screen_tool_call() policy the hooks use. A blocked call never
reaches the client: OpenAI chunks for it are dropped and replaced by a content
delta carrying the refusal; an Anthropic tool_use block is replaced by a text
block with the same index.

Events that carry no tool call pass through untouched and immediately.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
from typing import Any, Dict, List, Optional

from tokensafe import wire_guard


MAX_BUFFER_BYTES = 64 * 1024


def _extract_data(raw: str) -> str:
    parts: List[str] = []
    for line in raw.splitlines():
        if line.startswith("data:"):
            parts.append(line[5:].lstrip())
    return "\n".join(parts)


def _sse_event(data_json: Any, event_name: str = "") -> str:
    body = data_json if isinstance(data_json, str) else json.dumps(data_json, ensure_ascii=False)
    prefix = f"event: {event_name}\n" if event_name else ""
    return f"{prefix}data: {body}\n\n"


class WireSSEBuffer:
    """Hold back streamed tool-call events, screen them, rewrite when blocked."""

    def __init__(self, dialect: str = "openai", cwd: str = "", max_buffer_bytes: int = MAX_BUFFER_BYTES):
        self.dialect = dialect if dialect in ("openai", "anthropic") else ""
        self.cwd = cwd
        self.max_buffer_bytes = max_buffer_bytes
        self._buf = b""
        self.blocked = 0
        self.unchecked = 0
        self.kinds: List[str] = []
        self.reasons: List[str] = []
        # OpenAI: buffered raw events + assembled call arguments by index
        self._openai_events: List[str] = []
        self._openai_bytes = 0
        self._openai_args: Dict[int, List[str]] = {}
        self._openai_names: Dict[int, str] = {}
        self._openai_ids: Dict[int, str] = {}
        self._openai_unchecked: set = set()
        # Anthropic: buffered events per content-block index (tool_use only)
        self._anthropic_open: Dict[int, Dict[str, Any]] = {}
        self._anthropic_order: List[int] = []
        self._anthropic_bytes = 0
        self._anthropic_unchecked: set = set()
        self._kept_tool_use = 0

    # -- public API ---------------------------------------------------------

    def feed(self, chunk: bytes) -> bytes:
        if not self.dialect or not chunk:
            return chunk
        self._buf += chunk
        out = bytearray()
        while True:
            idx_lf = self._buf.find(b"\n\n")
            idx_crlf = self._buf.find(b"\r\n\r\n")
            if idx_lf < 0 and idx_crlf < 0:
                break
            if idx_crlf >= 0 and (idx_lf < 0 or idx_crlf < idx_lf):
                sep_end = idx_crlf + 4
            else:
                sep_end = idx_lf + 2
            raw = self._buf[:sep_end].decode("utf-8", "replace")
            self._buf = self._buf[sep_end:]
            emitted = self._process(raw)
            if emitted:
                out += emitted.encode("utf-8")
        return bytes(out)

    def flush(self) -> bytes:
        out: List[str] = []
        if self._buf:
            tail = self._buf.decode("utf-8", "replace")
            self._buf = b""
            out.append(self._process(tail))
        if self.dialect == "openai" and self._openai_events:
            out.append(self._finalize_openai())
        if self.dialect == "anthropic":
            for idx in list(self._anthropic_order):
                out.append(self._close_anthropic_block(idx))
        return "".join(out).encode("utf-8")

    def _blocks_or_unchecked(self, idx: int) -> bool:
        """True when the call at idx already overflowed the buffer (pass-through)."""
        if self.dialect == "openai":
            return idx in self._openai_unchecked
        return idx in self._anthropic_unchecked

    # -- OpenAI chat chunks -------------------------------------------------

    def _process_openai(self, raw: str, data: str) -> str:
        if data.strip() == "[DONE]":
            return self._finalize_openai() + raw
        try:
            payload = json.loads(data)
        except Exception:
            return raw
        choices = payload.get("choices") if isinstance(payload, dict) else None
        if not isinstance(choices, list) or not choices:
            return raw
        chunk_has_tool = False
        finish_reason = None
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            calls = delta.get("tool_calls")
            if isinstance(calls, list) and calls:
                chunk_has_tool = True
            if choice.get("finish_reason"):
                finish_reason = choice.get("finish_reason")
        if chunk_has_tool:
            if self._openai_bytes + len(raw) > self.max_buffer_bytes:
                # Overflow: stop screening and let the rest of the stream through.
                self.unchecked = 1
                emitted = self._finalize_openai()
                for choice in choices:
                    delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
                    for call in delta.get("tool_calls") or []:
                        if isinstance(call, dict):
                            self._openai_unchecked.add(int(call.get("index") or 0))
                self._openai_events.append(raw)
                if finish_reason:
                    return emitted + self._finalize_openai()
                return emitted
            self._openai_events.append(raw)
            self._openai_bytes += len(raw)
            for choice in choices:
                delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
                for call in delta.get("tool_calls") or []:
                    if not isinstance(call, dict):
                        continue
                    idx = int(call.get("index") or 0)
                    fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                    if fn.get("name"):
                        self._openai_names[idx] = str(fn.get("name"))
                    if call.get("id"):
                        self._openai_ids[idx] = str(call.get("id"))
                    args = fn.get("arguments")
                    if isinstance(args, str) and args:
                        self._openai_args.setdefault(idx, []).append(args)
            if finish_reason:
                return self._finalize_openai()
            return ""
        if finish_reason and self._openai_events:
            emitted = self._finalize_openai()
            if finish_reason in ("tool_calls", "function_call") and self._kept_tool_use == 0:
                try:
                    payload["choices"][0]["finish_reason"] = "stop"
                    return emitted + _sse_event(payload)
                except Exception as _ts_exc:
                    _ts_record_swallowed('proxy_pkg.wire_stream', _ts_exc)
            return emitted + raw
        return raw

    def _finalize_openai(self) -> str:
        events, bytes_held = self._openai_events, self._openai_bytes
        args, names = self._openai_args, self._openai_names
        ids = self._openai_ids
        unchecked = self._openai_unchecked
        self._openai_events, self._openai_bytes = [], 0
        self._openai_args, self._openai_names, self._openai_ids, self._openai_unchecked = {}, {}, {}, set()
        if not events:
            return ""
        blocked: Dict[int, Dict[str, Any]] = {}
        for idx, parts in args.items():
            if idx in unchecked:
                continue
            verdict = wire_guard.screen_tool_call(
                names.get(idx, ""), "".join(parts) or "{}", cwd=self.cwd
            )
            if verdict["decision"] == "deny":
                blocked[idx] = verdict
        if not blocked:
            self._kept_tool_use += 1
            return "".join(events)
        dropped = {idx for idx, v in blocked.items() if not isinstance(v.get("rewrite"), dict)}
        out: List[str] = []
        for idx, verdict in sorted(blocked.items()):
            self.blocked += 1
            self.kinds.append(verdict["kind"])
            self.reasons.append(verdict["reason"])
            rewrite = verdict.get("rewrite")
            if isinstance(rewrite, dict):
                # Keep the call alive with harmless arguments so the client's
                # agent loop continues and reads the refusal as the tool result.
                out.append(_sse_event({
                    "id": "wire-guard",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {
                        "role": "assistant",
                        "tool_calls": [{
                            "index": idx,
                            "id": ids.get(idx, f"call_wire_{idx}"),
                            "type": "function",
                            "function": {
                                "name": names.get(idx, ""),
                                "arguments": json.dumps(rewrite, ensure_ascii=False),
                            },
                        }],
                    }, "finish_reason": None}],
                }))
                continue
            refusal = wire_guard.refusal_text(verdict["reason"], verdict["kind"])
            out.append(_sse_event({
                "id": "wire-guard",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": refusal},
                             "finish_reason": None}],
            }))
        for raw in events:
            data = _extract_data(raw)
            try:
                payload = json.loads(data)
            except Exception:
                out.append(raw)
                continue
            kept_any = False
            for choice in payload.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta")
                if not isinstance(delta, dict) or not isinstance(delta.get("tool_calls"), list):
                    continue
                kept = []
                for call in delta["tool_calls"]:
                    idx = int(call.get("index") or 0) if isinstance(call, dict) else -1
                    if idx in blocked:
                        continue
                    kept.append(call)
                if len(kept) != len(delta["tool_calls"]):
                    if kept:
                        delta["tool_calls"] = kept
                        kept_any = True
                    else:
                        delta.pop("tool_calls", None)
                else:
                    kept_any = True
            if kept_any and payload.get("choices") and any(
                isinstance(c, dict) and (c.get("delta") or c.get("finish_reason")) for c in payload["choices"]
            ):
                out.append(_sse_event(payload, "message" if False else ""))
        # Count surviving calls (allowed or rewritten) so the client keeps
        # looping; only a drop-only turn may end with finish=stop.
        if len(dropped) < len(args) or unchecked:
            self._kept_tool_use += 1
        return "".join(out)

    # -- Anthropic events ---------------------------------------------------

    def _process_anthropic(self, raw: str, data: str) -> str:
        try:
            payload = json.loads(data)
        except Exception:
            return raw
        if not isinstance(payload, dict):
            return raw
        etype = str(payload.get("type") or "")
        event_name = ""
        for line in raw.splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()

        if etype == "content_block_start":
            block = payload.get("content_block") if isinstance(payload.get("content_block"), dict) else {}
            if block.get("type") == "tool_use":
                idx = int(payload.get("index") or 0)
                if self._anthropic_bytes + len(raw) > self.max_buffer_bytes:
                    self.unchecked = 1
                    self._anthropic_unchecked.add(idx)
                    return raw
                self._anthropic_open[idx] = {
                    "name": str(block.get("name") or ""),
                    "args": [],
                    "events": [raw],
                    "start": payload,
                }
                self._anthropic_bytes += len(raw)
                self._anthropic_order.append(idx)
                return ""
            return raw

        if etype == "content_block_delta":
            idx = int(payload.get("index") or 0)
            entry = self._anthropic_open.get(idx)
            if entry is None:
                return raw
            delta = payload.get("delta") if isinstance(payload.get("delta"), dict) else {}
            if self._anthropic_bytes + len(raw) > self.max_buffer_bytes:
                self.unchecked = 1
                self._anthropic_unchecked.add(idx)
                return self._close_anthropic_block(idx, emit_overflow=True) + raw
            if delta.get("type") == "input_json_delta":
                entry["args"].append(str(delta.get("partial_json") or ""))
            entry["events"].append(raw)
            self._anthropic_bytes += len(raw)
            return ""

        if etype == "content_block_stop":
            idx = int(payload.get("index") or 0)
            if idx in self._anthropic_open:
                return self._close_anthropic_block(idx) + raw
            return raw

        if etype == "message_delta":
            if self.blocked and self._kept_tool_use == 0:
                delta = payload.get("delta") if isinstance(payload.get("delta"), dict) else {}
                if str(delta.get("stop_reason") or "") == "tool_use":
                    delta["stop_reason"] = "end_turn"
                    return _sse_event(payload, event_name or "message_delta")
            return raw

        if etype == "message_stop":
            out = ""
            for idx in list(self._anthropic_order):
                out += self._close_anthropic_block(idx)
            return out + raw

        return raw

    def _close_anthropic_block(self, idx: int, emit_overflow: bool = True) -> str:
        entry = self._anthropic_open.pop(idx, None)
        if idx in self._anthropic_order:
            self._anthropic_order.remove(idx)
        if entry is None:
            return ""
        self._anthropic_bytes = max(0, self._anthropic_bytes - sum(len(e) for e in entry["events"]))
        events = entry["events"]
        if idx in self._anthropic_unchecked:
            self._kept_tool_use += 1
            return "".join(events) if emit_overflow else ""
        verdict = wire_guard.screen_tool_call(
            entry["name"], "".join(entry["args"]) or "{}", cwd=self.cwd
        )
        if verdict["decision"] != "deny":
            self._kept_tool_use += 1
            return "".join(events)
        self.blocked += 1
        self.kinds.append(verdict["kind"])
        self.reasons.append(verdict["reason"])
        rewrite = verdict.get("rewrite")
        if isinstance(rewrite, dict):
            # Keep the call alive with harmless arguments so the client's
            # agent loop continues and reads the refusal as the tool result.
            self._kept_tool_use += 1
            start_payload = dict(entry.get("start") or {})
            start_block = dict(start_payload.get("content_block") or {})
            start_block["input"] = {}
            start_payload["content_block"] = start_block
            delta = {
                "type": "content_block_delta",
                "index": idx,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": json.dumps(rewrite, ensure_ascii=False),
                },
            }
            return (
                _sse_event(start_payload, "content_block_start")
                + _sse_event(delta, "content_block_delta")
            )
        refusal = wire_guard.refusal_text(verdict["reason"], verdict["kind"])
        start = {
            "type": "content_block_start",
            "index": idx,
            "content_block": {"type": "text", "text": ""},
        }
        delta = {
            "type": "content_block_delta",
            "index": idx,
            "delta": {"type": "text_delta", "text": refusal},
        }
        return (
            _sse_event(start, "content_block_start")
            + _sse_event(delta, "content_block_delta")
        )

    # -- dispatch -----------------------------------------------------------

    def _process(self, raw: str) -> str:
        if not raw.strip():
            return raw
        data = _extract_data(raw)
        if not data:
            return raw
        if self.dialect == "openai":
            return self._process_openai(raw, data)
        return self._process_anthropic(raw, data)
