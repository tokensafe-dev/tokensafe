"""SSE event broadcasting and OpenAI/Anthropic/Responses streaming translators."""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import queue
import secrets
import threading
import time
from typing import Any, Dict, List, Optional

from tokensafe.proxy_pkg.providers import (
    _ANTHROPIC_FINISH_MAP,
    _RESPONSES_ID_PREFIX,
    _responses_envelope,
    _responses_function_item,
    _responses_message_item,
    _responses_usage,
)


class EventBroadcaster:
    """Thread-safe pub/sub for Server-Sent Events (SSE) streaming."""
    def __init__(self):
        self._subscribers: List[queue.Queue] = []
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=50)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def has_subscribers(self) -> bool:
        with self._lock:
            return bool(self._subscribers)

    def publish(self, event_type: str, data: Dict[str, Any]):
        # Live relay: anonymized metadata copy to the cloud live view (best-effort)
        try:
            from tokensafe.live_relay import LIVE_RELAY
            LIVE_RELAY.record(event_type, data if isinstance(data, dict) else {})
        except Exception as _ts_exc:
            _ts_record_swallowed('proxy_pkg.streaming', _ts_exc)
        payload = f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        with self._lock:
            dead = []
            for q in self._subscribers:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
            for d in dead:
                self._subscribers.remove(d)
                try:
                    d.get_nowait()
                except queue.Empty:
                    pass
                try:
                    d.put_nowait(None)
                except queue.Full:
                    pass


BROADCASTER = EventBroadcaster()


