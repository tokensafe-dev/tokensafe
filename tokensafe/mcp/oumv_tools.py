"""OUMV live runtime inspection, mutation, and verification handlers."""

import atexit
from collections import OrderedDict
import contextvars
import fnmatch
import hashlib
import json
import os
import re
import stat
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from tokensafe import call_context as _call_context
from tokensafe import oumv_policy
from tokensafe import route_index
from tokensafe import ssl_context as _ssl_context  # noqa: F401
from tokensafe.agent_firewall import AgentFirewall
from tokensafe.binary_files import describe_binary, is_binary_file
from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe.compactor import PromptCompactor
from tokensafe.dashboard import Dashboard
from tokensafe.dependency_prefetcher import DependencyPrefetcher
from tokensafe.diff_slicer import DiffSlicer
from tokensafe.governor import ContextBudget
from tokensafe.graph_engine import GraphEngine
from tokensafe.guard import TokenSafeGuard
from tokensafe.history_compactor import HistoryCompactor
from tokensafe.license_manager import LicenseManager
from tokensafe.loop_detector import LoopDetector
from tokensafe.metrics import MetricsTracker
from tokensafe.paths import (
    get_active_workspace,
    is_installed_package_dir,
    is_plugin_or_system_dir,
    safe_getcwd,
)
from tokensafe.schema_slicer import SchemaSlicer
from tokensafe.scoped_search import ScopedSearch
from tokensafe.session_context import current_root, current_session_id
from tokensafe.skeletonizer import Skeletonizer
from tokensafe.slicer import ToolSlicer
from tokensafe.team_cache import TeamCache
from tokensafe.tokenizer import count_tokens
from tokensafe.win_paths import is_within
from tokensafe.workspace_roots import (
    client_roots,
    known_roots,
    primary_client_root,
    rebase_edits,
    register_roots,
    resolve_input_path,
    roots_from_list_result,
    set_client_roots,
)

