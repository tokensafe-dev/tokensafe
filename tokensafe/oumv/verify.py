"""OUMV verify, A/B control, verification chain, and static verification mixin."""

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


class _OUMVVerifyMixin(_OUMVMixinBase):
    """OUMV verify, A/B control, verification chain, and static verification mixin."""

    @staticmethod
    def _normalize_browser_telemetry(raw: Any) -> Dict[str, Any]:
        """Bound ``browserTelemetry`` to schema caps and per-entry/total byte caps."""
        if not isinstance(raw, dict):
            return {}

        def _cap_item(item: Any, max_chars: int = 512) -> Any:
            if isinstance(item, str):
                return item[:max_chars] + ("…" if len(item) > max_chars else "")
            try:
                encoded = json.dumps(item, ensure_ascii=False)
            except (TypeError, ValueError):
                text = str(item)
                return text[:max_chars] + ("…" if len(text) > max_chars else "")
            if len(encoded) <= max_chars:
                return item
            return {"truncated": True, "preview": encoded[:max_chars] + "…"}

        errors = raw.get("errors")
        network_errors = raw.get("networkErrors")
        out: Dict[str, Any] = {
            "errors": [_cap_item(e) for e in list(errors)[:10]] if isinstance(errors, list) else [],
            "networkErrors": [_cap_item(e) for e in list(network_errors)[:20]] if isinstance(network_errors, list) else [],
        }
        if isinstance(raw.get("layoutShift"), dict):
            out["layoutShift"] = _cap_item(raw["layoutShift"], max_chars=1024)
        if isinstance(raw.get("aria"), dict):
            out["aria"] = _cap_item(raw["aria"], max_chars=1024)
        parts = [f"console errors: {len(out['errors'])}", f"network errors: {len(out['networkErrors'])}"]
        raw_ls = out.get("layoutShift")
        ls: Dict[str, Any] = raw_ls if isinstance(raw_ls, dict) else {}
        for key in ("cls", "score", "value"):
            if key in ls:
                parts.append(f"layoutShift {key}={ls[key]}")
                break
        raw_aria = out.get("aria")
        aria: Dict[str, Any] = raw_aria if isinstance(raw_aria, dict) else {}
        if isinstance(aria.get("violations"), list):
            parts.append(f"aria violations: {len(aria['violations'])}")
        elif aria.get("ok") is not None:
            parts.append(f"aria ok={bool(aria.get('ok'))}")
        out["summary"] = ", ".join(parts)
        try:
            if len(json.dumps(out, ensure_ascii=False)) > 4096:
                out = {
                    "summary": out["summary"],
                    "truncated": True,
                    "errors": [_cap_item(e, max_chars=256) for e in out["errors"][:3]],
                    "networkErrors": [_cap_item(e, max_chars=256) for e in out["networkErrors"][:3]],
                }
                if len(json.dumps(out, ensure_ascii=False)) > 4096:
                    out = {"summary": out["summary"][:512], "truncated": True}
        except (TypeError, ValueError):
            pass
        return out

    @classmethod
    @_tracks_request
    def verify(cls, target: str, action: str = "invoke", payload: Optional[dict] = None, runtime: str = "auto", workspace_dir: Optional[str] = None, sandbox: Optional[dict] = None) -> Any:
        cls.mark_oumv_used(workspace_dir)
        if runtime == "backend":
            _, be = cls.get_endpoints(workspace_dir=workspace_dir)
            if not be:
                notice = cls._unsupported_backend_notice(workspace_dir, runtime)
                if notice:
                    return {"status": "unsupported", **notice}
        # Reuse a fresh, byte-identical live verdict from the Unified Verification
        # Ledger when the caller asked for nothing beyond it: the ledger keys on file
        # bytes only, so it cannot answer a payload (expect, contractSchema, force...).
        if not payload and not sandbox and action == "invoke":
            try:
                from tokensafe.verify_ledger import lookup_cached_verdict
                _ws_cache = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
                if _ws_cache and target and os.path.isfile(os.path.join(_ws_cache, target)):
                    _cached = lookup_cached_verdict(
                        _ws_cache, target, max_age_sec=3600.0, require_live=True,
                    )
                    if _cached and _cached.get("passed") is True:
                        _res_cached: Dict[str, Any] = {
                            "status": "PASSED",
                            "passed": True,
                            "reused": True,
                            "mode": "CACHED_LIVE_VERIFY",
                            "source": "verify_ledger",
                            "target": target,
                            "timestamp": _cached.get("timestamp", ""),
                            "scope": {
                                "checked": ["verify_ledger sha256 match (live verdict reused)"],
                                "notExecuted": ["re-dispatch skipped (file bytes unchanged)"],
                            },
                        }
                        if _cached.get("statusCode") is not None:
                            _res_cached["statusCode"] = _cached["statusCode"]
                        return _res_cached
            except Exception as _exc:
                try:
                    from tokensafe.error_telemetry import record_swallowed
                    record_swallowed("oumv_gateway.verify_reuse", _exc)
                except Exception as _ts_exc:
                    _ts_record_swallowed('oumv_gateway', _ts_exc)
        try:
            url = cls._resolve_client_url(runtime=runtime, target=target, workspace_dir=workspace_dir)
        except RuntimeError:
            # Try safe auto-live bootstrap once before falling back to static verify.
            try:
                from tokensafe import dev_supervisor
                ws_auto = resolve_workspace(workspace_dir)
                if dev_supervisor.ensure_live_runtime(ws_auto, wait_sec=4.0).get("state") == "live":
                    url = cls._resolve_client_url(runtime=runtime, target=target, workspace_dir=workspace_dir)
                else:
                    return cls._static_verify(target, action, payload or {}, workspace_dir, sandbox)
            except RuntimeError:
                return cls._static_verify(target, action, payload or {}, workspace_dir, sandbox)
            except Exception:
                return cls._static_verify(target, action, payload or {}, workspace_dir, sandbox)
        # A live verify dispatches application code (handlers, DOM actions):
        # policy applies. The static subset above executes nothing.
        cls._enforce_write_policy(workspace_dir, "verify")
        _payload_dict = payload if isinstance(payload, dict) else {}
        if isinstance(_payload_dict.get("chain"), list) and _payload_dict.get("chain"):
            return cls.verify_chain(
                steps=_payload_dict["chain"],
                workspace_dir=workspace_dir,
                sandbox=sandbox,
                side_effects=_payload_dict.get("sideEffects"),
            )
        _expect_arg = _payload_dict.get("expect")
        _golden_mode = _payload_dict.get("golden", "auto")
        _strict_golden = bool(_payload_dict.get("strictGolden"))
        _contract_schema = _payload_dict.get("contractSchema")
        _bypass_sandbox = bool(_payload_dict.get("bypassSandbox"))
        _side_effects = _payload_dict.get("sideEffects")
        _sandbox_session = _payload_dict.get("sandboxSession")
        _traceparent = _payload_dict.get("traceparent")
        _auto_control_ab = _payload_dict.get("autoControlAb", True)
        _internal_ab = bool(_payload_dict.get("_internalAb"))
        _direct_url_override = _payload_dict.get("directUrl")
        params: Dict[str, Any] = {
            "target": target,
            "action": action,
            "payload": payload or {},
        }
        if isinstance(_expect_arg, dict):
            params["expect"] = _expect_arg
        if isinstance(_contract_schema, dict):
            params["contractSchema"] = _contract_schema
        if _bypass_sandbox:
            params["bypassSandbox"] = True
        if isinstance(_side_effects, dict):
            params["sideEffects"] = _side_effects
        if _sandbox_session:
            params["sandboxSession"] = str(_sandbox_session)
        if _traceparent:
            params["traceparent"] = str(_traceparent)
        # §4.5/§18 (revision v1.18): `verify.sandbox` is only meaningful when the
        # runtime advertises sandboxRollback. Sending it to an older runtime used
        # to execute the probe unsandboxed; refuse before the call.
        if isinstance(sandbox, dict) and sandbox.get("mode"):
            handshake = cls._handshake(url) or {}
            capabilities = handshake.get("capabilities") if isinstance(handshake, dict) else {}
            verify_caps = capabilities.get("verify") if isinstance(capabilities, dict) else {}
            req_mode = str(sandbox.get("mode")).lower()
            needed_cap = "sandboxEphemeral" if req_mode == "ephemeral" else "sandboxRollback"
            if not (isinstance(verify_caps, dict) and verify_caps.get(needed_cap)):
                return {
                    "status": "unsupported",
                    "code": -32006,
                    "reason": "capability_not_advertised",
                    "message": f"verify.{needed_cap} is not advertised by this runtime; the sandbox request was not sent.",
                }
            params["sandbox"] = sandbox
        res = cls._rpc_call(url, "oumv/verify", params)
        # Honest verification scope (spec §13): state exactly what was verified.
        if isinstance(res, dict):
            if not isinstance(res.get("scope"), dict):
                res["scope"] = {}
            scope = res["scope"]
            if not isinstance(scope.get("checked"), list):
                scope["checked"] = []
            checked = scope["checked"]
            # The gateway reaches every server adapter over its HTTP RPC endpoint;
            # calling that "in-memory dispatch" described the runtime's own routing,
            # not what this call did.
            checked_entry = "http-loopback dispatch against live runtime"
            if checked_entry not in checked:
                checked.append(checked_entry)
            scope.setdefault("notExecuted", [
                "end-to-end browser flow",
                "production behavior",
                "full test suite",
            ])
            # 202 means the handler accepted work; the queue/worker behind it was
            # not exercised by this dispatch. Status stays spec-defined (HTTP < 400
            # is passed) and the gap is named explicitly in scope.
            if res.get("statusCode") == 202:
                not_executed = scope.get("notExecuted")
                if not isinstance(not_executed, list):
                    not_executed = []
                    scope["notExecuted"] = not_executed
                queued = "queued/background work (HTTP 202 Accepted)"
                if queued not in not_executed:
                    not_executed.insert(0, queued)
            # Optional browser telemetry (OUMV 1.20+, wire 1.11.0): bound it to
            # the schema caps and add a one-line summary so a noisy console cannot
            # dominate the reply.
            if res.get("browserTelemetry") is not None:
                res["browserTelemetry"] = cls._normalize_browser_telemetry(res.get("browserTelemetry"))
            # TS-INT-22: Explicit transportStatus vs assertionStatus separation
            _sc = res.get("statusCode")
            if "transportStatus" not in res:
                res["transportStatus"] = "passed" if (isinstance(_sc, int) and _sc < 400) or (res.get("status") == "passed") else "failed"
            _raw_body = (res.get("diff") or {}).get("responseBody") if isinstance(res.get("diff"), dict) else None
            _parsed_body = _raw_body
            if isinstance(_raw_body, str):
                try:
                    _parsed_body = json.loads(_raw_body)
                except ValueError:
                    pass
            # TS-INT-10: Gateway fallback evaluation for expect assertions
            if isinstance(_expect_arg, dict) and res.get("assertionStatus") in (None, "not_checked"):
                try:
                    from tokensafe.oumv_expect import evaluate_expect
                    a_status, mismatches = evaluate_expect(
                        _expect_arg,
                        status_code=_sc if isinstance(_sc, int) else None,
                        body=_parsed_body,
                        state=res.get("diff") if isinstance(res.get("diff"), dict) else None,
                    )
                    res["assertionStatus"] = a_status
                    if mismatches:
                        res["assertionMismatches"] = mismatches
                        res["status"] = "failed"
                    if _expect_arg.get("sqlInvariants") and isinstance(scope.get("notExecuted"), list):
                        scope["notExecuted"].insert(0, "expect.sqlInvariants (not evaluated by this runtime)")
                except Exception as _ts_exc:
                    res.setdefault("adapterWarnings", []).append(f"expect evaluator warning: {_ts_exc}")
            res.setdefault("assertionStatus", "not_checked")
            # TS-INT-11: OpenAPI / JSON Schema response contract validation
            if "contractValidation" not in res:
                try:
                    from tokensafe.oumv_contract import validate_verify_response_contract
                    cv = validate_verify_response_contract(
                        workspace_dir=workspace_dir or get_active_workspace_via_facade() or safe_getcwd(),
                        target=target,
                        status_code=_sc if isinstance(_sc, int) else None,
                        body=_parsed_body,
                        explicit_schema=_contract_schema if isinstance(_contract_schema, dict) else None,
                    )
                    if cv.get("status") != "unavailable" or isinstance(_contract_schema, dict):
                        res["contractValidation"] = cv
                        if cv.get("status") == "failed":
                            res["status"] = "failed"
                except Exception as _ts_exc:
                    res.setdefault("adapterWarnings", []).append(f"contract validation warning: {_ts_exc}")
            # Auto-expect synthesized from route contract when caller did not supply expect
            if _expect_arg is None and _expect_arg is not False and res.get("assertionStatus") in (None, "not_checked") and _parsed_body is not None:
                try:
                    from tokensafe.oumv_contract import find_route_response_schema
                    from tokensafe.oumv_expect import evaluate_expect, synthesize_default_expect
                    _ws_c = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
                    _rs, _rroot, _ = find_route_response_schema(_ws_c, target, _sc, explicit_schema=_contract_schema if isinstance(_contract_schema, dict) else None)
                    _auto_exp = synthesize_default_expect(status_code=_sc if isinstance(_sc, int) else None, contract_schema=_rs, root_doc=_rroot)
                    if _auto_exp:
                        a_status, mismatches = evaluate_expect(_auto_exp, status_code=_sc if isinstance(_sc, int) else None, body=_parsed_body, state=res.get("diff") if isinstance(res.get("diff"), dict) else None)
                        res["assertionStatus"] = a_status
                        res["autoExpect"] = True
                        if "auto-expect from route contract" not in checked:
                            checked.append("auto-expect from route contract")
                        if mismatches:
                            res["assertionMismatches"] = mismatches
                            res["status"] = "failed"
                except Exception as _ts_exc:
                    res.setdefault("adapterWarnings", []).append(f"auto-expect warning: {_ts_exc}")
            # Record contract validation in scope.checked when it ran
            if isinstance(res.get("contractValidation"), dict) and res["contractValidation"].get("status") in ("passed", "failed"):
                if "contract validation (auto)" not in checked:
                    checked.append("contract validation (auto)")
            # TS-INT-12 + v2 auto-golden capture/compare
            if _golden_mode in ("capture", "compare", "auto"):
                try:
                    from tokensafe.oumv_golden import capture_golden, compare_golden
                    _ws_g = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
                    if _golden_mode == "capture":
                        res["golden"] = capture_golden(_ws_g, target, res)
                    elif _golden_mode == "compare":
                        cmp_res = compare_golden(_ws_g, target, res)
                        res["golden"] = cmp_res
                        if cmp_res.get("baselineFound") and not cmp_res.get("matched"):
                            res["status"] = "failed"
                    elif _golden_mode == "auto" and res.get("mode") != "OFFLINE_STATIC_VERIFY":
                        cmp_res = compare_golden(_ws_g, target, res)
                        if cmp_res.get("baselineFound"):
                            cmp_res["autoGolden"] = True
                            res["golden"] = cmp_res
                            if "golden structural diff (auto)" not in checked:
                                checked.append("golden structural diff (auto)")
                            if not cmp_res.get("matched"):
                                res["goldenDrift"] = True
                                if _strict_golden:
                                    res["status"] = "failed"
                        elif (isinstance(_sc, int) and _sc < 400) and str(res.get("status") or "").lower() != "failed":
                            cap = capture_golden(_ws_g, target, res)
                            cap["autoCaptured"] = True
                            res["golden"] = cap
                except Exception as _ts_exc:
                    res.setdefault("adapterWarnings", []).append(f"golden snapshot warning: {_ts_exc}")
            # v2 auto-escalation to verify_control_ab on ambiguous/sandbox failures
            _failed_now = str(res.get("status") or "").lower() == "failed" or (isinstance(_sc, int) and _sc >= 500)
            _ambiguous = (
                res.get("faultOrigin") in (None, "unknown", "sandbox", "oumv_adapter")
                or bool(res.get("adapterWarnings"))
                or bool(sandbox)
            )
            if _auto_control_ab and not _internal_ab and _failed_now and _ambiguous:
                try:
                    parts = (target or "").strip().split(None, 1)
                    meth = parts[0].upper() if len(parts) == 2 and parts[0].isupper() else "GET"
                    if meth in ("GET", "HEAD") and _direct_url_override:
                        ab = cls.verify_control_ab(target=target, direct_url=str(_direct_url_override), payload=payload, workspace_dir=workspace_dir, sandbox=sandbox, _oumv_res=res)
                        res["controlAb"] = {k: v for k, v in ab.items() if k != "oumvResult"}
                        if ab.get("faultOrigin"):
                            res["faultOrigin"] = ab["faultOrigin"]
                        if ab.get("agentGuardrail"):
                            res["agentGuardrail"] = ab["agentGuardrail"]
                    elif meth in ("POST", "PUT", "PATCH", "DELETE") and isinstance(sandbox, dict) and str(sandbox.get("mode") or "").lower() == "rollback":
                        hs = cls._handshake(url) or {}
                        vc = (hs.get("capabilities") or {}).get("verify") if isinstance(hs, dict) else {}
                        if isinstance(vc, dict) and vc.get("sandboxEphemeral"):
                            eph_payload = dict(_payload_dict)
                            eph_payload["_internalAb"] = True
                            eph_payload["autoControlAb"] = False
                            eph_res = cls.verify(target=target, action=action, payload=eph_payload, runtime=runtime, workspace_dir=workspace_dir, sandbox={"mode": "ephemeral"})
                            eph_ok = isinstance(eph_res, dict) and str(eph_res.get("status") or "").lower() == "passed"
                            res["controlAb"] = {
                                "target": target,
                                "controlMode": "ephemeral",
                                "rollbackStatus": res.get("status"),
                                "ephemeralStatus": eph_res.get("status") if isinstance(eph_res, dict) else "error",
                                "faultOrigin": "sandbox" if eph_ok else "application",
                            }
                            if eph_ok:
                                res["faultOrigin"] = "sandbox"
                                res["agentGuardrail"] = (
                                    "Failure reproduced ONLY under rollback sandbox (ephemeral passed) — do NOT edit application business code; "
                                    "verify with sandbox={mode:'ephemeral'} or native tests."
                                )
                except Exception as _ts_exc:
                    res.setdefault("adapterWarnings", []).append(f"auto control-ab warning: {_ts_exc}")
            # Persist live verification verdicts AFTER expect, contract, auto-expect,
            # and golden checks so a 200 response with failed assertions never poisons the ledger.
            try:
                from tokensafe.verify_ledger import record_verification
                ws_rec = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
                if ws_rec and res.get("mode") != "OFFLINE_STATIC_VERIFY":
                    ok_rec = (
                        res.get("passed") is not False
                        and not res.get("error")
                        and str(res.get("status") or "").lower() not in ("failed", "unsupported", "error")
                        and str(res.get("assertionStatus") or "").lower() != "failed"
                        and str((res.get("contractValidation") or {}).get("status") or "").lower() != "failed"
                    )
                    rel_rec = target if (target and os.path.isfile(os.path.join(ws_rec, target))) else ""
                    record_verification(
                        ws_rec,
                        rel_path=rel_rec,
                        target=target,
                        passed=bool(ok_rec),
                        live=True,
                        mode="live",
                        role=str(runtime or "auto"),
                        source="oumv_gateway",
                        status="PASSED" if ok_rec else "FAILED",
                        status_code=res.get("statusCode") if isinstance(res.get("statusCode"), int) else None,
                        rolled_back=bool(res.get("rolledBack") or res.get("rollbackStatus")),
                    )
            except Exception as _exc:
                try:
                    from tokensafe.error_telemetry import record_swallowed
                    record_swallowed("oumv_gateway.verify_ledger", _exc)
                except Exception as _ts_exc:
                    _ts_record_swallowed('oumv_gateway', _ts_exc)
        return res

    @classmethod
    def verify_control_ab(
        cls,
        target: str,
        direct_url: Optional[str] = None,
        payload: Optional[dict] = None,
        workspace_dir: Optional[str] = None,
        sandbox: Optional[dict] = None,
        _oumv_res: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """A/B control check comparing OUMV/sandbox verify vs direct HTTP request (TS-INT-22)."""
        if _oumv_res is not None:
            oumv_res = _oumv_res
        else:
            p = dict(payload) if isinstance(payload, dict) else {}
            p["_internalAb"] = True
            p["autoControlAb"] = False
            oumv_res = cls.verify(target=target, payload=p, workspace_dir=workspace_dir, sandbox=sandbox)
        parts = (target or "").strip().split(None, 1)
        method = parts[0].upper() if len(parts) == 2 and parts[0].isupper() else "GET"
        path = parts[1] if len(parts) == 2 and parts[0].isupper() else target
        # Safe read-only bypass check
        direct_status = None
        direct_error = None
        if method in ("GET", "HEAD") and direct_url:
            parsed_direct = urllib.parse.urlsplit(str(direct_url).strip())
            if parsed_direct.scheme not in ("http", "https") or not _is_loopback_url(str(direct_url)):
                direct_error = "refusing non-loopback direct_url in verify_control_ab"
            else:
                try:
                    req = urllib.request.Request(direct_url.rstrip("/") + (path if path.startswith("/") else "/" + path), method=method)
                    opener = current_rpc_opener()
                    with opener.open(req, timeout=5.0) as resp:
                        direct_status = resp.status
                except urllib.error.HTTPError as he:
                    direct_status = he.code
                except Exception as exc:
                    direct_error = str(exc)

        oumv_failed = isinstance(oumv_res, dict) and str(oumv_res.get("status") or "").lower() == "failed"
        direct_ok = direct_status is not None and direct_status < 400
        adapter_fault = oumv_failed and direct_ok
        out: Dict[str, Any] = {
            "target": target,
            "oumvStatus": oumv_res.get("status") if isinstance(oumv_res, dict) else "error",
            "oumvStatusCode": oumv_res.get("statusCode") if isinstance(oumv_res, dict) else None,
            "directStatusCode": direct_status,
            "directError": direct_error,
            "faultOrigin": ("sandbox" if sandbox else "oumv_adapter") if adapter_fault else ("application" if oumv_failed else None),
            "oumvResult": oumv_res,
        }
        if adapter_fault:
            out["agentGuardrail"] = (
                "Failure reproduced ONLY under OUMV adapter/sandbox — do NOT edit application business code; "
                "verify with native tests or bypass sandbox."
            )
        return out

    @classmethod
    def verify_chain(
        cls,
        steps: List[Dict[str, Any]],
        workspace_dir: Optional[str] = None,
        sandbox: Optional[dict] = None,
        side_effects: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """Distributed cross-service verify propagating X-OUMV-Sandbox-Session and traceparent."""
        import uuid as _uuid
        session_id = f"oumv-{_uuid.uuid4().hex[:16]}"
        traceparent = f"00-{_uuid.uuid4().hex}-{_uuid.uuid4().hex[:16]}-01"
        chain_results: List[Dict[str, Any]] = []
        merged_diffs: List[Dict[str, Any]] = []
        merged_se: List[Dict[str, Any]] = []
        first_fault: Optional[str] = None
        all_passed = True
        for step in steps:
            if not isinstance(step, dict):
                continue
            svc = str(step.get("service") or "").strip()
            tgt = str(step.get("target") or "").strip()
            if not tgt:
                continue
            step_payload = dict(step.get("payload") or {}) if isinstance(step.get("payload"), dict) else {}
            step_payload["sandboxSession"] = session_id
            step_payload["traceparent"] = traceparent
            if isinstance(step.get("expect"), dict):
                step_payload["expect"] = step["expect"]
            se = step.get("sideEffects") if isinstance(step.get("sideEffects"), dict) else side_effects
            if isinstance(se, dict):
                step_payload["sideEffects"] = se
            rt = f"service:{svc}" if svc else "auto"
            sres = cls.verify(target=tgt, payload=step_payload, runtime=rt, workspace_dir=workspace_dir, sandbox=sandbox)
            st = str(sres.get("status") or "failed").lower() if isinstance(sres, dict) else "failed"
            if st != "passed":
                all_passed = False
            fo = sres.get("faultOrigin") if isinstance(sres, dict) else None
            if fo and not first_fault:
                first_fault = str(fo)
            entry: Dict[str, Any] = {
                "service": svc or "default",
                "target": tgt,
                "status": "passed" if st == "passed" else ("unsupported" if st == "unsupported" else "failed"),
            }
            if isinstance(sres, dict):
                if isinstance(sres.get("statusCode"), int):
                    entry["statusCode"] = sres["statusCode"]
                if fo:
                    entry["faultOrigin"] = fo
                dbd = sres.get("dbDiff")
                if isinstance(dbd, dict):
                    entry["dbDiff"] = dbd
                    for td in dbd.get("tableDiffs") or []:
                        if isinstance(td, dict):
                            prefixed = dict(td)
                            prefixed["table"] = f"{svc}:{td.get('table')}" if svc else str(td.get("table") or "")
                            merged_diffs.append(prefixed)
                se_cap = sres.get("sideEffectsCaptured")
                if isinstance(se_cap, list) and se_cap:
                    entry["sideEffectsCaptured"] = se_cap
                    merged_se.extend(se_cap)
            chain_results.append(entry)
        out: Dict[str, Any] = {
            "status": "passed" if all_passed and chain_results else "failed",
            "sandboxSession": session_id,
            "traceparent": traceparent,
            "distributedChain": chain_results,
            "diff": {"chainSteps": len(chain_results)},
        }
        if merged_diffs:
            out["dbDiff"] = {"rollback": bool(sandbox and sandbox.get("mode") == "rollback"), "tableDiffs": merged_diffs}
        if merged_se:
            out["sideEffectsCaptured"] = merged_se
        if first_fault:
            out["faultOrigin"] = first_fault
        return out

    @classmethod
    def _static_verify(cls, target: str, action: str, payload: dict, workspace_dir: Optional[str], sandbox: Optional[dict]) -> Dict[str, Any]:
        """Offline verify: only what the static index can prove, labelled as such.

        A live runtime dispatches actions in memory; without one the gateway can
        still check the preconditions — the file exists, it parses, the OCC token
        matches, a named symbol is declared, and the route/symbol is present in
        the static surface. Those checks are named in ``scope.checked``; anything
        that needs execution is listed in ``scope.notExecuted``.
        """
        ws = os.path.abspath(workspace_dir or get_active_workspace_via_facade() or safe_getcwd())
        raw = (target or "").strip()
        checks: Dict[str, Any] = {}
        checked: List[str] = []
        not_executed: List[str] = [
            "in-memory dispatch (no live OUMV runtime)",
            "end-to-end browser flow",
            "production behavior",
            "full test suite",
        ]
        failures: List[str] = []
        resolved_file = False
        found_static = False

        abs_path = raw if os.path.isabs(raw) else os.path.join(ws, raw)
        if raw and os.path.isfile(abs_path):
            # §12 boundary: verify is read-only, but reading a file outside the
            # workspace still leaks it to the caller. Refuse instead of hashing
            # and parsing whatever absolute path was passed.
            real_ws = os.path.realpath(ws)
            real_target = os.path.realpath(abs_path)
            if (real_target != real_ws and not real_target.startswith(real_ws + os.sep)) or cls._is_sensitive_path(ws, abs_path):
                return {
                    "status": "FAILED",
                    "mode": "OFFLINE_STATIC_VERIFY",
                    "target": raw,
                    "action": action,
                    "checks": {"boundary": {"path": raw, "insideWorkspace": False}},
                    "scope": {
                        "checked": ["workspace boundary"],
                        "notExecuted": not_executed,
                        "mode": "static",
                    },
                    "requiresRuntime": False,
                    "evidence": {
                        "provenance": "static",
                        "sourceAdapter": "tokensafe-graph-engine",
                        "confidence": "confirmed",
                    },
                    "hint": "verify reads only workspace files; pass a path inside the workspace.",
                }
            resolved_file = True
            abs_path = os.path.abspath(abs_path)
            rel = os.path.relpath(abs_path, ws).replace(os.sep, "/")
            if rel.startswith("../"):
                # Outside the workspace: keep the absolute path instead of a
                # traversal-looking relative one (verify is read-only).
                rel = abs_path.replace(os.sep, "/")
            checks["file"] = {"path": rel, "exists": True}
            checked.append("target file exists")
            current_version = cls._hash_version(abs_path)
            checks["currentVersion"] = current_version
            try:
                with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                    source = f.read()
            except OSError:
                source = ""
            if source and (is_background_job_path(rel) or contains_async_work_markers(source)):
                not_executed.insert(0, _ASYNC_SCOPE_NOTE)
            from tokensafe.syntax_guard import check_syntax
            checks["syntax"] = check_syntax(abs_path, source) if source else {"status": "skipped", "reason": "unreadable file"}
            checked.append("syntax check")
            if checks["syntax"].get("status") == "failed":
                failures.append(f"syntax check failed: {checks['syntax'].get('error') or 'parse error'}")
            expected = str(payload.get("expectedVersion") or "").strip()
            if expected:
                occ_ok = expected == current_version
                checks["occ"] = {"expected": expected, "current": current_version, "match": occ_ok}
                checked.append("OCC version")
                if not occ_ok:
                    failures.append(f"OCC version mismatch: expected {expected}, current is {current_version}")
            wanted_symbol = str(payload.get("symbol") or "").strip()
            if wanted_symbol:
                symbol_range = cls._resolve_symbol_range(ws, rel, wanted_symbol)
                checks["symbol"] = {
                    "name": wanted_symbol,
                    "found": bool(symbol_range),
                    "lines": list(symbol_range) if symbol_range else None,
                }
                checked.append("symbol presence")
                if not symbol_range:
                    failures.append(f"symbol '{wanted_symbol}' is not declared in {rel}")
            try:
                from tokensafe.graph_engine import GraphEngine
                surface = GraphEngine.get_instance(ws).get_static_oumv_slice(level="L1", target=rel)
                checks["staticSurface"] = {
                    "endpoints": len(surface.get("endpoints") or []),
                    "clientCalls": len(surface.get("clientCalls") or []),
                    "symbols": len(surface.get("matchingSymbols") or []),
                }
                checked.append("static surface (endpoints/client calls)")
            except Exception:
                checks["staticSurface"] = {"status": "unavailable"}
        elif raw:
            route_method = ""
            lookup = raw
            method_match = re.match(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(\S+)$", raw, re.IGNORECASE)
            if method_match:
                # The documented target format is 'POST /api/orders'; the static
                # index keys endpoints by path, so verify the method separately.
                route_method = method_match.group(1).upper()
                lookup = method_match.group(2)
            try:
                from tokensafe.graph_engine import GraphEngine
                surface = GraphEngine.get_instance(ws).get_static_oumv_slice(level="L1", target=lookup)
                endpoints = surface.get("endpoints") or []
                symbols = surface.get("matchingSymbols") or []
                if route_method and endpoints:
                    methods = sorted({str(item.get("method") or "").upper() for item in endpoints})
                    matched = [item for item in endpoints if str(item.get("method") or "").upper() == route_method]
                    checks["route"] = {
                        "path": lookup,
                        "method": route_method,
                        "methodMatch": bool(matched),
                        "availableMethods": methods,
                    }
                    checked.append("route method")
                    endpoints = matched
                found_static = bool(endpoints or symbols)
                checks["staticSurface"] = {
                    "endpoints": [
                        {"method": item.get("method"), "path": item.get("path") or item.get("route") or item.get("target")}
                        for item in endpoints[:10]
                    ],
                    "symbols": [
                        {"name": item.get("name"), "kind": item.get("kind"), "file": item.get("file")}
                        for item in symbols[:10]
                    ],
                }
                checked.append("static endpoint/symbol index lookup")
                candidate_files = []
                for item in list(endpoints or [])[:10] + list(symbols or [])[:10]:
                    rel_file = str(item.get("file") or "").replace("\\", "/")
                    if rel_file and rel_file not in candidate_files:
                        candidate_files.append(rel_file)
                async_hit = any(is_background_job_path(name) for name in candidate_files)
                if not async_hit:
                    for rel_file in candidate_files[:3]:
                        candidate = rel_file if os.path.isabs(rel_file) else os.path.join(ws, rel_file)
                        try:
                            if os.path.isfile(candidate) and os.path.getsize(candidate) <= 2 * 1024 * 1024:
                                with open(candidate, "r", encoding="utf-8", errors="replace") as fh:
                                    if contains_async_work_markers(fh.read()):
                                        async_hit = True
                                        break
                        except OSError:
                            continue
                if async_hit:
                    not_executed.insert(0, _ASYNC_SCOPE_NOTE)
            except Exception as exc:
                checks["staticSurface"] = {"status": "unavailable", "reason": str(exc)}

        if isinstance(payload, dict) and payload and raw.startswith(("/", "POST ", "PUT ", "PATCH ")):
            try:
                from tokensafe.schema_constraints import validate_payload_against_schema
                sc_res = validate_payload_against_schema(ws, raw, payload)
                if sc_res.get("status") != "unavailable":
                    checks["schemaConstraints"] = sc_res
                    checked.append("static schema constraints")
                    if sc_res.get("status") == "failed":
                        for v in sc_res.get("violations", []):
                            failures.append(f"schema constraint violation: {v.get('message')}")
            except Exception as _ts_exc:
                _ts_record_swallowed("oumv_gateway.schema_constraints", _ts_exc)

        has_expect = isinstance(payload, dict) and bool(payload.get("expect"))
        if has_expect:
            not_executed.insert(0, "expect assertions (no live OUMV runtime response)")

        checks["action"] = {
            "requested": action,
            "executed": False,
            "reason": "in-memory action dispatch requires a live OUMV runtime",
        }

        sandbox_note = None
        if isinstance(sandbox, dict) and sandbox.get("mode"):
            sandbox_note = {
                "requested": sandbox.get("mode"),
                "status": "unavailable offline",
                "reason": "sandbox rollback runs inside the live runtime's transaction",
            }
            not_executed.insert(0, "sandbox rollback")

        if failures:
            status = "FAILED"
            hint = "Static checks failed and need no runtime to reproduce; fix them, then re-run verify."
        elif resolved_file or found_static:
            # Not "PASSED": nothing was executed, and agents read a bare PASSED as
            # "the behaviour works".
            status = "STATIC_PASSED"
            hint = (
                "Static checks only. Start the runtime (`tokensafe dev` or `tokensafe run-backend ...`) "
                "for in-memory dispatch and surface diffs."
            )
        else:
            status = "UNKNOWN"
            hint = (
                "Target is not in the static index — that is not proof of absence (dynamic routes, "
                "generated files). Start the runtime for a real dispatch, or pass a file path."
            )

        unknowns: List[Dict[str, str]] = [
            {
                "area": "runtime_execution",
                "reason": item,
                "requires": "live_runtime" if "runtime" in item or "sandbox" in item or "async" in item else "test_execution",
            }
            for item in not_executed
        ]
        if status == "UNKNOWN":
            unknowns.insert(0, {
                "area": "static_target_missing",
                "reason": "Target was not found in the static graph index (could be dynamic or generated).",
                "requires": "live_runtime",
            })

        result: Dict[str, Any] = {
            "status": status,
            "mode": "OFFLINE_STATIC_VERIFY",
            "target": raw,
            "action": action,
            "checks": checks,
            "scope": {"checked": checked, "notExecuted": not_executed, "mode": "static"},
            "unknowns": unknowns,
            "requiresRuntime": True,
            "evidence": {
                "provenance": "static",
                "sourceAdapter": "tokensafe-graph-engine",
                # A target the static index does not contain proves nothing;
                # "confirmed" there was a claim the data did not support.
                "confidence": "unknown" if status == "UNKNOWN" else "confirmed",
            },
            "hint": hint,
        }
        if has_expect:
            result["assertionStatus"] = "not_checked"
        if sandbox_note:
            result["sandbox"] = sandbox_note
        if failures:
            result["failures"] = failures
        return result
