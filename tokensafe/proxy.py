"""
Local AI Transparent Proxy for Token Optimizer.
Intercepts LLM requests from any agent (Cursor, Claude Code, Windsurf, Aider, Cline).
Performs in-flight prompt compaction, output streaming, tool loop detection, and token tracking.
Endpoint: http://127.0.0.1:8765/v1
"""

import sys
import os
import re
import hmac
import json
import time
import queue
import ipaddress
import threading
import urllib.request
import urllib.error
import urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from typing import Dict, Any, List, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from tokensafe.compactor import PromptCompactor
from tokensafe.metrics import MetricsTracker
from tokensafe.dashboard import Dashboard
from tokensafe.secret_redactor import SecretRedactor
from tokensafe.graph_engine import GraphEngine
from tokensafe.cache_normalizer import PromptCacheNormalizer
from tokensafe.governor import ContextGovernor
from tokensafe.result_ledger import fold_catalog_results, fold_tool_results
from tokensafe.thinking_fold import fold_aged_thinking
from tokensafe.tool_pruner import _tool_name, apply_subset, detect_prune_miss
from tokensafe.paths import resolve_data_dir

DEFAULT_PORT = 8765
def _in_container() -> bool:
    if os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
        return True
    try:
        with open("/proc/1/cgroup", "r", encoding="utf-8") as fh:
            data = fh.read()
        return any(k in data for k in ("docker", "containerd", "kubepods", "podman"))
    except OSError:
        return False


def _resolve_bind_host() -> str:
    """Interface the proxy listens on: loopback unless explicitly widened.

    TOKENSAFE_HOST is the explicit switch. The generic HOST variable is set by
    many dev setups (HOST=0.0.0.0 for a front-end dev server); honoring it on a
    workstation turned the proxy into a LAN relay that injects the server-side
    API keys. It is still honored inside a container, where the published-port
    mapping is the boundary (the shipped Dockerfile uses it).
    """
    explicit = os.environ.get("TOKENSAFE_HOST", "").strip()
    if explicit:
        return explicit
    legacy = os.environ.get("HOST", "").strip()
    if legacy and _in_container():
        return legacy
    return "127.0.0.1"


# A non-loopback bind puts the proxy on a network interface. Without client
# authentication, anyone who reaches it can spend the server-side provider
# keys (proxy.py injects them when the request carries none).
_PROXY_TOKEN_ENV = "TOKENSAFE_PROXY_TOKEN"
_ALLOW_UNAUTHENTICATED_ENV = "TOKENSAFE_PROXY_ALLOW_UNAUTHENTICATED"
_SERVER_KEY_ENVS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "DEEPSEEK_API_KEY",
    "TOKENSAFE_UPSTREAM_KEY",
)
_CONF_KEY_NAMES = (
    "openai_api_key",
    "anthropic_api_key",
    "gemini_api_key",
    "deepseek_api_key",
    "upstream_key",
)


def _is_loopback_host(host: str) -> bool:
    """True for localhost/loopback literals; an empty bind is every interface."""
    value = (host or "").strip().lower()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    if not value:
        return False
    if value == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _proxy_token() -> str:
    return str(os.environ.get(_PROXY_TOKEN_ENV) or "").strip()


def _server_side_keys_present() -> bool:
    if any(str(os.environ.get(name) or "").strip() for name in _SERVER_KEY_ENVS):
        return True
    try:
        conf = _load_proxy_config()
    except Exception:
        return False
    return any(str(conf.get(name) or "").strip() for name in _CONF_KEY_NAMES)


def _client_token_ok(headers: Any) -> bool:
    """Whether a request may use the proxy's own provider keys.

    No token configured keeps the loopback behaviour; when one is set, every
    caller must present it (Bearer, x-api-key or x-tokensafe-proxy-token).
    """
    token = _proxy_token()
    if not token:
        return True
    auth = str(headers.get("Authorization") or "")
    supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    supplied = supplied or str(headers.get("x-api-key") or "").strip()
    supplied = supplied or str(headers.get("x-tokensafe-proxy-token") or "").strip()
    return bool(supplied) and hmac.compare_digest(supplied, token)


def _validate_bind_security(host: str) -> None:
    """Refuse a non-loopback bind that relays server-side keys unauthenticated."""
    if _is_loopback_host(host):
        return
    allow = str(os.environ.get(_ALLOW_UNAUTHENTICATED_ENV) or "").strip().lower()
    if allow in ("1", "true", "yes", "on"):
        print(
            f"[TokenSafe] WARNING: proxy bound to {host} without client authentication "
            f"({_ALLOW_UNAUTHENTICATED_ENV} is set). Anyone who can reach the port can "
            "spend the configured provider keys."
        )
        return
    if not _server_side_keys_present() or _proxy_token():
        return
    raise SystemExit(
        f"TokenSafe proxy: refusing to bind {host} with server-side provider keys and no "
        f"{_PROXY_TOKEN_ENV}. Bind 127.0.0.1, set {_PROXY_TOKEN_ENV}, or set "
        f"{_ALLOW_UNAUTHENTICATED_ENV}=1 when a trusted front proxy authenticates callers."
    )


# Ports this process can be serving on: a route pointing here would loop.
_SELF_PORTS = {DEFAULT_PORT}

# Request/body guards for the daemon: an unbounded body or an unbounded number
# of handler threads is an out-of-memory / thread-exhaustion path for a
# local service any local process can reach.
_MAX_BODY_BYTES = int(os.environ.get("TOKENSAFE_PROXY_MAX_BODY_MB", "64")) * 1024 * 1024
_MAX_CONCURRENT_REQUESTS = int(os.environ.get("TOKENSAFE_PROXY_MAX_CONCURRENCY", "64"))
_REQUEST_SEMAPHORE = threading.BoundedSemaphore(_MAX_CONCURRENT_REQUESTS)
_CLIENT_IDLE_TIMEOUT_S = float(os.environ.get("TOKENSAFE_PROXY_CLIENT_TIMEOUT", "60"))
# Cache-observation state used to grow for the process lifetime; keep it
# bounded (oldest insertion is evicted first).
_CACHE_STATE_MAX_KEYS = 512


class _BodyTooLarge(Exception):
    """Request body exceeded the daemon cap; answered with 413."""
DEFAULT_HOST = _resolve_bind_host()

_LOOPBACK_ORIGIN_HOSTS = frozenset({"127.0.0.1", "localhost", "0.0.0.0", "::1", "[::1]"})
# Ports this process can be serving on: a route pointing here would loop.
_SELF_PORTS = {DEFAULT_PORT}


def _origin_allowed(origin: str, custom_origins: str = "") -> bool:
    """Exact scheme+host match for the browser Origin header (port free on loopback).

    A `startswith("http://localhost")` test also accepted
    `http://localhost.evil.com`, a host the attacker controls.
    """
    try:
        parsed = urllib.parse.urlsplit(origin.strip())
    except ValueError:
        return False
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host:
        return False
    if scheme == "http" and host in _LOOPBACK_ORIGIN_HOSTS:
        return True
    if scheme == "https" and host == "tokensafe.dev":
        return True
    origin_norm = f"{scheme}://{parsed.netloc.lower()}"
    for allowed in (o.strip() for o in (custom_origins or "").split(",")):
        if not allowed:
            continue
        try:
            a = urllib.parse.urlsplit(allowed)
        except ValueError:
            continue
        if a.scheme and a.netloc and origin_norm == f"{a.scheme.lower()}://{a.netloc.lower()}":
            return True
    return False


def _host_matches(host: str, domain: str) -> bool:
    """Exact domain or subdomain match (never substring match)."""
    clean = (host or "").strip().lower().rstrip(".")
    target = (domain or "").strip().lower().rstrip(".")
    return bool(clean and target) and (clean == target or clean.endswith("." + target))


def _is_http_upstream_url(url: str) -> bool:
    """True only for http:// or https:// URLs with a non-empty hostname."""
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return False
    return (parsed.scheme or "").lower() in ("http", "https") and bool(parsed.hostname)
DEFAULT_UPSTREAM = "https://api.deepseek.com/v1"

class EventBroadcaster:
    """Thread-safe pub/sub for Server-Sent Events (SSE) streaming."""
    def __init__(self):
        self._subscribers: List[queue.Queue] = []
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q = queue.Queue(maxsize=50)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def publish(self, event_type: str, data: Dict[str, Any]):
        # Live relay: anonymized metadata copy to the cloud live view (best-effort)
        try:
            from tokensafe.live_relay import LIVE_RELAY
            LIVE_RELAY.record(event_type, data if isinstance(data, dict) else {})
        except Exception:
            pass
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

BROADCASTER = EventBroadcaster()

_CACHE_OBS_MIN_INTERVAL_S = 30.0
_last_cache_obs_ts = 0.0
_SESSION_CACHE_WARM: Dict[Tuple[str, str], bool] = {}
# Set when the last response came back fully uncached on a large prompt: the
# provider's prompt cache expired (idle gap, model switch, restart). The next
# request then forces the ledger fold so the cold prompt is billed smaller.
_COLD_CACHE_PENDING: Dict[Tuple[str, str], bool] = {}
# Index where the warm-cached prefix ended on the last request, in pre-governor
# internal OpenAI message coordinates, scoped per (key_fp, model, session_id).
# The ledger and thinking-fold stages may fold on or after it for free;
# rewriting anything before it buys a full cache rebuild.
_FROZEN_FROM: Dict[Tuple[str, str, str], int] = {}
_CACHE_STATE_LOCK = threading.Lock()
_cache_obs_lock = threading.Lock()


def _bound_cache_state() -> None:
    """Caps the cache-observation dicts (oldest insertion evicted first).

    They are keyed by (key fingerprint, model); a daemon that sees rotating
    keys or many models used to grow them for the process lifetime. Caller
    holds `_CACHE_STATE_LOCK`."""
    for state in (_SESSION_CACHE_WARM, _COLD_CACHE_PENDING, _FROZEN_FROM):
        overflow = len(state) - _CACHE_STATE_MAX_KEYS
        if overflow > 0:
            for key in list(state)[:overflow]:
                state.pop(key, None)
_DEEP_REASONING_RE = re.compile(
    r"\b(architect|architecture|design|plan|audit|security|migrate|migration|investigate|refactor|root\s+cause)\b"
    r"|архитектур|план|аудит|расследован|безопасност|рефактор",
    re.IGNORECASE,
)


def _apply_effort_clamp(
    payload: Dict[str, Any],
    messages: List[Dict[str, Any]],
    provider: str,
) -> Optional[str]:
    """Clamps reasoning/thinking effort on routine or tool-continuation turns.

    Z.ai Coding Plan defaults `thinking: enabled` (without explicit effort) to
    `max` effort, inflating expensive output tokens (x16-x24). Tool-result
    continuation turns clamp to `low`; routine non-architectural turns clamp
    to `medium`. Opt-out via TOKENSAFE_EFFORT_CLAMP=0.
    """
    mode = os.environ.get("TOKENSAFE_EFFORT_CLAMP", "1").strip().lower()
    if mode in ("0", "false", "no", "off"):
        return None
    strict = mode == "strict"

    last_msg = messages[-1] if messages and isinstance(messages[-1], dict) else {}
    last_role = str(last_msg.get("role") or "")
    last_user_text = ""
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, str):
                last_user_text = c
            elif isinstance(c, list):
                last_user_text = " ".join(
                    str(b.get("text") or "") for b in c if isinstance(b, dict) and b.get("text")
                )
            break

    is_deep = bool(_DEEP_REASONING_RE.search(last_user_text)) or len(last_user_text) >= 600
    if last_role == "tool":
        target_effort = "low"
    elif not is_deep:
        target_effort = "medium"
    else:
        return None

    if provider == "anthropic":
        thinking_cfg = payload.get("_tokensafe_thinking_cfg") or payload.get("thinking")
        out_cfg = payload.get("_tokensafe_output_config") or payload.get("output_config")
        model_l = str(payload.get("model") or "").lower()
        # Only touch payloads that use thinking/effort or GLM/Claude models.
        if thinking_cfg is None and out_cfg is None and "glm" not in model_l and "claude" not in model_l:
            return None
        out_cfg_dict = dict(out_cfg) if isinstance(out_cfg, dict) else {}
        cur_effort = str(out_cfg_dict.get("effort") or "").strip().lower()
        if cur_effort and cur_effort not in ("high", "max", "xhigh", "ultra", "auto", "adaptive") and not strict:
            return None
        if cur_effort == "high" and not strict and last_role != "tool":
            return None
        out_cfg_dict["effort"] = target_effort
        payload["_tokensafe_output_config"] = out_cfg_dict
        return target_effort

    if "reasoning_effort" in payload:
        cur_re = str(payload.get("reasoning_effort") or "").strip().lower()
        if cur_re in ("", "high", "xhigh", "max") or strict:
            payload["reasoning_effort"] = target_effort
            return target_effort
    return None


def _stream_usage_providers() -> frozenset:
    """Providers that accept `stream_options.include_usage`.

    `generic` is an OpenAI-compatible server we know nothing about. Asking it
    is the default (without the usage chunk the cold-cache detector is blind),
    and `TOKENSAFE_STREAM_USAGE_GENERIC=0` is the escape hatch for the ones
    that answer 400 on the unknown field."""
    names = {"openai", "deepseek", "gemini", "generic"}
    if os.environ.get("TOKENSAFE_STREAM_USAGE_GENERIC", "1").strip().lower() in (
        "0", "false", "no", "off",
    ):
        names.discard("generic")
    return frozenset(names)


