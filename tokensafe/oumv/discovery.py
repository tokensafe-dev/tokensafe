"""Runtime discovery, liveness probing, descriptor trust, and service registry mixin."""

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


class _OUMVDiscoveryMixin(_OUMVMixinBase):
    """Runtime discovery, liveness probing, descriptor trust, and service registry mixin."""

    @classmethod
    def _is_port_open(cls, host: str, port: int, timeout: Optional[float] = None, use_cache: bool = True) -> bool:
        """Cheap TCP liveness check with a short TTL cache (never raises)."""
        key = (host or "127.0.0.1", int(port))
        now = time.time()
        if use_cache:
            hit = cls._port_liveness.get(key)
            if hit and (now - hit[0]) < cls._PORT_TTL_SEC:
                return hit[1]
        alive = False
        try:
            with socket.create_connection(key, timeout=timeout or cls._PORT_PROBE_TIMEOUT):
                alive = True
        except OSError:
            alive = False
        # Bound and lock port-liveness cache so concurrent probes never race or grow forever.
        with cls._states_lock:
            if len(cls._port_liveness) > 256:
                oldest = sorted(cls._port_liveness.items(), key=lambda kv: kv[1][0])[:64]
                for ok_k, _ in oldest:
                    cls._port_liveness.pop(ok_k, None)
            cls._port_liveness[key] = (now, alive)
        return alive

    @classmethod
    def _is_url_live(cls, url: Optional[str]) -> bool:
        """True when a runtime URL's port accepts connections (port-less URLs are trusted)."""
        if not url:
            return False
        try:
            parsed = urllib.parse.urlparse(url)
            port = parsed.port
        except ValueError:
            return False
        except Exception:
            return True
        if not port:
            return True
        return cls._is_port_open(parsed.hostname or "127.0.0.1", int(port))

    @classmethod
    def _ws_key(cls, workspace_dir: Optional[str] = None) -> str:
        """Canonical per-workspace cache key (realpath'd, never empty)."""
        base = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
        return os.path.realpath(os.path.abspath(base))

    @classmethod
    def _state_for(cls, workspace_dir: Optional[str] = None) -> Dict[str, Any]:
        """Per-workspace endpoint state: {"fe", "be", "last_scan"}."""
        key = cls._ws_key(workspace_dir)
        with cls._states_lock:
            st = cls._workspace_states.setdefault(key, {"fe": None, "be": None, "services": {}, "last_scan": 0.0})
            st.setdefault("services", {})
            return st

    @classmethod
    def _states_snapshot(cls) -> List[Tuple[str, Dict[str, Any]]]:
        """(ws key, state) pairs, copied under the lock so callers may iterate."""
        with cls._states_lock:
            return list(cls._workspace_states.items())

    @classmethod
    def _drop_stale_descriptor_endpoints(cls, workspace_dir: Optional[str] = None) -> List[Dict[str, Any]]:
        """Clears descriptor-sourced endpoints whose port no longer listens.

        A descriptor is a hint written by the dev server; after a crash it keeps
        pointing at a dead (or reused) port and every consumer would report CONNECTED.
        Without a workspace_dir, every cached workspace is checked; with one, only
        that root's state is touched (and its drops reported to the caller).
        Returns the dropped entries so callers can explain the downgrade.
        """
        dropped: List[Dict[str, Any]] = []
        if workspace_dir is not None:
            states = [cls._state_for(workspace_dir)]
        elif cls._workspace_states:
            states = [st for _key, st in cls._states_snapshot()]
        else:
            states = [cls._state_for(None)]
        for st in states:
            for slot in ("fe", "be"):
                entry = st.get(slot)
                # Probe-discovered endpoints die too: only descriptor entries used to
                # be checked, so a stopped dev server stayed "connected" for the life
                # of the process and every write failed instead of going offline.
                if entry:
                    url = entry.get("url")
                    if url and not cls._is_url_live(url):
                        dropped.append(entry)
                        st[slot] = None
        return dropped

    @classmethod
    def _disconnect_endpoint(cls, url: Optional[str], token: Optional[str] = None) -> None:
        """Best-effort session close before an endpoint is dropped or the process exits."""
        if not url:
            return
        try:
            handshake = cls._handshake(url, token)
            session_id = (handshake or {}).get("sessionId")
            if isinstance(session_id, str) and session_id:
                cls._rpc_call(url, "oumv/disconnect", {"sessionId": session_id}, timeout=1.0, token=token)
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)

    @classmethod
    def shutdown(cls) -> None:
        """Close every known live runtime session (process-exit hook)."""
        seen = set()
        for _key, st in cls._states_snapshot():
            for slot in ("fe", "be"):
                entry = st.get(slot)
                if not isinstance(entry, dict):
                    continue
                url = entry.get("url")
                if not url or url in seen:
                    continue
                seen.add(url)
                if cls._is_url_live(url):
                    cls._disconnect_endpoint(url, entry.get("authToken") or entry.get("sessionToken"))
        _KEEP_ALIVE_POOL.close_all()

    @classmethod
    def _forget_endpoint(cls, url: Optional[str]) -> None:
        """Drops every cached endpoint at `url` (it refused a connection)."""
        if not url:
            return
        cls._disconnect_endpoint(url)
        for _key, st in cls._states_snapshot():
            for slot in ("fe", "be"):
                entry = st.get(slot)
                if entry and entry.get("url") == url:
                    st[slot] = None
            svcs = st.get("services")
            if isinstance(svcs, dict):
                for sname, sentry in list(svcs.items()):
                    if isinstance(sentry, dict) and sentry.get("url") == url:
                        svcs.pop(sname, None)
        with cls._handshake_cache_lock:
            for hk in [k for k in list(getattr(cls, "_handshake_cache", {})) if isinstance(k, tuple) and k and k[0] == url]:
                cls._handshake_cache.pop(hk, None)
        with cls._states_lock:
            try:
                parsed = urllib.parse.urlparse(url)
                if parsed.port:
                    cls._port_liveness.pop((parsed.hostname or "127.0.0.1", int(parsed.port)), None)
            except ValueError:
                pass

    @classmethod
    def get_endpoints(cls, workspace_dir: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Returns (frontend_endpoint, backend_endpoint) for the given workspace root.

        Each root has its own scan timestamp and endpoint pair; a scan performed for
        root A never satisfies root B's discovery.
        """
        st = cls._state_for(workspace_dir)
        now = time.time()
        if now - st["last_scan"] > cls._SCAN_INTERVAL_SEC:
            cls.scan(workspace_dir=workspace_dir)
        elif not st["fe"] and not st["be"]:
            # Negative result cached: without a runtime, every call used to
            # re-probe all 14 well-known URLs. Until the interval passes only
            # the cheap descriptor files are re-read, so a dev server that
            # writes its runtime.json is still picked up at once.
            ws = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
            cls._check_workspace_runtime_files(ws, st)
        cls._drop_stale_descriptor_endpoints(workspace_dir)
        return st["fe"], st["be"]

    @classmethod
    def scan(cls, workspace_dir: Optional[str] = None):
        """Scans workspace runtime lockfiles and local ports in parallel."""
        ws = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
        st = cls._state_for(ws)
        st["stale"] = []
        st["last_scan"] = time.time()

        # 0. A probe-found endpoint is re-confirmed on every scan: its port may now
        # belong to another checkout's dev server (or to nothing OUMV at all).
        for slot in ("fe", "be"):
            entry = st.get(slot)
            if entry and entry.get("source") != "descriptor":
                handshake = cls._handshake(entry.get("url"), entry.get("authToken") or entry.get("sessionToken"))
                if handshake is None or not cls._probed_runtime_belongs_to(handshake, entry["url"], ws):
                    st[slot] = None

        # 1. Check workspace runtime files (.tokensafe/runtime.json or .oumv/runtime.json)
        cls._check_workspace_runtime_files(ws, st)

        # 2. Parallel candidate probe for remaining missing endpoints
        env_fe = os.environ.get("TOKENSAFE_FRONTEND_URL")
        fe_candidates = [
            *( [env_fe] if env_fe else [] ),
            "http://localhost:5173/__oumv/rpc",
            "http://localhost:5173/__tokensafe_ui/rpc",
            "http://localhost:5173/__agent_dom/rpc",
            "http://localhost:3000/__oumv/rpc",
            "http://localhost:3000/__tokensafe_ui/rpc",
            "http://localhost:4173/__oumv/rpc",
            "http://localhost:5174/__oumv/rpc",
            "http://localhost:8081/__oumv/rpc",
        ]

        env_be = os.environ.get("TOKENSAFE_BACKEND_URL")
        be_candidates = [
            *( [env_be] if env_be else [] ),
            "http://localhost:8080/__oumv/rpc",
            "http://localhost:8000/__oumv/rpc",
            "http://localhost:3000/__oumv/rpc",
            "http://localhost:3001/__oumv/rpc",
            "http://localhost:5000/__oumv/rpc",
            "http://localhost:9000/__oumv/rpc",
            "http://localhost:4000/__oumv/rpc",
        ]

        skip_fe_probe = False
        skip_be_probe = False
        try:
            from tokensafe.retrofit import detect_project_stack_cached
            stack = detect_project_stack_cached(ws)
            has_fe = bool(stack.get("frontend"))
            has_be = bool(stack.get("backend"))
            if st.get("fe") and has_fe and not has_be and not env_be:
                skip_be_probe = True
            if st.get("be") and has_be and not has_fe and not env_fe:
                skip_fe_probe = True
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)

        with ThreadPoolExecutor(max_workers=6) as executor:
            future_fe = executor.submit(cls._probe_candidates, fe_candidates, "frontend", ws) if (not st["fe"] and not skip_fe_probe) else None
            future_be = executor.submit(cls._probe_candidates, be_candidates, "backend", ws) if (not st["be"] and not skip_be_probe) else None

            if future_fe:
                found_fe = future_fe.result()
                if found_fe:
                    st["fe"] = found_fe
            if future_be:
                found_be = future_be.result()
                if found_be:
                    st["be"] = found_be


    @classmethod
    def _tcp_open_ports(cls, urls: Sequence[str], timeout: float = 0.05) -> Set[Tuple[str, int]]:
        """Parallel 50ms TCP precheck over deduplicated (host, port) targets."""
        targets: Dict[Tuple[str, int], Tuple[str, int]] = {}
        for url in urls:
            try:
                parsed = urllib.parse.urlparse(str(url or ""))
                if not parsed.port:
                    continue
                hp = ((parsed.hostname or "127.0.0.1"), int(parsed.port))
                targets[hp] = hp
            except ValueError:
                continue
        if not targets:
            return set()
        open_set: Set[Tuple[str, int]] = set()
        with ThreadPoolExecutor(max_workers=min(8, len(targets))) as ex:
            futs = {
                ex.submit(cls._is_port_open, host, port, timeout, False): (host, port)
                for host, port in targets.values()
            }
            for fut in as_completed(futs):
                hp = futs[fut]
                try:
                    if fut.result():
                        open_set.add(hp)
                except Exception as _ts_exc:
                    _ts_record_swallowed('oumv_gateway', _ts_exc)
        return open_set

    @classmethod
    def _probe_candidates(cls, urls: List[str], kind: str, workspace_dir: Optional[str] = None) -> Optional[Dict[str, Any]]:
        # Fast-path filter: only send HTTP handshakes to listening TCP ports
        # when neither _RPC_OPENER nor _handshake/_rpc_call/_rpc_send is monkeypatched in tests.
        unpatched_net = (
            current_rpc_opener() is _DEFAULT_RPC_OPENER
            and not _is_rpc_method_patched(cls, "_handshake")
            and not _is_rpc_method_patched(cls, "_rpc_call")
            and not _is_rpc_method_patched(cls, "_rpc_send")
            and os.environ.get("TOKENSAFE_OUMV_SKIP_TCP_PRECHECK") != "1"
        )
        candidate_urls = list(urls)
        if unpatched_net and candidate_urls:
            open_hp = cls._tcp_open_ports(candidate_urls, timeout=cls._PORT_PROBE_TIMEOUT)
            filtered: List[str] = []
            for u in candidate_urls:
                try:
                    p = urllib.parse.urlparse(u)
                    if not p.port or ((p.hostname or "127.0.0.1"), int(p.port)) in open_hp:
                        filtered.append(u)
                except ValueError:
                    continue
            candidate_urls = filtered
            if not candidate_urls:
                return None

        # A runtime TokenSafe spawned for this root answers only with its token.
        token = oumv_home.read_session_token(workspace_dir, kind)
        for url in candidate_urls:
            res = cls._handshake(url, token)
            used_token = token
            if res is None and token and cls._is_url_live(url):
                # A runtime not launched by TokenSafe has its own (or no) token.
                res = cls._handshake(url)
                used_token = None
            if res is None:
                continue
            if workspace_dir is not None and not cls._probed_runtime_belongs_to(res, url, workspace_dir):
                continue
            raw_info = res.get("runtimeInfo")
            info: Dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
            return {
                "kind": kind,
                "name": info.get("name", f"{kind}-runtime"),
                "version": info.get("version", "1.0.0"),
                "url": url,
                "sessionToken": used_token,
            # Wire 1.11.0 canonical name; the legacy key stays for one MINOR.
            "authToken": used_token,
                "healthy": True,
                "source": "probe",
                "capabilities": cls._caps_from_handshake(res),
            }
        return None

    @classmethod
    def _probed_runtime_belongs_to(cls, handshake: Dict[str, Any], url: str, workspace_dir: str) -> bool:
        """Whether a runtime found by a well-known-port probe may serve `workspace_dir`."""
        want = cls._ws_key(workspace_dir)
        raw_info = handshake.get("runtimeInfo")
        info: Dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
        reported = None
        for src in (info, handshake):
            for key in ("workspaceRoot", "root", "cwd"):
                val = src.get(key) if isinstance(src, dict) else None
                if isinstance(val, str) and val.strip():
                    reported = val.strip()
                    break
            if reported:
                break
        if reported:
            try:
                return os.path.realpath(os.path.abspath(reported)) == want
            except Exception:
                return False

        want_id = hashlib.sha256(want.encode("utf-8")).hexdigest()[:16]
        reported_id = info.get("workspaceId") or handshake.get("workspaceId")
        if isinstance(reported_id, str) and reported_id.strip():
            return reported_id.strip().lower().startswith(want_id.lower()) or want_id.lower().startswith(reported_id.strip().lower())

        def _host_port(u: Optional[str]) -> Optional[Tuple[str, Optional[int]]]:
            if not u:
                return None
            try:
                p = urllib.parse.urlsplit(str(u))
                host = (p.hostname or "").lower()
                if host in ("127.0.0.1", "::1", "0.0.0.0"):
                    host = "localhost"
                return (host, p.port)
            except ValueError:
                return None

        target_hp = _host_port(url)
        matched_self = False
        for ws_key, st in cls._states_snapshot():
            for slot in ("fe", "be"):
                entry = st.get(slot)
                if not entry:
                    continue
                entry_url = entry.get("url")
                if entry_url == url or (target_hp and _host_port(entry_url) == target_hp):
                    if ws_key == want:
                        matched_self = True
                    else:
                        return False
        if matched_self:
            return True

        # Check persisted global runtime descriptors so one checkout never
        # hijacks a port owned by another checkout's dev server.
        tokensafe_home = os.environ.get("TOKENSAFE_HOME") or os.path.expanduser("~/.tokensafe")
        runtimes_dir = os.path.join(tokensafe_home, "runtimes")
        if target_hp and os.path.isdir(runtimes_dir):
            try:
                for fname in os.listdir(runtimes_dir):
                    if not fname.endswith(".json"):
                        continue
                    fpath = os.path.join(runtimes_dir, fname)
                    try:
                        with open(fpath, "r", encoding="utf-8") as fh:
                            ddata = json.load(fh)
                    except Exception as _ts_exc:
                        _ts_record_swallowed('oumv_gateway', _ts_exc)
                        continue
                    if not isinstance(ddata, dict):
                        continue
                    rec = cls._descriptor_workspace_root(ddata)
                    rec_key = cls._ws_key(rec) if rec else ""
                    for prof in ("frontend", "backend"):
                        purl = (ddata.get(prof) or {}).get("url") if isinstance(ddata.get(prof), dict) else None
                        if _host_port(purl) == target_hp:
                            if rec_key and rec_key != want:
                                return False
                            if rec_key == want and cls._descriptor_path_is_trusted(fpath, want):
                                return True
            except OSError:
                pass

        return str(os.environ.get("TOKENSAFE_OUMV_ALLOW_UNBOUND_PROBE") or "").strip().lower() in ("1", "true", "yes")

    @classmethod
    def _runtime_is_reachable(cls, url: Optional[str], token: Optional[str] = None) -> bool:
        """True when a live OUMV runtime answers a handshake at `url`."""
        return cls._handshake(url, token) is not None

    @classmethod
    def register_service(
        cls,
        name: str,
        url: str,
        role: str = "backend",
        workspace_dir: Optional[str] = None,
        auth_token: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Registers a named service in the multi-service OUMV registry (TS-INT-01)."""
        svc_name = str(name or "").strip()
        if not svc_name or not url:
            raise ValueError("service name and url are required")
        st = cls._state_for(workspace_dir)
        entry: Dict[str, Any] = {
            "name": svc_name,
            "role": role,
            "url": url,
            "source": "registered",
            "workspaceRoot": cls._ws_key(workspace_dir),
        }
        if auth_token:
            entry["authToken"] = auth_token
        if meta:
            entry["meta"] = dict(meta)
        st.setdefault("services", {})[svc_name] = entry
        if role == "frontend" and not st.get("fe"):
            st["fe"] = entry
        elif role == "backend" and not st.get("be"):
            st["be"] = entry
        return entry

    @classmethod
    def list_services(cls, workspace_dir: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        """Returns all known named services (fe, be, descriptor services[], env TOKENSAFE_SERVICES)."""
        st = cls._state_for(workspace_dir)
        svcs: Dict[str, Dict[str, Any]] = dict(st.get("services") or {})
        if st.get("fe"):
            svcs.setdefault(str(st["fe"].get("name") or "frontend"), st["fe"])
        if st.get("be"):
            svcs.setdefault(str(st["be"].get("name") or "backend"), st["be"])
        raw_env = os.environ.get("TOKENSAFE_SERVICES", "").strip()
        if raw_env:
            if raw_env.startswith("[") or raw_env.startswith("{"):
                try:
                    parsed = json.loads(raw_env)
                    items = parsed.items() if isinstance(parsed, dict) else [(x.get("name"), x) for x in parsed if isinstance(x, dict)]
                    for k, v in items:
                        if not k:
                            continue
                        if isinstance(v, str):
                            svcs.setdefault(str(k), {"name": str(k), "role": "backend", "url": v, "source": "env"})
                        elif isinstance(v, dict) and v.get("url"):
                            svcs.setdefault(str(k), {"name": str(k), "role": str(v.get("role") or "backend"), "url": str(v["url"]), "source": "env"})
                except ValueError:
                    pass
            else:
                for part in raw_env.split(","):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        k, v = k.strip(), v.strip()
                        if k and v:
                            svcs.setdefault(k, {"name": k, "role": "backend", "url": v, "source": "env"})
        return svcs

    @classmethod
    def get_service(cls, name: str, workspace_dir: Optional[str] = None) -> Optional[Dict[str, Any]]:
        return cls.list_services(workspace_dir=workspace_dir).get(name)

    @classmethod
    def _resolve_client_url(cls, runtime: str = "auto", target: Optional[str] = None, workspace_dir: Optional[str] = None) -> str:
        fe, be = cls.get_endpoints(workspace_dir=workspace_dir)

        if runtime and runtime.startswith("service:"):
            svc_name = runtime.split(":", 1)[1].strip()
            svc = cls.get_service(svc_name, workspace_dir=workspace_dir)
            if not svc or not svc.get("url"):
                raise RuntimeError(f"Named OUMV service '{svc_name}' not found in registry")
            return svc["url"]
        if runtime == "frontend":
            if not fe:
                raise RuntimeError("No active frontend runtime detected on ports 5173/3000")
            return fe["url"]
        elif runtime == "backend":
            if not be:
                raise RuntimeError("No active backend runtime detected on ports 8080/8000")
            return be["url"]

        # Auto detection based on target (string hints avoid uncached full-repo stack walks).
        if target:
            # Frontend files first: an absolute `/…/App.tsx` starts with "/" too.
            if target.endswith((".tsx", ".jsx", ".vue", ".svelte")) and fe:
                return fe["url"]
            # Backend hints: HTTP method prefixes, API paths, SQL, handlers
            if any(target.startswith(m) for m in ["GET ", "POST ", "PUT ", "DELETE ", "PATCH "]) or "/api/" in target or target.startswith("/"):
                if be:
                    return be["url"]
            # Frontend hints: DOM selectors (#, .), components (<, JSX, Tab)
            if any(target.startswith(c) for c in ["#", ".", "[", "button", "input"]) or target.startswith("<"):
                if fe:
                    return fe["url"]

        # Default fallback: backend if exists else frontend
        if be:
            return be["url"]
        if fe:
            return fe["url"]
        raise RuntimeError("No live OUMV runtime (Frontend or Backend) detected in workspace.")

    @classmethod
    def _runtime_marker_path(cls, workspace_dir: Optional[str] = None) -> str:
        from tokensafe.paths import resolve_data_dir
        ws = os.path.realpath(os.path.abspath(resolve_workspace(workspace_dir)))
        ws_id = hashlib.sha256(ws.encode("utf-8")).hexdigest()[:16]
        return os.path.join(resolve_data_dir(), f".oumv_used_{ws_id}")

    @classmethod
    def mark_oumv_used(cls, workspace_dir: Optional[str] = None) -> None:
        try:
            marker = cls._runtime_marker_path(workspace_dir)
            os.makedirs(os.path.dirname(marker), exist_ok=True)
            with open(marker, "w", encoding="utf-8") as f:
                f.write(str(time.time()))
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)

    @classmethod
    def was_recently_used(cls, workspace_dir: Optional[str] = None, max_age_sec: float = 1800.0) -> bool:
        try:
            marker = cls._runtime_marker_path(workspace_dir)
            if not os.path.isfile(marker):
                return False
            return (time.time() - os.path.getmtime(marker)) < max_age_sec
        except Exception:
            return False

    @classmethod
    def get_live_ports(cls, workspace_dir: Optional[str] = None) -> List[int]:
        """Ports from OUMV runtime descriptors that are fresh AND actually listening.

        Guards that hard-block raw curl rely on this list, so a descriptor left behind
        by a crashed dev server (or a port later reused by another process) must not
        count as a live runtime.
        """
        ws = workspace_dir or get_active_workspace_via_facade()
        if not ws:
            return []
        now = time.time()
        ports: List[int] = []
        allow_remote = _remote_runtimes_allowed()
        candidates: List[Tuple[str, str]] = [
            (cls.global_runtime_file(ws), ws),
            (os.path.join(ws, ".tokensafe", "runtime.json"), ws),
            (os.path.join(ws, ".oumv", "runtime.json"), ws),
        ]
        for child in cls._child_runtime_files(ws):
            try:
                with open(child, "r", encoding="utf-8") as cf:
                    cdata = json.load(cf)
                croot = cls._descriptor_workspace_root(cdata if isinstance(cdata, dict) else {})
                if croot:
                    candidates.append((child, croot))
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)
        seen_paths: set = set()
        for lp, trust_root in candidates:
            if lp in seen_paths or not os.path.isfile(lp) or not cls._descriptor_path_is_trusted(lp, trust_root):
                continue
            seen_paths.add(lp)
            try:
                if (now - os.path.getmtime(lp)) > cls._DESCRIPTOR_MAX_AGE_SEC:
                    continue
                with open(lp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for sec in ("frontend", "backend"):
                    url = (data.get(sec) or {}).get("url")
                    if not url or (not allow_remote and not _is_loopback_url(url)):
                        continue
                    parsed = urllib.parse.urlparse(url)
                    if not parsed.port:
                        continue
                    port = int(parsed.port)
                    if port in ports:
                        continue
                    if cls._is_port_open(parsed.hostname or "127.0.0.1", port):
                        ports.append(port)
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)
        return ports
