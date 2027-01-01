"""JSON-RPC 2.0 handshake, transport, cancellation, and diagnostics mixin."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tokensafe.oumv._shared import (  # noqa: F401
    _ASYNC_SCOPE_NOTE,
    _CALL_CTX,
    _CLIENT_MIN_VERSION,
    _CLIENT_PROTOCOL_VERSION,
    _DEFAULT_RPC_OPENER,
    _INFLIGHT,
    _INFLIGHT_LOCK,
    _KEEP_ALIVE_POOL,
    _LOCALE_PATH_RE,
    _LOOPBACK_NAMES,
    _NO_REQUEST_ID_METHODS,
    _RPC_DEFAULT_TIMEOUT,
    _RPC_IDS,
    _RPC_MAX_REPLY_BYTES,
    _RPC_MAX_TIMEOUT,
    _RPC_TIMEOUTS,
    _UNSUPPORTED_HINTS,
    OUMVRpcError,
    OUMVUnsupportedMethodError,
    Any,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    ThreadPoolExecutor,
    Tuple,
    _dedupe_fts_rows,
    _inflight_add,
    _inflight_remove,
    _is_english_locale,
    _is_loopback_url,
    _is_low_signal_index_path,
    _is_method_missing,
    _is_rpc_method_patched,
    _new_request_id,
    _remote_runtimes_allowed,
    _tracks_request,
    _ts_record_swallowed,
    _wire_at_least,
    as_completed,
    contains_async_work_markers,
    current_rpc_opener,
    deque,
    difflib,
    get_active_workspace_via_facade,
    hashlib,
    http,
    ipaddress,
    is_background_job_path,
    is_within,
    json,
    os,
    oumv_home,
    re,
    resolve_workspace,
    safe_getcwd,
    socket,
    threading,
    time,
    urllib,
)

if TYPE_CHECKING:
    from tokensafe.oumv._types import _OUMVGatewayHost as _OUMVMixinBase
else:
    _OUMVMixinBase = object


class _OUMVRpcMixin(_OUMVMixinBase):
    """JSON-RPC 2.0 handshake, transport, cancellation, and diagnostics mixin."""

    @staticmethod
    def _caps_from_handshake(res: Dict[str, Any]) -> Dict[str, Any]:
        """Capability summary from a live handshake (never from a descriptor file:
        a descriptor is a hint, the handshake is what the runtime actually serves)."""
        raw_caps = res.get("capabilities")
        caps: Dict[str, Any] = raw_caps if isinstance(raw_caps, dict) else {}

        def _sub(name: str) -> Dict[str, Any]:
            val = caps.get(name)
            return val if isinstance(val, dict) else {}

        return {
            "observeLevels": _sub("observe").get("levels"),
            "causality": _sub("understand").get("causality"),
            "occ": _sub("mutate").get("occ"),
            # Spec §8.5 (revision v1.11): a read-only deployment registers no writing
            # method at all, so the answer is -32601 and this flag is the
            # authoritative "do not edit behind its back" signal.
            "readOnly": bool(caps.get("readOnly")),
            # Spec §7.4 (revision v1.12): a browser bridge turns the server runtime
            # into one that can see client components and dispatch DOM actions.
            "bridge": {
                "ephemeralDispatch": bool(_sub("mutate").get("ephemeralDispatch")),
                "surfaceDiff": bool(_sub("verify").get("surfaceDiff")),
            },
            "protocolVersion": res.get("protocolVersion"),
        }

    @classmethod
    def _handshake(cls, url: Optional[str], token: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """The runtime's handshake result, or None when nothing OUMV answers at `url`.

        Memoised per (url, token): a scan every 5 s created a new runtime session
        each time and never closed one, so a long-lived dev server accumulated
        sessions forever. The TTL is well below the default session TTL.
        """
        if not url:
            return None
        key = (url, token or "")
        now = time.time()
        with cls._handshake_cache_lock:
            cached = cls._handshake_cache.get(key)
        if cached and now - cached[0] < cls._HANDSHAKE_TTL_SEC:
            return cached[1]
        try:
            res = cls._rpc_call(url, "oumv/handshake", {"protocolVersion": _CLIENT_PROTOCOL_VERSION, "minVersion": _CLIENT_MIN_VERSION}, token=token)
        except Exception:
            return None
        if isinstance(res, dict) and "runtimeInfo" in res:
            negotiated = res.get("negotiatedVersion")
            if isinstance(negotiated, str) and negotiated and not _wire_at_least(negotiated, _CLIENT_MIN_VERSION):
                return None
            with cls._handshake_cache_lock:
                cls._handshake_cache[key] = (now, res)
            return res
        return None

    @classmethod
    def _send_cancel(cls, url: str, request_id: str, token: Optional[str]) -> None:
        """Best-effort `oumv/cancel` after a local timeout (spec §3).

        Without it the runtime keeps working on a request whose caller has given
        up — a long build or verify used to run to completion unobserved.
        """
        try:
            headers = {"Content-Type": "application/json", "User-Agent": "TokenSafe-Gateway/1.0"}
            if token:
                headers["X-OUMV-Auth-Token"] = token
                headers["X-OUMV-Session-Token"] = token
            params_obj: Dict[str, Any] = {"requestId": request_id}
            with cls._handshake_cache_lock:
                cached = cls._handshake_cache.get((url, token or ""))
            if cached and isinstance(cached[1], dict) and cached[1].get("sessionId"):
                params_obj["sessionId"] = cached[1]["sessionId"]
            payload = json.dumps({
                "jsonrpc": "2.0",
                "id": next(_RPC_IDS),
                "method": "oumv/cancel",
                "params": params_obj,
            }).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with current_rpc_opener().open(req, timeout=1.0):
                pass
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)

    @classmethod
    def _rpc_call(
        cls,
        endpoint_url: str,
        method: str,
        params: Optional[dict] = None,
        timeout: Optional[float] = None,
        token: Optional[str] = None,
    ) -> Any:
        if timeout is None:
            timeout = _RPC_TIMEOUTS.get(method, _RPC_DEFAULT_TIMEOUT)
        if not _is_loopback_url(endpoint_url) and not _remote_runtimes_allowed():
            raise OUMVRpcError(
                f"refusing non-loopback OUMV runtime {endpoint_url} "
                "(set TOKENSAFE_OUMV_ALLOW_REMOTE=1 to allow)",
                transport="refused",
            )
        params = dict(params or {})
        scope = getattr(_CALL_CTX, "scope", None)
        tracked_id: Optional[str] = None
        if method not in _NO_REQUEST_ID_METHODS:
            tracked_id = str(params.get("requestId") or "").strip() or (
                scope["requestId"] if scope else _new_request_id()
            )
            params["requestId"] = tracked_id
        headers = {"Content-Type": "application/json", "User-Agent": "TokenSafe-Gateway/1.0"}
        # Session tokens live in per-workspace states; a URL identifies its runtime
        # unambiguously, so scan every root's state for a match. A descriptor probe
        # passes the token before the entry is adopted.
        if token is None:
            for _key, st in cls._states_snapshot():
                for slot in ("fe", "be"):
                    entry = st.get(slot)
                    if entry and entry.get("url") == endpoint_url and (entry.get("authToken") or entry.get("sessionToken")):
                        token = entry.get("authToken") or entry["sessionToken"]
                        break
                if not token and isinstance(st.get("services"), dict):
                    for sentry in st["services"].values():
                        if isinstance(sentry, dict) and sentry.get("url") == endpoint_url and (sentry.get("authToken") or sentry.get("sessionToken")):
                            token = sentry.get("authToken") or sentry["sessionToken"]
                            break
                if token:
                    break

        if token:
            headers["X-OUMV-Auth-Token"] = token
            headers["X-OUMV-Session-Token"] = token

        # Reuse the session the handshake issued instead of opening a new one on
        # every call; the handshake memo makes this the same session for the TTL.
        if method != "oumv/handshake":
            with cls._handshake_cache_lock:
                cached = cls._handshake_cache.get((endpoint_url, token or ""))
            if cached:
                session_id = cached[1].get("sessionId")
                if isinstance(session_id, str) and session_id:
                    params.setdefault("sessionId", session_id)

        def _send_once() -> Any:
            payload_bytes = json.dumps({
                "jsonrpc": "2.0",
                "id": next(_RPC_IDS),
                "method": method,
                "params": params,
            }).encode("utf-8")
            req = urllib.request.Request(
                endpoint_url,
                data=payload_bytes,
                headers=headers,
                method="POST",
            )
            return cls._rpc_send(req, endpoint_url, timeout)

        ws_key = scope["ws"] if scope else "_global"
        if tracked_id:
            _inflight_add(ws_key, tracked_id, endpoint_url, method)
        try:
            try:
                result = _send_once()
            except OUMVRpcError as exc:
                err_reason = str((exc.data or {}).get("reason") or "") if isinstance(exc.data, dict) else ""
                is_session_error = exc.code == -32011 and (
                    err_reason in ("session_required", "session_expired")
                    or (not err_reason and "session" in str(exc).lower())
                )
                if is_session_error and method != "oumv/handshake":
                    with cls._handshake_cache_lock:
                        cls._handshake_cache.pop((endpoint_url, token or ""), None)
                    hs = cls._handshake(endpoint_url, token)
                    if isinstance(hs, dict) and isinstance(hs.get("sessionId"), str):
                        params["sessionId"] = hs["sessionId"]
                        result = _send_once()
                    else:
                        raise
                else:
                    raise
        except OUMVRpcError as exc:
            # A local timeout must tell the runtime to stop: without cancel it
            # kept running a request whose caller had already given up.
            if getattr(exc, "transport", None) == "timeout" and tracked_id:
                cls._send_cancel(endpoint_url, tracked_id, token)
            raise
        finally:
            if tracked_id:
                _inflight_remove(ws_key, tracked_id)
        if tracked_id and scope is not None:
            scope["live"] = True
        return result

    @classmethod
    def _send_raw_post(
        cls,
        endpoint_url: str,
        payload_bytes: bytes | bytearray,
        headers: Dict[str, str],
        timeout: float,
    ) -> Any:
        """Send JSON-RPC POST via Keep-Alive pool (or patched _RPC_OPENER)."""
        from tokensafe.call_context import check_cancelled
        check_cancelled()

        if current_rpc_opener() is not _DEFAULT_RPC_OPENER:
            req = urllib.request.Request(
                endpoint_url, data=payload_bytes, headers=headers, method="POST"
            )
            with current_rpc_opener().open(req, timeout=timeout) as resp:
                body = resp.read(_RPC_MAX_REPLY_BYTES + 1)
                if len(body) > _RPC_MAX_REPLY_BYTES:
                    raise OUMVRpcError(f"reply from {endpoint_url} exceeds {_RPC_MAX_REPLY_BYTES} bytes")
                return json.loads(body.decode("utf-8"))

        parsed = urllib.parse.urlparse(endpoint_url)
        scheme = parsed.scheme or "http"
        netloc = parsed.netloc
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        _is_idempotent = False
        try:
            _req_obj = json.loads(payload_bytes.decode("utf-8")) if payload_bytes else {}
            _req_meth = str(_req_obj.get("method") or "") if isinstance(_req_obj, dict) else ""
            _is_idempotent = _req_meth in (
                "oumv/handshake", "oumv/capabilities", "oumv/observe", "oumv/getSnapshot",
                "oumv/understand", "oumv/diagnose", "oumv/brief", "oumv/listRoutes",
                "oumv/getLogs", "oumv/getTraces", "oumv/getState", "oumv/previewEdit",
            )
        except Exception:
            _is_idempotent = False

        for attempt in range(2):
            conn, reused = _KEEP_ALIVE_POOL.acquire(scheme, netloc, timeout)
            released = False
            try:
                conn.request("POST", path, body=payload_bytes, headers=headers)
                resp = conn.getresponse()
                body = resp.read(_RPC_MAX_REPLY_BYTES + 1)
                status = resp.status
                if len(body) > _RPC_MAX_REPLY_BYTES:
                    raise OUMVRpcError(f"reply from {endpoint_url} exceeds {_RPC_MAX_REPLY_BYTES} bytes")
                conn_hdr = (resp.getheader("Connection") or "").lower()
                will_close = conn_hdr == "close" or (resp.version < 11 and conn_hdr != "keep-alive")
                if status >= 400:
                    raw_text = body.decode("utf-8", "replace")
                    code = None
                    msg = raw_text.strip() or f"HTTP {status}"
                    err_data = None
                    try:
                        err = json.loads(raw_text).get("error")
                        if isinstance(err, dict):
                            code = err.get("code")
                            msg = err.get("message") or msg
                            err_data = err.get("data") if isinstance(err.get("data"), dict) else None
                        elif isinstance(err, str):
                            msg = err
                    except Exception as _ts_exc:
                        _ts_record_swallowed('oumv_gateway', _ts_exc)
                    if not will_close:
                        _KEEP_ALIVE_POOL.release(scheme, netloc, conn)
                        released = True
                    raise OUMVRpcError(f"JSON-RPC error ({code}) from {endpoint_url}: {msg}", code=code, data=err_data)
                parsed_body = json.loads(body.decode("utf-8"))
                if will_close:
                    try:
                        conn.close()
                    except Exception as _ts_exc:
                        _ts_record_swallowed('oumv_gateway', _ts_exc)
                    released = True
                else:
                    _KEEP_ALIVE_POOL.release(scheme, netloc, conn)
                    released = True
                return parsed_body
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
                if not released:
                    try:
                        conn.close()
                    except Exception as _ts_exc:
                        _ts_record_swallowed('oumv_gateway', _ts_exc)
                if reused and attempt == 0 and _is_idempotent:
                    continue
                raise
            except Exception:
                if not released:
                    try:
                        conn.close()
                    except Exception as _ts_exc:
                        _ts_record_swallowed('oumv_gateway', _ts_exc)
                raise

    @classmethod
    def _rpc_send(cls, req: urllib.request.Request, endpoint_url: str, timeout: float) -> Any:
        try:
            headers = dict(req.header_items())
            payload_bytes = req.data if isinstance(req.data, (bytes, bytearray)) else b""
            data = cls._send_raw_post(endpoint_url, payload_bytes, headers, timeout)
            if not isinstance(data, dict):
                raise OUMVRpcError(f"non-JSON-RPC reply from {endpoint_url}")
            if "error" in data and data["error"]:
                err = data["error"]
                if isinstance(err, dict):
                    code = err.get("code")
                    msg = err.get("message") or str(err)
                    raise OUMVRpcError(
                        f"JSON-RPC error ({code}) from {endpoint_url}: {msg}",
                        code=code,
                        data=err.get("data") if isinstance(err.get("data"), dict) else None,
                    )
                raise OUMVRpcError(f"JSON-RPC error from {endpoint_url}: {err}")
            return data.get("result")
        except OUMVRpcError:
            raise
        except urllib.error.HTTPError as exc:
            # Some bridges answer an unsupported method with HTTP 400 instead of a
            # JSON-RPC envelope. Treat that as a protocol error (RuntimeError) so
            # callers can fall back to offline operation instead of crashing on OSError.
            code, msg = cls._http_error_detail(exc)
            raise OUMVRpcError(f"JSON-RPC error ({code}) from {endpoint_url}: {msg}", code=code) from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (ConnectionRefusedError, socket.gaierror)):
                raise OUMVRpcError(f"runtime unreachable at {endpoint_url}: {reason}", transport="refused") from exc
            kind = "timeout" if isinstance(reason, (TimeoutError, socket.timeout)) else "lost"
            raise OUMVRpcError(f"runtime unreachable at {endpoint_url}: {reason}", transport=kind) from exc
        except ValueError as exc:
            raise OUMVRpcError(f"non-JSON reply from {endpoint_url}: {exc}") from exc
        except (TimeoutError, socket.timeout) as exc:
            raise OUMVRpcError(
                f"runtime timed out at {endpoint_url} after {timeout:g}s: {exc}", transport="timeout"
            ) from exc
        except ConnectionRefusedError as exc:
            raise OUMVRpcError(f"runtime unreachable at {endpoint_url}: {exc}", transport="refused") from exc
        except OSError as exc:
            raise OUMVRpcError(f"runtime connection lost at {endpoint_url}: {exc}", transport="lost") from exc

    @staticmethod
    def _http_error_detail(exc: urllib.error.HTTPError) -> Tuple[Optional[int], str]:
        """Extracts (JSON-RPC code, message) from an HTTP error body (read once)."""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:
            return None, str(exc)
        try:
            err = json.loads(raw).get("error")
            if isinstance(err, dict):
                return err.get("code"), err.get("message") or raw.strip() or str(exc)
            if isinstance(err, str):
                return None, err
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)
        return None, raw.strip() or str(exc)

    @classmethod
    def cancel(cls, request_id: Optional[str] = None, target: Optional[str] = None,
               runtime: str = "auto", workspace_dir: Optional[str] = None) -> Any:
        """Proxies `oumv/cancel`.

        Cancellation is cooperative and best-effort: the runtime answers
        `{"cancelled": bool}` — a request that already finished is not an error.
        There is no offline fallback, because a cancellation no runtime received
        is not a cancellation.
        """
        cls.mark_oumv_used(workspace_dir)
        request_id = (request_id or "").strip()
        target = (target or "").strip()
        if not request_id and not target:
            raise ValueError("cancel needs requestId or target='last'")
        url: Optional[str] = None
        if not request_id:
            if target.lower() != "last":
                raise ValueError("cancel target must be 'last' (or pass requestId)")
            found = cls.last_inflight(workspace_dir)
            if not found:
                return {
                    "cancelled": False,
                    "requestId": None,
                    "reason": "no OUMV request is in flight for this workspace",
                }
            request_id, url = found
        else:
            url = cls._inflight_url(workspace_dir, request_id)
        params: Dict[str, Any] = {"requestId": request_id}
        if not url:
            url = cls._resolve_client_url(runtime=runtime, workspace_dir=workspace_dir)
        try:
            res = cls._rpc_call(url, "oumv/cancel", params)
        except OUMVRpcError as e:
            if not _is_method_missing(e):
                raise
            raise OUMVUnsupportedMethodError(str(e), code=e.code)
        if isinstance(res, dict):
            res.setdefault("requestId", request_id)
            if "evidence" not in res:
                res["evidence"] = {"provenance": "runtime", "confidence": "confirmed", "sourceAdapter": "live-devserver"}
        return res

    @classmethod
    def cancel_inflight(cls, request_id: str) -> Optional[Any]:
        """Forwards `oumv/cancel` for `request_id` if it is in flight in any workspace.

        Used by the MCP transport when the client sends `notifications/cancelled`
        (or a call times out): the transport knows the requestId it assigned, not
        the workspace key. Returns the runtime's answer, or None when nothing with
        that id is in flight (the call never reached a runtime). Never raises.
        """
        rid = str(request_id or "").strip()
        if not rid:
            return None
        with _INFLIGHT_LOCK:
            url = next((per_ws[rid]["url"] for per_ws in _INFLIGHT.values() if rid in per_ws), None)
        if not url:
            return None
        try:
            return cls._rpc_call(url, "oumv/cancel", {"requestId": rid})
        except Exception:
            return None

    @classmethod
    def inflight(cls, workspace_dir: Optional[str] = None) -> List[Dict[str, Any]]:
        """In-flight requests of this workspace, oldest first (snapshot)."""
        key = cls._ws_key(workspace_dir)
        with _INFLIGHT_LOCK:
            return [
                {"requestId": rid, "url": e["url"], "method": e["method"], "startedAt": e["startedAt"]}
                for rid, e in _INFLIGHT.get(key, {}).items()
            ]

    @classmethod
    def last_inflight(cls, workspace_dir: Optional[str] = None) -> Optional[Tuple[str, str]]:
        """(requestId, url) of the most recent in-flight request, or None."""
        items = cls.inflight(workspace_dir)
        if not items:
            return None
        return items[-1]["requestId"], items[-1]["url"]

    @classmethod
    def _inflight_url(cls, workspace_dir: Optional[str], request_id: str) -> Optional[str]:
        with _INFLIGHT_LOCK:
            entry = _INFLIGHT.get(cls._ws_key(workspace_dir), {}).get(request_id)
            return entry["url"] if entry else None

    @staticmethod
    def _hash_version(abs_path: str) -> Optional[str]:
        import hashlib as _hashlib
        if not os.path.isfile(abs_path):
            return None
        with open(abs_path, "rb") as f:
            return "sha256:" + _hashlib.sha256(f.read()).hexdigest()

    @classmethod
    def diagnose(
        cls,
        target: Optional[str] = None,
        workspace_dir: Optional[str] = None,
        max_tokens: int = 900,
    ) -> Dict[str, Any]:
        """1-call Runtime Root-Cause Diagnose packet (<= 900 tokens).

        Correlates L4 runtime traces across frontend/backend by W3C
        `traceparent`, collects errors / HTTP >= 400 responses, and pairs with
        static `understand(causality)` in one compact response.
        """
        from tokensafe.tokenizer import count_tokens
        ws = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
        packet: Dict[str, Any] = {
            "workspace": ws,
            "target": target,
            "errors": [],
            "correlatedTraces": [],
            "causality": None,
        }
        try:
            obs = cls.observe(level="L4", target=target, workspace_dir=ws)
            traces: List[Any] = []
            if isinstance(obs, dict):
                traces = obs.get("traces") or (obs.get("data") or {}).get("traces") or []
                if not traces and isinstance(obs.get("payload"), dict):
                    traces = obs["payload"].get("traces") or []
            by_tp: Dict[str, List[Dict[str, Any]]] = {}
            for tr in traces:
                if not isinstance(tr, dict):
                    continue
                status = tr.get("status") or tr.get("statusCode") or 0
                if tr.get("error") or (isinstance(status, int) and status >= 400):
                    packet["errors"].append({
                        "url": tr.get("url") or tr.get("path"),
                        "status": status,
                        "error": str(tr.get("error") or "")[:160],
                        "traceparent": tr.get("traceparent"),
                    })
                tp = str(tr.get("traceparent") or "").strip()
                if tp:
                    by_tp.setdefault(tp, []).append({
                        "url": tr.get("url") or tr.get("path"),
                        "status": status,
                        "source": tr.get("source") or tr.get("layer") or "runtime",
                    })
            for tp, items in list(by_tp.items())[:5]:
                if len(items) >= 2:
                    packet["correlatedTraces"].append({"traceparent": tp, "hops": items[:4]})
        except Exception as exc:
            packet["observeNote"] = str(exc)[:140]
        if target:
            try:
                packet["causality"] = cls.understand(query="causality", target=target, workspace_dir=ws)
            except Exception as exc:
                packet["causalityNote"] = str(exc)[:140]
        packet["errors"] = packet["errors"][:5]
        # Bound packet size strictly
        while count_tokens(json.dumps(packet, ensure_ascii=False)) > max_tokens:
            if packet["causality"] not in (None, {"truncated": True}):
                packet["causality"] = {"truncated": True}
            elif len(packet["errors"]) > 2:
                packet["errors"].pop()
            elif packet["correlatedTraces"]:
                packet["correlatedTraces"].pop()
            else:
                break
        return packet
