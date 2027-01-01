"""Provider payload, header, and error translators for OpenAI, Anthropic, and Responses APIs."""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import http.client
import json
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple


_ANTHROPIC_FINISH_MAP = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}


_OPENAI_ONLY_FIELDS = (
    "frequency_penalty", "presence_penalty", "logprobs", "top_logprobs", "n",
    "response_format", "seed", "stream_options", "user", "parallel_tool_calls",
    "prompt_cache_key", "logit_bias", "service_tier",
)


# Anthropic request fields with a counterpart in the internal chat form. Every
# other one (metadata, top_k, context_management, ...) rides along unchanged.
_ANTHROPIC_MAPPED_FIELDS = frozenset({
    "model", "max_tokens", "messages", "system", "temperature", "top_p", "stop_sequences",
    "stream", "thinking", "output_config", "tools", "tool_choice",
})
_ANTHROPIC_MAPPED_TOOL_FIELDS = frozenset({
    "type", "name", "description", "input_schema", "cache_control",
})


def _without_cache_control(blocks: List[Any]) -> List[Any]:
    """Client breakpoints are dropped: the proxy sets its own, and four is the limit."""
    return [
        {k: v for k, v in b.items() if k != "cache_control"} if isinstance(b, dict) else b
        for b in blocks
    ]


def _client_cache_ttl(payload: Dict[str, Any]) -> str:
    """The longest cache lifetime the client asked for on a breakpoint, "" without any."""
    found = ""
    groups = [payload.get("system"), payload.get("tools")]
    groups += [m.get("content") for m in payload.get("messages") or [] if isinstance(m, dict)]
    for group in groups:
        for block in group if isinstance(group, list) else []:
            marker = block.get("cache_control") if isinstance(block, dict) else None
            if isinstance(marker, dict):
                if marker.get("ttl") == "1h":
                    return "1h"
                found = "5m"
    return found


def _needs_verbatim(blocks: List[Any]) -> bool:
    """True for assistant content the chat form cannot hold: other block types or another order."""
    rank = {"thinking": 0, "redacted_thinking": 0, "text": 1, "tool_use": 2}
    last = 0
    for block in blocks:
        kind = rank.get(block.get("type"), -1) if isinstance(block, dict) else -1
        if kind < last:
            return True
        last = kind
    return False


def _verbatim_blocks(msg: Dict[str, Any]) -> List[Any]:
    """The client's own assistant blocks, with a breakpoint set on the chat form moved over."""
    blocks = list(msg["_tokensafe_verbatim"])
    content = msg.get("content")
    marker = next((
        b["cache_control"] for b in (content if isinstance(content, list) else [])
        if isinstance(b, dict) and isinstance(b.get("cache_control"), dict)
    ), None)
    if marker:
        for i in range(len(blocks) - 1, -1, -1):
            if isinstance(blocks[i], dict) and blocks[i].get("type") not in ("thinking", "redacted_thinking"):
                blocks[i] = {**blocks[i], "cache_control": marker}
                break
    return blocks


def _blocks_from_content(content: Any, role: str = "user") -> List[Dict[str, Any]]:
    """Converts one OpenAI message content (str or block list) into Anthropic content blocks."""
    blocks: List[Dict[str, Any]] = []
    if isinstance(content, str):
        if content:
            blocks.append({"type": "text", "text": content})
        return blocks
    if not isinstance(content, list):
        return blocks
    for blk in content:
        if not isinstance(blk, dict):
            continue
        btype = blk.get("type")
        # Empty text blocks are rejected by strict Anthropic mirrors (z.ai 1214)
        # and carry no information — drop them at the source.
        if btype == "text" and isinstance(blk.get("text"), str) and blk["text"]:
            nb = {"type": "text", "text": blk["text"]}
            if isinstance(blk.get("cache_control"), dict):
                nb["cache_control"] = blk["cache_control"]
            blocks.append(nb)
        elif btype == "image_url":
            url = (blk.get("image_url") or {}).get("url", "") if isinstance(blk.get("image_url"), dict) else ""
            if url.startswith("data:"):
                head, _, b64 = url.partition(",")
                media = head[5:].split(";", 1)[0] or "image/png"
                if b64:
                    blocks.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": b64}})
            elif url:
                blocks.append({"type": "image", "source": {"type": "url", "url": url}})
        elif btype == "_tokensafe_block" and isinstance(blk.get("block"), dict):
            # Anthropic-only block (e.g. `document`) carried through the OpenAI-form
            # pipeline by ingest; a cache breakpoint set on the wrapper moves onto it.
            nb = dict(blk["block"])
            if isinstance(blk.get("cache_control"), dict):
                nb["cache_control"] = blk["cache_control"]
            blocks.append(nb)
    return blocks


def _collapse_plain_text(blocks: List[Dict[str, Any]]) -> Any:
    """Collapses pure-text blocks (no cache_control) back into a plain string —
    Anthropic accepts string content, and it keeps payloads closest to the client's shape."""
    if not blocks or any(b.get("type") != "text" or "cache_control" in b for b in blocks):
        return blocks
    texts = [b.get("text", "") for b in blocks]
    return texts[0] if len(texts) == 1 else "\n\n".join(texts)


