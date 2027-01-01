"""OUMV live runtime inspection, mutation, and verification handlers."""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
from typing import Any, Optional

from tokensafe.paths import safe_getcwd

from tokensafe.mcp._shared import (
    _fallback_error,
    _guidance_response,
    _observe_seed_read_cache,
    _oumv_await_warm,
    _oumv_cold_graph_response,
    _oumv_default_workspace,
    _oumv_graph_warm,
    _oumv_request_id,
    _oumv_workspace_arg,
    fget,
)


_OUMV_ACTIONS = {
    "status": "oumv_status",
    "observe": "oumv_observe",
    "understand": "oumv_understand",
    "brief": "oumv_brief",
    "mutate": "oumv_mutate",
    "verify": "oumv_verify",
    "graph": "oumv_graph",
    "index": "oumv_index",
    "preview": "oumv_preview",
    "build": "oumv_build",
    "cancel": "oumv_cancel",
    "diagnose": "oumv_diagnose",
}


def _replacement_text(value: Any) -> Optional[str]:
    """`replacement` as text; an array of lines is joined, as in apply_edits."""
    if isinstance(value, list) and all(isinstance(line, str) for line in value):
        return "\n".join(value)
    return value if isinstance(value, str) else None


def _format_oumv_out(name: str, res: Any, args: dict) -> dict:
    from tokensafe.oumv_formatter import format_oumv_payload
    fmt = str(args.get("format") or "json").strip().lower()
    text = format_oumv_payload(name, res, fmt=fmt)
    return {"content": [{"type": "text", "text": text}]}