from tokensafe.mcp import _shared
from tokensafe.mcp._shared import (
    _observe_seed_read_cache,
    SERVER_INFO,
    _MCP_CLIENT_NAME,
    _HOST_CONVERSATION,
    _HOST_BINDING_REASON,
    _TOOLS_LISTED,
    _EPOCH_GEN,
    _IN_PROCESS_DELIVERED,
    _KNOWN_POINTER_CLIENTS,
    _DELIVERED_SESSION,
    _DELIVERED_MAX_ENTRIES,
    _DELIVERED_SESSION_CACHE,
    _DELIVERED_SESSION_CACHE_MAX,
    _DELIVERED_FLUSH_DELAY,
    _DELIVERED_LOCK,
    _delivered_dirty,
    _delivered_last_write,
    _delivered_timer,
    _delivered_snapshot_path,
    _delivered_key,
    _ensure_delivered_loaded,
    _ensure_delivered_loaded_locked,
    _save_delivered_snapshot,
    _flush_delivered_snapshot,
    _schedule_delivered_save,
    _read_cache_key,
    _resolve_read_cache_path,
    _remember_delivered,
    _forget_delivered_for_read,
    _bump_delivered_epoch,
    _set_mcp_client,
    _host_agent_hint,
    _mcp_session_id,
    _delivered_session_id,
    _LAST_GOOD_WORKSPACE,
    _remember_workspace_root,
    _cwd_is_workspace,
    _workspace_root,
    _recent_hook_workspace,
    _FOREIGN_ROOT_NOTIFIED,
    _OUMV_USED_SESSIONS,
    _oumv_session_key,
    _note_oumv_used,
    _oumv_used_in_session,
    _foreign_root_note,
    _plausible_project_root,
    _oumv_default_workspace,
    _client_supports_pointers,
    _REPO_MARKER_NAMES,
    _multi_repo_children,
    _resolve_project_root,
    _shared_batch_root,
    _oumv_request_id,
    _oumv_workspace_arg,
    MCP_TOOL_TIMEOUT,
    MCP_GRAPH_TIMEOUT,
    _GRAPH_TOOLS,
    _input_error,
    _apply_edit_miss_kind,
    _dict_error,
    _fallback_error,
    _NoOpTracker,
    _SafeTrackerProxy,
    _get_safe_tracker,
    _safe_int,
    _LAST_READ_WINDOWS,
    _LAST_READ_WINDOWS_LOCK,
    _MAX_READ_WINDOWS,
    _IMAGE_DELIVERED,
    _MAX_IMAGE_DELIVERED,
    _READ_SNAPSHOTS,
    _MAX_READ_SNAPSHOTS,
    _file_signature,
    _remap_windows,
    _sync_read_windows,
    _remember_symbol_window,
    _remember_read_window,
    _remember_rendered_windows,
    _invalidate_read_windows,
    _slice_coverage,
    _slice_dedup_response,
    _read_line_slice,
    _resolve_dep_mode,
    _graph_for_read,
    _default_read_text,
    _runtime_identity,
    _quota_banner_if_due,
    _tier_quota_limit_msg,
    _oumv_primary_mode,
    _oumv_read_mode,
    _oumv_workspace_from_args,
    _oumv_live,
    _oumv_supported_path,
    _quota_paused_result,
    _oumv_cold_graph_response,
    _oumv_await_warm,
    _oumv_graph_warm,
    _oumv_warm_async,
    _oumv_brief_text,
    _oumv_observe_text,
    _oumv_record_delegated,
    _parse_if_modified_since,
    _stamp_matches,
    _version_token,
    _parse_diff_since,
    _render_diff_read,
    _redact_result_secrets,
    _ENVELOPE_HEADROOM_BYTES,
    _wire_bytes,
    _fit_prefix,
    _fit_suffix,
    _is_expand_call,
    _SLICE_TOOLS,
    _drop_slice_prelude,
    _symbol_norm,
    _symbol_declaration,
    _DECL_LINE_RE,
    _declaration_matchers,
    _enclosed_by_owner,
    _rendered_block_end,
    _TOP_LEVEL_RE,
    _find_rendered_declaration,
    _verbatim_symbol_block,
    _declaration_missing_note,
    _focus_source_block,
    _JSON_TOP_KEYS,
    _json_clip,
    _json_compact,
    _fold_json_preview,
    _fold_text_for_guard,
    _cap_mcp_output_size,
    _RESPONSE_BUDGET_BYTES,
    _slice_continuation,
    _page_range_slice,
    _expand_page_bytes,
    _expand_page_lines,
    _verify_default_enabled,
    _default_verify_timeout,
    _tool_timeout,
    _LAST_ACTIVITY,
    _RELOAD_PENDING,
    _SERVER_ACTIVE,
    _CLIENT_HAS_ROOTS,
    _env_float,
    _WORKER_SLOTS,
    _SERVER_CLOSED,
    BASE_DIR,
    fget,
    fset,
    gset,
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
}