class _OpenAISSEToAnthropicTranslator:
    """Converts an OpenAI chat.completion.chunk SSE stream into Anthropic /v1/messages SSE events."""

    def __init__(self, model: str = ""):
        self.model = model or "claude"
        self._buf = b""
        self._started = False
        self._text_open = False
        self._tool_open: Dict[int, int] = {}
        self._open_tool_blocks: Dict[int, int] = {}
        self._block_index = -1
        self._msg_id = f"msg_{int(time.time() * 1000)}_{secrets.token_hex(4)}"
        self._done = False
        self._finished = False
        self._usage_out = 0

    def _event(self, name: str, data: Dict[str, Any]) -> bytes:
        return (f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n").encode("utf-8")

    def _start_message(self) -> bytes:
        self._started = True
        return self._event("message_start", {
            "type": "message_start",
            "message": {
                "id": self._msg_id, "type": "message", "role": "assistant",
                "model": self.model, "content": [],
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        })

    def _close_open_blocks(self) -> bytes:
        out = b""
        if self._text_open:
            out += self._event("content_block_stop", {"type": "content_block_stop", "index": self._text_block_idx})
            self._text_open = False
        for _idx, blk_idx in sorted(self._open_tool_blocks.items()):
            out += self._event("content_block_stop", {"type": "content_block_stop", "index": blk_idx})
        self._open_tool_blocks.clear()
        return out

    def _handle_chunk(self, chunk: Dict[str, Any]) -> bytes:
        out = b""
        if not self._started:
            out += self._start_message()
        choices = chunk.get("choices") or []
        choice = choices[0] if choices else {}
        delta = choice.get("delta") or {}
        if isinstance(delta.get("content"), str) and delta["content"]:
            if not self._text_open:
                if self._open_tool_blocks:
                    out += self._close_open_blocks()
                self._block_index += 1
                self._text_block_idx = self._block_index
                out += self._event("content_block_start", {"type": "content_block_start", "index": self._text_block_idx, "content_block": {"type": "text", "text": ""}})
                self._text_open = True
            out += self._event("content_block_delta", {"type": "content_block_delta", "index": self._text_block_idx, "delta": {"type": "text_delta", "text": delta["content"]}})
        for tc in delta.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            idx = int(tc.get("index") or 0)
            if idx not in self._open_tool_blocks:
                if self._text_open:
                    out += self._event("content_block_stop", {"type": "content_block_stop", "index": self._text_block_idx})
                    self._text_open = False
                self._block_index += 1
                blk_idx = self._block_index
                self._tool_open[idx] = blk_idx
                self._open_tool_blocks[idx] = blk_idx
                fn = tc.get("function") or {}
                out += self._event("content_block_start", {
                    "type": "content_block_start", "index": blk_idx,
                    "content_block": {"type": "tool_use", "id": tc.get("id") or f"toolu_{idx}", "name": fn.get("name") or "unknown", "input": {}},
                })
            else:
                blk_idx = self._open_tool_blocks[idx]
            fn = tc.get("function") or {}
            if fn.get("arguments"):
                out += self._event("content_block_delta", {"type": "content_block_delta", "index": blk_idx, "delta": {"type": "input_json_delta", "partial_json": fn["arguments"]}})
        finish = choice.get("finish_reason")
        usage = chunk.get("usage") or {}
        if usage.get("completion_tokens"):
            self._usage_out = int(usage["completion_tokens"])
        if finish and not self._finished:
            self._finished = True
            out += self._close_open_blocks()
            stop_reason = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use"}.get(finish, "end_turn")
            out += self._event("message_delta", {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": self._usage_out},
            })
        return out

    def feed(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        self._buf += chunk
        out = b""
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                break
            line = self._buf[:nl].rstrip(b"\r")
            self._buf = self._buf[nl + 1:]
            if not line:
                continue
            if not line.startswith(b"data:"):
                continue
            body = line[5:].strip()
            if body == b"[DONE]":
                if not self._done:
                    self._done = True
                    out += self._close_open_blocks()
                    if not self._finished:
                        self._finished = True
                        out += self._event("message_delta", {
                            "type": "message_delta",
                            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                            "usage": {"output_tokens": self._usage_out},
                        })
                    out += self._event("message_stop", {"type": "message_stop"})
                continue
            try:
                data = json.loads(body.decode("utf-8"))
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.streaming', _ts_exc)
                continue
            if isinstance(data, dict):
                out += self._handle_chunk(data)
        return out

    def flush(self) -> bytes:
        """Emits final Anthropic close events if the upstream ended abruptly."""
        if self._done and self._started:
            return b""
        out = b""
        if not self._started:
            out += self._start_message()
        out += self._close_open_blocks()
        if not self._done:
            if not self._finished:
                self._finished = True
                out += self._event("message_delta", {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": self._usage_out},
                })
            out += self._event("message_stop", {"type": "message_stop"})
        self._done = True
        return out


class _AnthropicSSETranslator:
    """Converts an Anthropic /v1/messages SSE event stream into OpenAI chat.completion.chunk SSE lines."""

    def __init__(self, model: str = ""):
        self.model = model or "claude"
        self._buf = b""
        self._tool_blocks: Dict[int, Dict[str, Any]] = {}
        self._chunk_id = f"chatcmpl-{int(time.time() * 1000)}-{secrets.token_hex(4)}"
        self._done = False
        self._usage_in = 0

    def _chunk(self, delta: Dict[str, Any], finish: Any = None) -> bytes:
        payload = {
            "id": self._chunk_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        return (b"data: " + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\n")

    _model_state_lock = threading.Lock()
    _global_model_state_model = ""
    _global_model_state_ts = 0.0

    def _touch_proxy_model_state(self, model: str) -> None:
        """Persists the last-seen model so hook-side attribution can read it:
        adapters resolve event models from ~/.tokensafe/data/proxy_state.json
        because lifecycle hosts never pass the model to hooks. Throttled to one
        write per 30s (or on model change); never raises."""
        now = time.time()
        cls = type(self)
        with cls._model_state_lock:
            if model == cls._global_model_state_model and now - cls._global_model_state_ts < 30.0:
                return
            cls._global_model_state_ts = now
            cls._global_model_state_model = model
            tmp = ""
            try:
                from tokensafe.paths import resolve_data_dir
                state_path = os.path.join(resolve_data_dir(), "proxy_state.json")
                tmp = f"{state_path}.tmp.{os.getpid()}.{threading.get_ident()}"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"model": str(model or "")[:64], "ts": now}, f)
                os.replace(tmp, state_path)
                tmp = ""
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.streaming', _ts_exc)
            finally:
                if tmp:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass

    def _handle_event(self, event: str, data: Dict[str, Any]) -> bytes:
        out = b""
        if event == "message_start":
            msg = data.get("message") or {}
            if msg.get("model"):
                self.model = msg["model"]
                self._touch_proxy_model_state(str(self.model))
            self._usage_in = int((msg.get("usage") or {}).get("input_tokens") or 0)
            out += self._chunk({"role": "assistant", "content": ""})
        elif event == "content_block_start":
            blk = data.get("content_block") or {}
            if blk.get("type") == "tool_use":
                idx = int(data.get("index") or 0)
                self._tool_blocks[idx] = {"id": blk.get("id") or "toolu_call", "name": blk.get("name") or "unknown"}
                out += self._chunk({"tool_calls": [{"index": idx, "id": self._tool_blocks[idx]["id"], "type": "function", "function": {"name": self._tool_blocks[idx]["name"], "arguments": ""}}]})
        elif event == "content_block_delta":
            delta = data.get("delta") or {}
            if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                out += self._chunk({"content": delta["text"]})
            elif delta.get("type") == "input_json_delta":
                idx = int(data.get("index") or 0)
                out += self._chunk({"tool_calls": [{"index": idx, "function": {"arguments": delta.get("partial_json") or ""}}]})
        elif event == "message_delta":
            delta = data.get("delta") or {}
            finish = _ANTHROPIC_FINISH_MAP.get(str(delta.get("stop_reason") or ""))
            if finish or data.get("usage"):
                out += self._chunk({}, finish=finish)
        elif event == "message_stop" and not self._done:
            self._done = True
            out += b"data: [DONE]\n\n"
        return out

    def feed(self, chunk: bytes) -> bytes:
        """Feeds raw upstream bytes; returns translated OpenAI SSE bytes (may be empty)."""
        if not chunk:
            return b""
        self._buf += chunk
        out = b""
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                break
            line = self._buf[:nl].rstrip(b"\r")
            self._buf = self._buf[nl + 1:]
            if not line:
                continue
            if line.startswith(b"event:"):
                self._pending_event = line[6:].strip().decode("utf-8", "replace")
            elif line.startswith(b"data:"):
                try:
                    data = json.loads(line[5:].strip().decode("utf-8"))
                except Exception as _ts_exc:
                    _ts_record_swallowed('proxy_pkg.streaming', _ts_exc)
                    continue
                if isinstance(data, dict):
                    out += self._handle_event(getattr(self, "_pending_event", ""), data)
        return out

    def flush(self) -> bytes:
        """Emits a final [DONE] if the upstream stream ended without message_stop."""
        if self._done:
            return b""
        self._done = True
        return self._chunk({}, finish="stop") + b"data: [DONE]\n\n"


class _OpenAISSEToResponsesTranslator:
    """Converts an OpenAI chat.completion.chunk SSE stream into Responses events."""

    def __init__(self, model: str = "", response_id: str = ""):
        self.model = model or ""
        self.response_id = response_id or f"{_RESPONSES_ID_PREFIX}_{int(time.time() * 1000)}"
        self._buf = b""
        self._seq = 0
        self._created = False
        self._msg_index: Optional[int] = None
        self._msg_id = ""
        self._text: List[str] = []
        self._text_closed = True
        self._tools: Dict[int, Dict[str, Any]] = {}
        self._next_index = 0
        self._usage: Dict[str, Any] = {}
        self._finish_reason = ""
        self._completed = False

    # -- plumbing ---------------------------------------------------------
    def _event(self, name: str, data: Dict[str, Any]) -> bytes:
        payload = {"type": name, "sequence_number": self._seq}
        payload.update(data)
        self._seq += 1
        return (f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n").encode("utf-8")

    def _created_events(self) -> bytes:
        if self._created:
            return b""
        self._created = True
        skeleton = _responses_envelope(self.model, [], _responses_usage({}), response_id=self.response_id, status="in_progress")
        skeleton["usage"] = None
        return (
            self._event("response.created", {"response": skeleton})
            + self._event("response.in_progress", {"response": skeleton})
        )

    def _output_items(self) -> List[Dict[str, Any]]:
        by_out_idx: Dict[int, Dict[str, Any]] = {}
        if self._msg_index is not None:
            by_out_idx[self._msg_index] = _responses_message_item("".join(self._text), self._msg_id)
        for entry in self._tools.values():
            out_idx = int(entry.get("_output_index", 0))
            by_out_idx[out_idx] = _responses_function_item(entry)
        return [by_out_idx[k] for k in sorted(by_out_idx)]

    def _open_message(self) -> bytes:
        self._msg_index = self._next_index
        self._next_index += 1
        self._msg_id = f"msg_tokensafe_{self._msg_index}"
        self._text_closed = False
        item = _responses_message_item("", self._msg_id)
        item["status"] = "in_progress"
        item["content"] = []
        return (
            self._event("response.output_item.added", {"output_index": self._msg_index, "item": item})
            + self._event("response.content_part.added", {
                "item_id": self._msg_id, "output_index": self._msg_index, "content_index": 0,
                "part": {"type": "output_text", "text": "", "annotations": []},
            })
        )

    def _close_message(self) -> bytes:
        if self._text_closed or self._msg_index is None:
            return b""
        self._text_closed = True
        text = "".join(self._text)
        return (
            self._event("response.output_text.done", {
                "item_id": self._msg_id, "output_index": self._msg_index,
                "content_index": 0, "text": text,
            })
            + self._event("response.content_part.done", {
                "item_id": self._msg_id, "output_index": self._msg_index, "content_index": 0,
                "part": {"type": "output_text", "text": text, "annotations": []},
            })
            + self._event("response.output_item.done", {
                "output_index": self._msg_index,
                "item": _responses_message_item(text, self._msg_id),
            })
        )

    def _tool_delta(self, tool_call: Dict[str, Any]) -> bytes:
        try:
            tool_index = int(tool_call.get("index") or 0)
        except (TypeError, ValueError):
            tool_index = 0
        entry: Optional[Dict[str, Any]] = self._tools.get(tool_index)
        delta = tool_call.get("function") or {}
        if entry is None:
            out = self._close_message()
            call_id = str(tool_call.get("id") or f"call_tokensafe_{tool_index}")
            new_entry: Dict[str, Any] = {
                "id": call_id,
                "type": "function",
                "function": {"name": str(delta.get("name") or "unknown"), "arguments": ""},
            }
            entry = new_entry
            self._tools[tool_index] = entry
            output_index = self._next_index
            self._next_index += 1
            entry["_output_index"] = output_index
            item = _responses_function_item(entry)
            item["status"] = "in_progress"
            item["arguments"] = ""
            out += self._event("response.output_item.added", {"output_index": output_index, "item": item})
        else:
            out = b""
            if delta.get("name"):
                fn_obj: Dict[str, Any] = entry["function"]
                fn_obj["name"] = str(delta["name"])
        if isinstance(delta.get("arguments"), str) and delta["arguments"]:
            fn_obj = entry["function"]
            fn_obj["arguments"] = str(fn_obj["arguments"]) + delta["arguments"]
            out += self._event("response.function_call_arguments.delta", {
                "item_id": f"fc_{entry['id']}",
                "output_index": entry.get("_output_index", 0),
                "delta": delta["arguments"],
            })
        return out

    def _chunk(self, chunk: Dict[str, Any]) -> bytes:
        out = self._created_events()
        if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
            self._usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            text_delta = delta.get("content")
            if isinstance(text_delta, str) and text_delta:
                if self._text_closed:
                    out += self._open_message()
                self._text.append(text_delta)
                out += self._event("response.output_text.delta", {
                    "item_id": self._msg_id, "output_index": self._msg_index,
                    "content_index": 0, "delta": text_delta,
                })
            for tool_call in delta.get("tool_calls") or []:
                if isinstance(tool_call, dict):
                    out += self._tool_delta(tool_call)
            if choice.get("finish_reason"):
                self._finish_reason = str(choice["finish_reason"])
        return out

    def feed(self, data: bytes) -> bytes:
        self._buf += data
        out = b""
        while True:
            idx_lf = self._buf.find(b"\n\n")
            idx_crlf = self._buf.find(b"\r\n\r\n")
            if idx_lf < 0 and idx_crlf < 0:
                break
            if idx_crlf >= 0 and (idx_lf < 0 or idx_crlf < idx_lf):
                frame, self._buf = self._buf[:idx_crlf], self._buf[idx_crlf + 4:]
            else:
                frame, self._buf = self._buf[:idx_lf], self._buf[idx_lf + 2:]
            for line in frame.split(b"\n"):
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                raw = line[5:].strip()
                if raw == b"[DONE]":
                    continue
                try:
                    chunk = json.loads(raw.decode("utf-8"))
                except Exception as _ts_exc:
                    _ts_record_swallowed('proxy_pkg.streaming', _ts_exc)
                    continue
                if isinstance(chunk, dict):
                    out += self._chunk(chunk)
        return out

    def flush(self) -> bytes:
        if self._completed:
            return b""
        pre = b""
        if self._buf.strip():
            tail, self._buf = self._buf, b""
            for line in tail.split(b"\n"):
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                raw = line[5:].strip()
                if raw == b"[DONE]":
                    continue
                try:
                    chunk = json.loads(raw.decode("utf-8"))
                except Exception as _ts_exc:
                    _ts_record_swallowed('proxy_pkg.streaming', _ts_exc)
                    continue
                if isinstance(chunk, dict):
                    pre += self._chunk(chunk)
        self._completed = True
        out = pre + self._created_events() + self._close_message()
        for tool_index in sorted(self._tools):
            entry = self._tools[tool_index]
            output_index = entry.get("_output_index", 0)
            out += self._event("response.function_call_arguments.done", {
                "item_id": f"fc_{entry['id']}", "output_index": output_index,
                "arguments": entry["function"]["arguments"],
            })
            out += self._event("response.output_item.done", {
                "output_index": output_index, "item": _responses_function_item(entry),
            })
        status = "incomplete" if self._finish_reason == "length" else "completed"
        response = _responses_envelope(
            self.model, self._output_items(), _responses_usage(self._usage),
            response_id=self.response_id, status=status,
            incomplete_reason="max_output_tokens" if status == "incomplete" else "",
        )
        return out + self._event("response.completed", {"response": response})


class _ChainedSSETranslator:
    """Runs one SSE translator's output through a second one."""

    def __init__(self, first: Any, second: Any):
        self.first = first
        self.second = second

    def feed(self, data: bytes) -> bytes:
        intermediate = self.first.feed(data)
        return self.second.feed(intermediate) if intermediate else b""

    def flush(self) -> bytes:
        tail = self.first.flush()
        out = self.second.feed(tail) if tail else b""
        return out + self.second.flush()