STREAM_USAGE_PROVIDERS = _stream_usage_providers()


def _ensure_stream_usage(payload: Dict[str, Any], provider: str) -> bool:
    """Asks a streaming OpenAI-dialect request to end with a usage chunk.

    Providers omit usage on `stream: true` unless `stream_options.include_usage`
    is set, which leaves the cold-cache detector blind exactly when it matters.
    Anthropic streams carry usage in `message_delta` already, so they are skipped.
    Returns True when the payload was changed.
    """
    if not isinstance(payload, dict) or not payload.get("stream"):
        return False
    if provider not in STREAM_USAGE_PROVIDERS:
        return False
    if os.environ.get("TOKENSAFE_STREAM_USAGE", "1") in ("0", "false", "False"):
        return False
    stream_opts = payload.get("stream_options")
    if not isinstance(stream_opts, dict):
        stream_opts = {}
    if stream_opts.get("include_usage"):
        return False
    stream_opts["include_usage"] = True
    payload["stream_options"] = stream_opts
    return True


def _record_cache_obs(tracker, provider: str, mutation_kinds: List[str],
                      input_tokens: int, cache_read: int, cache_write: int,
                      model: str = "", output_tokens: int = 0,
                      input_is_uncached: Optional[bool] = None,
                      session_id: str = "proxy_session") -> None:
    """CACHE_OBS: per-response KV-cache observation (zero-savings telemetry).

    Lets the dashboard PROVE cache stability: average cache-hit ratio on
    requests where history-mutation stages fired vs clean requests. Clean
    samples are throttled; every mutated request is recorded — that is the
    signal this metric exists for."""
    global _last_cache_obs_ts
    mutated = bool(mutation_kinds)
    if not mutated:
        # Check-and-set under a lock: two concurrent clean requests used to
        # both pass the throttle and record duplicate samples.
        now = time.time()
        with _cache_obs_lock:
            if (now - _last_cache_obs_ts) < _CACHE_OBS_MIN_INTERVAL_S:
                return
            _last_cache_obs_ts = now
    est_credits = None
    if "glm" in (model or "").lower():
        try:
            from tokensafe.burn_monitor import estimate_zai_credits
            if input_is_uncached is None:
                input_is_uncached = (provider == "anthropic")
            uncached = int(input_tokens or 0) if input_is_uncached else max(0, int(input_tokens or 0) - int(cache_read or 0))
            est_credits = estimate_zai_credits(uncached, int(cache_read or 0), int(output_tokens or 0), model=model)
        except Exception:
            est_credits = None
    try:
        details: Dict[str, Any] = {
            "provider": str(provider),
            "input": int(input_tokens or 0),
            "cache_read": int(cache_read or 0),
            "cache_write": int(cache_write or 0),
            "mutations": list(mutation_kinds or []),
        }
        if model:
            details["model"] = str(model)
        if output_tokens:
            details["output"] = int(output_tokens)
        if est_credits is not None:
            details["est_credits"] = est_credits
        tracker.record_event(
            session_id=session_id,
            event_type="CACHE_OBS",
            original_tokens=0,
            optimized_tokens=0,
            details=details,
            measurement="measured",
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# OpenAI <-> Anthropic payload translation.
# The proxy accepts OpenAI /v1/chat/completions bodies from any agent; when the
# resolved upstream is Anthropic (/v1/messages) the body, response, SSE stream,
# and error envelopes must be converted in-flight, otherwise the raw OpenAI
# shape is rejected by the Anthropic API (missing max_tokens, system role, etc).
# ---------------------------------------------------------------------------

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


def _translate_openai_payload_to_anthropic(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Converts an OpenAI chat-completions payload into an Anthropic /v1/messages payload."""
    src_messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []

    system_parts: List[Dict[str, Any]] = []
    out_messages: List[Dict[str, Any]] = []
    for msg in src_messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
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
                    # Self-healing: repair malformed argument JSON instead of
                    # silently dropping the tool call's inputs.
                    from tokensafe.json_repair import parse_tool_arguments
                    tool_input = parse_tool_arguments(fn.get("arguments")) or {}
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
            if isinstance(t.get("input_schema"), dict) and t.get("name"):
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
                if isinstance(t.get("cache_control"), dict):
                    at["cache_control"] = t["cache_control"]
            ant_tools.append(at)
        if ant_tools:
            out["tools"] = ant_tools
            tc = payload.get("tool_choice")
            if tc == "auto" or (isinstance(tc, dict) and tc.get("type") == "auto"):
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
    except Exception:
        pass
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
    except Exception:
        pass
    return err_bytes


_TOOL_RESULT_MEDIA_TYPES = ("image", "document")

# Anthropic request headers a client may set that change how upstream reads the
# body: beta features (extended context, interleaved thinking, OAuth) and the
# API version. Dropping them made beta-gated requests fail or silently degrade.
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
    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        msg.pop("_tokensafe_thinking", None)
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

    system_text = _text_blocks(payload.get("system"))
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
            if thinking_blocks:
                m["_tokensafe_thinking"] = thinking_blocks
            out_messages.append(m)
        elif role == "user":
            blocks = content if isinstance(content, list) else ([{"type": "text", "text": content}] if isinstance(content, str) else [])
            pending_results: List[Dict[str, Any]] = []
            user_parts: List[Dict[str, Any]] = []
            def _flush_user_parts():
                if not user_parts:
                    return
                if all(p.get("type") == "text" for p in user_parts):
                    pending_results.append({"role": "user", "content": "\n".join(p.get("text", "") for p in user_parts)})
                else:
                    pending_results.append({"role": "user", "content": list(user_parts)})
                user_parts.clear()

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
                        media = [b for b in tc if isinstance(b, dict) and b.get("type") in _TOOL_RESULT_MEDIA_TYPES]
                        if media:
                            tool_msg["_tokensafe_media"] = media
                    pending_results.append(tool_msg)
                elif btype == "document" and isinstance(blk.get("source"), dict):
                    # No OpenAI chat equivalent: carried verbatim for an Anthropic
                    # upstream (and stripped before an OpenAI-dialect one).
                    user_parts.append({"type": "_tokensafe_block", "block": blk})
                elif btype == "text" and isinstance(blk.get("text"), str):
                    user_parts.append({"type": "text", "text": blk["text"]})
                elif btype == "image" and isinstance(blk.get("source"), dict):
                    src = blk["source"]
                    if src.get("type") == "base64" and src.get("data"):
                        media = src.get("media_type") or "image/png"
                        user_parts.append({"type": "image_url", "image_url": {"url": f"data:{media};base64,{src['data']}"}})
                    elif src.get("url"):
                        user_parts.append({"type": "image_url", "image_url": {"url": src["url"]}})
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
            if not isinstance(t, dict) or not t.get("name"):
                continue
            if isinstance(t.get("parameters"), dict) and t.get("function") is None:
                # already OpenAI-shaped
                oai_tools.append(t)
                continue
            oai_tools.append({
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description") or "",
                    "parameters": t.get("input_schema") if isinstance(t.get("input_schema"), dict) else {"type": "object", "properties": {}},
                },
            })
        if oai_tools:
            out["tools"] = oai_tools
        tc = payload.get("tool_choice")
        if tc == "auto" or (isinstance(tc, dict) and tc.get("type") == "auto"):
            out["tool_choice"] = "auto"
        elif tc == "none" or (isinstance(tc, dict) and tc.get("type") == "none"):
            out["tool_choice"] = "none"
        elif tc == "required" or (isinstance(tc, dict) and tc.get("type") == "any"):
            out["tool_choice"] = "required"
        elif isinstance(tc, dict) and tc.get("type") == "tool" and tc.get("name"):
            out["tool_choice"] = {"type": "function", "function": {"name": tc["name"]}}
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


class _OpenAISSEToAnthropicTranslator:
    """Converts an OpenAI chat.completion.chunk SSE stream into Anthropic /v1/messages SSE events."""

    def __init__(self, model: str = ""):
        self.model = model or "claude"
        self._buf = b""
        self._started = False
        self._text_open = False
        self._tool_open: Dict[int, int] = {}
        self._active_tool_idx: Optional[int] = None
        self._block_index = -1
        self._msg_id = f"msg_{int(time.time() * 1000)}"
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
        if self._active_tool_idx is not None and self._active_tool_idx in self._tool_open:
            out += self._event("content_block_stop", {"type": "content_block_stop", "index": self._tool_open[self._active_tool_idx]})
            self._active_tool_idx = None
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
                if self._active_tool_idx is not None:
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
            if idx not in self._tool_open:
                out += self._close_open_blocks()
                self._block_index += 1
                blk_idx = self._block_index
                self._tool_open[idx] = blk_idx
                self._active_tool_idx = idx
                fn = tc.get("function") or {}
                out += self._event("content_block_start", {
                    "type": "content_block_start", "index": blk_idx,
                    "content_block": {"type": "tool_use", "id": tc.get("id") or f"toolu_{idx}", "name": fn.get("name") or "unknown", "input": {}},
                })
            else:
                blk_idx = self._tool_open[idx]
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
            except Exception:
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
        self._chunk_id = f"chatcmpl-{int(time.time() * 1000)}"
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

    def _touch_proxy_model_state(self, model: str) -> None:
        """Persists the last-seen model so hook-side attribution can read it:
        adapters resolve event models from ~/.tokensafe/data/proxy_state.json
        because lifecycle hosts never pass the model to hooks. Throttled to one
        write per 30s (or on model change); never raises."""
        now = time.time()
        if model == getattr(self, "_model_state_model", "") and now - getattr(self, "_model_state_ts", 0.0) < 30.0:
            return
        try:
            from tokensafe.paths import resolve_data_dir
            state_path = os.path.join(resolve_data_dir(), "proxy_state.json")
            tmp = f"{state_path}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"model": str(model or "")[:64], "ts": now}, f)
            os.replace(tmp, state_path)
            self._model_state_ts = now
            self._model_state_model = model
        except Exception:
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
            finish = _ANTHROPIC_FINISH_MAP.get(delta.get("stop_reason"))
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
                except Exception:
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


# ---------------------------------------------------------------------------
# OpenAI Responses API (Codex) <-> chat completions
# ---------------------------------------------------------------------------
#
# Codex speaks only the Responses wire format (`wire_api = "responses"`): the
# request carries `instructions` plus `input` items, the answer is a list of
# `output` items, and the stream is event-typed (`response.output_text.delta`,
# `response.function_call_arguments.delta`, `response.completed`, …). The
# optimization pipeline here is chat-completions shaped, so a /v1/responses
# request is folded into the chat form on the way in and the chat answer is
# rebuilt into Responses items and events on the way out.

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
                    messages.append({"role": "system", "content": summary})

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
        items: List[Dict[str, Any]] = []
        for index in range(self._next_index):
            if index == self._msg_index:
                items.append(_responses_message_item("".join(self._text), self._msg_id))
            elif index in self._tools:
                items.append(_responses_function_item(self._tools[index]))
        return items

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
        entry = self._tools.get(tool_index)
        delta = tool_call.get("function") or {}
        if entry is None:
            out = self._close_message()
            call_id = str(tool_call.get("id") or f"call_tokensafe_{tool_index}")
            entry = {
                "id": call_id,
                "type": "function",
                "function": {"name": str(delta.get("name") or "unknown"), "arguments": ""},
            }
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
                entry["function"]["name"] = str(delta["name"])
        if isinstance(delta.get("arguments"), str) and delta["arguments"]:
            entry["function"]["arguments"] = str(entry["function"]["arguments"]) + delta["arguments"]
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
        while b"\n\n" in self._buf:
            frame, self._buf = self._buf.split(b"\n\n", 1)
            for line in frame.split(b"\n"):
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                raw = line[5:].strip()
                if raw == b"[DONE]":
                    continue
                try:
                    chunk = json.loads(raw.decode("utf-8"))
                except Exception:
                    continue
                if isinstance(chunk, dict):
                    out += self._chunk(chunk)
        return out

    def flush(self) -> bytes:
        if self._completed:
            return b""
        self._completed = True
        out = self._created_events() + self._close_message()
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
        if not path or path.endswith("/anthropic"):
            return f"{trimmed}/v1/messages"
        return trimmed
    if lowered.endswith(("/chat/completions", "/completions", "/messages", "/responses")):
        return trimmed
    # Gemini's OpenAI-compatible surface hangs off /v1beta/openai, not /v1.
    if "googleapis.com" in lowered or "generativelanguage" in lowered:
        return trimmed
    if not path or re.fullmatch(r"/v\d+[a-z0-9]*", path):
        return f"{trimmed}/chat/completions"
    return trimmed


_BRIEF_CACHE: Dict[str, Tuple[float, str]] = {}
_BRIEF_CACHE_TTL_S = 60.0
_BRIEF_CACHE_MAX = 32

_BANNER_CACHE: Dict[str, Tuple[float, str]] = {}
_BANNER_CACHE_TTL_S = 60.0
_TEAM_BANNER_TIMEOUT_S = 0.45
_TEAM_BANNER_STATS = {"hit": 0, "miss": 0, "published": 0, "skipped": 0}


def _proxy_team_cache_allowed() -> bool:
    """Whether this proxy may read/write the team cache for the banner.

    Consent (owner policy + local opt-out) and a Team tier are both required;
    `TOKENSAFE_PROXY_TEAM_CACHE=0` turns the proxy's participation off without
    touching the MCP server's. Never raises: a proxy request must not depend
    on the licence, the policy file or the cloud answering."""
    if os.environ.get("TOKENSAFE_PROXY_TEAM_CACHE", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    if os.environ.get("TOKENSAFE_TESTS") == "1" and os.environ.get("TOKENSAFE_PROXY_TEAM_CACHE") != "1":
        # A suite run must never publish to the production team cache; opt in
        # explicitly when a test is about this path.
        return False
    try:
        from tokensafe.team_cache import TeamCache

        if not TeamCache._consent_allowed("ARCH_INDEX"):
            return False
        return bool(TeamCache._is_team_tier()[0])
    except Exception:
        return False


def _team_banner_key(ws_root: str) -> str:
    """Repo-scoped team-cache key for the God-Nodes banner.

    The banner is a pure function of committed content, so the key is the
    repository identity plus the current commit: a teammate on the same
    commit gets the same answer, a different commit is a different key. No
    key for a non-git workspace (git is the only cross-machine identity)."""
    try:
        from tokensafe.team_cache import TeamCache

        head = TeamCache._git("rev-parse", "HEAD", cwd=ws_root)
        if not head:
            return ""
        return TeamCache.scoped_key("ARCH_INDEX", f"ARCH_BANNER_V1|{head}", cwd=ws_root)
    except Exception:
        return ""


def _team_cached_banner(key: str) -> str:
    """The banner another machine already published for this commit, or ""."""
    try:
        from tokensafe.team_cache import TeamCache

        text = TeamCache.get("ARCH_INDEX", key, timeout=_TEAM_BANNER_TIMEOUT_S)
    except Exception:
        text = None
    if isinstance(text, str) and text.strip():
        _TEAM_BANNER_STATS["hit"] += 1
        return text
    _TEAM_BANNER_STATS["miss"] += 1
    return ""


def _publish_team_banner(key: str, text: str) -> None:
    """Queues this machine's banner for the team (async, fire and forget)."""
    if not key or not text.strip():
        return
    try:
        from tokensafe.team_cache import TeamCache
        from tokensafe.tokenizer import count_tokens

        TeamCache.put("ARCH_INDEX", key, text, tokens_saved=max(1, count_tokens(text)))
        _TEAM_BANNER_STATS["published"] += 1
    except Exception:
        _TEAM_BANNER_STATS["skipped"] += 1


def _workspace_banner(ws_root: str) -> str:
    """Architecture banner for a workspace: local index first, team cache second.

    Only the banner is shared with the team. It is derived from committed
    repository content and holds no prompt, tool result or file body, so it is
    the one artifact the proxy can publish without a privacy question. A
    cold index asks the team instead of crawling on the request thread; a warm
    one answers locally and (when the team cache is on) seeds the entry for
    everybody else. Memoized because the graph index load is not cheap."""
    now = time.time()
    entry = _BANNER_CACHE.get(ws_root)
    if entry is not None and (now - entry[0]) < _BANNER_CACHE_TTL_S:
        return entry[1]
    team_on = _proxy_team_cache_allowed()
    key = _team_banner_key(ws_root) if team_on else ""
    banner = ""
    graph = None
    try:
        graph = GraphEngine.get_cached(ws_root)
    except Exception:
        graph = None
    if graph is not None:
        try:
            banner = graph.format_topology_banner()
        except Exception:
            banner = ""
        if banner and key:
            _publish_team_banner(key, banner)
    elif key:
        banner = _team_cached_banner(key)
    if len(_BANNER_CACHE) >= _BRIEF_CACHE_MAX:
        _BANNER_CACHE.clear()
    _BANNER_CACHE[ws_root] = (now, banner)
    return banner


_GUARD_CACHE: Dict[str, Tuple[float, str]] = {}
_GUARD_CACHE_TTL_S = 60.0
_GUARD_MAX_TOKENS = 220


def _proxy_team_memory_allowed() -> bool:
    """Whether the proxy may add team-shared dead-ends to the guard.

    Dead-ends this machine recorded are its own data and are always
    injected. The team half additionally needs the proxy's own switch; the
    licence tier and the owner's policy for `TEAM_MISTAKE` are enforced
    inside `TeamCache`, so this only decides whether asking is worth a
    network call. Never raises: a proxy request must not depend on the
    licence, the policy file or the cloud answering."""
    if os.environ.get("TOKENSAFE_PROXY_TEAM_MEMORY", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    if os.environ.get("TOKENSAFE_TESTS") == "1" and os.environ.get("TOKENSAFE_PROXY_TEAM_MEMORY") != "1":
        return False
    try:
        from tokensafe.team_cache import TeamCache

        return bool(TeamCache._consent_allowed("TEAM_MISTAKE")) and bool(TeamCache._is_team_tier()[0])
    except Exception:
        return False


def _cap_guard(text: str, max_tokens: int = _GUARD_MAX_TOKENS) -> str:
    """Trims the guard to its budget by dropping trailing bullets.

    It lands in the system prompt of every request, so an unbounded list of
    dead-ends would cost more than the loop it prevents."""
    lines = [line for line in str(text or "").splitlines() if line.strip()]
    if len(lines) < 2:
        return ""
    try:
        from tokensafe.tokenizer import count_tokens
    except Exception:
        return "\n".join(lines)
    kept = [lines[0]]
    for line in lines[1:]:
        if count_tokens("\n".join(kept + [line])) > max_tokens:
            break
        kept.append(line)
    return "\n".join(kept) if len(kept) > 1 else ""


def _workspace_guard_cached(ws_root: str) -> str:
    """Anti-stuck guard for a workspace: dead-ends this repository already made.

    The SessionStart hooks and MCP `initialize` have always injected it; a
    proxied session did not, so one repository taught an agent two different
    sets of lessons depending on how it reached us. Memoized for a minute
    because the local ledger is a file read and the team half is a network
    call on the request thread. Read-only: a proxy cannot judge whether a
    failure is a dead-end, so it consumes mistakes and never records one."""
    now = time.time()
    entry = _GUARD_CACHE.get(ws_root)
    if entry is not None and (now - entry[0]) < _GUARD_CACHE_TTL_S:
        return entry[1]
    text = ""
    try:
        from tokensafe.mistakes import MistakesLedger

        text = _cap_guard(
            MistakesLedger.get_guard_prompt(
                project_root=ws_root, include_team=_proxy_team_memory_allowed()
            ) or ""
        )
    except Exception:
        text = ""
    if len(_GUARD_CACHE) >= _BRIEF_CACHE_MAX:
        _GUARD_CACHE.clear()
    _GUARD_CACHE[ws_root] = (now, text)
    return text


def _system_context_blocks(existing: str, banner: str, brief: str, guard: str) -> List[str]:
    """Which workspace blocks a request is still missing, in injection order.

    Each block is skipped when its marker is already in the host's system
    prompt: the hooks put them there for hook-capable hosts, and a second
    copy costs tokens while teaching the agent that the text is noise."""
    blocks: List[str] = []
    if banner and "[TokenSafe Architecture" not in existing:
        blocks.append(banner)
    if brief and "[TokenSafe OUMV routing brief]" not in existing:
        blocks.append(brief)
    if guard and "[TokenSafe Anti-Stuck Guard" not in existing:
        blocks.append(guard)
    return blocks


def _workspace_brief_cached(ws_root: str) -> str:
    """The unified OUMV routing brief for a workspace, memoized for a minute.

    `build_workspace_brief` stats the tree (stack detection, permissions,
    memory/handoff files) and the proxy sits on the hot path of every
    request, so the brief is rebuilt on a TTL instead of per call. The text
    is deterministic for a given workspace, which is also what keeps the
    system prompt — and the KV-cache prefix — stable across turns."""
    now = time.time()
    entry = _BRIEF_CACHE.get(ws_root)
    if entry is not None and (now - entry[0]) < _BRIEF_CACHE_TTL_S:
        return entry[1]
    try:
        from tokensafe.session_brief import build_workspace_brief

        text = build_workspace_brief(ws_root, include_live=False)
    except Exception:
        text = ""
    if len(_BRIEF_CACHE) >= _BRIEF_CACHE_MAX:
        _BRIEF_CACHE.clear()
    _BRIEF_CACHE[ws_root] = (now, text)
    return text


class TokenSafeProxyHandler(BaseHTTPRequestHandler):
    """Handles HTTP requests and proxies /v1/chat/completions with token optimization."""
    # A client that stops reading must not park a handler thread for the
    # lifetime of the process; BaseHTTPRequestHandler applies this to the
    # client socket (reads of the request and writes of the response).
    timeout = _CLIENT_IDLE_TIMEOUT_S
    # Set once a status line has gone out: later error paths must not try a
    # second response on an already-started stream.
    _headers_sent = False
    def log_message(self, format, *args):
        # Mute noisy default server logs
        pass

    def _valid_host(self) -> bool:
        """Reject DNS-rebinding Host headers when bound to a loopback address."""
        raw_host = (self.headers.get("Host") or "").strip().lower()
        if not raw_host:
            return True
        server = getattr(self, "server", None)
        addr = getattr(server, "server_address", None)
        if not addr or len(addr) < 2:
            return True
        bound_host, port = str(addr[0]), addr[1]
        if not _is_loopback_host(bound_host):
            return True
        allowed_hosts = {"127.0.0.1", "localhost", "[::1]", "::1"}
        for custom in (os.environ.get("TOKENSAFE_ALLOWED_ORIGINS") or "").split(","):
            custom = custom.strip()
            if not custom:
                continue
            try:
                h = (urllib.parse.urlsplit(custom).hostname or "").lower()
                if h:
                    allowed_hosts.add(h)
            except ValueError:
                continue
        allowed = set()
        for h in allowed_hosts:
            allowed.add(h)
            allowed.add(f"{h}:{port}")
        if raw_host not in allowed:
            self._send_json_error(403, "Forbidden: Untrusted Host header rejected")
            return False
        return True

    def _validate_origin(self) -> bool:
        """Protects against DNS rebinding and cross-origin attacks from arbitrary browser origins."""
        origin = self.headers.get("Origin", "")
        if origin and not _origin_allowed(origin, os.environ.get("TOKENSAFE_ALLOWED_ORIGINS", "")):
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error": "Forbidden: Untrusted cross-origin request rejected"}')
            return False
        return True

    def _authorize_client(self) -> bool:
        """401 unless the caller presents TOKENSAFE_PROXY_TOKEN (when configured)."""
        if not _client_token_ok(self.headers):
            self._send_json_error(401, f"Unauthorized: {_PROXY_TOKEN_ENV} is required")
            return False
        self._consume_proxy_token()
        return True

    def _consume_proxy_token(self) -> None:
        """Drop a credential that was the proxy token, not a provider key.

        Downstream code treats Authorization/x-api-key as the caller's own
        provider key; if the token stayed there it would be forwarded upstream
        instead of the resolved server-side key.
        """
        token = _proxy_token()
        if not token:
            return
        for header in ("Authorization", "x-api-key", "x-tokensafe-proxy-token"):
            value = str(self.headers.get(header) or "").strip()
            if not value:
                continue
            candidate = value[7:].strip() if header == "Authorization" and value.lower().startswith("bearer ") else value
            if hmac.compare_digest(candidate, token):
                del self.headers[header]

    def _send_status_json(self):
        """Local, network-free view of the daemon and its team-cache state.

        `/metrics` answers what the proxy saved. What an operator could not see
        is whether the proxy participates in Team Cloud at all and, when it
        does not, which of the three gates (kill switch, consent, tier) closed
        — each fails silently on the request path by design."""
        try:
            port = self.server.server_address[1]
        except Exception:
            port = DEFAULT_PORT
        team: Dict[str, Any] = {
            "enabled": _proxy_team_cache_allowed(),
            "kill_switch": os.environ.get("TOKENSAFE_PROXY_TEAM_CACHE", "1"),
            "shares": [
                "ARCH_INDEX: architecture banner, repo + commit scoped",
                "TEAM_MISTAKE: read-only, the team half of the anti-stuck guard",
            ],
            "banner": dict(_TEAM_BANNER_STATS),
            "team_memory": {
                "enabled": _proxy_team_memory_allowed(),
                "kill_switch": os.environ.get("TOKENSAFE_PROXY_TEAM_MEMORY", "1"),
                "injects": "local dead-ends always; the team half only when enabled",
            },
        }
        try:
            from tokensafe.team_cache import TeamCache

            team["consent"] = bool(TeamCache._consent_allowed("ARCH_INDEX"))
            team["team_tier"] = bool(TeamCache._is_team_tier()[0])
            team["team_memory"]["consent"] = bool(TeamCache._consent_allowed("TEAM_MISTAKE"))
        except Exception:
            team["consent"] = None
            team["team_tier"] = None
        body = json.dumps(
            {
                "proxy": {
                    "state": "active",
                    "port": port,
                    "max_body_bytes": _MAX_BODY_BYTES,
                    "max_concurrency": _MAX_CONCURRENT_REQUESTS,
                    "client_timeout_s": _CLIENT_IDLE_TIMEOUT_S,
                },
                "team_cache": team,
            },
            indent=2,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._valid_host():
            return
        if not self._validate_origin():
            return

        if self.path == "/health":
            payload_bytes = json.dumps({"status": "active", "proxy": "tokensafe"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload_bytes)))
            self.end_headers()
            self.wfile.write(payload_bytes)
            return

        if not self._authorize_client():
            return

        if self.path in ("/v1/models", "/models"):
            # Some agent harnesses probe /v1/models on connect before chatting.
            # The proxy is transparent about upstream models, so we serve a
            # minimal OpenAI-shaped empty catalog instead of a 404.
            body = json.dumps({"object": "list", "data": []}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path in ("/", "/dashboard", "/dashboard.html"):
            tracker = _shared_metrics_tracker()
            html_bytes = Dashboard(tracker).render_html().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                "img-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(html_bytes)

        elif self.path in ("/metrics", "/api/metrics"):
            tracker = _shared_metrics_tracker()
            summary = tracker.get_summary()
            summary_bytes = json.dumps(summary, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(summary_bytes)))
            self.end_headers()
            self.wfile.write(summary_bytes)

        elif self.path in ("/api/events", "/events"):
            tracker = _shared_metrics_tracker()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            req_origin = (self.headers.get("Origin") or "").strip()
            if req_origin:
                self.send_header("Access-Control-Allow-Origin", req_origin)
                self.send_header("Vary", "Origin")
            self.end_headers()

            q = BROADCASTER.subscribe()
            try:
                initial_summary = tracker.get_summary()
                init_msg = f"event: init\ndata: {json.dumps(initial_summary, ensure_ascii=False)}\n\n"
                self.wfile.write(init_msg.encode("utf-8"))
                self.wfile.flush()

                while True:
                    try:
                        msg = q.get(timeout=15.0)
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                BROADCASTER.unsubscribe(q)
            return

        elif self.path in ("/api/status", "/status"):
            self._send_status_json()

        else:
            err_bytes = b'{"error": "Not found"}'
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err_bytes)))
            self.end_headers()
            self.wfile.write(err_bytes)

    def do_POST(self):
        if not self._valid_host():
            return
        if not self._validate_origin():
            return

        if not self._authorize_client():
            return

        # /v1/messages/count_tokens is a token-count helper, not a completion.
        # It used to match the /v1/messages branch, run the whole optimization
        # pipeline and return a real (billed) completion where the client
        # expected {"input_tokens": n}. Forward it untouched.
        if self.path.split("?", 1)[0].rstrip("/").endswith("/v1/messages/count_tokens"):
            self._touch_proxy_heartbeat()
            self.handle_count_tokens()
            return

        if self.path.startswith("/v1/chat/completions"):
            self._touch_proxy_heartbeat()
            self.handle_chat_completions()
        elif self.path.startswith("/v1/messages"):
            # Anthropic-shape ingest (Claude Code points ANTHROPIC_BASE_URL here):
            # translate to the internal OpenAI form, run the same optimization
            # pipeline, and translate the response back to Anthropic shape.
            if not self._ingest_anthropic_body():
                return
            self._touch_proxy_heartbeat()
            self.handle_chat_completions()
        elif self.path.startswith("/v1/responses"):
            # Codex (`wire_api = "responses"`) talks only this dialect: fold the
            # request into the chat form the pipeline uses, then rebuild the
            # answer as Responses items and events.
            if not self._ingest_responses_body():
                return
            self._touch_proxy_heartbeat()
            self.handle_chat_completions()
        else:
            self.send_response(404)
            self.end_headers()

    def _ingest_anthropic_body(self) -> bool:
        """Translates the request body from Anthropic /v1/messages shape to the
        internal OpenAI chat-completions shape. Returns False after sending an
        error response when the payload is invalid."""
        try:
            body = self._read_request_body()
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
                raise ValueError("JSON body must be an Anthropic messages object")
        except _BodyTooLarge:
            self._send_json_error(413, "Request body too large")
            return False
        except Exception as e:
            self._send_json_error(400, f"Invalid /v1/messages payload: {e}")
            return False
        try:
            openai_payload = _translate_anthropic_payload_to_openai(payload)
        except Exception as e:
            try:
                sys.stderr.write(_debug_payload_line("translate fail", payload, preview_chars=800))
            except Exception:
                pass
            self._send_json_error(400, f"Failed to translate Anthropic payload: {e}")
            return False
        self._client_shape = "anthropic"
        # Hand the translated body to handle_chat_completions directly: the
        # original Content-Length header no longer matches the new bytes.
        self._ingested_body = json.dumps(openai_payload, ensure_ascii=False).encode("utf-8")
        return True

    def _ingest_responses_body(self) -> bool:
        """Translates a /v1/responses request into the internal chat shape.

        Returns False after sending an error response when the payload is
        invalid. Empty `input` with no messages is refused the way the upstream
        would refuse it, instead of forwarding a request that cannot answer.
        """
        try:
            body = self._read_request_body()
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("JSON body must be a Responses object")
            if payload.get("input") is None and payload.get("messages") is None:
                raise ValueError("`input` is required")
        except _BodyTooLarge:
            self._send_json_error(413, "Request body too large")
            return False
        except Exception as e:
            self._send_json_error(400, f"Invalid /v1/responses payload: {e}")
            return False
        try:
            openai_payload = _translate_responses_payload_to_openai(payload)
        except Exception as e:
            try:
                sys.stderr.write(_debug_payload_line("responses translate fail", payload, preview_chars=800))
            except Exception:
                pass
            self._send_json_error(400, f"Failed to translate Responses payload: {e}")
            return False
        self._client_shape = "responses"
        self._ingested_body = json.dumps(openai_payload, ensure_ascii=False).encode("utf-8")
        return True

    def handle_count_tokens(self):
        """Forwards POST /v1/messages/count_tokens to the routed upstream.

        The response is a small {"input_tokens": n} object and must never be
        turned into a chat completion. Routing, key precedence and the
        misroute guard are the same as for /v1/messages.
        """
        try:
            body = self._read_request_body()
        except _BodyTooLarge:
            self._send_json_error(413, "Request body too large")
            return
        except Exception as e:
            self._send_json_error(400, f"Invalid request body: {e}")
            return
        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except Exception as e:
            self._send_json_error(400, f"Invalid JSON payload: {e}")
            return
        if not isinstance(payload, dict):
            self._send_json_error(400, "JSON body must be an object")
            return
        auth_header = self.headers.get("Authorization", "")
        incoming_key = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
        if not incoming_key:
            try:
                incoming_key = self.headers.get("x-api-key", "") or ""
            except Exception:
                incoming_key = ""
        active_model = str(payload.get("model") or "")
        custom_url = _apply_route_override(
            incoming_key, os.environ.get("TOKENSAFE_UPSTREAM_URL", ""), active_model
        )
        unrouted = unrouted_reason(custom_url, incoming_key, active_model)
        if unrouted:
            self._send_json_error(502, unrouted)
            return
        upstream_url, resolved_key = self._resolve_upstream(_load_proxy_config(), custom_url)
        if not _is_http_upstream_url(upstream_url):
            self._send_json_error(502, "TokenSafe proxy: invalid upstream URL scheme")
            return
        if _is_self_url(upstream_url):
            self._send_json_error(502, "TokenSafe proxy: upstream route points at the proxy itself")
            return
        if self._detect_provider(upstream_url) != "anthropic":
            self._send_json_error(400, "count_tokens requires an Anthropic-compatible upstream")
            return
        endpoint = _endpoint_for(upstream_url, "anthropic").rstrip("/") + "/count_tokens"
        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        headers.update(_anthropic_upstream_headers(self.headers, auth_header, resolved_key))
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=_upstream_timeout(False)) as resp:
                data = resp.read()
                self.send_response(resp.status)
                self._headers_sent = True
                for k, v in resp.getheaders():
                    if k.lower() in ("content-type", "content-length"):
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)
        except urllib.error.HTTPError as e:
            with e:
                err_body = e.read()
                ctype = e.headers.get("Content-Type", "application/json") if e.headers else "application/json"
            self.send_response(e.code)
            self._headers_sent = True
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(err_body)))
            self.end_headers()
            try:
                self.wfile.write(err_body)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
        except Exception as e:
            self._send_json_error(502, f"Upstream proxy error: {type(e).__name__}")

    @staticmethod
    def _touch_proxy_heartbeat():
        """Marks the proxy as actively serving agent traffic.

        Lifecycle hooks read this marker to skip their own prompt compaction:
        when the proxy is in the loop it REPLACES the last user message with the
        TOCP form, so hook-side injection would double-count the same prompt."""
        try:
            marker = os.path.join(resolve_data_dir(), ".proxy_active")
            with open(marker, "w", encoding="utf-8") as f:
                f.write(str(int(__import__("time").time())))
        except Exception:
            pass
        _rotate_proxy_log_if_needed()

    def _read_request_body(self) -> bytes:
        """Reads the request body, refusing anything larger than the daemon cap.

        A local service any process can reach must not allocate a body of
        arbitrary size, and a chunked stream must not run forever: both used to
        grow without a bound. Raises `_BodyTooLarge` so the caller can answer
        413 instead of reading the body into memory first.
        """
        te = str(self.headers.get("Transfer-Encoding", "")).lower()
        if "chunked" in te:
            chunks: List[bytes] = []
            total = 0
            while True:
                line = self.rfile.readline(1024)
                if not line:
                    break
                size_str = line.split(b";", 1)[0].strip()
                try:
                    chunk_size = int(size_str, 16)
                except ValueError:
                    raise ValueError("invalid chunk size")
                if chunk_size < 0:
                    raise ValueError("negative chunk size")
                if chunk_size == 0:
                    while True:
                        trailer = self.rfile.readline(1024)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                total += chunk_size
                if total > _MAX_BODY_BYTES:
                    raise _BodyTooLarge()
                chunks.append(self.rfile.read(chunk_size))
                self.rfile.readline()  # trailing CRLF
            return b"".join(chunks)
        try:
            content_len = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            raise ValueError("invalid Content-Length")
        if content_len < 0:
            raise ValueError("negative Content-Length")
        if content_len > _MAX_BODY_BYTES:
            raise _BodyTooLarge()
        return self.rfile.read(content_len)

    def _send_json_error(self, status_code: int, message: str):
        try:
            sys.stderr.write(f"[TokenSafe] {self.command} {self.path} -> {status_code}: {message}\n")
        except Exception:
            pass
        if getattr(self, "_headers_sent", False):
            # The response has already started (an SSE stream, or a partially
            # written body): a second status line raises CannotSendHeader and
            # buries the real cause under a socketserver traceback. Close
            # instead, and leave the diagnosis in the log line above.
            self.close_connection = True
            return
        # Anthropic-dialect clients (ZCode /v1/messages) expect the Anthropic
        # error envelope; OpenAI-shape clients keep the flat {"error": ...} form.
        client_shape = getattr(self, "_client_shape", "") or (
            "anthropic" if self.path.rstrip("/").endswith("/v1/messages")
            else "responses" if "/v1/responses" in self.path
            else ""
        )
        if client_shape == "anthropic":
            err_type = "api_error" if status_code >= 500 else "invalid_request_error"
            err_body: Dict[str, Any] = {"type": "error", "error": {"type": err_type, "message": message}}
        elif client_shape == "responses":
            # Codex reads `error.message`; a flat {"error": "..."} string breaks
            # its parser and surfaces as "unexpected error" with no cause.
            err_type = "server_error" if status_code >= 500 else "invalid_request_error"
            err_body = {"error": {"message": message, "type": err_type, "code": None}}
        else:
            err_body = {"error": message}
        err_bytes = json.dumps(err_body).encode("utf-8")
        # Client may have already hung up (BrokenPipeError in the traceback log
        # used to bury the real cause under a full socketserver dump).
        try:
            self.send_response(status_code)
            self._headers_sent = True
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err_bytes)))
            self.end_headers()
            self.wfile.write(err_bytes)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def handle_chat_completions(self):
        try:
            body = getattr(self, "_ingested_body", None)
            if body is None:
                body = self._read_request_body()
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("JSON body must be an object")
        except _BodyTooLarge:
            self._send_json_error(413, "Request body too large")
            return
        except Exception as e:
            self._send_json_error(400, f"Invalid JSON payload: {e}")
            return

        proxy_tracker = _shared_metrics_tracker()
        from tokensafe.license_manager import LicenseManager
        quota = LicenseManager.check_quota(proxy_tracker)
        is_quota_exceeded = bool(quota.get("is_quota_exceeded", False))

        # 1. Local Secret Redaction: Scrub credentials across all messages before dispatch (always active)
        messages = payload.get("messages", [])
        # messages, the Anthropic `system` field and tool schemas: a secret in
        # tool_calls arguments or a tool description used to go upstream in
        # clear because only text blocks were walked.
        secrets_scrubbed = SecretRedactor.redact_payload(payload)
        if secrets_scrubbed > 0:
            print(f"[TokenSafe] Scrubbed {secrets_scrubbed} sensitive secret(s) from payload before transmission.")

        # Stage-local stats init: kept defined even when the quota gate skips
        # the stages below (the CACHE_OBS signature reads them afterwards).
        ledger_stats: Dict[str, Any] = {}
        think_stats: Dict[str, Any] = {}
        gov_stats: Dict[str, Any] = {}
        prompt_mutated = False
        clamped_effort: Optional[str] = None

        # 1.2 Resolve Multi-Provider Upstream & API Key early so ROI gates and
        #     effort clamping know the exact upstream provider, model, and warm-cache state.
        auth_header = self.headers.get("Authorization", "")
        incoming_key = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
        if not incoming_key:
            try:
                incoming_key = self.headers.get("x-api-key", "") or ""
            except Exception:
                incoming_key = ""
        active_model = str(payload.get("model") or "")
        custom_url = _apply_route_override(
            incoming_key, os.environ.get("TOKENSAFE_UPSTREAM_URL", ""), active_model
        )
        # A wired proxy that cannot place this request must say so. Falling back
        # to DEFAULT_UPSTREAM (api.deepseek.com) forwards another provider's
        # traffic — and model — to an unrelated account, which answers an opaque
        # 400 instead of "this key has no route".
        unrouted = unrouted_reason(custom_url, incoming_key, active_model)
        if unrouted:
            self._send_json_error(502, unrouted)
            return

        conf_keys = _load_proxy_config()

        upstream_url, resolved_key = self._resolve_upstream(conf_keys, custom_url)
        if not _is_http_upstream_url(upstream_url):
            self._send_json_error(502, "TokenSafe proxy: invalid upstream URL scheme")
            return
        provider = self._detect_provider(upstream_url)
        client_anthropic = getattr(self, "_client_shape", "") == "anthropic"
        client_responses = getattr(self, "_client_shape", "") == "responses"
        # Routes and provider bases name a base URL; the request needs one
        # endpoint. Anthropic-dialect upstreams take /v1/messages, everything
        # else /chat/completions — the proxy translates the client's dialect.
        upstream_url = _endpoint_for(upstream_url, "anthropic" if provider == "anthropic" else "openai")
        upstream_model = os.environ.get("TOKENSAFE_UPSTREAM_MODEL", "").strip()
        if upstream_model:
            payload["model"] = upstream_model

        # `active_model` is resolved above (before the routing guard); a
        # TOKENSAFE_UPSTREAM_MODEL override may still rewrite it here.
        active_model = str(payload.get("model") or "")
        cache_state_key = (_key_fingerprint(incoming_key or resolved_key), active_model)
        key_fp = cache_state_key[0]
        proxy_session_id = _session_id_for_request(
            self.headers, payload, key_fp, active_model
        )
        frozen_state_key = (key_fp, active_model, proxy_session_id)
        with _CACHE_STATE_LOCK:
            session_cache_warm = _SESSION_CACHE_WARM.get(cache_state_key)
            cold_restart = _COLD_CACHE_PENDING.pop(cache_state_key, False)
            frozen_from = _FROZEN_FROM.get(frozen_state_key)
            if cold_restart:
                _FROZEN_FROM.pop(frozen_state_key, None)
                frozen_from = None
        if frozen_from is not None and frozen_from > len(messages):
            # History shrank (rewind/new turn tree): drop stale boundary.
            frozen_from = None
        active_epoch_cut = (
            ContextGovernor.active_epoch_cut(proxy_session_id, messages)
            if messages and not is_quota_exceeded
            else None
        )
        # Turns before an active Epoch Ledger cut are discarded by Stage 5 anyway;
        # folding them wastes work and triggers false mutation flags.
        stage_frozen_from = (
            max(frozen_from or 0, active_epoch_cut)
            if active_epoch_cut is not None
            else frozen_from
        )
        if cold_restart:
            print("[TokenSafe] Cold prompt cache detected — forcing a history fold to shrink the uncached bill.")

        # 1.5 Tool Result Ledger: fold aged, oversized tool results into compact
        #     anchors + local archive (idempotent via marker; cache-aware ROI gate).
        if messages and not is_quota_exceeded:
            try:
                messages, ledger_stats = fold_tool_results(
                    messages,
                    model=active_model,
                    provider=provider,
                    cache_warm=session_cache_warm,
                    force_fold=cold_restart,
                    frozen_from=stage_frozen_from,
                )
                payload["messages"] = messages
                if ledger_stats.get("folded"):
                    print(
                        f"[TokenSafe] Tool Result Ledger: folded {ledger_stats['folded']} result(s), "
                        f"~{ledger_stats['saved_tokens']} input tokens lighter."
                    )
            except Exception:
                pass

        # 1.55 String Catalog Policy: a tool result that is an i18n catalog is
        #      replaced by a digest immediately, regardless of age. This is the
        #      only stage that sees native host reads (read_file), so it runs
        #      even when the license quota is exhausted — it lowers the bill.
        if messages:
            try:
                messages, catalog_stats = fold_catalog_results(messages)
                payload["messages"] = messages
                if catalog_stats.get("folded"):
                    print(
                        f"[TokenSafe] String catalogs: folded {catalog_stats['folded']} result(s), "
                        f"~{catalog_stats['saved_tokens']} input tokens lighter."
                    )
            except Exception:
                pass

        # 1.56 OUMV read advisory: the result that just came back is a whole file
        #      in a stack OUMV can answer without re-reading it. Appended to the
        #      trailing result only — the tail is not a cached prefix, so the
        #      KV-cache still holds — and once per session per workspace. This
        #      informs and never executes OUMV: the proxy stays a pass-through.
        if messages:
            try:
                from tokensafe.proxy_oumv_nudge import append_read_advisory

                messages, oumv_nudge_stats = append_read_advisory(
                    messages, session_id=proxy_session_id
                )
                if oumv_nudge_stats.get("nudged"):
                    payload["messages"] = messages
                    print(
                        f"[TokenSafe] OUMV advisory: {oumv_nudge_stats.get('provider')}/"
                        f"{oumv_nudge_stats.get('framework')} read result annotated."
                    )
            except Exception:
                pass

        # 1.6 Aged Thinking Fold (enabled by default; opt-out TOKENSAFE_FOLD_THINKING=0):
        #     collapse extended-thinking payloads of aged assistant turns into
        #     one-line stubs, gated by the same cache-break ROI check.
        if messages and not is_quota_exceeded:
            try:
                messages, think_stats = fold_aged_thinking(
                    messages,
                    model=active_model,
                    provider=provider,
                    cache_warm=session_cache_warm,
                    frozen_from=stage_frozen_from,
                )
                payload["messages"] = messages
                if think_stats.get("folded"):
                    print(
                        f"[TokenSafe] Aged thinking folded: {think_stats['folded']} turn(s), "
                        f"~{think_stats['saved_tokens']} input tokens lighter."
                    )
            except Exception:
                pass

        # 2. Ingress Optimization: REPLACE the last message with its TOCP form
        #    ONLY when the latest message is an actual user prompt (never mutate an
        #    older cached user turn mid-tool-loop).
        if messages and not is_quota_exceeded and messages[-1].get("role") == "user":
            msg = messages[-1]
            # Anthropic messages carry a block list; the prompt text lives in the
            # non-synthetic text block and must be staged/compacted in place, leaving
            # tool_result, <system-reminder>, and [TokenSafe hook output] blocks untouched.
            raw_prompt, _set_prompt = unwrap_user_prompt(msg)
            if _set_prompt is not None and raw_prompt:
                from tokensafe.injection_frame import (
                    extract_user_text as _extract_user_text,
                    has_synthetic_frames as _has_synthetic_frames,
                    replace_user_text as _replace_user_text,
                )

                has_frames = _has_synthetic_frames(raw_prompt)
                user_only = _extract_user_text(raw_prompt) if has_frames else raw_prompt
                if user_only.strip():
                    staged = None
                    try:
                        from tokensafe.ingress_staging import stage as _stage_ingress

                        staged = _stage_ingress(user_only, agent="proxy", session_id=proxy_session_id)
                    except Exception:
                        staged = None
                    if staged:
                        # The proxy is the one ingress path that discards the original
                        # in place; the handle is what keeps it recoverable.
                        _set_prompt(
                            _replace_user_text(raw_prompt, staged["context_text"])
                            if has_frames
                            else staged["context_text"]
                        )
                        prompt_mutated = True
                        try:
                            proxy_tracker.record_event(
                                session_id=proxy_session_id,
                                event_type="PROMPT",
                                original_tokens=staged["original_tokens"],
                                optimized_tokens=staged["injected_tokens"],
                                details={
                                    "mode": "proxy_ingress",
                                    "hash": staged["hash"],
                                    "sections": len(staged["sections"]),
                                    "tier": "INGRESS",
                                },
                                measurement="measured",
                            )
                            from tokensafe.telemetry_sync import TelemetrySync
                            TelemetrySync.sync_background(throttle_seconds=5.0)
                        except Exception:
                            pass
                    else:
                        # Compact only the user's own text; synthetic frames are
                        # reattached verbatim, never fed to the compactor.
                        # Never rewrite short conversational prompts in place:
                        # stripping stopwords saves <25 tokens while mangling
                        # grammar (e.g. Russian clauses) and breaking next-turn
                        # KV-cache when the client resends the raw user message.
                        compaction = PromptCompactor.compact(user_only, enable_distill=False)
                        has_structured_intent = (
                            compaction.get("action") != "TASK"
                            or bool(compaction.get("target_file"))
                            or bool(compaction.get("symbol"))
                        )
                        if (
                            compaction["original_tokens"] >= 80
                            and compaction["saved_tokens"] >= 25
                            and has_structured_intent
                        ):
                            _set_prompt(
                                _replace_user_text(raw_prompt, compaction["compact_text"])
                                if has_frames
                                else compaction["compact_text"]
                            )
                            prompt_mutated = True
                            try:
                                proxy_tracker.record_event(
                                    session_id=proxy_session_id,
                                    event_type="PROMPT",
                                    original_tokens=compaction["original_tokens"],
                                    optimized_tokens=compaction["compact_tokens"],
                                    details={
                                        "mode": "proxy_replace",
                                        "action": compaction.get("action"),
                                        "symbol": compaction.get("symbol"),
                                        "tier": compaction.get("tier", "REGEX"),
                                    },
                                    measurement="measured",
                                )
                                from tokensafe.telemetry_sync import TelemetrySync
                                TelemetrySync.sync_background(throttle_seconds=5.0)
                            except Exception:
                                pass
        # 3. Automatic Architecture Awareness & OUMV Capability Matrix (deterministic
        #    across turns for the active workspace so KV-cache prefixes stay identical).
        #    Two request shapes carry the system prompt differently: OpenAI puts it in
        #    messages[0] with role "system", Anthropic keeps it in a top-level
        #    `system` field (string or block list). Only the first was handled, so
        #    Claude Code and ZCode — both Anthropic-shaped — never received it.
        if messages and not is_quota_exceeded:
            try:
                from tokensafe.paths import get_active_workspace

                ws_root = get_active_workspace()
                if ws_root:
                    banner = ""
                    try:
                        banner = _workspace_banner(ws_root)
                    except Exception:
                        banner = ""
                    # The proxy used to inject its own capability matrix, which
                    # drifted from what the SessionStart hooks and MCP
                    # initialize send: two different OUMV verdicts for one repo
                    # teach an agent to trust neither, and a per-process
                    # difference breaks the KV-cache prefix. One builder, one
                    # text.
                    try:
                        oumv_brief = _workspace_brief_cached(ws_root)
                    except Exception:
                        oumv_brief = ""
                    # Team Memory: the same anti-stuck guard the hooks and
                    # MCP send, so a proxied session inherits what this
                    # repository already cost somebody.
                    try:
                        guard = _workspace_guard_cached(ws_root)
                    except Exception:
                        guard = ""

                    msg_parts: List[str] = []
                    for _m in messages:
                        if not isinstance(_m, dict):
                            continue
                        _c = _m.get("content")
                        if isinstance(_c, str) and "[TokenSafe " in _c:
                            msg_parts.append(_c)
                        elif isinstance(_c, list):
                            for _b in _c:
                                if isinstance(_b, dict) and isinstance(_b.get("text"), str) and "[TokenSafe " in _b["text"]:
                                    msg_parts.append(_b["text"])
                    msg_markers = "\n".join(msg_parts)

                    def _wanted(existing: str) -> List[str]:
                        combined = existing if not msg_markers else f"{existing}\n{msg_markers}"
                        blocks = _system_context_blocks(combined, banner, oumv_brief, guard)
                        if not blocks:
                            return []
                        from tokensafe.injection_frame import frame as _frame_hook

                        framed = _frame_hook("\n".join(blocks))
                        return [framed] if framed else []

                    prepend_system_context(
                        payload, messages, _wanted, shape=getattr(self, "_client_shape", "") or ""
                    )
            except Exception:
                pass

        # 4.5 Effort Clamp: reduce Z.ai/Anthropic default `max` effort on
        #     tool-continuation ("low") and routine ("medium") turns.
        if messages and not is_quota_exceeded:
            try:
                clamped_effort = _apply_effort_clamp(payload, messages, provider)
                if clamped_effort:
                    BROADCASTER.publish("effort_clamp", {"model": active_model, "effort": clamped_effort})
            except Exception:
                clamped_effort = None

        # 5. Epoch-Aware Context Governor (runs BEFORE cache normalization so breakpoints stay valid)
        pre_governor_msg_count = len(messages) if isinstance(messages, list) else 0
        if messages and not is_quota_exceeded:
            messages, gov_stats = ContextGovernor.govern_messages(
                messages,
                session_id=proxy_session_id,
                model=str(payload.get("model") or ""),
                append_only=True,
            )
            payload["messages"] = messages
            if gov_stats.get("throttled"):
                BROADCASTER.publish("governor_throttle", gov_stats)

        # 5.5 Session-stable tool pruning (opt-in, TOKENSAFE_TOOL_PRUNING=1):
        #     relevance subset chosen once per pseudo-session and kept
        #     byte-stable for the whole session (KV-cache safe). The agent
        #     still knows ALL its tools — pruned-tool calls still execute;
        #     we only measure the miss rate.
        sent_tool_names = None
        if isinstance(payload.get("tools"), list) and payload["tools"] and not is_quota_exceeded:
            sent_tool_names = {n for n in (_tool_name(t) for t in payload["tools"]) if n}
            try:
                pruned_tools, prune_meta = apply_subset(
                    payload["tools"],
                    payload.get("messages") or [],
                    str(payload.get("model") or ""),
                )
                if prune_meta.get("applied"):
                    payload["tools"] = pruned_tools
                    sent_tool_names = {n for n in (_tool_name(t) for t in pruned_tools) if n}
                    print(f"[TokenSafe] Tool pruning: {prune_meta.get('pool')} → {prune_meta.get('subset')} tools (session-stable).")
            except Exception:
                pass

        # 6. Prompt Cache Prefix & Tool Normalization (multi-breakpoint + deterministic ordering)
        if not is_quota_exceeded:
            if messages:
                messages, cache_meta = PromptCacheNormalizer.normalize_messages(
                    messages,
                    provider=provider,
                    inject_cache_control=(provider == "anthropic"),
                    tools=payload.get("tools") if isinstance(payload.get("tools"), list) else None,
                )
                payload["messages"] = messages
                if cache_meta.get("normalized_tools") is not None:
                    payload["tools"] = cache_meta["normalized_tools"]
                if provider == "openai" and cache_meta.get("prompt_cache_key"):
                    payload.setdefault("prompt_cache_key", cache_meta["prompt_cache_key"])
            elif "tools" in payload and isinstance(payload["tools"], list):
                payload["tools"] = PromptCacheNormalizer.normalize_tools(
                    payload["tools"], provider=provider, inject_cache_control=False
                )

        # Request mutation signature for cache-stability telemetry: which
        # history-mutation stages fired on THIS request (the CACHE_OBS panel
        # splits the cache-hit ratio into mutated vs clean by this list).
        mutation_kinds = [
            kind for kind, fired in (
                ("ledger", bool(ledger_stats.get("folded"))),
                ("thinking", bool(think_stats.get("folded"))),
                ("prompt", prompt_mutated),
                ("governor", bool(gov_stats.get("saved_tokens"))),
            ) if fired
        ]

        if provider == "anthropic":
            # Outbound OpenAI->Anthropic translation is skipped when the CLIENT
            # itself speaks Anthropic (ingest): the pipeline ran on the internal
            # OpenAI form, and this puts it back into Anthropic shape for upstream.
            payload = _translate_openai_payload_to_anthropic(payload)
        else:
            # The ingest side-channels are Anthropic-only — never leak them into
            # an OpenAI-dialect upstream request.
            _strip_anthropic_side_channels(payload)

        # Ask OpenAI-dialect providers to emit the trailing usage chunk; without
        # it a streaming session reports no input/cache numbers at all, and the
        # cold-cache detector stays blind. Must run BEFORE the body is
        # serialized below — this cost one live-test failure to notice.
        _ensure_stream_usage(payload, provider)

        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        if provider == "anthropic":
            headers.update(_anthropic_upstream_headers(self.headers, auth_header, resolved_key))
        elif auth_header:
            headers["Authorization"] = auth_header
        elif incoming_key:
            # Anthropic-dialect clients authenticate with x-api-key; the
            # non-Anthropic branch used to drop it and send the proxy's own
            # configured key to a model-routed provider instead.
            headers["Authorization"] = f"Bearer {incoming_key}"
        elif resolved_key:
            headers["Authorization"] = f"Bearer {resolved_key}"

        # Messages actually on the wire: the point a warm provider cache is
        # frozen at, and therefore the earliest index a later fold may touch
        # for free.
        sent_msg_count = len(payload.get("messages") or [])
        _record_proxy_audit(
            session_id=proxy_session_id,
            model=active_model,
            provider=provider,
            upstream_url=upstream_url,
            payload=payload,
            mutation_kinds=mutation_kinds,
        )
        req = urllib.request.Request(
            upstream_url,
            data=json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8"),
            headers=headers
        )

        is_stream = bool(payload.get("stream"))
        req_timeout = _upstream_timeout(is_stream)
        try:
            with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                self.send_response(resp.status)
                self._headers_sent = True
                for k, v in resp.getheaders():
                    if k.lower() == "content-type":
                        self.send_header(k, v)
                if is_quota_exceeded:
                    self.send_header("X-TokenSafe-Quota", "exceeded")

                if is_stream:
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    # Stream translation matrix:
                    #   anthropic upstream + openai client -> Anthropic SSE -> OpenAI chunks
                    #   openai upstream   + anthropic client -> OpenAI chunks -> Anthropic SSE
                    #   otherwise -> byte passthrough
                    sse_t = None
                    if provider == "anthropic" and not client_anthropic:
                        sse_t = _AnthropicSSETranslator(str(payload.get("model") or ""))
                    elif provider != "anthropic" and client_anthropic:
                        sse_t = _OpenAISSEToAnthropicTranslator(str(payload.get("model") or ""))
                    if client_responses:
                        # Responses events are only derivable from chat chunks, so an
                        # Anthropic upstream chains: Anthropic SSE -> chat chunks -> events.
                        responses_t = _OpenAISSEToResponsesTranslator(str(payload.get("model") or ""))
                        sse_t = _ChainedSSETranslator(sse_t, responses_t) if sse_t else responses_t
                    reader = getattr(resp, "read1", None) or resp.read
                    # Best-effort usage capture from the stream tail: Anthropic
                    # reports final usage in the trailing message_delta events.
                    # Bounded tail capture runs for every dialect: with
                    # stream_options.include_usage the final OpenAI chunk (or
                    # the trailing Anthropic message_delta) carries the usage.
                    sse_tail = bytearray()
                    while True:
                        try:
                            chunk = reader(4096)
                        except TypeError:
                            # Defensive fallback for readers without sized reads:
                            # buffer the whole stream, emit once (no streaming).
                            chunk = resp.read()
                            if chunk:
                                out = sse_t.feed(chunk) if sse_t else chunk
                                if out:
                                    self.wfile.write(out)
                                    self.wfile.flush()
                            break
                        if not chunk:
                            break
                        if sse_tail is not None:
                            sse_tail.extend(chunk)
                            if len(sse_tail) > 65536:
                                del sse_tail[: len(sse_tail) - 65536]
                        out = sse_t.feed(chunk) if sse_t else chunk
                        if out:
                            self.wfile.write(out)
                            self.wfile.flush()
                    if sse_t:
                        tail = sse_t.flush()
                        if tail:
                            self.wfile.write(tail)
                            self.wfile.flush()
                    # Parse the trailing usage from every dialect: a passthrough
                    # stream (openai client -> openai upstream) carries its usage
                    # chunk too, and skipping it left cache telemetry blind on
                    # exactly the requests it exists to measure.
                    try:
                        if sse_tail:
                            tail_text = sse_tail.decode("utf-8", "replace")
                            m_usage = re.search(
                                r'"usage":\s*\{[^}]*"(?:cache_read_input_tokens|input_tokens|prompt_tokens)":\s*(\d+)',
                                tail_text,
                            )
                            m_cached = re.search(
                                r'"(?:cached_tokens|cache_read_input_tokens|prompt_cache_hit_tokens)":\s*(\d+)',
                                tail_text,
                            )
                            if m_cached:
                                BROADCASTER.publish("cache_stats", {"provider": provider, "cached_tokens": int(m_cached.group(1))})
                            elif m_usage:
                                BROADCASTER.publish("cache_stats", {"provider": provider, "cached_tokens": 0})
                            # Cache-stability observation (Anthropic-shape tails):
                            # input/cache fields live in message_start, which the
                            # 64KB tail may evict on very long streams — record
                            # only when at least one real field survived.
                            m_prompt = re.search(r'"prompt_tokens":\s*(\d+)', tail_text)
                            m_input = re.search(r'"input_tokens":\s*(\d+)', tail_text)
                            m_out = re.search(r'"(?:completion_tokens|output_tokens)":\s*(\d+)', tail_text)
                            m_cw = re.search(r'"cache_creation_input_tokens":\s*(\d+)', tail_text)
                            # Anthropic reports uncached input, OpenAI the total.
                            # Passing the wrong flag makes the cache-hit ratio lie.
                            sse_uncached = bool(m_input and not m_prompt)
                            sse_total = m_prompt or m_input
                            sse_input = int(sse_total.group(1)) if sse_total else 0
                            sse_cached = int(m_cached.group(1)) if m_cached else 0
                            sse_out = int(m_out.group(1)) if m_out else 0
                            with _CACHE_STATE_LOCK:
                                _SESSION_CACHE_WARM[cache_state_key] = bool(sse_cached > 0)
                                if sse_cached > 0:
                                    _FROZEN_FROM[frozen_state_key] = pre_governor_msg_count
                                else:
                                    _FROZEN_FROM.pop(frozen_state_key, None)
                                if sse_input >= 50000 and sse_cached == 0:
                                    _COLD_CACHE_PENDING[cache_state_key] = True
                                _bound_cache_state()
                            if m_cached or sse_input > 0:
                                _record_cache_obs(
                                    proxy_tracker, provider, mutation_kinds,
                                    sse_input,
                                    sse_cached,
                                    int(m_cw.group(1)) if m_cw else 0,
                                    model=active_model,
                                    output_tokens=sse_out,
                                    input_is_uncached=sse_uncached,
                                    session_id=proxy_session_id,
                                )
                    except Exception:
                        pass
                else:
                    resp_data = resp.read()
                    if provider == "anthropic" and not client_anthropic:
                        try:
                            raw_json = json.loads(resp_data.decode("utf-8"))
                            resp_data = json.dumps(
                                _translate_anthropic_json_to_openai(raw_json, str(payload.get("model") or "")),
                                ensure_ascii=False,
                            ).encode("utf-8")
                        except Exception:
                            pass
                    elif client_anthropic and provider != "anthropic":
                        try:
                            raw_json = json.loads(resp_data.decode("utf-8"))
                            resp_data = json.dumps(
                                _translate_openai_json_to_anthropic(raw_json, str(payload.get("model") or "")),
                                ensure_ascii=False,
                            ).encode("utf-8")
                        except Exception:
                            pass
                    if client_responses:
                        # The pipeline answered in chat shape (Anthropic upstreams
                        # were converted just above); rebuild it as a Responses object.
                        try:
                            raw_json = json.loads(resp_data.decode("utf-8"))
                            resp_data = json.dumps(
                                _translate_openai_completion_to_responses(
                                    raw_json, str(payload.get("model") or ""),
                                ),
                                ensure_ascii=False,
                            ).encode("utf-8")
                        except Exception:
                            pass
                    self.send_header("Content-Length", str(len(resp_data)))
                    self.end_headers()
                    self.wfile.write(resp_data)

                    try:
                        resp_json = json.loads(resp_data.decode("utf-8"))
                        usage = resp_json.get("usage") or {}
                        cached = (
                            (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                            or usage.get("cache_read_input_tokens")
                            or usage.get("prompt_cache_hit_tokens")
                            or 0
                        )
                        # Cache-stability observation (non-stream path: both
                        # Anthropic and OpenAI usage shapes are available).
                        in_tok_obs = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
                        out_tok_obs = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
                        with _CACHE_STATE_LOCK:
                            _SESSION_CACHE_WARM[cache_state_key] = bool(int(cached or 0) > 0)
                            if int(cached or 0) > 0:
                                _FROZEN_FROM[frozen_state_key] = pre_governor_msg_count
                            else:
                                _FROZEN_FROM.pop(frozen_state_key, None)
                            if in_tok_obs >= 50000 and int(cached or 0) == 0:
                                _COLD_CACHE_PENDING[cache_state_key] = True
                            _bound_cache_state()
                        _record_cache_obs(
                            proxy_tracker, provider, mutation_kinds,
                            in_tok_obs,
                            int(cached or 0),
                            int(usage.get("cache_creation_input_tokens") or 0),
                            model=active_model,
                            output_tokens=out_tok_obs,
                            input_is_uncached=("input_tokens" in usage and "prompt_tokens" not in usage),
                            session_id=proxy_session_id,
                        )
                        if cached:
                            BROADCASTER.publish("cache_stats", {"provider": provider, "cached_tokens": int(cached)})
                        # Prune-miss telemetry: model called a tool outside the
                        # sent subset (call still flows to the agent).
                        if sent_tool_names:
                            miss = detect_prune_miss(resp_json, sent_tool_names)
                            if miss:
                                BROADCASTER.publish("prune_miss", {"tool": miss})
                                try:
                                    proxy_tracker.record_event(
                                        session_id=proxy_session_id,
                                        event_type="TOOL_PRUNE_MISS",
                                        original_tokens=0,
                                        optimized_tokens=0,
                                        details={"tool": miss, "subset_size": len(sent_tool_names)},
                                    )
                                except Exception:
                                    pass
                    except Exception:
                        pass

                # Broadcast live telemetry update to SSE dashboard subscribers
                try:
                    summary = proxy_tracker.get_summary()
                    BROADCASTER.publish("stats_update", summary)
                except Exception:
                    pass
        except urllib.error.HTTPError as e:
            with e:
                err_body = e.read()
                ctype = e.headers.get("Content-Type", "application/json") if e.headers else "application/json"
            # Permanent diagnostics: upstream rejections were previously forwarded
            # to the client without any server-side trace, making incidents like
            # z.ai 1214 undiagnosable from proxy.log alone.
            try:
                # Upstream error text can echo request fragments: secrets are
                # redacted before it reaches the plain-text proxy.log.
                err_preview = SecretRedactor.redact_text(err_body[:400].decode("utf-8", "replace"))[0]
                sys.stderr.write(
                    f"[TokenSafe] {self.command} {self.path} -> upstream {e.code}: {err_preview}\n"
                )
                if e.code == 400:
                    sys.stderr.write(_debug_payload_line("upstream-400", payload, preview_chars=1200))
            except Exception:
                pass
            if provider == "anthropic" and not client_anthropic:
                err_body = _translate_anthropic_error_body(err_body)
            elif client_anthropic and provider != "anthropic":
                err_body = _translate_openai_error_body_to_anthropic(err_body)
            if client_responses:
                err_body = _translate_error_body_to_responses(err_body)
            self.send_response(e.code)
            self._headers_sent = True
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(err_body)))
            self.end_headers()
            self.wfile.write(err_body)
        except Exception as e:
            # Log the cause server-side (the client must not receive provider
            # internals), and answer 504 for a timeout instead of a bare 502.
            try:
                sys.stderr.write(
                    f"[TokenSafe] {self.command} {self.path} -> 502: {type(e).__name__}: {e}\n"
                )
            except Exception:
                pass
            status = 504 if isinstance(e, TimeoutError) else 502
            self._send_json_error(status, f"Upstream proxy error ({type(e).__name__})")

    @staticmethod
    def _detect_provider(upstream_url: str) -> str:
        raw = str(upstream_url or "").strip()
        try:
            parsed = urllib.parse.urlsplit(raw)
            host = (parsed.hostname or "").lower().rstrip(".")
            path = (parsed.path or "").lower()
        except ValueError:
            host = ""
            path = raw.lower()
        if _host_matches(host, "anthropic.com"):
            return "anthropic"
        # Anthropic-compatible mirrors (e.g. Z.ai /api/anthropic[/v1/messages]
        # coding-plan endpoint): same wire dialect, client x-api-key is forwarded as-is.
        # Match "/anthropic" as a path SEGMENT, not a substring — a URL like
        # ".../my-anthropic-proxy/v1/chat/completions" is an OpenAI-dialect host.
        if re.search(r"/anthropic(/|$)", path):
            return "anthropic"
        if _host_matches(host, "openai.com"):
            return "openai"
        if _host_matches(host, "googleapis.com") or "generativelanguage" in host:
            return "gemini"
        if _host_matches(host, "deepseek.com"):
            return "deepseek"
        return "generic"

    @staticmethod
    def _resolve_upstream(conf_keys: Dict[str, Any], custom_url: str):
        deepseek_key = os.environ.get("DEEPSEEK_API_KEY", "") or conf_keys.get("deepseek_api_key", "")
        openai_key = os.environ.get("OPENAI_API_KEY", "") or conf_keys.get("openai_api_key", "")
        gemini_key = os.environ.get("GEMINI_API_KEY", "") or conf_keys.get("gemini_api_key", "")
        anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "") or conf_keys.get("anthropic_api_key", "")
        generic_upstream_key = os.environ.get("TOKENSAFE_UPSTREAM_KEY", "")

        pref = str(conf_keys.get("preferred_provider", "")).lower()
        if not custom_url:
            if (pref == "gemini" and gemini_key) or (gemini_key and not deepseek_key and not openai_key):
                return "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", gemini_key
            if openai_key and not deepseek_key:
                return "https://api.openai.com/v1/chat/completions", openai_key
            if anthropic_key and not deepseek_key:
                return "https://api.anthropic.com/v1/messages", anthropic_key
            return "https://api.deepseek.com/chat/completions", (deepseek_key or generic_upstream_key)

        try:
            host = (urllib.parse.urlsplit(str(custom_url).strip()).hostname or "").lower().rstrip(".")
        except ValueError:
            host = ""
        if _host_matches(host, "openai.com"):
            return custom_url, (openai_key or generic_upstream_key or deepseek_key)
        if _host_matches(host, "anthropic.com"):
            return custom_url, (anthropic_key or generic_upstream_key)
        if _host_matches(host, "googleapis.com"):
            return custom_url, (gemini_key or generic_upstream_key)
        if _host_matches(host, "deepseek.com"):
            return custom_url, (deepseek_key or generic_upstream_key)
        return custom_url, generic_upstream_key

