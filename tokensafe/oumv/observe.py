"""OUMV status, observe, brief, understand, graph, and index mixin."""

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


class _OUMVObserveMixin(_OUMVMixinBase):
    """OUMV status, observe, brief, understand, graph, and index mixin."""

    @classmethod
    def status(cls, workspace_dir: Optional[str] = None, warm_graph: bool = True,
               verbose: bool = False, mark_used: bool = True) -> Dict[str, Any]:
        # Session-start hooks call status() to render the live line; that is not
        # a code read/edit, so it must not silence the one-shot read/edit
        # advisory for the next 30 minutes (mark_used=False). An agent-initiated
        # oumv status keeps marking.
        if mark_used:
            cls.mark_oumv_used(workspace_dir)
        ws = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
        # A container ("folder of repos") is not a project: warming its graph
        # would crawl every child repo at once, and the first commit is never the
        # container. Report the child verdicts instead (see `repos` below).
        container = False
        if ws:
            try:
                from tokensafe.paths import is_project_root
                container = not is_project_root(ws)
            except Exception:
                container = False
        cls.scan(workspace_dir=ws)
        # A descriptor whose port is closed must not be reported as a live runtime.
        dropped = cls._drop_stale_descriptor_endpoints(ws)
        st = cls._state_for(ws)
        fe, be = st["fe"], st["be"]

        # Out-of-the-box stack detection
        stack_info = {}
        from tokensafe.stack_summary import compact_detected_stack
        try:
            from tokensafe.retrofit import detect_project_stack_cached
            stack_info = detect_project_stack_cached(ws)
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)

        fe_stack = stack_info.get("frontend") or {}
        be_stack = stack_info.get("backend") or {}
        fe_detected, be_detected = bool(fe_stack), bool(be_stack)

        def _role_block(connected: Optional[Dict[str, Any]], stack: Dict[str, Any]) -> Dict[str, Any]:
            if connected:
                _secret_keys = ("sessionToken", "authToken", "session_token", "auth_token")
                has_tok = any(connected.get(k) for k in _secret_keys)
                block = {k: v for k, v in connected.items() if k not in _secret_keys}
                if has_tok:
                    block["authenticated"] = True
                block["status"] = "LIVE"
                block.setdefault("tip", "Live DevServer connected.")
                return block
            if not stack:
                return {"status": "NOT_DETECTED"}
            supported = bool(stack.get("oumv_supported", True))
            if not supported:
                return {
                    "status": "UNSUPPORTED",
                    "framework": stack.get("framework", "node"),
                    "provider": stack.get("provider", "node"),
                    "tip": (f"No live runtime adapter for {stack.get('framework', 'this stack')} yet; "
                            "static brief/observe/understand/graph/index still work."),
                }
            return {
                "status": "STATIC_SUPPORTED",
                "framework": stack.get("framework", "None"),
                "provider": stack.get("provider"),
                "tip": ("Static OUMV works offline: brief/observe/understand/graph/index. "
                        "Run 'tokensafe dev' only for live DOM/state."),
            }

        if fe or be:
            overall = "LIVE"
        elif any(bool((stack_info.get(kind) or {}).get("oumv_supported", True))
                 for kind in ("frontend", "backend")) and (fe_detected or be_detected):
            overall = "STATIC_READY"
        elif fe_detected or be_detected:
            overall = "STATIC_ONLY"
        else:
            overall = "NO_STACK"

        result: Dict[str, Any] = {
            "mode": "OUT_OF_THE_BOX_HYBRID",
            "status": overall,
            "live": {"frontend": bool(fe), "backend": bool(be)},
            "static": {
                "ready": True,
                "actions": ["brief", "observe", "understand", "graph", "index"],
            },
            "next": "oumv(action='brief', target='<file|symbol>')",
            "frontend": _role_block(fe, fe_stack),
            "backend": _role_block(be, be_stack),
            "adapters": cls._adapter_lifecycle(stack_info, fe, be),
            "staticIntelligence": "ACTIVE (L0/L1/L2 AST observation & cross-stack linking ready)",
            # Actionable rows verbatim; tooling/library packages folded into one
            # line per role (the full list stays in detect_project_stack).
            "detectedStack": {
                k: v for k, v in compact_detected_stack(stack_info).items()
                if k not in ("workspace", "frontend", "backend")
            },
            "workspace": ws,
        }
        # A folder of repositories is the common multi-root shape (hosts report
        # one root). status() on it must answer "which repos are OUMV-ready?",
        # not "no stack detected".
        packages = [
            p for p in (stack_info.get("packages") or [])
            if isinstance(p, dict) and str(p.get("role") or "") in ("frontend", "backend")
        ]
        if container and len(packages) >= 2:
            result["container"] = True
            result["repos"] = [
                {
                    "name": os.path.basename(str(p.get("path") or "")) or str(p.get("path") or ""),
                    "path": p.get("path"),
                    "provider": p.get("provider"),
                    "framework": p.get("framework"),
                    "oumvSupported": bool(p.get("oumvSupported")),
                }
                for p in packages[:12]
            ]
        if dropped:
            result["staleRuntimes"] = [
                {
                    "kind": d.get("kind"),
                    "url": d.get("url"),
                    "reason": "runtime descriptor present but its port is closed (crashed dev server?)",
                }
                for d in dropped
            ]
        # Descriptors rejected by the scan (corrupt file, expired TTL, no live
        # handshake) are reported too, so the downgrade is visible and explained.
        recorded_stale = list(st.get("stale") or [])
        if recorded_stale:
            result["staleRuntimes"] = result.get("staleRuntimes", []) + recorded_stale
        # A cold AST crawl costs ~15 s on a large monorepo. Start it now, in the
        # background, so the first repo_map/observe/mutate call finds it warm.
        # Short-lived hooks pass warm_graph=False: the interpreter waits for the
        # crawl thread at exit, so warming there costs the same seconds.
        if warm_graph and not container:
            try:
                from tokensafe.graph_engine import GraphEngine
                GraphEngine.warm_async(ws)
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)
        if not verbose:
            # The full adapter contract (capabilities, technology, security) is
            # ~150 lines of matrix. Agents read it once to learn the stack, then
            # every later status pays for it again; keep the verdict and hide
            # the contract behind verbose=True.
            result["adapters"] = [
                {
                    "profile": item.get("profile"),
                    "adapter": item.get("adapter"),
                    "status": item.get("status"),
                    "effective": item.get("effective"),
                    "staticFallback": item.get("effective") in ("supported", "partial"),
                    "detail": ((item.get("lifecycle") or {}).get("health") or {}).get("detail"),
                    "lifecycle": {
                        "state": (item.get("lifecycle") or {}).get("state"),
                        "health": {
                            "status": ((item.get("lifecycle") or {}).get("health") or {}).get("status"),
                        },
                    },
                }
                for item in (result.get("adapters") or [])
            ]
        return result

    @staticmethod
    def _adapter_lifecycle(stack_info: Dict[str, Any], fe: Optional[Dict[str, Any]], be: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Per-adapter readiness per the OUMV Adapter Contract (schemas/adapter.json).

        Every entry carries ONE machine-readable readiness verdict (`status`, mirrored
        by `effective`): active > supported > partial > planned > unsupported. A runtime
        that answers UNSUPPORTED for a detected stack can no longer be reported as a
        `ready` adapter from the catalog at the same time.
        """
        adapters: List[Dict[str, Any]] = []
        fe_info = stack_info.get("frontend") or {}
        be_info = stack_info.get("backend") or {}
        fe_detected = bool(fe_info)
        be_detected = bool(be_info)
        if not fe_detected and not be_detected:
            return adapters

        try:
            from tokensafe.retrofit import get_adapters_catalog
            catalog = get_adapters_catalog()
        except Exception:
            catalog = []

        def _find_adapter(profile: str, provider: Optional[str]) -> Dict[str, Any]:
            """Exact catalog match only — never substitute a ready adapter of the same
            profile for a different provider (that is how planned stacks looked ready)."""
            if provider:
                for a in catalog:
                    if a.get("id") == f"{profile}/{provider}":
                        return a
            return {}

        def _entry(profile: str, connected: Optional[Dict[str, Any]], detected: bool, info: Dict[str, Any]) -> Dict[str, Any]:
            provider = info.get("provider")
            adapter = _find_adapter(profile, provider)
            catalog_status = adapter.get("status", "planned")
            catalog_ready = catalog_status == "ready"
            exact_match = bool(adapter)
            detection_planned = info.get("status") == "planned" or info.get("oumv_supported") is False

            if connected:
                effective = "active"
            elif not detected:
                effective = "unsupported"
            elif detection_planned or not catalog_ready:
                effective = "planned"
            elif not exact_match:
                # A ready adapter exists for the profile but not for this provider.
                effective = "partial"
            else:
                effective = "supported"

            if effective == "active":
                state, health = "ACTIVE", "healthy"
                detail = f"Live runtime: {(connected or {}).get('name', 'unknown')}"
            elif effective in ("supported", "partial"):
                state, health = "HANDSHAKE", "degraded"
                detail = (
                    f"Detected statically ({info.get('framework', 'unknown')}); runtime offline — "
                    "hybrid static fallback active"
                )
                if effective == "partial":
                    detail += f"; no exact adapter for {profile}/{provider} yet"
            elif effective == "planned":
                state, health = "UNSUPPORTED", "unsupported"
                detail = (
                    f"{f'{profile}/{provider}' if provider else profile} has no implemented OUMV "
                    "runtime adapter yet; static brief/observe/understand/graph/index still work."
                )
            else:
                state, health = "DISCOVER", "unavailable"
                detail = "Not detected in this workspace"

            caps = adapter.get("capabilities") if effective in ("active", "supported", "partial") else []
            return {
                "profile": profile,
                "adapter": adapter.get("id", f"{profile}/{provider or 'unknown'}"),
                "status": effective,
                "effective": effective,
                "catalogStatus": catalog_status,
                "technology": adapter.get("technology"),
                "capabilities": caps,
                "lifecycle": {"state": state, "health": {"status": health, "detail": detail}},
                "security": {
                    "productionFailClosed": True,
                    "workspaceBoundary": True,
                },
            }

        # Only detected profiles get a row: a backend-only repo used to emit a
        # phantom frontend/unknown "unsupported" entry (and vice versa).
        if fe_detected:
            adapters.append(_entry("frontend", fe, True, fe_info))
        if be_detected:
            adapters.append(_entry("backend", be, True, be_info))
        return adapters

    @staticmethod
    def _unsupported_backend_notice(workspace_dir: Optional[str], runtime: str) -> Optional[Dict[str, Any]]:
        if runtime != "backend":
            return None
        ws = workspace_dir or get_active_workspace_via_facade()
        if not ws:
            return None
        try:
            from tokensafe.retrofit import detect_project_stack
            stack = detect_project_stack(ws)
            be = stack.get("backend") or {}
            if be and not be.get("oumv_supported", True):
                fe = stack.get("frontend")
                supported = [f"frontend/{fe['provider']}"] if fe and fe.get("oumv_supported", True) else []
                return {
                    "unsupportedRuntime": f"backend/{be.get('provider', 'node')}",
                    "framework": be.get("framework"),
                    "supportedProfiles": supported,
                    "guidance": (
                        f"OUMV runtime adapter for {be.get('framework', 'Node.js')} is not available yet (planned). "
                        "Static L1 still answers for one file: "
                        "the oumv tool (action='observe', level='L1', path='<file>') returns its symbols, "
                        "file.version (the OCC token) and mutation how-to. "
                        "For source edits use tokensafe:apply_edits, or the oumv tool (action='mutate'; needs Solo) offline "
                        "with that expectedVersion (OCC + syntax guard + backup); "
                        + ("keep using the oumv tool (runtime='frontend') for UI." if supported else "use standard tests for verification.")
                    ),
                }
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)
        return None

    @classmethod
    def _observe_target(cls, target: Optional[str], path: Optional[str], workspace_dir: Optional[str]) -> Optional[str]:
        """`path` is a file to observe, not a second spelling of `workspace_dir`.

        The 2026-11-28 paidz session passed path=<file> and got target:null plus a
        33 KB whole-repo L1 dump: the file path was consumed as a workspace root.
        """
        t = (target or "").strip()
        if t:
            return t
        raw = (path or "").strip()
        if not raw:
            return None
        ws = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
        candidates = [raw] if os.path.isabs(raw) else [os.path.join(ws, raw), raw]
        for cand in candidates:
            if os.path.isfile(cand):
                try:
                    return os.path.relpath(os.path.abspath(cand), os.path.abspath(ws)).replace(os.sep, "/")
                except ValueError:
                    return os.path.basename(cand)
        return None

    @classmethod
    @_tracks_request
    def observe(cls, level: str = "L0", target: Optional[str] = None, runtime: str = "auto",
                workspace_dir: Optional[str] = None, path: Optional[str] = None) -> Any:
        cls.mark_oumv_used(workspace_dir)
        target = cls._observe_target(target, path, workspace_dir)
        fe, be = cls.get_endpoints(workspace_dir=workspace_dir)
        if not fe and not be:
            ws_auto = resolve_workspace(workspace_dir)
            try:
                from tokensafe import dev_supervisor
                if dev_supervisor.ensure_live_runtime(ws_auto, wait_sec=3.0).get("state") == "live":
                    fe, be = cls.get_endpoints(workspace_dir=ws_auto)
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)
        if runtime == "backend" and not be:
            notice = cls._unsupported_backend_notice(workspace_dir, runtime)
            if notice:
                from tokensafe.graph_engine import GraphEngine
                ws = resolve_workspace(workspace_dir)
                res = GraphEngine.get_instance(ws).get_static_oumv_slice(level=level, target=target)
                res.update(notice)
                return res

        # Consolidated fullstack L0 pulse (~30 tokens)
        if level.upper() == "L0" and (not target or target == "fullstack") and (runtime in ("auto", "")):
            results: Dict[str, Any] = {"mode": "FULLSTACK_PULSE"}
            if fe:
                try:
                    results["frontend"] = cls._rpc_call(fe["url"], "oumv/observe", {"level": "L0"})
                except Exception as e:
                    results["frontend"] = {"error": str(e)}
            if be:
                try:
                    results["backend"] = cls._rpc_call(be["url"], "oumv/observe", {"level": "L0"})
                except Exception as e:
                    results["backend"] = {"error": str(e)}

            # Out-of-the-box fallback when both are offline
            if not fe and not be:
                from tokensafe.graph_engine import GraphEngine
                ws = resolve_workspace(workspace_dir)
                graph = GraphEngine.get_instance(ws)
                results["staticAnalysis"] = graph.get_static_oumv_slice(level="L0")
                results["tip"] = "DevServers offline — static AST intelligence active out-of-the-box."
            else:
                if not fe:
                    results["frontend"] = {"status": "OFFLINE_STATIC", "tip": "Frontend DevServer offline (using static AST)"}
                if not be:
                    results["backend"] = {"status": "OFFLINE_STATIC", "tip": "Backend DevServer offline (using static AST)"}

            return results

        try:
            url = cls._resolve_client_url(runtime=runtime, target=target, workspace_dir=workspace_dir)
            obs_params: Dict[str, Any] = {"level": level}
            if target is not None:
                obs_params["target"] = target
                obs_params["componentId"] = target
            res = cls._rpc_call(url, "oumv/observe", obs_params)
            if isinstance(res, dict) and "evidence" not in res:
                res["evidence"] = {"provenance": "runtime", "confidence": "confirmed", "sourceAdapter": "live-devserver"}
            return res
        except RuntimeError as exc:
            # Level 1 Static Fallback via GraphEngine
            from tokensafe.graph_engine import GraphEngine
            ws = resolve_workspace(workspace_dir)
            graph = GraphEngine.get_instance(ws)
            res = graph.get_static_oumv_slice(level=level, target=target)
            cls._attach_runtime_error(res, exc)
            return res

    @classmethod
    def _attach_runtime_error(cls, res: Any, exc: BaseException) -> None:
        """A static fallback must say why the live runtime did not answer.

        Only "no runtime at all" is silent; a runtime that answered with an error
        (auth, invalid target, adapter crash) used to be indistinguishable from an
        offline one, so the agent trusted a static answer over a live failure.
        """
        if not isinstance(exc, OUMVRpcError) or not isinstance(res, dict):
            return
        if exc.transport == "refused":
            return  # the dev server is gone; the static answer is the whole story
        res["runtimeError"] = {
            "message": str(exc),
            "code": exc.code,
            "transport": exc.transport,
            "note": "the live runtime failed this call; the answer below is the static fallback",
        }

    @classmethod
    def brief(cls, target: Optional[str] = None, symbol: Optional[str] = None,
              workspace_dir: Optional[str] = None, path: Optional[str] = None,
              verbose: bool = False, mark_used: bool = True) -> Any:
        if mark_used:
            cls.mark_oumv_used(workspace_dir)
        target = cls._observe_target(target, path, workspace_dir)
        from tokensafe.oumv_brief import build_brief
        ws = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
        cache_key = ""
        cached = None
        if not verbose and target:
            abs_target = target if os.path.isabs(target) else os.path.join(ws, target)
            version = cls._hash_version(abs_target) if os.path.isfile(abs_target) else None
            if version:
                rel = os.path.relpath(abs_target, ws)
                cache_key = f"OUMV_BRIEF_V1|{rel}|{version}|{symbol or ''}"
                try:
                    from tokensafe.team_cache import TeamCache
                    raw = TeamCache.get("OUMV_BRIEF", cache_key, timeout=0.45)
                    if raw:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            cached = parsed
                except Exception:
                    cached = None
        result = cached if cached is not None else build_brief(ws, target or "", symbol=symbol, verbose=verbose)
        if cache_key and target and isinstance(result, dict) and result.get("targetResolved") is not False:
            try:
                from tokensafe.team_cache import TeamCache
                from tokensafe.tokenizer import count_tokens
                clean = {k: v for k, v in result.items()
                         if k not in ("workspace", "timestamp", "runtime")}
                payload = json.dumps(clean, ensure_ascii=False)
                if len(payload.encode("utf-8")) <= 262_144:
                    saved = 0
                    abs_target = target if os.path.isabs(target) else os.path.join(ws, target)
                    if os.path.isfile(abs_target):
                        try:
                            with open(abs_target, "r", encoding="utf-8", errors="replace") as handle:
                                saved = max(0, count_tokens(handle.read()) - count_tokens(payload))
                        except Exception:
                            saved = 0
                    TeamCache.put("OUMV_BRIEF", cache_key, payload, tokens_saved=saved)
                    result = clean
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)
        return result

    @classmethod
    @_tracks_request
    def understand(cls, query: str = "causality", target: Optional[str] = None, runtime: str = "auto",
                   workspace_dir: Optional[str] = None, path: Optional[str] = None) -> Any:
        cls.mark_oumv_used(workspace_dir)
        target = cls._observe_target(target, path, workspace_dir)
        fe, be = cls.get_endpoints(workspace_dir=workspace_dir)
        if not fe and not be:
            ws_auto = resolve_workspace(workspace_dir)
            try:
                from tokensafe import dev_supervisor
                if dev_supervisor.ensure_live_runtime(ws_auto, wait_sec=3.0).get("state") == "live":
                    fe, be = cls.get_endpoints(workspace_dir=ws_auto)
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)
        if runtime == "backend" and not be:
            notice = cls._unsupported_backend_notice(workspace_dir, runtime)
            if notice:
                return notice

        from tokensafe.graph_engine import GraphEngine
        ws = resolve_workspace(workspace_dir)
        graph = GraphEngine.get_instance(ws)

        # Impact analysis: static cross-stack graph as the backbone, runtime answers attached when online
        if query == "impact":
            report: Dict[str, Any] = {
                "query": "impact",
                "target": target,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            report.update(graph.get_static_impact(target or ""))
            if target:
                if fe:
                    try:
                        report["frontendImpact"] = cls._rpc_call(fe["url"], "oumv/understand", {"query": "impact", "target": target, "componentId": target})
                    except Exception as e:
                        report["frontendError"] = str(e)
                if be:
                    try:
                        report["backendImpact"] = cls._rpc_call(be["url"], "oumv/understand", {"query": "impact", "target": target})
                    except Exception as e:
                        report["backendError"] = str(e)
            return report

        # Cross-layer causality query. Handled for every runtime value: with an
        # explicit runtime this used to skip the static backbone entirely, and
        # offline it fell through to the generic slice below.
        if query == "causality":
            report = {
                "query": "causality",
                "target": target,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            if be:
                try:
                    report["backendCausality"] = cls._rpc_call(be["url"], "oumv/understand", {"query": query, "target": target})
                except Exception as e:
                    report["backendError"] = str(e)
            if fe:
                try:
                    report["frontendCausality"] = cls._rpc_call(fe["url"], "oumv/understand", {"query": query, "target": target, "componentId": target})
                except Exception as e:
                    report["frontendError"] = str(e)

            # Unified cross-stack relationships (frontend call -> backend endpoint), available online and offline
            cross = cls._static_cross_stack(graph, target)
            if cross["edges"]:
                report["crossStack"] = cross

            # Out-of-the-box static fallback if neither is online
            if not be and not fe:
                report["staticAnalysis"] = graph.get_static_oumv_slice(level="L1", target=target)
                report["evidence"] = {"provenance": "static", "confidence": "confirmed", "sourceAdapter": "tokensafe-graph-engine"}

            return report

        # Alias `why_state` -> `causality` for parity with OUMV protocol docs.
        if query == "why_state":
            return cls.understand(
                query="causality",
                target=target,
                runtime=runtime,
                workspace_dir=workspace_dir,
                path=path,
            )

        # Static outgoing dependencies for a file/symbol (`dependencies` query).
        if query == "dependencies":
            rel = graph._as_repo_rel(target or path or "")
            file_node = f"file:{rel}"
            deps = sorted(t[5:] for t in graph.edges.get(file_node, set()) if isinstance(t, str) and t.startswith("file:"))
            return {
                "query": "dependencies",
                "target": rel,
                "mode": "STATIC_DEPENDENCIES",
                "dependencies": deps[:50],
                "total": len(deps),
                "truncated": len(deps) > 50,
                "evidence": {"provenance": "static", "confidence": "confirmed", "sourceAdapter": "tokensafe-graph-engine"},
            }

        # Static L2 flow (offline contract): handler -> callees -> literal route.
        if query == "flow":
            report = graph.get_static_flow(target or "")
            report.setdefault("query", "flow")
            return report

        try:
            # A live adapter may accept queries beyond the offline contract.
            url = cls._resolve_client_url(runtime=runtime, target=target, workspace_dir=workspace_dir)
            und_params: Dict[str, Any] = {"query": query}
            if target is not None:
                und_params["target"] = target
                und_params["componentId"] = target
            return cls._rpc_call(url, "oumv/understand", und_params)
        except RuntimeError as exc:
            if isinstance(exc, OUMVRpcError) and exc.transport is None and not _is_method_missing(exc):
                # The runtime answered this query with an error: report that, not
                # "unsupported query".
                raise
            # Prose in `query` is not a question: the offline contract answers
            # impact/causality/flow only. Returning a surface dump here looked like
            # an answer (level "L1", confidence "confirmed") to a query nobody parsed.
            return {
                "query": query,
                "target": target,
                "error": "UNSUPPORTED_QUERY",
                "mode": "STATIC_SURFACE",
                "supportedQueries": ["impact", "causality", "flow"],
                "hint": (
                    "query is an enum, not text: 'impact' answers who depends on the target, "
                    "'causality' answers why state X / how frontend calls map to endpoints, "
                    "'flow' answers which client routes a handler reaches (L2). "
                    "For 'what this handler does', read the symbol with smart_read_file."
                ),
                "evidence": {"provenance": "static", "confidence": "confirmed", "sourceAdapter": "tokensafe-graph-engine"},
            }

    @staticmethod
    def _static_cross_stack(graph: Any, target: Optional[str]) -> Dict[str, Any]:
        """Cross-stack edges (frontend API call -> backend endpoint) from the static graph."""
        evidence = {"provenance": "static", "sourceAdapter": "tokensafe-graph-engine", "confidence": "probable"}
        edges: List[Dict[str, Any]] = []
        for link in getattr(graph, "api_links", []):
            if target:
                t = target.lower()
                hay = " ".join([
                    link["source"].get("route") or "", link["source"].get("file") or "",
                    link["target"].get("route") or "", link["target"].get("file") or "",
                ]).lower()
                if t not in hay:
                    continue
            edges.append({
                "source": link["source"],
                "target": link["target"],
                "evidence": evidence,
            })
        return {"edges": edges[:30], "count": len(edges), "evidence": evidence}

    @classmethod
    def graph(
        cls,
        query: str = "overview",
        target: Optional[str] = None,
        workspace_dir: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Any:
        """Unified & federated graph over static + contract + runtime evidence."""
        ws = workspace_dir or get_active_workspace_via_facade()
        q = (query or "overview").strip()

        # Refuse unguarded full scans of multi-repo containers (prevents 30s timeouts).
        if ws and q != "federated":
            try:
                from tokensafe.repo_layout import multi_repo_children
                children = multi_repo_children(ws)
            except Exception:
                children = []
            if len(children) >= 2:
                return {
                    "mode": "UNIFIED_CROSS_STACK_GRAPH",
                    "error": "MULTI_REPO_CONTAINER",
                    "workspace": ws,
                    "repos": children,
                    "hint": "This directory is a folder of multiple repositories. Pass workspace_dir='<repo>' for one repo or query='federated'.",
                }

        fe, be = cls.get_endpoints(workspace_dir=workspace_dir)
        svcs = cls.list_services(workspace_dir=workspace_dir)
        from tokensafe.cross_stack import (
            build_federated_graph,
            build_unified_graph,
            discover_federated_repos,
            impact_from_graph,
            who_depends_on,
        )

        if q == "federated":
            g = build_federated_graph(workspace_dir=ws or safe_getcwd(), services=svcs, rpc_call=cls._rpc_call)
        elif q == "who_depends_on":
            full = build_unified_graph(workspace_dir=ws, fe=fe, be=be, services=svcs, rpc_call=cls._rpc_call)
            return who_depends_on(target or "", full)
        elif q == "impact":
            full = build_unified_graph(workspace_dir=ws, fe=fe, be=be, services=svcs, rpc_call=cls._rpc_call)
            return impact_from_graph(target or "", full)
        elif ws and discover_federated_repos(ws):
            g = build_federated_graph(workspace_dir=ws, services=svcs, rpc_call=cls._rpc_call)
        else:
            g = build_unified_graph(workspace_dir=ws, fe=fe, be=be, services=svcs, rpc_call=cls._rpc_call)

        if target:
            t = target.lower()
            g["nodes"] = [n for n in g.get("nodes", []) if t in str(n).lower()]
            g["edges"] = [e for e in g.get("edges", []) if t in (str(e.get("source", "")) + str(e.get("target", ""))).lower()]
            g["filteredBy"] = target

        lim = max(1, min(int(limit or 50), 200))
        off = max(0, int(offset or 0))
        all_nodes = g.get("nodes") or []
        all_edges = g.get("edges") or []
        total_nodes = len(all_nodes)
        total_edges = len(all_edges)
        if total_nodes > lim or total_edges > lim or off > 0:
            g["nodes"] = all_nodes[off:off + lim]
            g["edges"] = all_edges[off:off + lim]
            g["totalNodes"] = total_nodes
            g["totalEdges"] = total_edges
            g["truncated"] = (off + lim < total_nodes) or (off + lim < total_edges)
            if g["truncated"]:
                g["nextCursor"] = off + lim
        return g

    @classmethod
    def index(cls, query: str, kinds: Optional[List[str]] = None, limit: int = 25, workspace_dir: Optional[str] = None) -> Dict[str, Any]:
        """Repo-wide symbol search over the static code graph (spec `oumv/index`).

        Closes the largest remaining agent token sink: without it, "where is X
        defined / who calls Y" needs raw grep. Ranking: exact name > prefix >
        qualified-suffix > substring; reverse-edge count (who imports/calls this
        symbol) breaks ties. Falls back to the FTS5 content index when the graph
        holds nothing for the query, and labels that fallback honestly.
        """
        from tokensafe.graph_engine import GraphEngine
        ws = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
        q = (query or "").strip()
        if not q:
            return {
                "workspace": ws,
                "query": query,
                "error": "VALIDATION_FAILED",
                "hint": "query is required (a symbol name, Type.member, or substring)",
            }
        kind_filter = {k.strip().lower() for k in (kinds or []) if str(k).strip()}

        graph = GraphEngine.get_instance(ws)
        q_lower = q.lower()
        scored: List[Tuple[int, int, str, Any]] = []  # (rank, -refs, sym_key, sym)
        for key, sym in getattr(graph, "symbols", {}).items():
            name = (sym.name or "").lower()
            if not name:
                continue
            if q_lower == name:
                rank = 0
            elif name.startswith(q_lower):
                rank = 1
            elif key.lower().endswith("." + q_lower) or key.lower().endswith("::" + q_lower) or name.endswith("." + q_lower):
                rank = 2
            elif q_lower in name or q_lower in (sym.signature or "").lower():
                rank = 3
            else:
                continue
            if kind_filter and sym.kind.lower() not in kind_filter:
                continue
            refs = len(getattr(graph, "rev_edges", {}).get(key, ()) or ())
            scored.append((rank, -refs, key, sym))

        scored.sort(key=lambda item: (item[0], item[1], item[2]))
        matches = [
            {
                "resourceId": f"{sym.kind}:{sym.name}@{sym.file_path}",
                "name": sym.name,
                "kind": sym.kind,
                "file": sym.file_path,
                "lines": [int(sym.line_start or 0), int(sym.line_end or 0)],
                "signature": (sym.signature or "").strip(),
                "refs": -neg_refs,
                "match": {0: "exact", 1: "prefix", 2: "qualified-suffix", 3: "substring"}[rank],
            }
            for rank, neg_refs, _key, sym in scored[:limit]
        ]
        provenance = "static-graph"
        note = ""
        fts_corpus_files: Optional[int] = None
        fts_total = 0
        if not matches:
            provenance = "fts-content-index"
            try:
                from tokensafe.fts_index import CodeFTSIndex
                fts = CodeFTSIndex(ws)
                fts_corpus_files = fts.indexed_file_count()
                if fts_corpus_files <= 0:
                    note = (
                        "symbol index had no match and the FTS corpus is empty; "
                        "run `tokensafe index` to build it, or pass a symbol name"
                    )
                elif kind_filter and "text" not in kind_filter:
                    note = (
                        "no symbol matched; content fallback skipped because "
                        "kinds excludes 'text'"
                    )
                else:
                    fts_rows = fts.search(q, limit=max(limit * 4, 50)) or []
                    deduped = _dedupe_fts_rows(fts_rows)
                    fts_total = len(deduped)
                    matches = deduped[:limit]
                    if fts_rows and not deduped:
                        note = (
                            "all content matches were locale catalogs, generated "
                            "code or docs/assets"
                        )
            except Exception as exc:
                matches = []
                note = f"content fallback unavailable: {exc}"
        matches = matches[: cls._INDEX_MATCH_CAP]
        result = {
            "workspace": ws,
            "query": q,
            "matches": matches,
            "totalMatches": len(scored) if provenance == "static-graph" else fts_total,
            "truncated": (len(scored) if provenance == "static-graph" else fts_total) > len(matches),
            "provenance": provenance,
            "evidence": {
                "provenance": "static",
                "confidence": "confirmed",
                "sourceAdapter": "tokensafe-graph-engine" if provenance == "static-graph" else "tokensafe-fts-index",
            },
        }
        if fts_corpus_files is not None:
            result["corpusFiles"] = fts_corpus_files
        if note:
            result["note"] = note
        return result
