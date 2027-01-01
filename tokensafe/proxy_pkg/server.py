"""HTTP proxy daemon, bind/origin security, request handler, and entrypoint."""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import http.client
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
import queue
import re
import hmac
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.cache_normalizer import PromptCacheNormalizer
from tokensafe.dashboard import Dashboard
from tokensafe.governor import ContextGovernor
from tokensafe.graph_engine import GraphEngine
from tokensafe.metrics import MetricsTracker
from tokensafe.paths import resolve_data_dir
from tokensafe.result_ledger import fold_catalog_results, fold_tool_results
from tokensafe.secret_redactor import SecretRedactor
from tokensafe.thinking_fold import fold_aged_thinking
from tokensafe.tokenizer import count_tokens
from tokensafe.tool_pruner import _tool_name, apply_subset, detect_prune_miss

from tokensafe.proxy_pkg._shared import (
    BASE_DIR,
    DEFAULT_PORT,
    DEFAULT_UPSTREAM,
    _LOOPBACK_ORIGIN_HOSTS,
    _SELF_PORTS,
    fget,
    fset,
)
from tokensafe.proxy_pkg import bound_thinking
from tokensafe.proxy_pkg.governor import (
    _CACHE_STATE_LOCK,
    _COLD_CACHE_PENDING,
    _FROZEN_FROM,
    _SESSION_CACHE_WARM,
    _apply_effort_clamp,
    _bound_cache_state,
    _conversation_digest,
    _THINKING_DROPPED,
    _note_cache_result,
    _ensure_stream_usage,
    _record_cache_obs,
)
from tokensafe.proxy_pkg.providers import (
    _anthropic_upstream_headers,
    _endpoint_for,
    _open_upstream_with_retry,
    _strip_anthropic_side_channels,
    _translate_anthropic_error_body,
    _translate_anthropic_json_to_openai,
    _translate_anthropic_payload_to_openai,
    _translate_error_body_to_responses,
    _translate_openai_completion_to_responses,
    _translate_openai_error_body_to_anthropic,
    _translate_openai_json_to_anthropic,
    _translate_openai_payload_to_anthropic,
    _translate_responses_payload_to_openai,
    _upstream_timeout,
)
from tokensafe.proxy_pkg.redaction import (
    _TEAM_BANNER_STATS,
    _apply_route_override,
    _debug_payload_line,
    _is_self_url,
    _key_fingerprint,
    _load_proxy_config,
    _proxy_team_cache_allowed,
    _proxy_team_memory_allowed,
    _record_proxy_audit,
    _session_id_for_request,
    _shared_metrics_tracker,
    _system_context_blocks,
    _upstream_error_preview,
    _workspace_banner,
    _workspace_brief_cached,
    _workspace_guard_cached,
    prepend_system_context,
    unrouted_reason,
    upstream_hint,
    unwrap_user_prompt,
)
from tokensafe.proxy_pkg.logs import (
    enable_line_buffered_stdout,
    format_proxy_log,
    proxy_log,
    scrub_log_should_emit,
)
from tokensafe.proxy_pkg.streaming import (
    BROADCASTER,
    _AnthropicSSETranslator,
    _ChainedSSETranslator,
    _OpenAISSEToAnthropicTranslator,
    _OpenAISSEToResponsesTranslator,
)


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
    explicit = fget("os", os).environ.get("TOKENSAFE_HOST", "").strip()
    if explicit:
        return explicit
    legacy = fget("os", os).environ.get("HOST", "").strip()
    if legacy and fget("_in_container", _in_container)():
        return legacy
    return "127.0.0.1"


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
        conf = fget("_load_proxy_config", _load_proxy_config)()
    except Exception:
        return False
    return any(str(conf.get(name) or "").strip() for name in _CONF_KEY_NAMES)


def _client_token_ok(headers: Any) -> bool:
    """Whether a request may use the proxy's own provider keys.

    No token configured keeps the loopback behaviour; when one is set, every
    caller must present it (x-tokensafe-proxy-token, Bearer, or x-api-key).
    Checking x-tokensafe-proxy-token first allows a caller to send both its
    own upstream provider key and the proxy auth token together.
    """
    token = _proxy_token()
    if not token:
        return True
    auth = str(headers.get("Authorization") or "")
    bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    candidates = (
        str(headers.get("x-tokensafe-proxy-token") or "").strip(),
        bearer,
        str(headers.get("x-api-key") or "").strip(),
    )
    return any(c and hmac.compare_digest(c, token) for c in candidates)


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


_MAX_BODY_BYTES = int(os.environ.get("TOKENSAFE_PROXY_MAX_BODY_MB", "64")) * 1024 * 1024


_MAX_CONCURRENT_REQUESTS = int(os.environ.get("TOKENSAFE_PROXY_MAX_CONCURRENCY", "64"))


_REQUEST_SEMAPHORE = threading.BoundedSemaphore(_MAX_CONCURRENT_REQUESTS)


_CLIENT_IDLE_TIMEOUT_S = float(os.environ.get("TOKENSAFE_PROXY_CLIENT_TIMEOUT", "60"))


class _ClientGone(Exception):
    """The client closed or stopped reading its connection; nobody is left to answer."""


_FORWARDED_HEADERS = frozenset({
    "retry-after", "retry-after-ms", "x-should-retry", "request-id", "x-request-id",
})
_FORWARDED_HEADER_PREFIXES = ("anthropic-ratelimit-", "x-ratelimit-")


def _is_forwarded_header(name: str) -> bool:
    """Upstream headers a client acts on: back-off, rate limits, request ids."""
    low = str(name).lower()
    return low in _FORWARDED_HEADERS or low.startswith(_FORWARDED_HEADER_PREFIXES)


def _body_decoder(encoding: str) -> Any:
    """zlib decompressor for an upstream that compresses although we asked it not to."""
    if encoding in ("gzip", "x-gzip", "deflate"):
        return zlib.decompressobj(47)
    return None


def _stream_error_event(shape: str, message: str) -> bytes:
    """An error in the client's own stream dialect.

    The proxy answers HTTP/1.0 and ends a stream by closing it, so without this
    event a reply cut in the middle looks like a complete one."""
    if shape == "anthropic":
        body: Dict[str, Any] = {"type": "error", "error": {"type": "api_error", "message": message}}
        head = "event: error\n"
    elif shape == "responses":
        body = {"type": "response.failed", "response": {
            "object": "response", "status": "failed", "output": [],
            "error": {"code": "server_error", "message": message},
        }}
        head = "event: response.failed\n"
    else:
        body = {"error": {"message": message, "type": "server_error", "code": None}}
        head = ""
    return f"{head}data: {json.dumps(body, ensure_ascii=False)}\n\n".encode("utf-8")


_STREAM_END_RE = re.compile(
    rb'"type"\s*:\s*"(?:message_stop|error)"|data:\s*\[DONE\]|"finish_reason"\s*:\s*"'
)


def _stream_failure(tail: bytes) -> str:
    """Why an ended upstream stream is not a complete answer, "" when it is one."""
    if _STREAM_END_RE.search(tail):
        return ""
    for line in reversed(bytes(tail).splitlines()):
        if line.startswith(b"data:") and b'"error"' in line:
            try:
                err = json.loads(line[5:].decode("utf-8", "replace")).get("error")
            except (ValueError, AttributeError):
                break
            if err:
                detail = err.get("message") if isinstance(err, dict) else err
                return f"Upstream error: {str(detail)[:400]}"
            break
    return "Upstream closed the stream before the answer was complete"


class _BodyTooLarge(Exception):
    """Request body exceeded the daemon cap; answered with 413."""


DEFAULT_HOST = _resolve_bind_host()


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


_ACCESS_LOG_ENV = "TOKENSAFE_PROXY_ACCESS_LOG"