def handle_oumv_action(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    if name == "oumv_status":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args, allow_path=True)
            if ws_err:
                return fget("_fallback_error", _fallback_error)("oumv_status", ws_err)
            ws = ws or fget("_oumv_default_workspace", _oumv_default_workspace)() or fget("safe_getcwd", safe_getcwd)()
            res = OUMVGateway.status(workspace_dir=ws, verbose=bool(args.get("verbose")),
                                 mark_used=False)
            return {"content": [{"type": "text", "text": fget("json", json).dumps(res, ensure_ascii=False, separators=(",", ":"))}]}
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_status", f"failed to check OUMV status: {e}")
    elif name == "oumv_observe":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            lvl = str(args.get("level") or "L0").strip()
            tgt = str(args.get("target") or "").strip() or None
            rt = str(args.get("runtime") or "auto").strip()
            raw_path = str(args.get("path") or "").strip() or None
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args)
            if ws_err:
                return fget("_fallback_error", _fallback_error)("oumv_observe", ws_err)
            res = OUMVGateway.observe(level=lvl, target=tgt, runtime=rt, workspace_dir=ws, path=raw_path,
                                     request_id=fget("_oumv_request_id", _oumv_request_id)(args))
            try:
                fget("_observe_seed_read_cache", _observe_seed_read_cache)(res, lvl, tgt, raw_path, ws)
            except Exception:
                pass
            return {"content": [{"type": "text", "text": fget("json", json).dumps(res, indent=2, ensure_ascii=False)}]}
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
                return fget("_fallback_error", _fallback_error)("oumv_brief", ws_err)
            if ws and not fget("_oumv_graph_warm", _oumv_graph_warm)(ws) and not fget("_oumv_await_warm", _oumv_await_warm)(ws):
                return fget("_oumv_cold_graph_response", _oumv_cold_graph_response)("brief", ws,
                                                 "the static graph for this workspace is still being built")
            res = OUMVGateway.brief(target=tgt, symbol=sym, workspace_dir=ws, path=raw_path,
                                    verbose=bool(args.get("verbose")))
            # Deliberately do NOT seed the read cache: brief returns signatures,
            # while a later read may return the raw body for files <200 lines.
            # A pointer would then claim the model already saw text it never got.
            return {"content": [{"type": "text", "text": fget("json", json).dumps(res, ensure_ascii=False, separators=(",", ":"))}]}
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
                return fget("_fallback_error", _fallback_error)("oumv_understand", ws_err)
            res = OUMVGateway.understand(query=qry, target=tgt, runtime=rt, workspace_dir=ws, path=raw_path,
                                        request_id=fget("_oumv_request_id", _oumv_request_id)(args))
            return {"content": [{"type": "text", "text": fget("json", json).dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_understand", f"failed to query OUMV understanding: {e}")
    elif name == "oumv_mutate":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            p = str(args.get("path") or "").strip()
            sym = str(args.get("symbol") or "").strip() or None
            rep = args.get("replacement")
            ev = str(args.get("expectedVersion") or "").strip() or None
            rt = str(args.get("runtime") or "auto").strip()
            ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(args)
            if ws_err:
                return fget("_fallback_error", _fallback_error)("oumv_mutate", ws_err)
            res = OUMVGateway.mutate(path=p, symbol=sym, replacement=rep, expected_version=ev, runtime=rt,
                                    workspace_dir=ws, request_id=fget("_oumv_request_id", _oumv_request_id)(args))
            return {"content": [{"type": "text", "text": fget("json", json).dumps(res, indent=2, ensure_ascii=False)}]}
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
            return {"content": [{"type": "text", "text": fget("json", json).dumps(res, indent=2, ensure_ascii=False)}]}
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
                return fget("_fallback_error", _fallback_error)("oumv_graph", ws_err)
            res = OUMVGateway.graph(query=qry, target=tgt, workspace_dir=ws)
            return {"content": [{"type": "text", "text": fget("json", json).dumps(res, indent=2, ensure_ascii=False)}]}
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
                return fget("_fallback_error", _fallback_error)("oumv_index", ws_err)
            if not q:
                return fget("_fallback_error", _fallback_error)("oumv_index", "missing required 'query' (symbol name or substring)")
            if ws and not fget("_oumv_graph_warm", _oumv_graph_warm)(ws) and not fget("_oumv_await_warm", _oumv_await_warm)(ws):
                return fget("_oumv_cold_graph_response", _oumv_cold_graph_response)("index", ws,
                                                 "the symbol index for this workspace is still being built")
            res = OUMVGateway.index(query=q, kinds=kinds, limit=limit, workspace_dir=ws)
            return {"content": [{"type": "text", "text": fget("json", json).dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_index", f"failed to search symbol index: {e}")
    elif name == "oumv_preview":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            p = str(args.get("path") or "").strip()
            sym = str(args.get("symbol") or "").strip() or None
            rep = args.get("replacement")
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
            return {"content": [{"type": "text", "text": fget("json", json).dumps(res, indent=2, ensure_ascii=False)}]}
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
            return {"content": [{"type": "text", "text": fget("json", json).dumps(res, indent=2, ensure_ascii=False)}]}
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
            return {"content": [{"type": "text", "text": fget("json", json).dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("oumv_cancel", f"failed to cancel OUMV request: {e}")
    return fget("_fallback_error", _fallback_error)(name, f"unknown tool '{name}'")