def handle_oumv_action(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    if name == "oumv_status":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args, allow_path=True)
            if ws_err:
                return fget("_guidance_response", _guidance_response)(
                    "oumv_status", ws_err,
                    next_action="pass workspace_dir pointing to a supported repository, or use explore/scoped_search instead",
                    code="OUMV_UNAVAILABLE",
                )
            ws = ws or fget("_oumv_default_workspace", _oumv_default_workspace)() or fget("safe_getcwd", safe_getcwd)()
            res = OUMVGateway.status(workspace_dir=ws, verbose=bool(args.get("verbose")),
                                 mark_used=False)
            return _format_oumv_out(name, res, args)
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_status", f"failed to check OUMV status: {e}")
    elif name == "oumv_observe":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            pl = args.get("payload") if isinstance(args.get("payload"), dict) else {}
            raw_lvl = args.get("level") if args.get("level") is not None else pl.get("level")
            if isinstance(raw_lvl, int):
                raw_lvl = f"L{raw_lvl}"
            elif isinstance(raw_lvl, str) and raw_lvl.strip().isdigit():
                raw_lvl = f"L{raw_lvl.strip()}"
            lvl = str(raw_lvl or "L0").strip()
            tgt = str(args.get("target") or pl.get("target") or "").strip() or None
            rt = str(args.get("runtime") or pl.get("runtime") or "auto").strip()
            raw_path = str(args.get("path") or pl.get("path") or "").strip() or None
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args)
            if ws_err:
                return fget("_guidance_response", _guidance_response)(
                    "oumv_observe", ws_err,
                    next_action="pass workspace_dir pointing to an OUMV-supported repo, or use explore/smart_read_file statically",
                    code="OUMV_UNAVAILABLE",
                )
            res = OUMVGateway.observe(level=lvl, target=tgt, runtime=rt, workspace_dir=ws, path=raw_path,
                                     request_id=fget("_oumv_request_id", _oumv_request_id)(args))
            try:
                fget("_observe_seed_read_cache", _observe_seed_read_cache)(res, lvl, tgt, raw_path, ws)
            except Exception as _ts_exc:
                _ts_record_swallowed('mcp.oumv_tools', _ts_exc)
            try:
                from tokensafe.oumv_formatter import apply_delta_observe
                from tokensafe.mcp._shared import _mcp_session_id
                res = apply_delta_observe(
                    str(fget("_mcp_session_id", _mcp_session_id)() or ""),
                    str(ws or ""),
                    str(tgt or raw_path or ""),
                    lvl,
                    res,
                    full=bool(args.get("full") or args.get("force_full")),
                )
            except Exception as _ts_exc:
                _ts_record_swallowed('mcp.oumv_tools', _ts_exc)
            return _format_oumv_out(name, res, args)
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_observe", f"failed to observe OUMV runtime: {e}")
    elif name == "oumv_brief":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            tgt = str(args.get("target") or "").strip() or None
            sym = str(args.get("symbol") or "").strip() or None
            raw_path = str(args.get("path") or "").strip() or None
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args)
            if ws_err:
                return fget("_guidance_response", _guidance_response)(
                    "oumv_brief", ws_err,
                    next_action="pass workspace_dir for an OUMV-supported repo, or call explore(query=...) statically",
                    code="OUMV_UNAVAILABLE",
                )
            if ws and not fget("_oumv_graph_warm", _oumv_graph_warm)(ws) and not fget("_oumv_await_warm", _oumv_await_warm)(ws):
                return fget("_oumv_cold_graph_response", _oumv_cold_graph_response)("brief", ws,
                                                 "the static graph for this workspace is still being built")
            res = OUMVGateway.brief(target=tgt, symbol=sym, workspace_dir=ws, path=raw_path,
                                    verbose=bool(args.get("verbose")))
            # Deliberately do NOT seed the read cache: brief returns signatures,
            # while a later read may return the raw body for files <200 lines.
            # A pointer would then claim the model already saw text it never got.
            return _format_oumv_out(name, res, args)
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_brief", f"failed to build brief: {e}")
    elif name == "oumv_understand":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            qry = str(args.get("query") or "causality").strip()
            tgt = str(args.get("target") or "").strip() or None
            rt = str(args.get("runtime") or "auto").strip()
            raw_path = str(args.get("path") or "").strip() or None
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args)
            if ws_err:
                return fget("_guidance_response", _guidance_response)(
                    "oumv_understand", ws_err,
                    next_action="pass workspace_dir for an OUMV-supported repo, or call explore(query=...) for static call paths",
                    code="OUMV_UNAVAILABLE",
                )
            res = OUMVGateway.understand(query=qry, target=tgt, runtime=rt, workspace_dir=ws, path=raw_path,
                                        request_id=fget("_oumv_request_id", _oumv_request_id)(args))
            return _format_oumv_out(name, res, args)
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_understand", f"failed to query OUMV understanding: {e}")
    elif name == "oumv_mutate":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            p = str(args.get("path") or "").strip()
            sym = str(args.get("symbol") or "").strip() or None
            rep = _replacement_text(args.get("replacement"))
            if not p or rep is None:
                return fget("_fallback_error", _fallback_error)(
                    "oumv_mutate", "needs 'path' and 'replacement' (text, or an array of lines); nothing was written")
            ev = str(args.get("expectedVersion") or "").strip() or None
            rt = str(args.get("runtime") or "auto").strip()
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args)
            if ws_err:
                return fget("_fallback_error", _fallback_error)("oumv_mutate", ws_err)
            res = OUMVGateway.mutate(path=p, symbol=sym, replacement=rep, expected_version=ev, runtime=rt,
                                    workspace_dir=ws, request_id=fget("_oumv_request_id", _oumv_request_id)(args))
            return _format_oumv_out(name, res, args)
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_mutate", f"failed to apply OUMV mutation: {e}")
    elif name == "oumv_verify":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            tgt = str(args.get("target") or "").strip()
            act = str(args.get("action") or "invoke").strip()
            payload = args.get("payload") if isinstance(args.get("payload"), dict) else None
            rt = str(args.get("runtime") or "auto").strip()
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args)
            if ws_err:
                return fget("_fallback_error", _fallback_error)("oumv_verify", ws_err)
            sandbox = args.get("sandbox") if isinstance(args.get("sandbox"), dict) else None
            res = OUMVGateway.verify(target=tgt, action=act, payload=payload, runtime=rt, workspace_dir=ws,
                                    sandbox=sandbox, request_id=fget("_oumv_request_id", _oumv_request_id)(args))
            return _format_oumv_out(name, res, args)
        except Exception as e:
            return fget("_fallback_error", _fallback_error)(
                "oumv_verify",
                f"failed to verify OUMV action: {e}",
                hint=(
                    "static verify answers without a live runtime (file exists, syntax, OCC version, "
                    "symbol/route presence); if this errored, call oumv(action='verify', target=<file or route>) "
                    "again or use oumv(action='observe', path=<file>) for the static surface."
                ),
            )
    elif name == "oumv_graph":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            qry = str(args.get("query") or "overview").strip()
            tgt = str(args.get("target") or "").strip() or None
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args)
            if ws_err:
                return fget("_guidance_response", _guidance_response)(
                    "oumv_graph", ws_err,
                    next_action="pass workspace_dir for an OUMV-supported repo, or call repo_map(view='graph')",
                    code="OUMV_UNAVAILABLE",
                )
            pl = args.get("payload") if isinstance(args.get("payload"), dict) else {}
            lim = args.get("limit") if isinstance(args.get("limit"), int) else pl.get("limit", 50)
            off = args.get("offset") if isinstance(args.get("offset"), int) else (args.get("cursor") if isinstance(args.get("cursor"), int) else pl.get("offset", 0))
            res = OUMVGateway.graph(query=qry, target=tgt, workspace_dir=ws, limit=int(lim or 50), offset=int(off or 0))
            return _format_oumv_out(name, res, args)
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_graph", f"failed to query cross-stack graph: {e}")
    elif name == "oumv_index":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            q = str(args.get("query") or "").strip()
            kinds = args.get("kinds") if isinstance(args.get("kinds"), list) else None
            limit = args.get("limit") if isinstance(args.get("limit"), int) else 25
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args)
            if ws_err:
                return fget("_guidance_response", _guidance_response)(
                    "oumv_index", ws_err,
                    next_action="pass workspace_dir for an OUMV-supported repo, or call scoped_search(mode='symbol')",
                    code="OUMV_UNAVAILABLE",
                )
            if not q:
                return fget("_guidance_response", _guidance_response)(
                    "oumv_index", "missing required 'query' (symbol name or substring)",
                    next_action="retry with query='<symbol_name>'",
                    retry_example={"action": "index", "query": "handleRequest"},
                    code="INVALID_QUERY",
                )
            if ws and not fget("_oumv_graph_warm", _oumv_graph_warm)(ws) and not fget("_oumv_await_warm", _oumv_await_warm)(ws):
                return fget("_oumv_cold_graph_response", _oumv_cold_graph_response)("index", ws,
                                                 "the symbol index for this workspace is still being built")
            res = OUMVGateway.index(query=q, kinds=kinds, limit=limit, workspace_dir=ws)
            return _format_oumv_out(name, res, args)
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_index", f"failed to search symbol index: {e}")
    elif name == "oumv_preview":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            p = str(args.get("path") or "").strip()
            sym = str(args.get("symbol") or "").strip() or None
            rep = _replacement_text(args.get("replacement"))
            ev = str(args.get("expectedVersion") or "").strip() or None
            batch = args.get("batch") if isinstance(args.get("batch"), list) else None
            rt = str(args.get("runtime") or "auto").strip()
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args)
            if ws_err:
                return fget("_fallback_error", _fallback_error)("oumv_preview", ws_err)
            if not p:
                return fget("_fallback_error", _fallback_error)("oumv_preview", "missing required 'path'")
            res = OUMVGateway.preview(path=p, symbol=sym, replacement=rep, expected_version=ev,
                                      batch=batch, runtime=rt, workspace_dir=ws,
                                      request_id=fget("_oumv_request_id", _oumv_request_id)(args))
            return _format_oumv_out(name, res, args)
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_preview", f"failed to preview OUMV mutation: {e}")
    elif name == "oumv_build":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            cmd = str(args.get("command") or "").strip() or None
            tgt = str(args.get("target") or "").strip() or None
            tms = args.get("timeout_ms") if isinstance(args.get("timeout_ms"), int) else None
            rt = str(args.get("runtime") or "auto").strip()
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args)
            if ws_err:
                return fget("_fallback_error", _fallback_error)("oumv_build", ws_err)
            res = OUMVGateway.build(command=cmd, target=tgt, timeout_ms=tms, runtime=rt, workspace_dir=ws,
                                   request_id=fget("_oumv_request_id", _oumv_request_id)(args))
            return _format_oumv_out(name, res, args)
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_build", f"failed to run OUMV build: {e}")
    elif name == "oumv_cancel":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            rid = str(args.get("requestId") or "").strip() or None
            tgt = str(args.get("target") or "").strip() or None
            rt = str(args.get("runtime") or "auto").strip()
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args)
            if ws_err:
                return fget("_fallback_error", _fallback_error)("oumv_cancel", ws_err)
            res = OUMVGateway.cancel(request_id=rid, target=tgt, runtime=rt, workspace_dir=ws)
            return _format_oumv_out(name, res, args)
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_cancel", f"failed to cancel OUMV request: {e}")
    elif name == "oumv_diagnose":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            tgt = str(args.get("target") or "").strip() or None
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args)
            if ws_err:
                return fget("_guidance_response", _guidance_response)(
                    "oumv_diagnose", ws_err,
                    next_action="pass workspace_dir pointing to a supported repository",
                    code="OUMV_UNAVAILABLE",
                )
            res = OUMVGateway.diagnose(target=tgt, workspace_dir=ws)
            return _format_oumv_out(name, res, args)
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_diagnose", f"failed to diagnose OUMV target: {e}")
    return fget("_fallback_error", _fallback_error)(name, f"unknown tool '{name}'")