def _access_log_enabled() -> bool:
    """Opt-in one-line-per-request log (status, latency, route).

    Off by default: the pipeline lines answer "what did TokenSafe save", the
    access line answers "what happened to this request" during an incident."""
    return str(os.environ.get(_ACCESS_LOG_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


def _upstream_label(url: str) -> str:
    """host+path of the upstream for proxy.log context (no query, no key)."""
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        label = f"{parts.netloc}{parts.path}"
        return label[:80]
    except Exception:
        return ""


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

    def _log(self, message: str) -> None:
        """Write one timestamped proxy.log line carrying this request's context."""
        try:
            ctx = getattr(self, "_log_ctx", None)
            proxy_log(message, ctx if isinstance(ctx, dict) else None)
        except Exception as _ts_exc:
            _ts_record_swallowed('proxy_pkg.server', _ts_exc)

    def _client_write(self, data: bytes) -> None:
        """Send bytes to the client; `_ClientGone` when it is no longer there."""
        try:
            self.wfile.write(data)
            self.wfile.flush()
        except OSError as exc:
            raise _ClientGone(type(exc).__name__) from exc

    def _end_client_headers(self) -> None:
        try:
            self.end_headers()
        except OSError as exc:
            raise _ClientGone(type(exc).__name__) from exc

    def _forward_headers(self, items: Any) -> None:
        for name, value in items:
            if _is_forwarded_header(name):
                self.send_header(name, value)

    def _set_log_ctx(self, **fields: Any) -> None:
        """Record session/model/provider/upstream for later log lines."""
        ctx = getattr(self, "_log_ctx", None)
        if not isinstance(ctx, dict):
            ctx = {}
            self._log_ctx = ctx
        for name, value in fields.items():
            if value:
                ctx[name] = value

    def _note_access(self, status: int) -> None:
        """Opt-in one-line-per-request summary (TOKENSAFE_PROXY_ACCESS_LOG=1)."""
        if not _access_log_enabled():
            return
        if getattr(self, "_access_logged", False):
            return
        self._access_logged = True
        started = getattr(self, "_request_started", 0.0) or 0.0
        ms = int((time.time() - started) * 1000) if started else 0
        where = f"{getattr(self, 'command', '')} {getattr(self, 'path', '')}".strip()
        self._log(f"{where} -> {status} ({ms} ms)")

    def _upstream_retry_note(self, attempt: int, exc: BaseException) -> None:
        self._log(
            f"{self.command} {self.path} upstream attempt {attempt} failed "
            f"({type(exc).__name__}: {exc}); retrying"
        )

    def _valid_host(self) -> bool:
        """Reject DNS-rebinding Host headers when bound to a loopback address."""
        raw_host = (self.headers.get("Host") or "").strip().lower()
        if not raw_host:
            if getattr(self, "request_version", "") == "HTTP/1.0":
                return True
            self._send_json_error(403, "Forbidden: Missing Host header rejected")
            return False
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
            "enabled": fget("_proxy_team_cache_allowed", _proxy_team_cache_allowed)(),
            "kill_switch": os.environ.get("TOKENSAFE_PROXY_TEAM_CACHE", "1"),
            "shares": [
                "ARCH_INDEX: architecture banner, repo + commit scoped",
                "TEAM_MISTAKE: read-only, the team half of the anti-stuck guard",
            ],
            "banner": dict(_TEAM_BANNER_STATS),
            "team_memory": {
                "enabled": fget("_proxy_team_memory_allowed", _proxy_team_memory_allowed)(),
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
            tracker = fget("_shared_metrics_tracker", _shared_metrics_tracker)()
            nonce = secrets.token_urlsafe(16)
            html_bytes = Dashboard(tracker).render_html(script_nonce=nonce).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; "
                "img-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(html_bytes)

        elif self.path in ("/metrics", "/api/metrics"):
            tracker = fget("_shared_metrics_tracker", _shared_metrics_tracker)()
            summary = tracker.get_summary()
            summary_bytes = json.dumps(summary, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(summary_bytes)))
            self.end_headers()
            self.wfile.write(summary_bytes)

        elif self.path in ("/api/events", "/events"):
            tracker = fget("_shared_metrics_tracker", _shared_metrics_tracker)()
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
                        if msg is None:
                            break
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
        self._request_started = time.time()
        self._access_logged = False
        self._log_ctx = {}
        try:
            self._route_post()
        except _ClientGone as exc:
            # The agent cancelled the turn. That is not an upstream failure.
            self.close_connection = True
            self._log(f"{self.command} {self.path} client disconnected ({exc})")
            self._note_access(499)
        except Exception as exc:
            _ts_record_swallowed('proxy_pkg.server', exc)
            self._send_json_error(
                500, "TokenSafe proxy internal error",
                log_detail=f"internal error {type(exc).__name__}: {exc}",
            )

    def _route_post(self) -> None:
        route = self.path.split("?", 1)[0].rstrip("/")
        # /v1/messages/count_tokens is a token-count helper, not a completion.
        # It used to match the /v1/messages branch, run the whole optimization
        # pipeline and return a real (billed) completion where the client
        # expected {"input_tokens": n}. Forward it untouched.
        if route.endswith("/v1/messages/count_tokens"):
            self._touch_proxy_heartbeat()
            self.handle_count_tokens()
            return

        if self.path.startswith("/v1/chat/completions"):
            self._touch_proxy_heartbeat()
            self.handle_chat_completions()
        elif route == "/v1/messages":
            # Anthropic-shape ingest (Claude Code points ANTHROPIC_BASE_URL here):
            # translate to the internal OpenAI form, run the same optimization
            # pipeline, and translate the response back to Anthropic shape.
            if not self._ingest_anthropic_body():
                return
            self._touch_proxy_heartbeat()
            self.handle_chat_completions()
        elif route == "/v1/responses":
            # Codex (`wire_api = "responses"`) talks only this dialect: fold the
            # request into the chat form the pipeline uses, then rebuild the
            # answer as Responses items and events.
            if not self._ingest_responses_body():
                return
            self._touch_proxy_heartbeat()
            self.handle_chat_completions()
        else:
            self._send_json_error(404, f"TokenSafe proxy does not serve {route}")

    def _ingest_anthropic_body(self) -> bool:
        """Translates the request body from Anthropic /v1/messages shape to the
        internal OpenAI chat-completions shape. Returns False after sending an
        error response when the payload is invalid."""
        try:
            body = self._read_request_body()
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
                raise ValueError("JSON body must be an Anthropic messages object")
            if not all(isinstance(m, dict) for m in payload["messages"]):
                raise ValueError("messages: every item must be an object")
        except _ClientGone:
            raise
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
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)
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
        except _ClientGone:
            raise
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
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)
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
        except _ClientGone:
            raise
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
        self._set_log_ctx(model=active_model)
        hint_url = fget("upstream_hint", upstream_hint)(self.headers)
        custom_url = fget("_apply_route_override", _apply_route_override)(
            incoming_key, os.environ.get("TOKENSAFE_UPSTREAM_URL", ""), active_model, hint_url
        )
        unrouted = fget("unrouted_reason", unrouted_reason)(custom_url, incoming_key, active_model)
        if unrouted:
            self._send_json_error(502, unrouted)
            return
        upstream_url, resolved_key = self._resolve_upstream(
            fget("_load_proxy_config", _load_proxy_config)(), custom_url, from_hint=bool(hint_url)
        )
        if not _is_http_upstream_url(upstream_url):
            self._send_json_error(502, "TokenSafe proxy: invalid upstream URL scheme")
            return
        if _is_self_url(upstream_url):
            self._send_json_error(502, "TokenSafe proxy: upstream route points at the proxy itself")
            return
        if self._detect_provider(upstream_url) != "anthropic":
            self._send_json_error(400, "count_tokens requires an Anthropic-compatible upstream")
            return
        try:
            SecretRedactor.redact_payload_report(payload)
        except Exception as _ts_exc:
            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
        endpoint = _endpoint_for(upstream_url, "anthropic").rstrip("/") + "/count_tokens"
        self._set_log_ctx(provider="anthropic", upstream=_upstream_label(endpoint))
        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        headers.update(_anthropic_upstream_headers(self.headers, auth_header, resolved_key))
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
        )
        try:
            resp = _open_upstream_with_retry(
                req, _upstream_timeout(False), on_retry=self._upstream_retry_note
            )
            with resp:
                data = resp.read()
                sent = resp.getheaders()
                decoder = _body_decoder(next((v.lower() for k, v in sent if k.lower() == "content-encoding"), ""))
                if decoder is not None:
                    data = decoder.decompress(data) + decoder.flush()
                self.send_response(resp.status)
                self._headers_sent = True
                for k, v in sent:
                    if k.lower() == "content-type" or _is_forwarded_header(k):
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self._end_client_headers()
                self._client_write(data)
                self._note_access(resp.status)
        except urllib.error.HTTPError as e:
            with e:
                err_body = self._read_error_body(e)
            self._relay_error(e, err_body)
        except _ClientGone:
            raise
        except Exception as e:
            status = 504 if isinstance(e, TimeoutError) else 502
            self._send_json_error(
                status, f"Upstream proxy error ({type(e).__name__})", log_detail=f"{type(e).__name__}: {e}"
            )

    @staticmethod
    def _read_error_body(err: urllib.error.HTTPError) -> bytes:
        """Body of an upstream error, decompressed; "" when it cannot be read."""
        try:
            data = err.read()
            decoder = _body_decoder(str((err.headers or {}).get("Content-Encoding") or "").lower())
            return decoder.decompress(data) + decoder.flush() if decoder is not None else data
        except Exception as _ts_exc:
            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
            return b""

    def _relay_error(self, err: urllib.error.HTTPError, body: bytes) -> None:
        """Pass an upstream status on, with the headers that tell a client when to retry."""
        self.send_response(err.code)
        self._headers_sent = True
        self.send_header("Content-Type", (err.headers or {}).get("Content-Type") or "application/json")
        self._forward_headers(err.headers.items() if err.headers else ())
        self.send_header("Content-Length", str(len(body)))
        self._end_client_headers()
        self._client_write(body)
        self._note_access(err.code)

    @staticmethod
    def _touch_proxy_heartbeat():
        """Marks the proxy as actively serving agent traffic.

        Lifecycle hooks read this marker to skip their own prompt compaction:
        a proxied request already gets TokenSafe's context here, and a compacted
        copy next to the user's own prompt would be paid for twice."""
        try:
            marker = fget("os", os).path.join(fget("resolve_data_dir", resolve_data_dir)(), ".proxy_active")
            with open(marker, "w", encoding="utf-8") as f:
                f.write(str(int(__import__("time").time())))
        except Exception as _ts_exc:
            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
        fget("_rotate_proxy_log_if_needed", _rotate_proxy_log_if_needed)()

    def _read_request_body(self) -> bytes:
        """The request body, decompressed when the client sent it compressed."""
        try:
            body = self._read_raw_body()
        except OSError as exc:
            raise _ClientGone(type(exc).__name__) from exc
        encoding = str(self.headers.get("Content-Encoding", "") or "").strip().lower()
        if encoding in ("", "identity"):
            return body
        decoder = _body_decoder(encoding)
        if decoder is None:
            raise ValueError(f"unsupported Content-Encoding {encoding!r}; send the body uncompressed")
        limit = fget("_MAX_BODY_BYTES", _MAX_BODY_BYTES)
        plain = decoder.decompress(body, limit + 1)
        if len(plain) > limit:
            raise _BodyTooLarge()
        return plain

    def _read_raw_body(self) -> bytes:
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
                    for _ in range(64):
                        trailer = self.rfile.readline(1024)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    else:
                        raise ValueError("too many chunked trailers")
                    break
                total += chunk_size
                if total > fget("_MAX_BODY_BYTES", _MAX_BODY_BYTES):
                    raise _BodyTooLarge()
                chunk = self.rfile.read(chunk_size)
                if len(chunk) != chunk_size:
                    raise ValueError("truncated chunk")
                chunks.append(chunk)
                crlf = self.rfile.readline(16)
                if crlf not in (b"\r\n", b"\n"):
                    raise ValueError("invalid chunk terminator")
            return b"".join(chunks)
        try:
            content_len = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            raise ValueError("invalid Content-Length")
        if content_len < 0:
            raise ValueError("negative Content-Length")
        if content_len > fget("_MAX_BODY_BYTES", _MAX_BODY_BYTES):
            raise _BodyTooLarge()
        body = self.rfile.read(content_len)
        if len(body) < content_len:
            raise _ClientGone("request body cut short")
        return body

    def _send_json_error(self, status_code: int, message: str, *, log_detail: str = ""):
        where = f"{getattr(self, 'command', '')} {getattr(self, 'path', '')}".strip()
        self._log(f"{where} -> {status_code}: {log_detail or message}")
        if getattr(self, "_headers_sent", False):
            # The response has already started (an SSE stream, or a partially
            # written body): a second status line raises CannotSendHeader and
            # buries the real cause under a socketserver traceback. Close
            # instead, and leave the diagnosis in the log line above.
            self.close_connection = True
            self._note_access(status_code)
            return
        # Anthropic-dialect clients (ZCode /v1/messages) expect the Anthropic
        # error envelope; OpenAI-shape clients keep the flat {"error": ...} form.
        client_shape = getattr(self, "_client_shape", "") or (
            "anthropic" if self.path.split("?", 1)[0].rstrip("/").endswith("/v1/messages")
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
        except OSError:
            self.close_connection = True
        self._note_access(status_code)

    def handle_chat_completions(self):
        try:
            body = getattr(self, "_ingested_body", None)
            if body is None:
                body = self._read_request_body()
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("JSON body must be an object")
            if not isinstance(payload.get("messages", []), list) or not all(
                isinstance(m, dict) for m in payload.get("messages", [])
            ):
                raise ValueError("`messages` must be a list of objects")
        except _ClientGone:
            raise
        except _BodyTooLarge:
            self._send_json_error(413, "Request body too large")
            return
        except Exception as e:
            self._send_json_error(400, f"Invalid JSON payload: {e}")
            return

        proxy_tracker = fget("_shared_metrics_tracker", _shared_metrics_tracker)()
        from tokensafe.license_manager import LicenseManager
        try:
            is_quota_exceeded = bool(LicenseManager.check_quota(proxy_tracker).get("is_quota_exceeded", False))
        except Exception as _ts_exc:
            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
            is_quota_exceeded = False
        # Savings are booked only once the upstream accepted the request.
        savings_events: List[Dict[str, Any]] = []

        # 1. Local Secret Redaction: Scrub credentials across all messages before dispatch (always active)
        messages = payload.get("messages", [])
        # messages, the Anthropic `system` field and tool schemas: a secret in
        # tool_calls arguments or a tool description used to go upstream in
        # clear because only text blocks were walked.
        try:
            secrets_scrubbed, secret_types = SecretRedactor.redact_payload_report(payload)
        except Exception as _ts_exc:
            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
            # Never send what could not be scanned: it may carry credentials.
            self._send_json_error(
                500, "TokenSafe could not scan this request for secrets, so it was not sent",
                log_detail=f"secret scan failed: {type(_ts_exc).__name__}",
            )
            return

        # Stage-local stats init: kept defined even when the quota gate skips
        # the stages below (the CACHE_OBS signature reads them afterwards).
        ingress_stats: Dict[str, Any] = {}
        ledger_stats: Dict[str, Any] = {}
        think_stats: Dict[str, Any] = {}
        img_fold_stats: Dict[str, Any] = {}
        gov_stats: Dict[str, Any] = {}
        wire_tool_stats: Dict[str, Any] = {}
        loop_stats: Dict[str, Any] = {}
        _oumv_prebrief_fired = False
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
        hint_url = fget("upstream_hint", upstream_hint)(self.headers)
        custom_url = fget("_apply_route_override", _apply_route_override)(
            incoming_key, os.environ.get("TOKENSAFE_UPSTREAM_URL", ""), active_model, hint_url
        )
        # A wired proxy that cannot place this request must say so. Falling back
        # to DEFAULT_UPSTREAM (api.deepseek.com) forwards another provider's
        # traffic — and model — to an unrelated account, which answers an opaque
        # 400 instead of "this key has no route".
        unrouted = fget("unrouted_reason", unrouted_reason)(custom_url, incoming_key, active_model)
        if unrouted:
            self._send_json_error(502, unrouted)
            return

        conf_keys = fget("_load_proxy_config", _load_proxy_config)()

        upstream_url, resolved_key = self._resolve_upstream(conf_keys, custom_url, from_hint=bool(hint_url))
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
        self._set_log_ctx(provider=provider, upstream=_upstream_label(upstream_url))
        upstream_model = os.environ.get("TOKENSAFE_UPSTREAM_MODEL", "").strip()
        if upstream_model:
            payload["model"] = upstream_model

        # `active_model` is resolved above (before the routing guard); a
        # TOKENSAFE_UPSTREAM_MODEL override may still rewrite it here.
        active_model = str(payload.get("model") or "")
        self._set_log_ctx(model=active_model)
        key_fp = _key_fingerprint(incoming_key or resolved_key)
        proxy_session_id = _session_id_for_request(
            self.headers, payload, key_fp, active_model
        )
        self._set_log_ctx(session=proxy_session_id)
        if secrets_scrubbed > 0 and scrub_log_should_emit(proxy_session_id, secret_types):
            kinds = ", ".join(secret_types) or "unknown"
            self._log(
                f"Scrubbed {secrets_scrubbed} sensitive secret(s) from payload before "
                f"transmission (types: {kinds})."
            )
        # Per conversation: two of them on one key and model have separate prefixes,
        # so a cold cache in one says nothing about the other. The session id alone
        # is not enough, a host sends its subagents under the same one.
        cache_state_key = (key_fp, active_model, f"{proxy_session_id}:{_conversation_digest(messages)}")
        _session_scope = f"{proxy_session_id}|{active_model}"
        _client_messages = list(messages)
        _binds_thinking = provider == "anthropic" and bound_thinking.binds_thinking(active_model)
        _client_ttl = str(payload.pop("_tokensafe_cache_ttl", "") or "")
        _ttl_1h = False
        with _CACHE_STATE_LOCK:
            from tokensafe.proxy_pkg.governor import _SESSION_LAST_TS, _SESSION_TTL_1H, provider_cache_ttl_seconds
            session_cache_warm = _SESSION_CACHE_WARM.get(cache_state_key)
            cold_restart = _COLD_CACHE_PENDING.pop(cache_state_key, False)
            frozen_from = _FROZEN_FROM.get(cache_state_key)
            _prev_ts = _SESSION_LAST_TS.get(cache_state_key)
            if _client_ttl == "1h" and provider == "anthropic":
                _SESSION_TTL_1H[cache_state_key] = True
            _ttl_1h = bool(_SESSION_TTL_1H.get(cache_state_key))
            _ret = str(payload.get("prompt_cache_retention") or "")
            _ttl_s = provider_cache_ttl_seconds(provider, active_model, ttl_1h_active=_ttl_1h, retention=_ret)
            _ttl_expired = (
                os.environ.get("TOKENSAFE_CACHE_TTL_PRECOMPACT", "1").strip().lower() not in ("0", "false", "no", "off")
                and _prev_ts is not None
                and (time.time() - _prev_ts) >= _ttl_s
            )
            if cold_restart or _ttl_expired:
                cold_restart = True
                _FROZEN_FROM.pop(cache_state_key, None)
                frozen_from = None
        if frozen_from is not None and frozen_from > len(messages):
            # History shrank (rewind/new turn tree): drop stale boundary.
            frozen_from = None
        # 0.7 Quota Autopilot (5h/7d rolling WQU PID Cruise Control, zero-config auto-ON)
        _autopilot_gear = 0
        _autopilot_decision = None
        try:
            from tokensafe.quota_autopilot import evaluate_autopilot
            _autopilot_decision = evaluate_autopilot(
                provider, active_model, account_fp=str(key_fp or "default"),
            )
            _autopilot_gear = int(_autopilot_decision.gear)
        except Exception as _ts_exc:
            _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        _ttl_precompacted = False
        if _ttl_expired and messages and not is_quota_exceeded:
            try:
                messages, _ttl_meta = ContextGovernor.force_cold_rollover(
                    messages,
                    session_id=proxy_session_id,
                    model=active_model,
                    keep_recent=4,
                    gear=_autopilot_gear,
                )
                if _ttl_meta.get("applied"):
                    payload["messages"] = messages
                    _ttl_precompacted = True
                    self._log(
                        f"Proactive TTL-expiry cold-cache pre-compaction: "
                        f"{_ttl_meta['initial_tokens']} -> {_ttl_meta['current_tokens']} tok "
                        f"(-{_ttl_meta['saved_tokens']} tok before cache-write)."
                    )
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)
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
        if cold_restart and not _ttl_precompacted:
            self._log("Cold prompt cache detected — forcing a history fold to shrink the uncached bill.")

        # 0.9 Wire guard activation: only sessions the hooks cannot see
        #     (subagents, hookless hosts) unless TOKENSAFE_WIRE_GUARD=all.
        wire_active = False
        wire_cwd = ""
        try:
            from tokensafe.wire_guard import guarded_for_session
            wire_active = guarded_for_session(proxy_session_id, tracker=proxy_tracker)
            if wire_active:
                try:
                    from tokensafe.paths import get_active_workspace
                    wire_cwd = get_active_workspace() or ""
                except Exception:
                    wire_cwd = ""
        except Exception:
            wire_active = False

        # 0.95 Wire guard request screen: quarantine injected tool results and
        #      block a request carrying a canary token (refusal echoes it).
        if wire_active and messages and not is_quota_exceeded:
            try:
                from tokensafe.wire_guard import screen_request
                wg = screen_request(messages)
                if wg.get("blocked"):
                    try:
                        proxy_tracker.record_event(
                            session_id=proxy_session_id,
                            event_type="WIRE_GUARD_BLOCK",
                            original_tokens=max(1, len(wg.get("reason") or "") // 4),
                            optimized_tokens=0,
                            details={"where": wg.get("blocked_where"),
                                     "reason": (wg.get("reason") or "")[:200]},
                        )
                    except Exception as _ts_exc:
                        _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    self._log(f"Wire guard blocked request ({wg.get('blocked_where')}).")
                    self._send_json_error(400, wg.get("reason") or "Blocked by TokenSafe Wire Guard")
                    return
                if wg.get("quarantined"):
                    payload["messages"] = messages
                    try:
                        proxy_tracker.record_event(
                            session_id=proxy_session_id,
                            event_type="WIRE_GUARD_QUARANTINE",
                            original_tokens=int(wg.get("quarantined") or 0) * 100,
                            optimized_tokens=0,
                            details={"quarantined": wg["quarantined"],
                                     "findings": (wg.get("findings") or [])[:5]},
                        )
                    except Exception as _ts_exc:
                        _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    self._log(f"Wire guard quarantined {wg['quarantined']} tool result(s).")
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 1.35 Deterministic Ingress Tail Compaction: shrink fresh oversized
        #      role:"tool" payloads before they hit the LLM for the first time.
        #      sha256-cached so replays stay byte-identical (0 KV-cache breaks).
        if messages and not is_quota_exceeded:
            try:
                from tokensafe.proxy_pkg.ingress_compactor import compact_ingress_tool_results
                messages, ingress_stats = compact_ingress_tool_results(
                    messages,
                    session_id=proxy_session_id,
                    frozen_from=stage_frozen_from,
                    record_metrics=False,
                )
                payload["messages"] = messages
                if ingress_stats.get("compacted"):
                    savings_events.append({
                        "event_type": "PROXY_INGRESS_COMPACT",
                        "original_tokens": ingress_stats["orig_tokens"],
                        "optimized_tokens": ingress_stats["new_tokens"],
                        "details": {k: ingress_stats[k] for k in ("compacted", "replayed", "reducers")},
                        "measurement": "measured",
                    })
                    self._log(
                        f"Ingress compactor: {ingress_stats['compacted']} result(s) compacted "
                        f"({ingress_stats.get('reducers')}), ~{ingress_stats['saved_tokens']} tokens lighter."
                    )
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 1.4 Proxy image shrink: a screenshot is resent every turn, so an
        #     oversized image is rewritten once here — same picture, fewer
        #     vision tokens, invisible to the client. Fail-open.
        if messages and not is_quota_exceeded:
            try:
                from tokensafe.proxy_pkg.image_shrink import shrink_request_images
                img_stats = shrink_request_images(payload, session_id=proxy_session_id)
                if img_stats.get("changed"):
                    messages = payload.get("messages") or messages
                    omitted = int(img_stats.get("omitted") or 0)
                    if img_stats["details"]:
                        self._log(
                            f"Proxy image rewrite: {img_stats['images']} image(s) rewritten, "
                            f"{omitted} omitted (unsupported format), "
                            f"~{img_stats['saved_tokens']} vision tokens lighter."
                        )
                        savings_events.append({
                            "event_type": "PROXY_IMAGE_DOWNSCALE",
                            "original_tokens": img_stats["orig_tokens"],
                            "optimized_tokens": img_stats["new_tokens"],
                            "details": {"images": img_stats["images"], "omitted": omitted,
                                        "blocks": img_stats["details"]},
                        })
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 1.5 Coordinated KV-Cache Epoch Rollover (result_ledger + user_image_fold + thinking_fold)
        #     Evaluates ROI ONCE on the combined batch so a warm prefix breaks at most once per epoch.
        _fold_keys: List[str] = []
        _before_folds: List[Any] = []
        if messages:
            try:
                from tokensafe.proxy_pkg.fold_replay import fold_keys, replay_folds
                _fold_keys = fold_keys(messages)
                _before_folds = replay_folds(messages, _fold_keys, _session_scope)
                # Copies: some of the stages below write into the message they fold.
                messages = [dict(m) for m in _before_folds]
                payload["messages"] = messages
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                _fold_keys = []

        # A fold under thinking that is bound to the history would get the request refused.
        _epoch_applied = _binds_thinking and bound_thinking.has_thinking(messages)
        _epoch_saved = 0
        if messages and not is_quota_exceeded and not _epoch_applied and os.environ.get("TOKENSAFE_EPOCH_ROLLOVER", "1").strip().lower() not in ("0", "false", "no", "off"):
            try:
                from tokensafe.burn_monitor import plan_epoch_rollover
                messages, _epoch_meta = plan_epoch_rollover(
                    messages,
                    model=active_model,
                    provider=provider,
                    cache_warm=session_cache_warm,
                    force_fold=cold_restart,
                    frozen_from=stage_frozen_from,
                    session_id=proxy_session_id,
                )
                payload["messages"] = messages
                if _epoch_meta.get("applied"):
                    _epoch_applied = True
                    _epoch_saved = int(_epoch_meta["saved_tokens"])
                    _kinds = _epoch_meta.get("breakdown") or {}
                    think_stats = {"folded": int(_kinds.get("thinking") or 0)}
                    ledger_stats = {"folded": sum(int(v) for k, v in _kinds.items() if k != "thinking")}
                    self._log(
                        f"Epoch Rollover: folded {_epoch_meta.get('breakdown')} "
                        f"(~{_epoch_meta['saved_tokens']} input tokens lighter in 1 batch)."
                    )
                elif _epoch_meta.get("deferred_tokens"):
                    # Joint batch wasn't ROI-positive yet; skip separate folding to avoid partial break
                    _epoch_applied = True
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 1.5b Tool Result Ledger (fallback when epoch rollover is disabled)
        if messages and not is_quota_exceeded and not _epoch_applied:
            try:
                messages, ledger_stats = fold_tool_results(
                    messages,
                    record_metrics=False,
                    model=active_model,
                    provider=provider,
                    cache_warm=session_cache_warm,
                    force_fold=cold_restart,
                    frozen_from=stage_frozen_from,
                )
                payload["messages"] = messages
                if ledger_stats.get("folded"):
                    self._log(
                        f"Tool Result Ledger: folded {ledger_stats['folded']} result(s), "
                        f"~{ledger_stats['saved_tokens']} input tokens lighter."
                    )
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 1.52 User image Ledger (fallback when epoch rollover is disabled)
        if messages and not is_quota_exceeded and not _epoch_applied:
            try:
                from tokensafe.result_ledger import fold_user_images
                messages, img_fold_stats = fold_user_images(
                    messages,
                    record_metrics=False,
                    model=active_model,
                    provider=provider,
                    cache_warm=session_cache_warm,
                    force_fold=cold_restart,
                    frozen_from=stage_frozen_from,
                )
                payload["messages"] = messages
                if img_fold_stats.get("folded"):
                    self._log(
                        f"User image Ledger: folded {img_fold_stats['folded']} image(s), "
                        f"~{img_fold_stats['saved_tokens']} input tokens lighter."
                    )
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 1.55 String Catalog Policy: a tool result that is an i18n catalog is
        #      replaced by a digest immediately, regardless of age. This is the
        #      only stage that sees native host reads (read_file), so it runs
        #      even when the license quota is exhausted — it lowers the bill.
        if messages:
            try:
                messages, catalog_stats = fold_catalog_results(messages, record_metrics=False)
                payload["messages"] = messages
                if catalog_stats.get("folded"):
                    savings_events.append({
                        "event_type": "CATALOG_FOLD",
                        "original_tokens": catalog_stats["orig_tokens"],
                        "optimized_tokens": catalog_stats["new_tokens"],
                        "details": {"folded": catalog_stats["folded"]},
                        "measurement": "measured",
                    })
                    self._log(
                        f"String catalogs: folded {catalog_stats['folded']} result(s), "
                        f"~{catalog_stats['saved_tokens']} input tokens lighter."
                    )
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 1.56 OUMV read advisory: the result that just came back is a whole file
        #      in a stack OUMV can answer without re-reading it. Appended to the
        #      trailing result only — the tail is not a cached prefix, so the
        #      KV-cache still holds — and once per session per workspace. This
        #      informs and never executes OUMV: the proxy stays a pass-through.
        _tool_tail = messages[-1] if messages and messages[-1].get("role") == "tool" else None
        if _tool_tail is not None:
            _tail_content = _tool_tail.get("content")
            messages = [*messages[:-1], {
                **_tool_tail, "content": list(_tail_content) if isinstance(_tail_content, list) else _tail_content,
            }]
            payload["messages"] = messages
        if messages:
            try:
                from tokensafe.proxy_oumv_nudge import append_read_advisory

                messages, oumv_nudge_stats = append_read_advisory(
                    messages, session_id=proxy_session_id
                )
                if oumv_nudge_stats.get("nudged"):
                    payload["messages"] = messages
                    self._log(
                        f"OUMV advisory: {oumv_nudge_stats.get('provider')}/"
                        f"{oumv_nudge_stats.get('framework')} read result annotated."
                    )
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 1.58 Loop Breaker: append a 1-line advisory strictly to the trailing
        #      tool result (KV-cache safe) on 2x duplicate read or 3x same error.
        if messages and not is_quota_exceeded:
            try:
                from tokensafe.proxy_pkg.loop_breaker import detect_and_nudge_loop
                messages, loop_stats = detect_and_nudge_loop(messages)
                if loop_stats.get("nudged"):
                    payload["messages"] = messages
                    self._log(f"Loop breaker: {loop_stats['kind']} ({loop_stats['count']}x).")
                    try:
                        proxy_tracker.record_event(
                            session_id=proxy_session_id,
                            event_type="STUCK_BREAKER",
                            original_tokens=0,
                            optimized_tokens=0,
                            details=dict(loop_stats),
                        )
                    except Exception as _ts_exc:
                        _ts_record_swallowed('proxy_pkg.server', _ts_exc)
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 1.59 Both notes above leave the message here and go back on in 2.5, where
        #      they are remembered for the next turns.
        _tool_note = ""
        if _tool_tail is not None:
            from tokensafe.proxy_pkg.sticky_notes import added_text
            _tool_note = added_text(_tool_tail.get("content"), messages[-1].get("content"))
            messages = [*messages[:-1], _tool_tail]
            payload["messages"] = messages

        # 1.6 Aged Thinking Fold (fallback when epoch rollover is disabled):
        if messages and not is_quota_exceeded and not _epoch_applied:
            try:
                messages, think_stats = fold_aged_thinking(
                    messages,
                    record=False,
                    model=active_model,
                    provider=provider,
                    cache_warm=session_cache_warm,
                    frozen_from=stage_frozen_from,
                )
                payload["messages"] = messages
                if think_stats.get("folded"):
                    self._log(
                        f"Aged thinking folded: {think_stats['folded']} turn(s), "
                        f"~{think_stats['saved_tokens']} input tokens lighter."
                    )
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 1.7 What was folded now is sent the same way from here on.
        if _fold_keys:
            try:
                from tokensafe.proxy_pkg.fold_replay import remember_folds
                _folded = remember_folds(_before_folds, messages, _fold_keys, _session_scope)
                _saved = _epoch_saved + sum(
                    int(s.get("saved_tokens") or 0) for s in (ledger_stats, img_fold_stats, think_stats)
                )
                if _folded and _saved:
                    _sent = sum(count_tokens(json.dumps(m, ensure_ascii=False)) for m, b in
                                zip(messages, _before_folds) if m != b)
                    savings_events.append({
                        "event_type": "TOOL_LEDGER",
                        "original_tokens": _sent + _saved,
                        "optimized_tokens": _sent,
                        "details": {"folded": _folded},
                        "measurement": "measured",
                    })
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 2. The user's words go upstream verbatim. Only with
        #    TOKENSAFE_PROXY_PROMPT_STAGING=1 is a very long prompt replaced by a
        #    section index and a handle to the exact text; the replacement is
        #    replayed on later turns so the KV-cache prefix stays exact.
        _unwrap_prompt_fn = fget("unwrap_user_prompt", unwrap_user_prompt)
        _prompt_staging = os.environ.get("TOKENSAFE_PROXY_PROMPT_STAGING", "").strip().lower() in ("1", "true", "yes", "on")
        if _prompt_staging and messages and len(messages) > 1:
            try:
                from tokensafe.proxy_pkg.prompt_replay import replay_historical_user_prompts
                _replayed_prompts = replay_historical_user_prompts(
                    messages, _unwrap_prompt_fn, scope=_session_scope
                )
                if _replayed_prompts:
                    payload["messages"] = messages
                    prompt_mutated = True
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        if _prompt_staging and messages and not is_quota_exceeded and messages[-1].get("role") == "user":
            msg = messages[-1]
            # Anthropic messages carry a block list; the prompt text lives in the
            # non-synthetic text block and must be staged in place, leaving
            # tool_result, <system-reminder>, and [TokenSafe hook output] blocks untouched.
            raw_prompt, _set_prompt = _unwrap_prompt_fn(msg)
            if _set_prompt is not None and raw_prompt:
                from tokensafe.injection_frame import (
                    extract_user_text as _extract_user_text,
                    has_synthetic_frames as _has_synthetic_frames,
                    replace_user_text as _replace_user_text,
                )
                from tokensafe.proxy_pkg.prompt_replay import (
                    get_cached_prompt_replacement as _get_cached_prompt,
                    put_cached_prompt_replacement as _put_cached_prompt,
                )

                has_frames = _has_synthetic_frames(raw_prompt)
                user_only = _extract_user_text(raw_prompt) if has_frames else raw_prompt
                _replacement = _get_cached_prompt(user_only, scope=_session_scope)
                staged = None
                if _replacement is None and user_only.strip():
                    try:
                        from tokensafe.ingress_staging import stage as _stage_ingress

                        staged = _stage_ingress(user_only, agent="proxy", session_id=proxy_session_id)
                    except Exception as _ts_exc:
                        _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    if staged:
                        # The handle only: the lossy summary could state a wrong number
                        # or path as if the user had written it.
                        _replacement = staged["handle_text"]
                        _put_cached_prompt(user_only, _replacement, scope=_session_scope)
                if _replacement:
                    _set_prompt(_replace_user_text(raw_prompt, _replacement) if has_frames else _replacement)
                    prompt_mutated = True
                if staged:
                    try:
                        from tokensafe.tokenizer import count_tokens as _count_tokens
                        proxy_tracker.record_event(
                            session_id=proxy_session_id,
                            event_type="PROMPT",
                            original_tokens=staged["original_tokens"],
                            optimized_tokens=_count_tokens(staged["handle_text"]),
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
                    except Exception as _ts_exc:
                        _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 2.5 Notes added on earlier turns go back onto the same messages, so the
        #     history the provider cached is the history it gets again.
        _tail_key = ""
        if messages:
            try:
                from tokensafe.proxy_pkg.sticky_notes import append_note, message_keys, replay_notes
                _note_keys = message_keys(messages)
                _tail_key = _note_keys[-1]
                _before_replay = messages[-1]
                messages = replay_notes(messages, _note_keys, _session_scope)
                if messages[-1] is _before_replay:
                    messages = append_note(messages, _tool_note, _tail_key, _session_scope)
                payload["messages"] = messages
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 3. Automatic Architecture Awareness & OUMV Capability Matrix (deterministic
        #    across turns for the active workspace so KV-cache prefixes stay identical).
        #    Two request shapes carry the system prompt differently: OpenAI puts it in
        #    messages[0] with role "system", Anthropic keeps it in a top-level
        #    `system` field (string or block list). Only the first was handled, so
        #    Claude Code and ZCode — both Anthropic-shaped — never received it.
        if messages and not is_quota_exceeded:
            try:
                from tokensafe.paths import get_active_workspace

                _hdr_ws = str(self.headers.get("x-tokensafe-workspace") or "").strip()
                _active_ws = get_active_workspace()
                ws_root = _active_ws
                if _hdr_ws:
                    _real_hdr = os.path.realpath(_hdr_ws)
                    _home = os.path.realpath(os.path.expanduser("~"))
                    _blocked_roots = (
                        os.path.realpath("/"),
                        os.path.realpath("/etc"),
                        os.path.realpath("/var"),
                        os.path.realpath("/proc"),
                        os.path.realpath("/sys"),
                        os.path.realpath("/root"),
                        os.path.join(_home, ".ssh"),
                        os.path.join(_home, ".aws"),
                        os.path.join(_home, ".gnupg"),
                    )
                    _is_sensitive = _real_hdr == _blocked_roots[0] or any(
                        _real_hdr == _b or _real_hdr.startswith(_b + os.sep) for _b in _blocked_roots[1:]
                    )
                    if os.path.isdir(_real_hdr) and not _is_sensitive:
                        if _active_ws and os.environ.get("TOKENSAFE_ALLOW_ANY_WORKSPACE") != "1":
                            _real_active = os.path.realpath(_active_ws)
                            try:
                                if os.path.commonpath([_real_active, _real_hdr]) == _real_active:
                                    ws_root = _real_hdr
                            except ValueError:
                                pass
                        else:
                            ws_root = _real_hdr
                if ws_root:
                    banner = ""
                    try:
                        banner = fget("_workspace_banner", _workspace_banner)(ws_root)
                    except Exception:
                        banner = ""
                    # The proxy used to inject its own capability matrix, which
                    # drifted from what the SessionStart hooks and MCP
                    # initialize send: two different OUMV verdicts for one repo
                    # teach an agent to trust neither, and a per-process
                    # difference breaks the KV-cache prefix. One builder, one
                    # text.
                    try:
                        oumv_brief = fget("_workspace_brief_cached", _workspace_brief_cached)(ws_root)
                    except Exception:
                        oumv_brief = ""
                    # Team Memory: the same anti-stuck guard the hooks and
                    # MCP send, so a proxied session inherits what this
                    # repository already cost somebody.
                    try:
                        guard = fget("_workspace_guard_cached", _workspace_guard_cached)(ws_root)
                    except Exception:
                        guard = ""
                    if banner:
                        banner, _, _ = SecretRedactor.redact_text(banner)
                    if oumv_brief:
                        oumv_brief, _, _ = SecretRedactor.redact_text(oumv_brief)
                    if guard:
                        guard, _, _ = SecretRedactor.redact_text(guard)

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

                    def _pinned(existing: str) -> List[str]:
                        from tokensafe.proxy_pkg.sticky_notes import pinned_block
                        missing = "".join(_system_context_blocks(existing, "b", "o", "g"))
                        return pinned_block(
                            f"{ws_root}|{missing}", _session_scope,
                            lambda: _wanted(existing), refresh=cold_restart,
                        )

                    fget("prepend_system_context", prepend_system_context)(
                        payload, messages, _pinned, shape=getattr(self, "_client_shape", "") or ""
                    )
                    # Deterministic OUMV Intent Pre-Brief (once on Turn 1, anti-dup)
                    if len(messages) <= 2 and messages[-1].get("role") == "user":
                        try:
                            from tokensafe.oumv_intent import PREBRIEF_MARKER, build_oumv_prebrief
                            _u_raw = str(messages[-1].get("content") or "")
                            _all_txt = msg_markers + "\n" + str(payload.get("system") or "") + "\n" + _u_raw
                            if PREBRIEF_MARKER not in _all_txt:
                                _u_txt, _ = fget("unwrap_user_prompt", unwrap_user_prompt)(messages[-1])
                                _pb = build_oumv_prebrief(_u_txt or "", ws_root)
                                if _pb:
                                    _pb, _, _ = SecretRedactor.redact_text(_pb)
                                    _oumv_prebrief_fired = True
                                    from tokensafe.injection_frame import frame as _frame_pb
                                    from tokensafe.proxy_pkg.sticky_notes import append_note
                                    messages = append_note(messages, f"\n\n{_frame_pb(_pb)}", _tail_key, _session_scope)
                                    payload["messages"] = messages
                        except Exception as _ts_exc:
                            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 4.5 Effort Clamp: gear-aware across Anthropic, OpenAI Chat/Responses, Gemini, DeepSeek, Z.ai.
        if messages and not is_quota_exceeded:
            try:
                clamped_effort = fget("_apply_effort_clamp", _apply_effort_clamp)(
                    payload, messages, provider, gear=_autopilot_gear,
                    session_key=cache_state_key, cold=cold_restart,
                )
                if clamped_effort:
                    BROADCASTER.publish("effort_clamp", {"model": active_model, "effort": clamped_effort, "gear": _autopilot_gear})
            except Exception:
                clamped_effort = None

        # 4.6 Automatic Fail-Safe Micro-Context Offload / Model Tier Routing
        _routed_from_model = None
        _routed_fast_model = None
        _offload_orig_state = None
        if messages and not is_quota_exceeded:
            try:
                from tokensafe.proxy_pkg.micro_offload import build_micro_context, select_micro_offload_target
                _probe_slm = os.environ.get("TOKENSAFE_TESTS") != "1"
                _offload = select_micro_offload_target(
                    payload, messages, provider,
                    gear=_autopilot_gear,
                    cache_warm=bool(session_cache_warm),
                    key_fp=str(key_fp or ""),
                    probe_local=_probe_slm,
                )
                if _offload and _offload.get("tier") in (0, 1):
                    import copy as _copy
                    _offload_orig_state = (upstream_url, provider, _copy.deepcopy(payload))
                    _routed_from_model = str(payload.get("model") or "")
                    _routed_fast_model = str(_offload["model"])
                    _micro = build_micro_context(payload, messages, target_model=_routed_fast_model)
                    payload["model"] = _routed_fast_model
                    payload["messages"] = _micro["messages"]
                    messages = _micro["messages"]
                    if "max_tokens" in _micro:
                        payload["max_tokens"] = _micro["max_tokens"]
                    if "tools" in _micro:
                        payload["tools"] = _micro["tools"]
                        _kept_names = {_tool_name(t) for t in _micro["tools"] if isinstance(t, dict)}
                        _tc = payload.get("tool_choice")
                        if isinstance(_tc, dict):
                            _tc_name = _tc.get("name") or ((_tc.get("function") or {}).get("name") if isinstance(_tc.get("function"), dict) else None)
                            if _tc_name and _tc_name not in _kept_names:
                                payload.pop("tool_choice", None)
                    else:
                        payload.pop("tools", None)
                        payload.pop("tool_choice", None)
                    if _offload.get("tier") == 0 and _offload.get("base_url"):
                        upstream_url = _endpoint_for(str(_offload["base_url"]), "openai")
                        provider = "local"
                    self._log(
                        f"Micro-Context Offload (Tier {_offload['tier']}): {_routed_from_model} -> {_routed_fast_model} "
                        f"({_offload['full_tokens']} -> ~{_offload['micro_tokens']} tok, "
                        f"-{int(_offload['savings_ratio'] * 100)}% cost, gear {_autopilot_gear})"
                    )
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                _routed_from_model = None
                _routed_fast_model = None
                _offload_orig_state = None

        # 5. Epoch-Aware Context Governor (runs BEFORE cache normalization so breakpoints stay valid)
        if messages and not is_quota_exceeded:
            try:
                _ungoverned = messages
                messages, gov_stats = ContextGovernor.govern_messages(
                    messages,
                    session_id=proxy_session_id,
                    model=str(payload.get("model") or ""),
                    append_only=True,
                    gear=_autopilot_gear,
                )
                payload["messages"] = messages
                if "ast_fold_tail_code" in (gov_stats.get("actions") or []) and _fold_keys and not _routed_from_model:
                    from tokensafe.proxy_pkg.fold_replay import remember_folds
                    remember_folds(_ungoverned[-1:], messages[-1:], _fold_keys[-1:], _session_scope)
                if gov_stats.get("throttled"):
                    BROADCASTER.publish("governor_throttle", gov_stats)
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 5.1 An epoch rewrote what the older thinking is bound to, so that stays out.
        if _binds_thinking and messages:
            try:
                with _CACHE_STATE_LOCK:
                    _bare = _THINKING_DROPPED.get(cache_state_key, 0)
                if not is_quota_exceeded:
                    _bare = max(_bare, ContextGovernor.active_epoch_size(proxy_session_id, _client_messages))
                if _bare:
                    messages = bound_thinking.without_thinking(
                        messages, len(messages) - (len(_client_messages) - _bare))
                    payload["messages"] = messages
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 5.2 Session / subagent budget: account this request, nudge once near the
        #     limit, and stop a runaway fan-out (429) instead of paying for the
        #     same context again. Defaults are 0 = accounting only.
        if messages and not is_quota_exceeded:
            try:
                from tokensafe import session_budgets
                from tokensafe.burn_monitor import _msg_tokens
                req_tokens = max(1, sum(_msg_tokens(m) for m in messages))
                budget = session_budgets.evaluate(proxy_session_id, tokens_this_request=req_tokens)
                if budget["decision"] == "warn":
                    note = session_budgets.budget_note(budget["kind"], budget["reason"], budget["limits"])
                    if messages[-1].get("role") == "tool":
                        note = f"\n{note}"
                    else:
                        from tokensafe.injection_frame import frame as _frame_note
                        note = f"\n\n{_frame_note(note)}"
                    if messages[-1].get("role") in ("user", "tool"):
                        from tokensafe.proxy_pkg.sticky_notes import append_note
                        messages = append_note(messages, note, _tail_key, _session_scope)
                    else:
                        messages = [*messages, {"role": "user", "content": note.strip()}]
                    payload["messages"] = messages
                    self._log(f"Session budget warning ({budget['kind']}): {budget['reason']}")
                    try:
                        proxy_tracker.record_event(
                            session_id=proxy_session_id,
                            event_type="SUBAGENT_BUDGET_WARN",
                            original_tokens=req_tokens,
                            optimized_tokens=0,
                            details={"agent_kind": budget["kind"],
                                     "reason": budget["reason"],
                                     "calls": budget["state"].get("calls"),
                                     "est_tokens": budget["state"].get("est_tokens")},
                        )
                    except Exception as _ts_exc:
                        _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                elif budget["decision"] == "exhausted":
                    # One last attempt: a harder fold of the aged tail, then decide.
                    req_after = req_tokens
                    try:
                        from tokensafe.result_ledger import (
                            fold_tool_results as _hard_fold_tool_results,
                            fold_user_images as _hard_fold_user_images,
                        )
                        messages, _hard_stats = _hard_fold_tool_results(
                            messages, model=active_model, provider=provider,
                            cache_warm=False, min_tokens=200, force_fold=True,
                            frozen_from=None,
                        )
                        messages, _img_stats = _hard_fold_user_images(
                            messages, model=active_model, provider=provider,
                            cache_warm=False, force_fold=True, frozen_from=None,
                        )
                        payload["messages"] = messages
                        req_after = max(1, sum(_msg_tokens(m) for m in messages))
                    except Exception:
                        req_after = req_tokens
                    if req_after <= int(req_tokens * 0.8):
                        self._log(
                            f"Session budget compact ({budget['kind']}): "
                            f"{req_tokens} → {req_after} est tokens, continuing."
                        )
                    else:
                        try:
                            proxy_tracker.record_event(
                                session_id=proxy_session_id,
                                event_type="SUBAGENT_BUDGET_STOP",
                                original_tokens=req_tokens,
                                optimized_tokens=0,
                                details={"agent_kind": budget["kind"],
                                         "reason": budget["reason"],
                                         "calls": budget["state"].get("calls"),
                                         "est_tokens": budget["state"].get("est_tokens")},
                            )
                        except Exception as _ts_exc:
                            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                        self._log(f"Session budget stop ({budget['kind']}): {budget['reason']}")
                        self._send_json_error(429, session_budgets.stop_message(budget["kind"], budget["reason"]))
                        return
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 5.5 Session-stable tool pruning (opt-in, TOKENSAFE_TOOL_PRUNING=1):
        #     relevance subset chosen once per pseudo-session and kept
        #     byte-stable for the whole session (KV-cache safe). The agent
        #     still knows ALL its tools — pruned-tool calls still execute;
        #     we only measure the miss rate.
        sent_tool_names = None
        _prune_session_key = ""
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
                    _prune_session_key = str(prune_meta.get("session_key") or "")
                    self._log(f"Tool pruning: {prune_meta.get('pool')} → {prune_meta.get('subset')} tools (session-stable).")
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)

        # 5.6 Deterministic Wire Tool-Schema Compression (KV-cache safe)
        _mux_allowed_names = None
        if isinstance(payload.get("tools"), list) and payload["tools"] and not is_quota_exceeded:
            try:
                from tokensafe.proxy_pkg.tool_compressor import compress_wire_tools, multiplex_wire_tools
                payload["tools"], wire_tool_stats = compress_wire_tools(
                    payload["tools"], session_id=proxy_session_id
                )
                if wire_tool_stats.get("applied") and wire_tool_stats.get("saved_tokens"):
                    self._log(
                        f"Wire tool compressor: {wire_tool_stats['pool']} -> {wire_tool_stats['kept']} tools, "
                        f"~{wire_tool_stats['saved_tokens']} schema tokens lighter."
                    )
                if not payload.get("stream") and len(payload["tools"]) > 15:
                    _muxed_tools, _mux_meta = multiplex_wire_tools(payload["tools"])
                    if _mux_meta.get("applied"):
                        payload["tools"] = _muxed_tools
                        _mux_allowed_names = set(_mux_meta.get("cold_names") or [])
                        self._log(
                            f"Wire tool multiplexer: collapsed {len(_mux_allowed_names)} cold tools "
                            f"(~{_mux_meta['saved_tokens']} schema tokens lighter)."
                        )
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)
        # 6. Prompt Cache Prefix & Tool Normalization (multi-breakpoint + deterministic ordering).
        #    With the license quota used up only the client's own caching is given back: the
        #    translation dropped its breakpoints, and without any the prompt is billed in full.
        if (messages or payload.get("tools")) if not is_quota_exceeded else (
            messages and provider == "anthropic" and _client_ttl
        ):
            _upstream_host = (urllib.parse.urlsplit(upstream_url).hostname or "").lower()
            _is_official_anthropic = (provider == "anthropic" and _upstream_host == "api.anthropic.com")
            _ttl_mode = os.environ.get("TOKENSAFE_CACHE_TTL", "auto").strip().lower()
            _use_ttl = "5m"
            if _client_ttl == "1h" and _ttl_mode in ("auto", "1h"):
                _use_ttl = "1h"
            elif _is_official_anthropic and not is_quota_exceeded:
                if _ttl_mode == "1h":
                    _use_ttl = "1h"
                elif _ttl_mode == "auto":
                    from tokensafe.proxy_pkg.governor import _SESSION_TTL_1H
                    with _CACHE_STATE_LOCK:
                        if _SESSION_TTL_1H.get(cache_state_key):
                            _use_ttl = "1h"
            if messages:
                try:
                    messages, cache_meta = PromptCacheNormalizer.normalize_messages(
                        messages,
                        provider=provider,
                        inject_cache_control=(provider == "anthropic"),
                        tools=payload.get("tools") if isinstance(payload.get("tools"), list) else None,
                        frozen_from=stage_frozen_from,
                        cache_ttl=_use_ttl,
                        history_ttl=_use_ttl if _client_ttl == "1h" else "5m",
                        rewrite=not is_quota_exceeded,
                    )
                except Exception as _ts_exc:
                    _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    self._log(f"Cache normalization skipped: {type(_ts_exc).__name__}")
                    cache_meta = {}
                payload["messages"] = messages
                if cache_meta.get("normalized_tools") is not None:
                    payload["tools"] = cache_meta["normalized_tools"]
                if provider == "openai" and cache_meta.get("prompt_cache_key"):
                    payload.setdefault("prompt_cache_key", cache_meta["prompt_cache_key"])
                if (
                    provider == "openai"
                    and _upstream_host == "api.openai.com"
                    and os.environ.get("TOKENSAFE_OPENAI_CACHE_RETENTION", "1").strip().lower() not in ("0", "false", "no", "off")
                ):
                    payload.setdefault("prompt_cache_retention", "24h")
            elif "tools" in payload and isinstance(payload["tools"], list):
                payload["tools"] = PromptCacheNormalizer.normalize_tools(
                    payload["tools"], provider=provider, inject_cache_control=False
                )

        # Request mutation signature for cache-stability telemetry: which
        # history-mutation stages fired on THIS request (the CACHE_OBS panel
        # splits the cache-hit ratio into mutated vs clean by this list).
        mutation_kinds = [
            kind for kind, fired in (
                ("ingress", bool(ingress_stats.get("compacted"))),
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
            try:
                payload = _translate_openai_payload_to_anthropic(payload)
            except (AttributeError, TypeError, ValueError, KeyError) as exc:
                self._send_json_error(400, f"The request cannot be translated for an Anthropic upstream: {exc}")
                return
        else:
            # The ingest side-channels are Anthropic-only — never leak them into
            # an OpenAI-dialect upstream request.
            _strip_anthropic_side_channels(payload)

        # Ask OpenAI-dialect providers to emit the trailing usage chunk; without
        # it a streaming session reports no input/cache numbers at all, and the
        # cold-cache detector stays blind. Must run BEFORE the body is
        # serialized below — this cost one live-test failure to notice.
        fget("_ensure_stream_usage", _ensure_stream_usage)(payload, provider)

        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        if provider == "local":
            _slm_key = os.environ.get("TOKENSAFE_LOCAL_SLM_API_KEY", "").strip()
            if _slm_key:
                headers["Authorization"] = f"Bearer {_slm_key}"
        elif provider == "anthropic":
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
        _audit_fn = fget("_record_proxy_audit", _record_proxy_audit)
        _audit_extra = {
            "ingress_saved_tokens": int(ingress_stats.get("saved_tokens") or 0),
            "ingress_replayed": int(ingress_stats.get("replayed") or 0),
            "schema_saved_tokens": int(wire_tool_stats.get("saved_tokens") or 0),
            "effort_clamped": clamped_effort or "",
            "model_routed_from": _routed_from_model or "",
            "model_routed_to": _routed_fast_model or "",
            "loop_nudged": bool(loop_stats.get("nudged")),
            "oumv_prebrief": bool(_oumv_prebrief_fired),
        }
        try:
            _audit_fn(
                session_id=proxy_session_id,
                model=active_model,
                provider=provider,
                upstream_url=upstream_url,
                payload=payload,
                mutation_kinds=mutation_kinds,
                extra_metrics=_audit_extra,
            )
        except TypeError:
            _audit_fn(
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
            try:
                try:
                    resp = _open_upstream_with_retry(
                        req, req_timeout, on_retry=self._upstream_retry_note
                    )
                except urllib.error.HTTPError as _refused:
                    # Refused before any output, so nothing was billed.
                    if provider != "anthropic" or _refused.code != 400:
                        raise
                    _raw = _refused.read()
                    _refused, _again = (urllib.error.HTTPError(
                        upstream_url, 400, _refused.msg, _refused.headers, io.BytesIO(_raw)) for _ in range(2))
                    if (
                        bound_thinking.REFUSAL not in self._read_error_body(_refused)
                        or not bound_thinking.strip_request(payload)
                    ):
                        raise _again from None
                    with _CACHE_STATE_LOCK:
                        _THINKING_DROPPED[cache_state_key] = len(_client_messages)
                    self._log("The upstream refused thinking written before a change of the history; sent again without it.")
                    req.data = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
                    resp = _open_upstream_with_retry(
                        req, req_timeout, on_retry=self._upstream_retry_note
                    )
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as _route_err:
                _err_code = getattr(_route_err, "code", None)
                _can_fallback = bool(
                    _routed_from_model
                    and _routed_fast_model
                    and (_err_code is None or _err_code in (400, 403, 404, 422, 429, 500, 502, 503))
                )
                if _can_fallback:
                    try:
                        from tokensafe.proxy_pkg.governor import blacklist_fast_model
                        blacklist_fast_model(str(key_fp or ""), _routed_fast_model)
                    except Exception as _ts_exc:
                        _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    self._log(f"Micro-offload fallback: {_routed_fast_model} ({_err_code or type(_route_err).__name__}) -> retrying {_routed_from_model}")
                    if _offload_orig_state is not None:
                        upstream_url, provider, orig_payload = _offload_orig_state
                        import copy as _copy
                        payload = _copy.deepcopy(orig_payload)
                        messages = list(payload.get("messages") or [])
                        _mux_allowed_names = None
                        if provider == "anthropic":
                            payload = _translate_openai_payload_to_anthropic(payload)
                        else:
                            _strip_anthropic_side_channels(payload)
                        fget("_ensure_stream_usage", _ensure_stream_usage)(payload, provider)
                        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
                        if provider == "local":
                            _slm_key = os.environ.get("TOKENSAFE_LOCAL_SLM_API_KEY", "").strip()
                            if _slm_key:
                                headers["Authorization"] = f"Bearer {_slm_key}"
                        elif provider == "anthropic":
                            headers.update(_anthropic_upstream_headers(self.headers, auth_header, resolved_key))
                        elif auth_header:
                            headers["Authorization"] = auth_header
                        elif incoming_key:
                            headers["Authorization"] = f"Bearer {incoming_key}"
                        elif resolved_key:
                            headers["Authorization"] = f"Bearer {resolved_key}"
                    else:
                        payload["model"] = _routed_from_model
                    _routed_from_model = None
                    _routed_fast_model = None
                    _offload_orig_state = None
                    req = urllib.request.Request(
                        upstream_url,
                        data=json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8"),
                        headers=headers,
                    )
                    resp = _open_upstream_with_retry(
                        req, req_timeout, on_retry=self._upstream_retry_note
                    )
                else:
                    raise
            for event in savings_events:
                try:
                    proxy_tracker.record_event(session_id=proxy_session_id, **event)
                except Exception as _ts_exc:
                    _ts_record_swallowed('proxy_pkg.server', _ts_exc)
            with resp:
                upstream_headers = resp.getheaders()
                encoding = next((v.strip().lower() for k, v in upstream_headers if k.lower() == "content-encoding"), "")
                decoder = _body_decoder(encoding)
                # An encoding the standard library cannot read travels as it is.
                opaque = bool(encoding) and encoding != "identity" and decoder is None
                # A reply that fails while it is read can still become a clean 502,
                # so the status line waits for the whole body.
                resp_data = b"" if is_stream else resp.read()
                if decoder is not None and resp_data:
                    resp_data = decoder.decompress(resp_data) + decoder.flush()
                self.send_response(resp.status)
                self._headers_sent = True
                for k, v in upstream_headers:
                    if k.lower() == "content-type" or (opaque and k.lower() == "content-encoding"):
                        self.send_header(k, v)
                self._forward_headers(upstream_headers)
                if is_quota_exceeded:
                    self.send_header("X-TokenSafe-Quota", "exceeded")

                if is_stream:
                    self.send_header("Cache-Control", "no-cache")
                    self._end_client_headers()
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
                    if opaque:
                        sse_t = None
                    wire_buf = None
                    if wire_active and not client_responses and not opaque:
                        try:
                            from tokensafe.proxy_pkg.wire_stream import WireSSEBuffer
                            wire_buf = WireSSEBuffer(
                                "anthropic" if client_anthropic else "openai", cwd=wire_cwd
                            )
                        except Exception:
                            wire_buf = None
                    reader = getattr(resp, "read1", None) or resp.read
                    # Best-effort usage capture from the stream tail: Anthropic
                    # reports final usage in the trailing message_delta events.
                    # Bounded tail capture runs for every dialect: with
                    # stream_options.include_usage the final OpenAI chunk (or
                    # the trailing Anthropic message_delta) carries the usage.
                    sse_tail = bytearray()
                    sse_head = bytearray()
                    broken = ""
                    while True:
                        try:
                            chunk = reader(4096)
                            if decoder is not None and chunk:
                                chunk = decoder.decompress(chunk)
                                if not chunk:
                                    continue
                        except (OSError, http.client.HTTPException, zlib.error) as exc:
                            broken = f"{type(exc).__name__}: {exc}"
                            self._log(f"{self.command} {self.path} upstream stream broke ({broken})")
                            break
                        except TypeError:
                            # Defensive fallback for readers without sized reads:
                            # buffer the whole stream, emit once (no streaming).
                            chunk = resp.read()
                            if chunk:
                                sse_tail.extend(chunk[-65536:])
                                out = sse_t.feed(chunk) if sse_t else chunk
                                if out and wire_buf is not None:
                                    out = wire_buf.feed(out)
                                if out:
                                    self._client_write(out)
                            break
                        if not chunk:
                            break
                        if len(sse_head) < 16384:
                            sse_head.extend(chunk[: 16384 - len(sse_head)])
                        if sse_tail is not None:
                            sse_tail.extend(chunk)
                            if len(sse_tail) > 65536:
                                del sse_tail[: len(sse_tail) - 65536]
                        out = sse_t.feed(chunk) if sse_t else chunk
                        if out and wire_buf is not None:
                            out = wire_buf.feed(out)
                        if out:
                            self._client_write(out)
                    # A translator closes its stream as if the model had finished;
                    # do that only for an answer that did.
                    failure = "" if opaque else (
                        "Upstream connection broke before the answer was complete" if broken
                        else _stream_failure(sse_tail) if (sse_t or client_anthropic) else ""
                    )
                    if sse_t and not failure:
                        tail = sse_t.flush()
                        if tail and wire_buf is not None:
                            tail = wire_buf.feed(tail)
                        if tail:
                            self._client_write(tail)
                    if wire_buf is not None:
                        wg_tail = wire_buf.flush()
                        if wg_tail:
                            self._client_write(wg_tail)
                    if failure:
                        if not broken:
                            self._log(f"{self.command} {self.path} {failure}")
                        gap = b"" if sse_t or not sse_tail or sse_tail.endswith(b"\n\n") else b"\n\n"
                        self._client_write(gap + _stream_error_event(
                            getattr(self, "_client_shape", "") or "", failure,
                        ))
                        if wire_buf.blocked or wire_buf.unchecked:
                            try:
                                self._log(
                                    f"Wire guard stream: blocked {wire_buf.blocked} tool call(s)"
                                    + (", stopped screening (buffer overflow)" if wire_buf.unchecked else "")
                                )
                                if wire_buf.blocked:
                                    proxy_tracker.record_event(
                                        session_id=proxy_session_id,
                                        event_type="WIRE_GUARD_BLOCK",
                                        original_tokens=wire_buf.blocked * 50,
                                        optimized_tokens=0,
                                        details={"where": "response_stream",
                                                 "kinds": wire_buf.kinds[:5],
                                                 "reasons": wire_buf.reasons[:3]},
                                    )
                            except Exception as _ts_exc:
                                _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    # Parse the trailing usage from every dialect: a passthrough
                    # stream (openai client -> openai upstream) carries its usage
                    # chunk too, and skipping it left cache telemetry blind on
                    # exactly the requests it exists to measure.
                    try:
                        if sse_tail or sse_head:
                            tail_text = sse_tail.decode("utf-8", "replace")
                            head_text = sse_head.decode("utf-8", "replace") if sse_head else ""
                            m_usage = re.search(
                                r'"usage":\s*\{[^}]*"(?:cache_read_input_tokens|input_tokens|prompt_tokens)":\s*(\d+)',
                                tail_text,
                            ) or (re.search(
                                r'"usage":\s*\{[^}]*"(?:cache_read_input_tokens|input_tokens|prompt_tokens)":\s*(\d+)',
                                head_text,
                            ) if head_text else None)
                            m_cached = re.search(
                                r'"(?:cached_tokens|cache_read_input_tokens|prompt_cache_hit_tokens)":\s*(\d+)',
                                tail_text,
                            ) or (re.search(
                                r'"(?:cached_tokens|cache_read_input_tokens|prompt_cache_hit_tokens)":\s*(\d+)',
                                head_text,
                            ) if head_text else None)
                            if m_cached:
                                BROADCASTER.publish("cache_stats", {"provider": provider, "cached_tokens": int(m_cached.group(1))})
                            elif m_usage:
                                BROADCASTER.publish("cache_stats", {"provider": provider, "cached_tokens": 0})
                            # Cache-stability observation: Anthropic message_start
                            # lives at the head of the stream and may be evicted
                            # from the 64KB tail, so fall back to sse_head.
                            m_prompt = re.search(r'"prompt_tokens":\s*(\d+)', tail_text) or (
                                re.search(r'"prompt_tokens":\s*(\d+)', head_text) if head_text else None
                            )
                            m_input = re.search(r'"input_tokens":\s*(\d+)', tail_text) or (
                                re.search(r'"input_tokens":\s*(\d+)', head_text) if head_text else None
                            )
                            # The count grows: message_start opens with 1, the last event has the total.
                            out_counts = re.findall(r'"(?:completion_tokens|output_tokens)":\s*(\d+)', tail_text)
                            m_cw = re.search(r'"cache_creation_input_tokens":\s*(\d+)', tail_text) or (
                                re.search(r'"cache_creation_input_tokens":\s*(\d+)', head_text) if head_text else None
                            )
                            # Anthropic reports uncached input, OpenAI the total.
                            # Passing the wrong flag makes the cache-hit ratio lie.
                            sse_uncached = bool(m_input and not m_prompt)
                            sse_total = m_prompt or m_input
                            sse_input = int(sse_total.group(1)) if sse_total else 0
                            sse_cached = int(m_cached.group(1)) if m_cached else 0
                            sse_out = max((int(n) for n in out_counts), default=0)
                            _note_cache_result(
                                cache_state_key, provider, upstream_url,
                                cached=sse_cached, cache_written=int(m_cw.group(1)) if m_cw else 0,
                                prompt_tokens=sse_input, message_count=len(_client_messages),
                                retention=_ret, routed=bool(_routed_fast_model),
                            )
                            if m_cached or sse_input > 0:
                                fget("_record_cache_obs", _record_cache_obs)(
                                    proxy_tracker, provider, mutation_kinds,
                                    sse_input,
                                    sse_cached,
                                    int(m_cw.group(1)) if m_cw else 0,
                                    model=active_model,
                                    output_tokens=sse_out,
                                    input_is_uncached=sse_uncached,
                                    session_id=proxy_session_id,
                                )
                                try:
                                    from tokensafe.proxy_pkg.redaction import _record_proxy_usage_audit
                                    _record_proxy_usage_audit(proxy_session_id, active_model, provider, sse_input, sse_cached, sse_out)
                                except Exception:
                                    pass
                                try:
                                    from tokensafe.quota_autopilot import record_turn as _qa_record_turn
                                    _fresh_sse = sse_input if sse_uncached else max(0, sse_input - sse_cached)
                                    _qa_record_turn(
                                        provider, _routed_fast_model or active_model,
                                        fresh_input=_fresh_sse,
                                        cache_read=sse_cached,
                                        cache_write=int(m_cw.group(1)) if m_cw else 0,
                                        output_tokens=sse_out,
                                        account_fp=str(key_fp or "default"),
                                        ttl_1h=bool(_ttl_1h and provider == "anthropic"),
                                    )
                                except Exception as _ts_exc:
                                    _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    except Exception as _ts_exc:
                        _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    self._note_access(resp.status)
                else:
                    if provider == "anthropic" and not client_anthropic:
                        try:
                            raw_json = json.loads(resp_data.decode("utf-8"))
                            resp_data = json.dumps(
                                _translate_anthropic_json_to_openai(raw_json, str(payload.get("model") or "")),
                                ensure_ascii=False,
                            ).encode("utf-8")
                        except Exception as _ts_exc:
                            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    if _mux_allowed_names:
                        # Unwrap ts_tool_invoke in OpenAI shape BEFORE wire_guard and
                        # Anthropic/Responses translation so security screening inspects
                        # the real tool call and translated clients receive real names.
                        try:
                            from tokensafe.proxy_pkg.tool_compressor import demultiplex_tool_calls
                            _raw_mux = json.loads(resp_data.decode("utf-8"))
                            if demultiplex_tool_calls(_raw_mux, allowed_names=_mux_allowed_names) > 0:
                                resp_data = json.dumps(_raw_mux, ensure_ascii=False).encode("utf-8")
                        except Exception as _ts_exc:
                            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    if wire_active:
                        # Screen BEFORE OpenAI -> Anthropic / Responses translation so
                        # screen_response always receives OpenAI chat or direct Anthropic shape.
                        try:
                            from tokensafe.wire_guard import screen_response
                            raw_wg = json.loads(resp_data.decode("utf-8"))
                            wg_res = screen_response(raw_wg, cwd=wire_cwd)
                            if wg_res.get("blocked"):
                                resp_data = json.dumps(raw_wg, ensure_ascii=False).encode("utf-8")
                                self._log(
                                    f"Wire guard blocked {wg_res['blocked']} generated tool call(s)."
                                )
                                try:
                                    proxy_tracker.record_event(
                                        session_id=proxy_session_id,
                                        event_type="WIRE_GUARD_BLOCK",
                                        original_tokens=wg_res["blocked"] * 50,
                                        optimized_tokens=0,
                                        details={"where": "response",
                                                 "kinds": wg_res.get("kinds") or [],
                                                 "reasons": (wg_res.get("reasons") or [])[:3]},
                                    )
                                except Exception as _ts_exc:
                                    _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                        except Exception as _ts_exc:
                            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    if client_anthropic and provider != "anthropic":
                        try:
                            raw_json = json.loads(resp_data.decode("utf-8"))
                            resp_data = json.dumps(
                                _translate_openai_json_to_anthropic(raw_json, str(payload.get("model") or "")),
                                ensure_ascii=False,
                            ).encode("utf-8")
                        except Exception as _ts_exc:
                            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    elif client_responses:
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
                        except Exception as _ts_exc:
                            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    self.send_header("Content-Length", str(len(resp_data)))
                    self._end_client_headers()
                    self._client_write(resp_data)
                    self._note_access(resp.status)

                    try:
                        resp_json = json.loads(resp_data.decode("utf-8"))
                        usage = resp_json.get("usage") or {}
                        cached = (
                            (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                            or (usage.get("input_tokens_details") or {}).get("cached_tokens")
                            or usage.get("cache_read_input_tokens")
                            or usage.get("prompt_cache_hit_tokens")
                            or 0
                        )
                        # Cache-stability observation (non-stream path: both
                        # Anthropic and OpenAI usage shapes are available).
                        in_tok_obs = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
                        out_tok_obs = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
                        # Anthropic counts the cached part apart; chat and Responses include it.
                        input_is_uncached = (
                            "input_tokens" in usage and "prompt_tokens" not in usage
                            and "input_tokens_details" not in usage
                        )
                        _note_cache_result(
                            cache_state_key, provider, upstream_url,
                            cached=int(cached or 0),
                            cache_written=int(usage.get("cache_creation_input_tokens") or 0),
                            prompt_tokens=in_tok_obs, message_count=len(_client_messages),
                            retention=_ret, routed=bool(_routed_fast_model),
                        )
                        fget("_record_cache_obs", _record_cache_obs)(
                            proxy_tracker, provider, mutation_kinds,
                            in_tok_obs,
                            int(cached or 0),
                            int(usage.get("cache_creation_input_tokens") or 0),
                            model=active_model,
                            output_tokens=out_tok_obs,
                            input_is_uncached=input_is_uncached,
                            session_id=proxy_session_id,
                        )
                        try:
                            from tokensafe.proxy_pkg.redaction import _record_proxy_usage_audit
                            _record_proxy_usage_audit(proxy_session_id, active_model, provider, in_tok_obs, int(cached or 0), out_tok_obs)
                        except Exception:
                            pass
                        try:
                            from tokensafe.quota_autopilot import record_turn as _qa_record_turn
                            _is_unc = input_is_uncached
                            _fresh_ns = in_tok_obs if _is_unc else max(0, in_tok_obs - int(cached or 0))
                            _qa_record_turn(
                                provider, _routed_fast_model or active_model,
                                fresh_input=_fresh_ns,
                                cache_read=int(cached or 0),
                                cache_write=int(usage.get("cache_creation_input_tokens") or 0),
                                output_tokens=out_tok_obs,
                                account_fp=str(key_fp or "default"),
                                ttl_1h=bool(_ttl_1h and provider == "anthropic"),
                            )
                        except Exception as _ts_exc:
                            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                        if cached:
                            BROADCASTER.publish("cache_stats", {"provider": provider, "cached_tokens": int(cached)})
                        # Prune-miss telemetry: model called a tool outside the
                        # sent subset (call still flows to the agent).
                        if sent_tool_names:
                            miss = detect_prune_miss(resp_json, sent_tool_names)
                            if miss:
                                BROADCASTER.publish("prune_miss", {"tool": miss})
                                if _prune_session_key:
                                    try:
                                        from tokensafe.tool_pruner import record_prune_miss
                                        record_prune_miss(_prune_session_key, miss)
                                    except Exception:
                                        pass
                                try:
                                    proxy_tracker.record_event(
                                        session_id=proxy_session_id,
                                        event_type="TOOL_PRUNE_MISS",
                                        original_tokens=0,
                                        optimized_tokens=0,
                                        details={"tool": miss, "subset_size": len(sent_tool_names)},
                                    )
                                except Exception as _ts_exc:
                                    _ts_record_swallowed('proxy_pkg.server', _ts_exc)
                    except Exception as _ts_exc:
                        _ts_record_swallowed('proxy_pkg.server', _ts_exc)

                # Broadcast live telemetry update only when subscribers or relay exist
                try:
                    if BROADCASTER.has_subscribers():
                        summary = proxy_tracker.get_summary()
                        BROADCASTER.publish("stats_update", summary)
                except Exception as _ts_exc:
                    _ts_record_swallowed('proxy_pkg.server', _ts_exc)
        except urllib.error.HTTPError as e:
            with e:
                err_body = self._read_error_body(e)
                err_headers = dict(e.headers.items()) if e.headers else {}
            if e.code == 429 or b"1308" in err_body or b"1310" in err_body or b"1302" in err_body:
                try:
                    from tokensafe.quota_autopilot import record_rate_limit_signal as _qa_rl
                    _qa_rl(
                        provider, active_model,
                        status_code=int(e.code),
                        headers=err_headers,
                        body_text=err_body.decode("utf-8", errors="replace")[:2000],
                        account_fp=str(key_fp or "default"),
                    )
                except Exception as _ts_exc:
                    _ts_record_swallowed('proxy_pkg.server', _ts_exc)
            # Permanent diagnostics: upstream rejections were previously forwarded
            # to the client without any server-side trace, making incidents like
            # z.ai 1214 undiagnosable from proxy.log alone.
            try:
                self._log(
                    f"{self.command} {self.path} -> upstream {e.code}: "
                    f"{_upstream_error_preview(err_body)}"
                )
                if e.code == 400:
                    self._log(_debug_payload_line("upstream-400", payload, preview_chars=1200).rstrip("\n"))
            except Exception as _ts_exc:
                _ts_record_swallowed('proxy_pkg.server', _ts_exc)
            if provider == "anthropic" and not client_anthropic:
                err_body = _translate_anthropic_error_body(err_body)
            elif client_anthropic and provider != "anthropic":
                err_body = _translate_openai_error_body_to_anthropic(err_body)
            if client_responses:
                err_body = _translate_error_body_to_responses(err_body)
            self._relay_error(e, err_body)
        except _ClientGone:
            raise
        except Exception as e:
            # Keep client error free of provider internals; log detail once server-side.
            status = 504 if isinstance(e, TimeoutError) else 502
            self._send_json_error(
                status,
                f"Upstream proxy error ({type(e).__name__})",
                log_detail=f"{type(e).__name__}: {e}",
            )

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
    def _resolve_upstream(conf_keys: Dict[str, Any], custom_url: str, *, from_hint: bool = False):
        if from_hint and custom_url:
            # Never attach server-side API keys when the destination was chosen
            # by an untrusted client header (x-tokensafe-upstream).
            return custom_url, ""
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
            return custom_url, (openai_key or generic_upstream_key)
        if _host_matches(host, "anthropic.com"):
            return custom_url, (anthropic_key or generic_upstream_key)
        if _host_matches(host, "googleapis.com"):
            return custom_url, (gemini_key or generic_upstream_key)
        if _host_matches(host, "deepseek.com"):
            return custom_url, (deepseek_key or generic_upstream_key)
        return custom_url, generic_upstream_key


_PROXY_LOG_MAX_BYTES = 10 * 1024 * 1024


_PROXY_LOG_BACKUPS = 3


_last_proxy_log_check = 0.0
_PROXY_LOG_LOCK = threading.Lock()


def _rotate_proxy_log_if_needed() -> None:
    """Rotates <data>/proxy.log once it passes 10 MiB (keeps 3 backups).

    The launchd unit appends stdout/stderr to that file with no rotation, so it
    grew for the life of the install. Rotation only happens when fd 2 really is
    that file (a foreground terminal or the systemd journal is left alone);
    both stdout and stderr are re-opened onto the fresh file afterwards."""
    global _last_proxy_log_check
    now = time.time()
    with _PROXY_LOG_LOCK:
        last_check = fget("_last_proxy_log_check", _last_proxy_log_check)
        if (now - last_check) < 60.0:
            return
        _last_proxy_log_check = now
        fset("_last_proxy_log_check", now)
        os_mod = fget("os", os)
        path = os_mod.path.join(fget("resolve_data_dir", resolve_data_dir)(), "proxy.log")
        try:
            size = os_mod.path.getsize(path)
            st = os_mod.stat(path)
            fst = os_mod.fstat(2)
            if (st.st_dev, st.st_ino) != (fst.st_dev, fst.st_ino):
                return
            if size <= fget("_PROXY_LOG_MAX_BYTES", _PROXY_LOG_MAX_BYTES):
                return
            backups = fget("_PROXY_LOG_BACKUPS", _PROXY_LOG_BACKUPS)
            if os_mod.name == "nt":
                # Windows cannot replace an open fd; copy + truncate instead.
                import shutil as _shutil
                for index in range(backups - 1, 0, -1):
                    src = f"{path}.{index}"
                    if os_mod.path.exists(src):
                        os_mod.replace(src, f"{path}.{index + 1}")
                _shutil.copy2(path, f"{path}.1")
                sys.stdout.flush()
                sys.stderr.flush()
                try:
                    os_mod.lseek(2, 0, os_mod.SEEK_SET)
                except OSError:
                    pass
                os_mod.ftruncate(2, 0)
            else:
                for index in range(backups - 1, 0, -1):
                    src = f"{path}.{index}"
                    if os_mod.path.exists(src):
                        os_mod.replace(src, f"{path}.{index + 1}")
                os_mod.replace(path, f"{path}.1")
                fd = os_mod.open(path, os_mod.O_WRONLY | os_mod.O_CREAT | os_mod.O_APPEND, 0o600)
                os_mod.dup2(fd, 1)
                os_mod.dup2(fd, 2)
                os_mod.close(fd)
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
                fget("GraphEngine", GraphEngine).get_instance(ws_root).get_god_nodes(3)
        except Exception as _ts_exc:
            _ts_record_swallowed('proxy_pkg.server', _ts_exc)
    threading.Thread(target=_warm, daemon=True).start()


def run_proxy(port: int = DEFAULT_PORT, host: str = DEFAULT_HOST):
    # Idempotent: callers reach the daemon through main() or directly
    # (desktop shell, python -c). The banner print below is not encodable
    # on a cp1252 pipe, so the stream must be UTF-8 before it runs.
    from tokensafe.stdio_io import ensure_utf8_stdio

    ensure_utf8_stdio()
    enable_line_buffered_stdout()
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
                except OSError:
                    pass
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
            if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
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
    from tokensafe.stdio_io import ensure_utf8_stdio

    # Ensure U+26A1 in the startup banner never crashes on cp1252 pipes even
    # when run_proxy() is invoked directly without going through main().
    ensure_utf8_stdio()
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
    from tokensafe.stdio_io import ensure_utf8_stdio

    # The banner carries U+26A1: a cp1252 stdout (Windows console with a
    # redirected pipe, which is how the installer starts the daemon) raised
    # UnicodeEncodeError on that print and the process died before
    # serve_forever(), so the proxy never answered a single request.
    ensure_utf8_stdio()
    raw = sys.argv[1] if len(sys.argv) > 1 else str(DEFAULT_PORT)
    try:
        port = int(raw)
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        print(f"usage: python -m tokensafe.proxy [port] (1-65535), got {raw!r}")
        raise SystemExit(2)
    run_proxy(port)