_DEBUG_BODY_ENV = "TOKENSAFE_PROXY_DEBUG_BODY"


def _debug_body_enabled() -> bool:
    """Raw request-body previews in proxy.log are strictly opt-in."""
    return str(os.environ.get(_DEBUG_BODY_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


def _payload_shape_summary(payload: Any) -> str:
    """Structural metadata of a request body, never its text.

    model, message count, per-message role and content block types, total
    serialized bytes, top-level keys and max_tokens: enough to diagnose an
    upstream 400 (shape, size, ordering) without writing prompts, tool inputs
    or tool results to a plain-text log."""
    if not isinstance(payload, dict):
        return f"type={type(payload).__name__}"
    try:
        body_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    except Exception:
        body_bytes = -1
    messages = payload.get("messages")
    messages = messages if isinstance(messages, list) else []
    shapes: List[str] = []
    for msg in messages[:40]:
        if not isinstance(msg, dict):
            shapes.append(type(msg).__name__)
            continue
        role = str(msg.get("role") or "?")[:16]
        content = msg.get("content")
        if isinstance(content, list):
            kinds = [
                str(b.get("type") or "?")[:24] if isinstance(b, dict) else type(b).__name__
                for b in content[:12]
            ]
            if len(content) > 12:
                kinds.append(f"+{len(content) - 12}")
            shapes.append(f"{role}[{','.join(kinds)}]")
        elif isinstance(content, str):
            shapes.append(f"{role}[text]")
        else:
            shapes.append(f"{role}[{type(content).__name__}]")
        if msg.get("tool_calls"):
            shapes[-1] += f"+tool_calls:{len(msg.get('tool_calls') or [])}"
    if len(messages) > 40:
        shapes.append(f"...+{len(messages) - 40}")
    keys = ",".join(sorted(str(k) for k in payload.keys()))
    tools = payload.get("tools")
    n_tools = len(tools) if isinstance(tools, list) else 0
    return (
        f"model={str(payload.get('model') or '')[:80]!r} msgs={len(messages)} "
        f"roles={' '.join(shapes)} bytes={body_bytes} tools={n_tools} "
        f"max_tokens={payload.get('max_tokens', payload.get('max_completion_tokens'))!r} keys={keys}"
    )


def _debug_payload_line(label: str, payload: Any, preview_chars: int = 1200) -> str:
    """One proxy.log line describing a rejected payload.

    Default: structural metadata only. With TOKENSAFE_PROXY_DEBUG_BODY=1 a
    raw body preview is appended, secrets redacted first."""
    line = f"[TokenSafe][debug] {label} payload shape: {_payload_shape_summary(payload)}"
    if _debug_body_enabled():
        try:
            raw = json.dumps(payload, ensure_ascii=False)
        except Exception:
            raw = repr(payload)
        redacted = SecretRedactor.redact_text(raw)[0]
        line += f" body[:{preview_chars}]={redacted[:preview_chars]}"
    return line + "\n"


_PROXY_AUDIT_LOCK = threading.Lock()
_PROXY_AUDIT_MAX_BYTES = 5 * 1024 * 1024
_PROXY_AUDIT_BACKUPS = 2


def _extract_wire_system_text(payload: Dict[str, Any]) -> str:
    sys_val = payload.get("system")
    if isinstance(sys_val, str):
        return sys_val
    if isinstance(sys_val, list):
        return "\n".join(str(b.get("text") or "") for b in sys_val if isinstance(b, dict))
    msgs = payload.get("messages")
    if isinstance(msgs, list):
        parts = []
        for m in msgs:
            if isinstance(m, dict) and m.get("role") in ("system", "developer"):
                c = m.get("content")
                if isinstance(c, str):
                    parts.append(c)
                elif isinstance(c, list):
                    parts.extend(str(b.get("text") or "") for b in c if isinstance(b, dict) and isinstance(b.get("text"), str))
        return "\n".join(parts)
    return ""


def _extract_wire_tail_user_text(payload: Dict[str, Any]) -> str:
    msgs = payload.get("messages")
    if not isinstance(msgs, list):
        return ""
    for m in reversed(msgs):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            parts = [
                str(b.get("text") or "")
                for b in c
                if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
            ]
            if parts:
                return "\n".join(parts)
    return ""


def _record_proxy_audit(
    session_id: str,
    model: str,
    provider: str,
    upstream_url: str,
    payload: Dict[str, Any],
    mutation_kinds: List[str],
) -> None:
    """Append a bounded, secret-redacted outbound wire audit record to proxy_audit.jsonl.

    Keeps proxy.log completely free of request bodies while letting
    `tokensafe injection-check` verify what the proxy actually sent upstream.
    """
    if str(os.environ.get("TOKENSAFE_PROXY_AUDIT", "1")).strip().lower() in ("0", "false", "no", "off"):
        return
    explicit_path = os.environ.get("TOKENSAFE_PROXY_AUDIT_PATH", "").strip()
    if os.environ.get("TOKENSAFE_TESTS") == "1" and not explicit_path and not os.environ.get("TOKENSAFE_DATA_DIR"):
        return
    try:
        import hashlib
        from datetime import datetime, timezone

        path = explicit_path or os.path.join(resolve_data_dir(), "proxy_audit.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            max_chars = max(512, int(os.environ.get("TOKENSAFE_PROXY_AUDIT_MAX_CHARS", "16384")))
        except ValueError:
            max_chars = 16384

        sys_raw = _extract_wire_system_text(payload)
        user_raw = _extract_wire_tail_user_text(payload)
        sys_redacted = SecretRedactor.redact_text(sys_raw)[0] if sys_raw else ""
        user_redacted = SecretRedactor.redact_text(user_raw)[0] if user_raw else ""
        parsed_url = urllib.parse.urlsplit(upstream_url or "")
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "session_id": str(session_id or ""),
            "model": str(model or ""),
            "provider": str(provider or ""),
            "upstream": f"{parsed_url.netloc}{parsed_url.path}",
            "mutation_kinds": list(mutation_kinds or []),
            "msg_count": len(payload.get("messages") or []) if isinstance(payload.get("messages"), list) else 0,
            "system_sha256": hashlib.sha256(sys_raw.encode("utf-8", errors="replace")).hexdigest()[:16] if sys_raw else "",
            "tail_user_sha256": hashlib.sha256(user_raw.encode("utf-8", errors="replace")).hexdigest()[:16] if user_raw else "",
            "system": sys_redacted[:max_chars],
            "tail_user": user_redacted[:max_chars],
        }
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with _PROXY_AUDIT_LOCK:
            try:
                if os.path.exists(path) and os.path.getsize(path) > _PROXY_AUDIT_MAX_BYTES:
                    for idx in range(_PROXY_AUDIT_BACKUPS - 1, 0, -1):
                        src = f"{path}.{idx}"
                        if os.path.exists(src):
                            os.replace(src, f"{path}.{idx + 1}")
                    os.replace(path, f"{path}.1")
            except OSError:
                pass
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
    except Exception:
        pass


def _key_fingerprint(api_key: str) -> str:
    """Stable fingerprint of a client API key (never store the key itself)."""
    import hashlib
    return hashlib.sha256((api_key or "").strip().encode("utf-8")).hexdigest()[:16]


# Headers a host may use to name the conversation it is proxying.
_SESSION_HEADERS = (
    "x-session-id",
    "x-claude-code-session-id",
    "x-codex-session-id",
    "x-tokensafe-session",
)


def _session_id_for_request(headers, payload: Dict[str, Any], key_fp: str, model: str) -> str:
    """Best-effort session id for a proxied request.

    Every event the proxy recorded landed under the literal "proxy_session",
    so two conversations from two agents (or two ZCode windows) were the same
    session in the dashboard, in the staging store and in the ledger. Prefer
    what the client says; otherwise group by a stable hash of key + model +
    the first user turn, so consecutive turns of one conversation share an id
    instead of collapsing into one bucket.
    """
    for name in _SESSION_HEADERS:
        try:
            value = str(headers.get(name) or "").strip()
        except Exception:
            value = ""
        if value:
            return value[:64]
    metadata = payload.get("metadata") if isinstance(payload, dict) else None
    if isinstance(metadata, dict):
        user_id = str(metadata.get("user_id") or "").strip()
        if user_id:
            return user_id[:64]
    seed = ""
    for msg in (payload.get("messages") or []) if isinstance(payload, dict) else []:
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            seed = content if isinstance(content, str) else json.dumps(
                content, ensure_ascii=False, sort_keys=True, default=str
            )
            break
    import hashlib
    digest = hashlib.sha256(
        f"{key_fp}|{model}|{seed[:400]}".encode("utf-8")
    ).hexdigest()[:12]
    return f"proxy-{digest}"


_JSON_FILE_CACHE: Dict[str, Tuple[Tuple[int, int, int, int], Any]] = {}
_JSON_FILE_CACHE_LOCK = threading.Lock()
_JSON_PARSE_FAILED = object()


def _load_json_file_cached(path: str) -> Any:
    """Parsed JSON content of `path`, or None when the file is missing or invalid.

    The parse is cached per path and keyed by the file's (device, inode,
    mtime_ns, size) stamp, so an unchanged file is stat'ed but not re-read;
    any write or atomic replace changes the stamp and forces a re-parse.
    Returns a deep copy: callers may mutate the result freely."""
    import copy

    try:
        st = os.stat(path)
    except OSError:
        with _JSON_FILE_CACHE_LOCK:
            _JSON_FILE_CACHE.pop(path, None)
        return None
    stamp = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    with _JSON_FILE_CACHE_LOCK:
        entry = _JSON_FILE_CACHE.get(path)
    if entry is not None and entry[0] == stamp:
        data = entry[1]
    else:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = _JSON_PARSE_FAILED
        with _JSON_FILE_CACHE_LOCK:
            _JSON_FILE_CACHE[path] = (stamp, data)
    if data is _JSON_PARSE_FAILED:
        return None
    return copy.deepcopy(data)


def _load_proxy_config() -> Dict[str, Any]:
    """The data dir's config.json (provider keys), cached by file stamp."""
    data = _load_json_file_cached(os.path.join(resolve_data_dir(), "config.json"))
    return data if isinstance(data, dict) else {}


_SHARED_TRACKER_LOCK = threading.Lock()
_SHARED_TRACKER: Optional[Tuple[Tuple[Any, ...], Any]] = None


def _shared_metrics_tracker() -> Any:
    """One MetricsTracker reused across proxy requests, created lazily.

    Keyed by everything MetricsTracker() reads at construction (the database
    path from TOKENSAFE_DB_PATH or the data dir, and the retention env), so a
    changed data dir or env yields a fresh tracker exactly as before. The
    tracker has no per-request state; request threads are worker threads, so
    each call opens and closes its own connection (see MetricsTracker)."""
    global _SHARED_TRACKER
    db_path = os.environ.get("TOKENSAFE_DB_PATH", os.path.join(resolve_data_dir(), "metrics.db"))
    key = (
        MetricsTracker,
        os.path.abspath(db_path),
        os.environ.get("TOKENSAFE_RETENTION_DAYS", "30"),
        os.environ.get("TOKENSAFE_MAX_EVENTS", "5000"),
    )
    with _SHARED_TRACKER_LOCK:
        entry = _SHARED_TRACKER
        if entry is not None and entry[0] == key:
            tracker = entry[1]
        else:
            tracker = MetricsTracker()
            _SHARED_TRACKER = (key, tracker)
            return tracker
    # A fresh tracker re-creates the schema when the database file was deleted
    # or emptied; keep that for the reused one (a stat-only no-op otherwise).
    try:
        tracker._init_db()
    except Exception:
        pass
    return tracker


def _load_proxy_routes() -> Dict[str, Any]:
    """Per-agent upstream route table written by the installer
    (fingerprint -> {upstream_url, label}). Checked per request so routes
    added by `tokensafe proxy on` are picked up without a daemon restart; the
    parse is cached until the file's stamp changes."""
    try:
        data = _load_json_file_cached(os.path.join(resolve_data_dir(), "proxy_routes.json"))
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items() if isinstance(v, dict)}
    except Exception:
        pass
    return {}


MODEL_ROUTES_KEY = "__models__"


def model_route(model: str) -> str:
    """Upstream for a model name, from the `__models__` map in the routes file.

    A custom provider in ZCode keeps its API key encrypted in
    `credentials.json`, so the installer cannot fingerprint it and cannot build
    a key route. The model name travels in the request body in clear text, and
    the client sends its own key: routing by model lets such a provider go
    through the proxy without TokenSafe ever seeing the secret.
    """
    name = str(model or "").strip()
    if not name:
        return ""
    routes = _load_proxy_routes()
    models = routes.get(MODEL_ROUTES_KEY)
    if isinstance(models, dict):
        upstream = models.get(name)
        if isinstance(upstream, str) and upstream.strip():
            return upstream.strip()
    return ""


def has_any_route() -> bool:
    """True when this proxy is wired for at least one key or model.

    The silent-misroute guard only applies to a wired proxy: a manual
    `tokensafe proxy` with its own config keys keeps the old default-upstream
    behaviour.
    """
    routes = _load_proxy_routes()
    if not routes:
        return False
    for key, value in routes.items():
        if key == MODEL_ROUTES_KEY:
            if isinstance(value, dict) and value:
                return True
            continue
        if isinstance(value, dict) and value.get("upstream_url"):
            return True
    return False


def unwrap_user_prompt(message: Any):
    """(text, setter) for a user message in either request shape.

    OpenAI keeps the prompt in `content` as a string; Anthropic sends a block
    list where the prompt is a `text` block among `tool_result` and synthetic
    `<system-reminder>` blocks. Returns ("", None) when there is no user text
    block to work on, so callers skip purely synthetic tool-result turns.
    """
    if not isinstance(message, dict):
        return "", None
    content = message.get("content")
    if isinstance(content, str):
        return content, lambda text: message.__setitem__("content", text)
    if isinstance(content, list):
        from tokensafe.injection_frame import extract_user_text

        index = next(
            (
                i
                for i, block in enumerate(content)
                if isinstance(block, dict)
                and block.get("type") == "text"
                and extract_user_text(str(block.get("text") or "")).strip()
            ),
            None,
        )
        if index is None:
            return "", None

        def _set(text: str) -> None:
            blocks = list(message.get("content") or [])
            block = dict(blocks[index])
            block["text"] = text
            blocks[index] = block
            message["content"] = blocks

        return str(content[index].get("text") or ""), _set
    return "", None

def prepend_system_context(payload: Dict[str, Any], messages: List[Any], build,
                           shape: str = "") -> bool:
    """Prepends text to the system prompt in either shape; True when it applied.

    `build(existing_text)` returns the blocks to prepend and is given whatever
    system text is already there, so a marker check keeps the call idempotent.
    OpenAI: `messages[0]` with role "system". Anthropic: a top-level `system`
    field, a string or a block list. Only the first shape used to be handled, so
    Claude Code and ZCode never received the workspace context at all.

    A request with no system prompt at all gets one: `shape="anthropic"` adds
    the top-level `system` field (an Anthropic `messages` list must never
    carry a system turn), everything else prepends a system message."""
    first = messages[0] if messages and isinstance(messages[0], dict) else {}
    if first.get("role") == "system" and isinstance(first.get("content"), str):
        blocks = build(first["content"])
        if blocks:
            first["content"] = "\n".join(blocks) + "\n" + first["content"]
        return True
    system = payload.get("system")
    if isinstance(system, str):
        blocks = build(system)
        if blocks:
            payload["system"] = "\n".join(blocks) + "\n" + system
        return True
    if isinstance(system, list):
        existing = "".join(str(b.get("text") or "") for b in system if isinstance(b, dict))
        blocks = build(existing)
        if blocks:
            payload["system"] = [{"type": "text", "text": "\n".join(blocks)}] + system
        return True
    blocks = build("")
    if not blocks:
        return False
    text = "\n".join(blocks)
    if shape == "anthropic":
        payload["system"] = text
    else:
        messages.insert(0, {"role": "system", "content": text})
    return True


def unrouted_reason(upstream_url: str, incoming_key: str, model: str) -> str:
    """Why this request must not be forwarded, or '' when it has a route.

    A wired proxy that cannot place a request used to fall back to
    DEFAULT_UPSTREAM (api.deepseek.com) and answer an opaque 400: another
    provider's key and model sent to an unrelated account, silently. Saying so
    is the only safe behaviour; TOKENSAFE_ALLOW_UNROUTED=1 restores the fallback
    for a manual proxy.
    """
    if upstream_url or not has_any_route() or _allow_unrouted():
        return ""
    return (
        "TokenSafe proxy: no upstream route for this request "
        f"(model '{model or 'unknown'}', key {'present' if incoming_key else 'absent'}). "
        "Run `tokensafe proxy on` to wire this provider, or "
        f"`tokensafe proxy route add --model {model or '<model>'} --upstream <provider-base-url>`. "
        "Set TOKENSAFE_ALLOW_UNROUTED=1 to forward to the default upstream instead."
    )


def _allow_unrouted() -> bool:
    """Escape hatch for the silent-misroute guard (legacy manual proxy use)."""
    return str(os.environ.get("TOKENSAFE_ALLOW_UNROUTED", "")).strip().lower() in ("1", "true", "yes")


def _is_self_url(url: str) -> bool:
    """True when this upstream is the proxy itself.

    A route written by hand (or by an older version) can name the proxy's own
    address; forwarding to it recurses until the sockets run out, so such a
    route is treated as absent and the misroute guard answers instead.
    """
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False
    return host in _LOOPBACK_ORIGIN_HOSTS and port in _SELF_PORTS


def _apply_route_override(incoming_key: str, custom_url: str, model: str = "") -> str:
    """Returns the upstream URL for this request, in order: installer-registered
    key route, explicit model route, TOKENSAFE_UPSTREAM_URL env, then the default
    provider resolution (the caller)."""
    if incoming_key:
        route = _load_proxy_routes().get(_key_fingerprint(incoming_key))
        if isinstance(route, dict) and route.get("upstream_url"):
            upstream = str(route["upstream_url"])
            if not _is_self_url(upstream):
                return upstream
    by_model = model_route(model)
    if by_model and not _is_self_url(by_model):
        return by_model
    # TOKENSAFE_UPSTREAM_URL is hand-written and used to bypass the self-route
    # guard, so a value naming the proxy looped until the sockets ran out.
    return "" if _is_self_url(custom_url) else custom_url


_PROXY_LOG_MAX_BYTES = 10 * 1024 * 1024
_PROXY_LOG_BACKUPS = 3
_last_proxy_log_check = 0.0


def _rotate_proxy_log_if_needed() -> None:
    """Rotates <data>/proxy.log once it passes 10 MiB (keeps 3 backups).

    The launchd unit appends stdout/stderr to that file with no rotation, so it
    grew for the life of the install. Rotation only happens when fd 2 really is
    that file (a foreground terminal or the systemd journal is left alone);
    both stdout and stderr are re-opened onto the fresh file afterwards."""
    global _last_proxy_log_check
    now = time.time()
    if (now - _last_proxy_log_check) < 60.0:
        return
    _last_proxy_log_check = now
    path = os.path.join(resolve_data_dir(), "proxy.log")
    try:
        size = os.path.getsize(path)
        st = os.stat(path)
        fst = os.fstat(2)
        if (st.st_dev, st.st_ino) != (fst.st_dev, fst.st_ino):
            return
        if size <= _PROXY_LOG_MAX_BYTES:
            return
        for index in range(_PROXY_LOG_BACKUPS - 1, 0, -1):
            src = f"{path}.{index}"
            if os.path.exists(src):
                os.replace(src, f"{path}.{index + 1}")
        os.replace(path, f"{path}.1")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.close(fd)
    except OSError:
        pass


def _warm_graph_background() -> None:
    """Warms the AST graph for the ACTIVE workspace, never for cwd.

    Under launchd/systemd the cwd is the install root: scanning it wrote
    API_SURFACE.md into the installation and warmed a tree no request uses.
    The warmup is a background thread so the first request is not blocked.
    """
    def _warm():
        try:
            from tokensafe.paths import get_active_workspace
            ws_root = get_active_workspace()
            if ws_root:
                GraphEngine.get_instance(ws_root).get_god_nodes(3)
        except Exception:
            pass
    threading.Thread(target=_warm, daemon=True).start()


def run_proxy(port: int = DEFAULT_PORT, host: str = DEFAULT_HOST):
    _validate_bind_security(host)
    _warm_graph_background()

    server_address = (host, port)

    class _TokenSafeThreadingServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True
        # The stdlib default backlog is 5: a burst of agent requests overflowed
        # it and the client saw connection resets instead of a queued request.
        request_queue_size = 64

        def process_request(self, request, client_address):
            # Bound the number of live handler threads: an unbounded
            # ThreadingHTTPServer is a thread-exhaustion path for any local
            # process that opens many connections.
            if not _REQUEST_SEMAPHORE.acquire(timeout=10):
                try:
                    self.shutdown_request(request)
                finally:
                    return
            try:
                super().process_request(request, client_address)
            except Exception:
                _REQUEST_SEMAPHORE.release()
                raise

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                _REQUEST_SEMAPHORE.release()

        def handle_error(self, request, client_address):
            # Client hangups (agent cancelled a request mid-stream) are routine
            # here — keep them out of proxy.log, surface everything else.
            import sys as _sys
            exc = _sys.exc_info()[1]
            if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
                return
            super().handle_error(request, client_address)

    try:
        httpd = _TokenSafeThreadingServer(server_address, TokenSafeProxyHandler)
    except OSError as exc:
        print(f"TokenSafe proxy: cannot bind {host}:{port}: {exc}")
        raise SystemExit(1)
    # Register the self-port only after the bind succeeded: an EADDRINUSE
    # used to leave a phantom port in the self-route set, so a later real
    # upstream on that port was treated as the proxy itself.
    _SELF_PORTS.add(port)
    display_host = "localhost" if host in ("0.0.0.0", "", "127.0.0.1") else host
    print(f"\n⚡ TokenSafe Local AI Proxy running on: http://{display_host}:{port} (bound to {host})")
    print(f"   Dashboard: http://{display_host}:{port}/dashboard")
    print(f"   OpenAI-compatible URL: http://{display_host}:{port}/v1")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nProxy stopped.")
    finally:
        try:
            httpd.server_close()
        except Exception:
            pass

def main():
    raw = sys.argv[1] if len(sys.argv) > 1 else str(DEFAULT_PORT)
    try:
        port = int(raw)
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        print(f"usage: python -m tokensafe.proxy [port] (1-65535), got {raw!r}")
        raise SystemExit(2)
    run_proxy(port)

if __name__ == "__main__":
    main()