def _merge_same_role(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Anthropic requires alternating roles; folds consecutive same-role messages."""
    merged: List[Dict[str, Any]] = []
    for msg in messages:
        if merged and merged[-1].get("role") == msg.get("role"):
            prev = merged[-1]
            prev_c = prev.get("content")
            cur_c = msg.get("content")
            prev_blocks = prev_c if isinstance(prev_c, list) else ([{"type": "text", "text": prev_c}] if prev_c else [])
            cur_blocks = cur_c if isinstance(cur_c, list) else ([{"type": "text", "text": cur_c}] if cur_c else [])
            prev["content"] = prev_blocks + cur_blocks
        else:
            merged.append(msg)
    return merged


def _stops_inside_a_value(raw: Any) -> bool:
    """True for JSON text that ends early by more than its last brace."""
    try:
        json.loads(raw)
    except json.JSONDecodeError as exc:
        if not exc.msg.startswith("Unterminated string") and exc.pos < len(raw.rstrip()):
            return False  # malformed in the middle, not cut off
    except TypeError:
        return False
    try:
        json.loads(raw.rstrip().rstrip(",") + "}")
        return False
    except json.JSONDecodeError:
        return True


def _translate_openai_payload_to_anthropic(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Converts an OpenAI chat-completions payload into an Anthropic /v1/messages payload."""
    src_messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []

    system_parts: List[Dict[str, Any]] = []
    out_messages: List[Dict[str, Any]] = []
    for msg in src_messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "system" and msg.get("_tokensafe_in_place"):
            out_messages.append({"role": "system", "content": _collapse_plain_text(_blocks_from_content(msg.get("content")))})
            continue
        if role == "assistant" and isinstance(msg.get("_tokensafe_verbatim"), list):
            out_messages.append({"role": "assistant", "content": _verbatim_blocks(msg)})
            continue
        if role in ("system", "developer"):
            for blk in _blocks_from_content(msg.get("content"), role):
                system_parts.append(blk)
            continue

        if role == "assistant":
            blocks: List[Dict[str, Any]] = _blocks_from_content(msg.get("content"), "assistant")
            thinking = msg.get("_tokensafe_thinking") if isinstance(msg.get("_tokensafe_thinking"), list) else []
            has_tool_use = False
            for tc in (msg.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                has_tool_use = True
                fn = tc.get("function") or {}
                try:
                    tool_input = json.loads(fn.get("arguments") or "{}")
                    if not isinstance(tool_input, dict):
                        tool_input = {"_raw": tool_input}
                except Exception:
                    from tokensafe.json_repair import parse_tool_arguments
                    raw = fn.get("arguments")
                    # Repair malformed argument JSON, but keep text that stops inside
                    # a value as it is: closing it would show the model a cut-off
                    # call as a complete one.
                    tool_input = {"_raw": raw} if _stops_inside_a_value(raw) else parse_tool_arguments(raw) or {}
                blocks.append({
                    "type": "tool_use",
                    "id": tc.get("id") or "toolu_call",
                    "name": fn.get("name") or "unknown",
                    "input": tool_input,
                })
            if not blocks and not thinking:
                # An assistant turn with neither text, tool_use, nor thinking is
                # illegal upstream (z.ai answers 1214 "messages parameter illegal").
                continue
            if thinking:
                # Extended-thinking models (GLM via z.ai, Claude): assistant
                # history must carry its thinking blocks back, signature included —
                # thinking first, then text/tool_use. Dropping them (the old
                # ingest behavior) trips strict mirrors with 1214.
                content: Any = thinking + blocks if blocks else list(thinking)
            elif len(blocks) == 1 and blocks[0].get("type") == "text":
                content = _collapse_plain_text(blocks)
            else:
                content = blocks
            out_messages.append({"role": "assistant", "content": content})
        elif role == "tool":
            tc_content = msg.get("content")
            hoisted_cc = None
            if isinstance(tc_content, list) and tc_content and all(
                isinstance(b, dict) and b.get("type") == "text" for b in tc_content
            ):
                for b in tc_content:
                    if isinstance(b.get("cache_control"), dict):
                        hoisted_cc = b["cache_control"]
                text = "\n".join(str(b.get("text") or "") for b in tc_content)
            else:
                text = tc_content if isinstance(tc_content, str) else json.dumps(tc_content, ensure_ascii=False)
            # tool_result.content goes out as a plain STRING: the Anthropic
            # API accepts both shapes, but the Z.ai /api/anthropic mirror
            # (code 1214 / "Input should be a valid dictionary") rejects
            # the block-list form — proven by live probes 2026-11-18. The list
            # form is used only when the result carries images/documents, which
            # a string cannot hold and which were dropped outright before.
            media = msg.get("_tokensafe_media") if isinstance(msg.get("_tokensafe_media"), list) else []
            result_content: Any = text
            if media:
                result_content = ([{"type": "text", "text": text}] if text else []) + [dict(b) for b in media]
            result_block: Dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": msg.get("tool_call_id") or "toolu_call",
                "content": result_content,
            }
            if hoisted_cc is not None:
                result_block["cache_control"] = dict(hoisted_cc)
            if msg.get("_tokensafe_is_error") is True:
                result_block["is_error"] = True
            out_messages.append({"role": "user", "content": [result_block]})
        elif role == "user":
            blocks = _blocks_from_content(msg.get("content"), "user")
            if not blocks:
                # Empty user turns are rejected by strict mirrors — drop instead
                # of emitting {"type":"text","text":""}; adjacent same-role
                # messages are re-merged below, so alternation stays valid.
                continue
            out_messages.append({"role": "user", "content": _collapse_plain_text(blocks)})

    out: Dict[str, Any] = {
        "model": payload.get("model") or "claude-3-5-sonnet-latest",
        "max_tokens": payload.get("max_tokens") if isinstance(payload.get("max_tokens"), int) and payload["max_tokens"] > 0 else 4096,
        "messages": _merge_same_role(out_messages),
    }
    if system_parts:
        out["system"] = system_parts if len(system_parts) > 1 or system_parts[0].get("cache_control") else system_parts[0]["text"]
    if isinstance(payload.get("temperature"), (int, float)):
        out["temperature"] = payload["temperature"]
    if isinstance(payload.get("top_p"), (int, float)):
        out["top_p"] = payload["top_p"]
    if payload.get("stop"):
        out["stop_sequences"] = payload["stop"] if isinstance(payload["stop"], list) else [payload["stop"]]
    if isinstance(payload.get("stream"), bool):
        out["stream"] = payload["stream"]

    # Tools: OpenAI {type:function, function:{...}} -> Anthropic schema.
    # Tools already in Anthropic shape ({name, input_schema}) pass through untouched.
    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        ant_tools = []
        for t in tools:
            if not isinstance(t, dict):
                continue
            if t.get("type") == "_tokensafe_tool" and isinstance(t.get("tool"), dict):
                at = dict(t["tool"])
                if isinstance(t.get("cache_control"), dict):
                    at["cache_control"] = t["cache_control"]
            elif isinstance(t.get("input_schema"), dict) and t.get("name"):
                at = dict(t)
            else:
                fn = t.get("function") if isinstance(t.get("function"), dict) else t
                name = fn.get("name")
                if not name:
                    continue
                at = {
                    "name": name,
                    "description": fn.get("description") or "",
                    "input_schema": fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {"type": "object", "properties": {}},
                }
                if isinstance(t.get("_tokensafe_tool_extra"), dict):
                    at.update(t["_tokensafe_tool_extra"])
                if isinstance(t.get("cache_control"), dict):
                    at["cache_control"] = t["cache_control"]
            ant_tools.append(at)
        if ant_tools:
            out["tools"] = ant_tools
            tc = payload.get("tool_choice")
            if tc is not None and isinstance(payload.get("_tokensafe_tool_choice"), dict):
                out["tool_choice"] = payload["_tokensafe_tool_choice"]
            elif tc == "none":
                out["tool_choice"] = {"type": "none"}
            elif tc == "auto" or (isinstance(tc, dict) and tc.get("type") == "auto"):
                out["tool_choice"] = {"type": "auto"}
            elif tc == "required" or (isinstance(tc, dict) and tc.get("type") == "required"):
                out["tool_choice"] = {"type": "any"}
            elif isinstance(tc, dict) and tc.get("type") == "function":
                fname = (tc.get("function") or {}).get("name")
                if fname:
                    out["tool_choice"] = {"type": "tool", "name": fname}

    for k in _OPENAI_ONLY_FIELDS:
        out.pop(k, None)
    if isinstance(payload.get("_tokensafe_thinking_cfg"), dict):
        out["thinking"] = payload["_tokensafe_thinking_cfg"]
    elif isinstance(payload.get("thinking"), dict):
        out["thinking"] = payload["thinking"]
    if isinstance(payload.get("_tokensafe_output_config"), dict):
        out["output_config"] = payload["_tokensafe_output_config"]
    elif isinstance(payload.get("output_config"), dict):
        out["output_config"] = payload["output_config"]
    extra = payload.get("_tokensafe_anthropic_extra")
    if isinstance(extra, dict):
        for k, v in extra.items():
            out.setdefault(k, v)
    return out


def _translate_anthropic_json_to_openai(resp_json: Dict[str, Any], fallback_model: str = "") -> Dict[str, Any]:
    """Converts a non-streaming Anthropic /v1/messages response into an OpenAI chat.completion."""
    if not isinstance(resp_json, dict) or resp_json.get("type") not in (None, "message"):
        return resp_json  # already OpenAI-shaped or unknown envelope: pass through
    blocks = resp_json.get("content") if isinstance(resp_json.get("content"), list) else []
    text_parts: List[str] = []
    tool_calls = []
    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        if blk.get("type") == "text" and isinstance(blk.get("text"), str):
            text_parts.append(blk["text"])
        elif blk.get("type") == "tool_use":
            tool_calls.append({
                "id": blk.get("id") or f"call_{blk.get('name', 'tool')}",
                "type": "function",
                "function": {
                    "name": blk.get("name") or "unknown",
                    "arguments": json.dumps(blk.get("input") or {}, ensure_ascii=False),
                },
            })
    usage = resp_json.get("usage") or {}
    in_tok = int(usage.get("input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    finish = _ANTHROPIC_FINISH_MAP.get(resp_json.get("stop_reason"), "stop" if resp_json.get("stop_reason") else None)
    message: Dict[str, Any] = {"role": "assistant", "content": "\n\n".join(text_parts) if text_parts else None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    translated = {
        "id": resp_json.get("id") or f"chatcmpl-{int(time.time() * 1000)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": resp_json.get("model") or fallback_model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": in_tok,
            "completion_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
            "prompt_tokens_details": {"cached_tokens": cache_read},
        },
    }
    return translated


def _translate_anthropic_error_body(err_bytes: bytes) -> bytes:
    """Maps an Anthropic error envelope {type:error,error:{type,message}} onto the OpenAI one."""
    try:
        data = json.loads(err_bytes.decode("utf-8"))
        if isinstance(data, dict) and isinstance(data.get("error"), dict) and data.get("type") == "error":
            inner = data["error"]
            return json.dumps({"error": {"message": inner.get("message", "Upstream error"), "type": inner.get("type", "api_error"), "code": None}}).encode("utf-8")
    except Exception as _ts_exc:
        _ts_record_swallowed('proxy_pkg.providers', _ts_exc)
    return err_bytes


def _translate_openai_error_body_to_anthropic(err_bytes: bytes) -> bytes:
    """Maps an OpenAI error envelope {"error":{message,type}} onto the Anthropic one."""
    try:
        data = json.loads(err_bytes.decode("utf-8"))
        if (
            isinstance(data, dict)
            and isinstance(data.get("error"), dict)
            and data.get("type") != "error"  # already Anthropic envelope
        ):
            inner = data["error"]
            return json.dumps({
                "type": "error",
                "error": {"type": str(inner.get("type") or "api_error"), "message": str(inner.get("message") or "Upstream error")},
            }).encode("utf-8")
    except Exception as _ts_exc:
        _ts_record_swallowed('proxy_pkg.providers', _ts_exc)
    return err_bytes


_ANTHROPIC_PASSTHROUGH_HEADERS = ("anthropic-beta", "anthropic-version")


_ANTHROPIC_DEFAULT_VERSION = "2023-06-01"


def _anthropic_upstream_headers(client_headers: Any, auth_header: str, resolved_key: str) -> Dict[str, str]:
    """Auth and protocol headers for an Anthropic(-compatible) upstream.

    - `x-api-key` from the client wins.
    - An OAuth access token (Claude subscription, `sk-ant-oat…`) must stay
      `Authorization: Bearer`; re-sending it as `x-api-key` is rejected.
    - Any other bearer value is an API key sent OpenAI-style and is moved to
      `x-api-key`, which is what the Anthropic API expects.
    - `anthropic-beta` / `anthropic-version` are forwarded; the version defaults.
    """
    def _get(name: str) -> str:
        try:
            return str(client_headers.get(name, "") or "") if hasattr(client_headers, "get") else ""
        except Exception:
            return ""

    out: Dict[str, str] = {}
    x_api_key = _get("x-api-key").strip()
    raw_auth = (auth_header or "").strip()
    bearer = raw_auth[7:].strip() if raw_auth.lower().startswith("bearer ") else raw_auth
    if x_api_key:
        out["x-api-key"] = x_api_key
    elif bearer and bearer.startswith("sk-ant-oat"):
        out["Authorization"] = f"Bearer {bearer}"
    elif bearer:
        out["x-api-key"] = bearer
    elif resolved_key:
        out["x-api-key"] = resolved_key
    for name in _ANTHROPIC_PASSTHROUGH_HEADERS:
        value = _get(name).strip()
        if value:
            out[name] = value
    out.setdefault("anthropic-version", _ANTHROPIC_DEFAULT_VERSION)
    return out


def _upstream_timeout(is_stream: bool) -> float:
    """Socket timeout for the upstream call.

    Streaming: the gap allowed between chunks. Non-streaming: the whole answer
    arrives at once, so the read waits for the full generation; long or
    extended-thinking completions take minutes, and the old 30 s cut them off as
    `502 Upstream proxy error: timed out`. 600 s matches the official SDKs'
    default; TOKENSAFE_UPSTREAM_TIMEOUT overrides it.
    """
    if is_stream:
        return 120.0
    try:
        return max(30.0, float(os.environ.get("TOKENSAFE_UPSTREAM_TIMEOUT", "600")))
    except (TypeError, ValueError):
        return 600.0


_UPSTREAM_RETRY_ENV = "TOKENSAFE_PROXY_RETRIES"
_UPSTREAM_RETRY_BACKOFF_ENV = "TOKENSAFE_PROXY_RETRY_BACKOFF"
_UPSTREAM_RETRY_MAX_ELAPSED_ENV = "TOKENSAFE_PROXY_RETRY_MAX_ELAPSED"


def _upstream_retries() -> int:
    """Connection-level retries after the first upstream attempt (0..5).

    One retry is the default: 54 proxy.log failures (RemoteDisconnected,
    broken pipe, connection reset) were one-shot 502s the client saw as a
    failed turn although a second connect would have answered. Set
    TOKENSAFE_PROXY_RETRIES=0 to disable, higher to allow more."""
    try:
        return max(0, min(5, int(os.environ.get(_UPSTREAM_RETRY_ENV, "1").strip())))
    except (TypeError, ValueError):
        return 1


def _upstream_retry_backoff() -> float:
    try:
        return max(0.0, min(5.0, float(os.environ.get(_UPSTREAM_RETRY_BACKOFF_ENV, "0.4"))))
    except (TypeError, ValueError):
        return 0.4


def _upstream_retry_max_elapsed() -> float:
    """Do not retry a call that already burned this many seconds.

    A read timeout is the slow failure; re-sending it would double the wait
    the user is already staring at. Fast connection drops stay retryable."""
    try:
        return max(0.0, float(os.environ.get(_UPSTREAM_RETRY_MAX_ELAPSED_ENV, "20")))
    except (TypeError, ValueError):
        return 20.0


def _is_retryable_upstream_error(exc: BaseException) -> bool:
    """Connection-level failure worth another attempt before the client sees 502."""
    if isinstance(exc, urllib.error.HTTPError):
        return False  # the upstream answered with a status; pass it through
    if isinstance(exc, (
        http.client.RemoteDisconnected,
        http.client.IncompleteRead,
        BrokenPipeError,
        ConnectionResetError,
        ConnectionAbortedError,
    )):
        return True
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, ssl.SSLError):
            return False  # certificate / protocol mismatch is permanent
        return isinstance(reason, (OSError, TimeoutError, socket.timeout))
    return False


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP 3xx redirects so provider credentials never leak cross-origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_ORIG_URLOPEN = urllib.request.urlopen
_NO_REDIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def _open_upstream_with_retry(
    req: urllib.request.Request,
    timeout: float,
    *,
    retries: Optional[int] = None,
    backoff: Optional[float] = None,
    max_elapsed: Optional[float] = None,
    on_retry: Optional[Callable[[int, BaseException], None]] = None,
    sleep: Optional[Callable[[float], None]] = None,
):
    """urlopen with one bounded retry on connection-level failures.

    Only failures raised before a response object exists are retried: once
    headers are out, the caller owns the stream and a retry cannot replay it.
    HTTP status errors (HTTPError) are never retried. Redirects are refused so
    Authorization / x-api-key headers never leak cross-origin."""
    attempts = _upstream_retries() if retries is None else max(0, int(retries))
    wait_s = _upstream_retry_backoff() if backoff is None else max(0.0, float(backoff))
    elapsed_cap = _upstream_retry_max_elapsed() if max_elapsed is None else max(0.0, float(max_elapsed))
    do_sleep = sleep or time.sleep
    attempt = 0
    while True:
        started = time.monotonic()
        try:
            if urllib.request.urlopen is _ORIG_URLOPEN:
                return _NO_REDIRECT_OPENER.open(req, timeout=timeout)
            return urllib.request.urlopen(req, timeout=timeout)
        except Exception as exc:
            elapsed = time.monotonic() - started
            if attempt >= attempts or not _is_retryable_upstream_error(exc) or elapsed > elapsed_cap:
                raise
            attempt += 1
            try:
                if on_retry is not None:
                    on_retry(attempt, exc)
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.providers', _ts_exc)
            if wait_s > 0:
                do_sleep(wait_s * attempt)


def _omitted_media_note(media: List[Dict[str, Any]]) -> str:
    """Text standing in for media an OpenAI-dialect upstream cannot carry.
    """
    counts: Dict[str, int] = {}
    for block in media:
        kind = str((block or {}).get("type") or "attachment")
        counts[kind] = counts.get(kind, 0) + 1
    parts = [f"{n} {kind} block" + ("s" if n > 1 else "") for kind, n in sorted(counts.items())]
    return (
        f"[{', '.join(parts)} omitted: the routed upstream speaks the OpenAI dialect,"
        " whose tool messages carry text only. You did not see this content.]"
    )


def _strip_anthropic_side_channels(payload: Dict[str, Any]) -> None:
    """Removes ingest-only side-channel keys before an OpenAI-dialect upstream.

    `_tokensafe_is_error` becomes a visible text marker, because the OpenAI tool
    message has no error flag and the model must still learn the tool failed.
    Media and Anthropic-only blocks have no OpenAI equivalent either, so they
    become an explicit omission marker too: dropping them silently made a Read
    of a screenshot look like a seen image.
    """
    payload.pop("_tokensafe_thinking_cfg", None)
    payload.pop("_tokensafe_output_config", None)
    payload.pop("_tokensafe_anthropic_extra", None)
    payload.pop("_tokensafe_tool_choice", None)
    payload.pop("_tokensafe_cache_ttl", None)
    if isinstance(payload.get("tools"), list):
        # Server tools run inside the Anthropic API; nobody else can answer them.
        payload["tools"] = [
            {k: v for k, v in t.items() if k != "_tokensafe_tool_extra"} if isinstance(t, dict) else t
            for t in payload["tools"] if not (isinstance(t, dict) and t.get("type") == "_tokensafe_tool")
        ]
        if not payload["tools"]:
            payload.pop("tools")
            payload.pop("tool_choice", None)
    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        msg.pop("_tokensafe_thinking", None)
        msg.pop("_tokensafe_verbatim", None)
        msg.pop("_tokensafe_in_place", None)
        if msg.get("role") == "system" and isinstance(msg.get("content"), list):
            msg["content"] = "\n".join(
                b["text"] for b in msg["content"] if isinstance(b, dict) and isinstance(b.get("text"), str)
            )
        media = msg.pop("_tokensafe_media", None)
        notes: List[str] = []
        if isinstance(media, list) and media:
            notes.append(_omitted_media_note(media))
        if msg.pop("_tokensafe_is_error", None) and msg.get("role") == "tool":
            notes.insert(0, "[tool error]")
        content = msg.get("content")
        if isinstance(content, list):
            kept = []
            dropped = 0
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "_tokensafe_block":
                    dropped += 1
                    continue
                kept.append(blk)
            if dropped:
                notes.append(_omitted_media_note([{"type": "document"}] * dropped))
                msg["content"] = kept if kept else ""
        if notes:
            body = msg.get("content")
            note_text = "\n".join(notes)
            if isinstance(body, list):
                # Keep the block shape: stringifying the list here would send a
                # JSON blob where the client had structured content.
                msg["content"] = [{"type": "text", "text": note_text}] + body
            elif isinstance(body, str) and body:
                msg["content"] = note_text + "\n" + body
            else:
                msg["content"] = note_text


def _translate_anthropic_payload_to_openai(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Converts an Anthropic /v1/messages request payload into the OpenAI chat-completions
    shape used by the internal optimization pipeline (ledger fold, governor, cache
    normalizer operate on the OpenAI form)."""
    out_messages: List[Dict[str, Any]] = []

    def _text_blocks(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for b in content:
                if isinstance(b, dict) and isinstance(b.get("text"), str):
                    parts.append(b["text"])
            return "\n".join(parts)
        return ""

    system = payload.get("system")
    system_blocks = [
        b for b in (system if isinstance(system, list) else [])
        if isinstance(b, dict) and isinstance(b.get("text"), str) and b["text"]
    ]
    if len(system_blocks) > 1:
        # Block borders matter to the API (the first block identifies the client).
        out_messages.append({"role": "system", "content": _without_cache_control(system_blocks)})
    else:
        system_text = _text_blocks(system)
        if system_text:
            out_messages.append({"role": "system", "content": system_text})

    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role == "assistant":
            text_parts: List[str] = []
            tool_calls = []
            thinking_blocks: List[Dict[str, Any]] = []
            blocks = content if isinstance(content, list) else ([{"type": "text", "text": content}] if isinstance(content, str) else [])
            for blk in blocks:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "text" and isinstance(blk.get("text"), str):
                    text_parts.append(blk["text"])
                elif blk.get("type") in ("thinking", "redacted_thinking"):
                    # Side-channel: extended-thinking blocks must survive the
                    # OpenAI-form pipeline untouched so the outbound Anthropic
                    # translation can restore them (strict mirrors reject
                    # assistant history whose tool_use turns lost their thinking
                    # prefix — z.ai 1214 "messages parameter is illegal").
                    thinking_blocks.append(blk)
                elif blk.get("type") == "tool_use":
                    tool_calls.append({
                        "id": blk.get("id") or f"call_{blk.get('name', 'tool')}",
                        "type": "function",
                        "function": {
                            "name": blk.get("name") or "unknown",
                            "arguments": json.dumps(blk.get("input") or {}, ensure_ascii=False),
                        },
                    })
            m: Dict[str, Any] = {"role": "assistant", "content": "\n\n".join(text_parts) if text_parts else None}
            if tool_calls:
                m["tool_calls"] = tool_calls
            if _needs_verbatim(blocks):
                m["_tokensafe_verbatim"] = _without_cache_control(blocks)
            elif thinking_blocks:
                m["_tokensafe_thinking"] = thinking_blocks
            out_messages.append(m)
        elif role == "system":
            out_messages.append({"role": "system", "content": _text_blocks(content), "_tokensafe_in_place": True})
        elif role == "user":
            blocks = content if isinstance(content, list) else ([{"type": "text", "text": content}] if isinstance(content, str) else [])
            pending_results: List[Dict[str, Any]] = []
            user_parts: List[Dict[str, Any]] = []
            def _flush_user_parts(
                _parts: List[Dict[str, Any]] = user_parts,
                _pending: List[Dict[str, Any]] = pending_results,
            ) -> None:
                if not _parts:
                    return
                if all(p.get("type") == "text" for p in _parts):
                    _pending.append({"role": "user", "content": "\n".join(p.get("text", "") for p in _parts)})
                else:
                    _pending.append({"role": "user", "content": list(_parts)})
                _parts.clear()

            for blk in blocks:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "tool_result":
                    _flush_user_parts()
                    tc = blk.get("content")
                    text = tc if isinstance(tc, str) else _text_blocks(tc) if isinstance(tc, list) else json.dumps(tc, ensure_ascii=False)
                    tool_msg: Dict[str, Any] = {"role": "tool", "tool_call_id": blk.get("tool_use_id") or "toolu_call", "content": text}
                    # Side-channels, restored by the outbound Anthropic translation:
                    # is_error tells the model the tool FAILED (without it a failed
                    # Bash reads as a success), and image/document blocks inside the
                    # result (a Read of a PNG/PDF, a screenshot) have no OpenAI
                    # tool-message equivalent. The text pipeline still sees `text`.
                    if blk.get("is_error") is True:
                        tool_msg["_tokensafe_is_error"] = True
                    if isinstance(tc, list):
                        media = [b for b in tc if isinstance(b, dict) and not isinstance(b.get("text"), str)]
                        if media:
                            tool_msg["_tokensafe_media"] = media
                    pending_results.append(tool_msg)
                elif btype == "text" and isinstance(blk.get("text"), str):
                    user_parts.append({"type": "text", "text": blk["text"]})
                elif btype == "image" and isinstance(blk.get("source"), dict):
                    src = blk["source"]
                    if src.get("type") == "base64" and src.get("data"):
                        media = src.get("media_type") or "image/png"
                        user_parts.append({"type": "image_url", "image_url": {"url": f"data:{media};base64,{src['data']}"}})
                    elif src.get("url"):
                        user_parts.append({"type": "image_url", "image_url": {"url": src["url"]}})
                    else:
                        user_parts.append({"type": "_tokensafe_block", "block": _without_cache_control([blk])[0]})
                else:
                    # No OpenAI chat equivalent (a document, a file image, ...):
                    # carried verbatim for an Anthropic upstream, and named as
                    # omitted for an OpenAI-dialect one.
                    user_parts.append({"type": "_tokensafe_block", "block": _without_cache_control([blk])[0]})
            _flush_user_parts()
            out_messages.extend(pending_results)
            if not pending_results:
                out_messages.append({"role": "user", "content": ""})

    out: Dict[str, Any] = {
        "model": payload.get("model") or "gpt-4o-mini",
        "max_tokens": payload.get("max_tokens") if isinstance(payload.get("max_tokens"), int) and payload["max_tokens"] > 0 else 4096,
        "messages": out_messages,
    }
    if isinstance(payload.get("temperature"), (int, float)):
        out["temperature"] = payload["temperature"]
    if isinstance(payload.get("top_p"), (int, float)):
        out["top_p"] = payload["top_p"]
    if payload.get("stop_sequences"):
        out["stop"] = payload["stop_sequences"]
    if isinstance(payload.get("stream"), bool):
        out["stream"] = payload["stream"]
    if isinstance(payload.get("thinking"), dict):
        out["_tokensafe_thinking_cfg"] = payload["thinking"]
    if isinstance(payload.get("output_config"), dict):
        out["_tokensafe_output_config"] = payload["output_config"]
    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        oai_tools = []
        for t in tools:
            if not isinstance(t, dict) or not (t.get("name") or t.get("type")):
                continue
            if t.get("type") not in (None, "custom", "function"):
                oai_tools.append({
                    "type": "_tokensafe_tool", "name": str(t.get("name") or t["type"]),
                    "tool": _without_cache_control([t])[0],
                })
                continue
            if isinstance(t.get("parameters"), dict) and t.get("function") is None:
                # already OpenAI-shaped
                oai_tools.append(t)
                continue
            oai_tool: Dict[str, Any] = {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description") or "",
                    "parameters": t.get("input_schema") if isinstance(t.get("input_schema"), dict) else {"type": "object", "properties": {}},
                },
            }
            tool_extra = {k: v for k, v in t.items() if k not in _ANTHROPIC_MAPPED_TOOL_FIELDS}
            if tool_extra:
                oai_tool["_tokensafe_tool_extra"] = tool_extra
            oai_tools.append(oai_tool)
        if oai_tools:
            out["tools"] = oai_tools
        tc = payload.get("tool_choice")
        if isinstance(tc, dict):
            out["_tokensafe_tool_choice"] = tc
        if tc == "auto" or (isinstance(tc, dict) and tc.get("type") == "auto"):
            out["tool_choice"] = "auto"
        elif tc == "none" or (isinstance(tc, dict) and tc.get("type") == "none"):
            out["tool_choice"] = "none"
        elif tc == "required" or (isinstance(tc, dict) and tc.get("type") == "any"):
            out["tool_choice"] = "required"
        elif isinstance(tc, dict) and tc.get("type") == "tool" and tc.get("name"):
            out["tool_choice"] = {"type": "function", "function": {"name": tc["name"]}}
    extra = {k: v for k, v in payload.items() if k not in _ANTHROPIC_MAPPED_FIELDS and v is not None}
    if extra:
        out["_tokensafe_anthropic_extra"] = extra
    client_ttl = _client_cache_ttl(payload)
    if client_ttl:
        out["_tokensafe_cache_ttl"] = client_ttl
    return out


def _translate_openai_json_to_anthropic(resp_json: Dict[str, Any], fallback_model: str = "") -> Dict[str, Any]:
    """Converts a non-streaming OpenAI chat.completion into an Anthropic /v1/messages response."""
    if not isinstance(resp_json, dict) or resp_json.get("object") not in (None, "chat.completion"):
        return resp_json  # already Anthropic-shaped or unknown envelope
    choice = (resp_json.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    blocks: List[Dict[str, Any]] = []
    if isinstance(msg.get("content"), str) and msg["content"]:
        blocks.append({"type": "text", "text": msg["content"]})
    for tc in msg.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        try:
            tool_input = json.loads(fn.get("arguments") or "{}")
            if not isinstance(tool_input, dict):
                tool_input = {"_raw": tool_input}
        except Exception:
            tool_input = {"_raw": fn.get("arguments")}
        blocks.append({"type": "tool_use", "id": tc.get("id") or "toolu_call", "name": fn.get("name") or "unknown", "input": tool_input})
    if not blocks:
        blocks = [{"type": "text", "text": ""}]
    usage = resp_json.get("usage") or {}
    finish = choice.get("finish_reason")
    stop_reason = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use"}.get(finish, "end_turn" if finish else None)
    out: Dict[str, Any] = {
        "id": resp_json.get("id") or f"msg_{int(time.time() * 1000)}",
        "type": "message",
        "role": "assistant",
        "model": resp_json.get("model") or fallback_model,
        "content": blocks,
        "stop_reason": stop_reason,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        },
    }
    return out


_RESPONSES_ID_PREFIX = "resp_tokensafe"


def _responses_text(content: Any) -> str:
    """Plain text of a Responses content value: a string, parts, or one object."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else ""
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif isinstance(part.get("content"), str):
                    parts.append(part["content"])
        return "\n".join(parts)
    return ""


def _translate_responses_payload_to_openai(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Folds a /v1/responses request into the chat-completions form.

    `input` items carry what chat calls messages, tool calls and tool results;
    `instructions` is the system prompt; Responses tools are flat
    (`name`/`parameters`) instead of nested under `function`.
    """
    messages: List[Dict[str, Any]] = []
    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})

    def _append_tool_call(call_id: str, name: str, arguments: Any) -> None:
        args = arguments if isinstance(arguments, str) else json.dumps(arguments or {}, ensure_ascii=False)
        call = {
            "id": call_id,
            "type": "function",
            "function": {"name": name or "unknown", "arguments": args or "{}"},
        }
        last = messages[-1] if messages else None
        if isinstance(last, dict) and last.get("role") == "assistant" and last.get("tool_calls") and not last.get("content"):
            last["tool_calls"].append(call)
        else:
            messages.append({"role": "assistant", "content": None, "tool_calls": [call]})

    raw_input = payload.get("input")
    if isinstance(raw_input, str):
        messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        for item in raw_input:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or ("message" if item.get("role") else ""))
            if itype == "message":
                messages.append({"role": str(item.get("role") or "user"),
                                 "content": _responses_text(item.get("content"))})
            elif itype == "function_call":
                _append_tool_call(str(item.get("call_id") or item.get("id") or "call"),
                                  str(item.get("name") or "unknown"),
                                  item.get("arguments"))
            elif itype == "function_call_output":
                output = item.get("output")
                if isinstance(output, str):
                    text = output
                else:
                    text = _responses_text(output)
                    if not text and output is not None:
                        text = json.dumps(output, ensure_ascii=False)
                messages.append({"role": "tool",
                                 "tool_call_id": str(item.get("call_id") or "call"),
                                 "content": text or ""})
            elif itype in ("reasoning", "item_reference"):
                # The encrypted reasoning payload has no chat-completions
                # equivalent; its readable summary is all such an upstream takes.
                summary = _responses_text(item.get("summary"))
                if summary:
                    messages.append({"role": "assistant", "content": f"[Reasoning summary]: {summary}"})

    out: Dict[str, Any] = {
        "model": str(payload.get("model") or ""),
        "messages": messages,
        "stream": bool(payload.get("stream")),
    }
    tools: List[Dict[str, Any]] = []
    for tool in payload.get("tools") or []:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            continue
        tools.append({"type": "function", "function": {
            "name": str(tool.get("name") or ""),
            "description": str(tool.get("description") or ""),
            "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
        }})
    if tools:
        out["tools"] = tools
    tool_choice = payload.get("tool_choice")
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        out["tool_choice"] = {"type": "function", "function": {"name": str(tool_choice.get("name") or "")}}
    elif tool_choice is not None:
        out["tool_choice"] = tool_choice
    if payload.get("parallel_tool_calls") is not None:
        out["parallel_tool_calls"] = payload["parallel_tool_calls"]
    max_out = payload.get("max_output_tokens") or payload.get("max_tokens")
    if max_out:
        out["max_tokens"] = max_out
    for key in ("temperature", "top_p"):
        if payload.get(key) is not None:
            out[key] = payload[key]
    text_cfg = payload.get("text")
    if isinstance(text_cfg, dict):
        fmt = text_cfg.get("format")
        if isinstance(fmt, dict) and fmt.get("type") == "json_schema":
            out["response_format"] = {"type": "json_schema", "json_schema": {
                "name": str(fmt.get("name") or "response"),
                "schema": fmt.get("schema") or {},
                "strict": bool(fmt.get("strict", False)),
            }}
        elif isinstance(fmt, dict) and fmt.get("type") == "json_object":
            out["response_format"] = {"type": "json_object"}
    return out


def _responses_usage(usage: Dict[str, Any]) -> Dict[str, Any]:
    prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    completion = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                 or usage.get("cache_read_input_tokens") or 0)
    reasoning = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
    return {
        "input_tokens": prompt,
        "input_tokens_details": {"cached_tokens": cached},
        "output_tokens": completion,
        "output_tokens_details": {"reasoning_tokens": reasoning},
        "total_tokens": prompt + completion,
    }


def _responses_message_item(text: str, item_id: str = "msg_tokensafe") -> Dict[str, Any]:
    return {
        "type": "message",
        "id": item_id,
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _responses_function_item(tool_call: Dict[str, Any]) -> Dict[str, Any]:
    fn = tool_call.get("function") or {}
    call_id = str(tool_call.get("id") or "call_tokensafe")
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": str(fn.get("name") or "unknown"),
        "arguments": str(fn.get("arguments") or "{}"),
        "status": "completed",
    }


def _responses_envelope(model: str, output: List[Dict[str, Any]], usage: Dict[str, Any],
                        response_id: str = "", status: str = "completed",
                        incomplete_reason: str = "") -> Dict[str, Any]:
    text_parts = [
        part.get("text", "")
        for item in output if item.get("type") == "message"
        for part in item.get("content") or [] if isinstance(part, dict)
    ]
    envelope: Dict[str, Any] = {
        "id": response_id or f"{_RESPONSES_ID_PREFIX}_{int(time.time() * 1000)}",
        "object": "response",
        "created_at": int(time.time()),
        "status": status,
        "model": model or "",
        "output": output,
        "output_text": "".join(text_parts),
        "error": None,
        "incomplete_details": {"reason": incomplete_reason} if incomplete_reason else None,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": usage,
    }
    return envelope


def _translate_openai_completion_to_responses(completion: Dict[str, Any], model: str = "",
                                              response_id: str = "") -> Dict[str, Any]:
    """Rebuilds a chat.completion as a Responses object (Codex non-stream path)."""
    choice = ((completion.get("choices") or [{}])[0]) or {}
    message = choice.get("message") or {}
    raw_text = message.get("content")
    text = raw_text if isinstance(raw_text, str) else _responses_text(raw_text)
    output: List[Dict[str, Any]] = []
    if text:
        output.append(_responses_message_item(text))
    for tool_call in message.get("tool_calls") or []:
        if isinstance(tool_call, dict):
            output.append(_responses_function_item(tool_call))
    finish_reason = str(choice.get("finish_reason") or "")
    return _responses_envelope(
        str(completion.get("model") or model),
        output,
        _responses_usage(completion.get("usage") or {}),
        response_id=response_id,
        status="incomplete" if finish_reason == "length" else "completed",
        incomplete_reason="max_output_tokens" if finish_reason == "length" else "",
    )


def _translate_error_body_to_responses(err_bytes: bytes) -> bytes:
    """Wraps an upstream error body into the Responses error envelope.

    Codex reads `error.message`; a flat OpenAI string or an Anthropic
    `{"type": "error", "error": {"type": …}}` body both surface as an
    unexplained failure there.
    """
    message = ""
    try:
        data = json.loads(err_bytes.decode("utf-8", "replace"))
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or "")
            elif isinstance(err, str):
                message = err
            if not message and data.get("message"):
                message = str(data.get("message"))
    except Exception:
        message = err_bytes.decode("utf-8", "replace").strip()[:400]
    return json.dumps({"error": {
        "message": message or "upstream error",
        "type": "server_error",
        "code": None,
    }}, ensure_ascii=False).encode("utf-8")


def _endpoint_for(url: str, dialect: str) -> str:
    """Appends the API path that a base URL is missing.

    Routes and provider base URLs are written as bases
    (`https://api.deepseek.com/v1`, `https://api.runcomputer.id`), while the
    request goes to one endpoint. A URL that already names an endpoint
    (`…/chat/completions`, `…/v1/messages`) is returned untouched, and so is a
    URL with a path this helper does not recognise (a gateway prefix).
    """
    trimmed = str(url or "").rstrip("/")
    if not trimmed:
        return trimmed
    lowered = trimmed.lower()
    after_host = trimmed.split("://", 1)[-1]
    path = "/" + after_host.split("/", 1)[1] if "/" in after_host else ""
    path = path.rstrip("/")
    if dialect == "anthropic":
        if lowered.endswith("/v1/messages"):
            return trimmed
        if lowered.endswith("/v1"):
            return f"{trimmed}/messages"
        if not path or path.endswith("/anthropic"):
            return f"{trimmed}/v1/messages"
        return trimmed
    if lowered.endswith(("/chat/completions", "/completions", "/messages", "/responses")):
        return trimmed
    # Gemini's OpenAI-compatible surface hangs off /v1beta/openai, not /v1.
    if "googleapis.com" in lowered or "generativelanguage" in lowered:
        if path.endswith("/openai"):
            return f"{trimmed}/chat/completions"
        return trimmed
    if not path or re.fullmatch(r"/v\d+[a-z0-9]*", path):
        return f"{trimmed}/chat/completions"
    return trimmed

