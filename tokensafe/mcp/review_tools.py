"""Review Gatekeeper MCP tool handler."""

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


def handle_review_gatekeeper(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    raw_test_cmd = args.get("test_cmd")
    if raw_test_cmd is not None and str(raw_test_cmd).strip():
        return fget("_input_error", _input_error)(
            "review_gatekeeper",
            "arbitrary test_cmd execution is disabled in MCP mode",
            fix="Run tests locally or via CLI `tokensafe review --test-cmd`.",
        )

    raw_ws = str(args.get("workspace_dir") or args.get("root") or "").strip()
    ws = raw_ws or str(fget("_workspace_root", _workspace_root)() or fget("safe_getcwd", safe_getcwd)())
    if raw_ws:
        roots = fget("known_roots", known_roots)()
        ws_real = os.path.realpath(os.path.abspath(raw_ws))
        if roots and not any(fget("is_within", is_within)(ws_real, r) for r in roots):
            return fget("_input_error", _input_error)(
                "review_gatekeeper",
                f"workspace_dir '{raw_ws}' is outside known client roots",
                fix="Pass a workspace_dir inside the active project root.",
            )
        ws = ws_real

    try:
        from tokensafe import review_brief, review_gate
        from tokensafe.review_safety import validate_git_ref

        base_arg = args.get("base")
        head_arg = args.get("head")
        base_ref = validate_git_ref(str(base_arg)) if base_arg is not None and str(base_arg).strip() else None
        head_ref = validate_git_ref(str(head_arg)) if head_arg is not None and str(head_arg).strip() else None
        run_critic = args.get("critic") if isinstance(args.get("critic"), bool) else None
        include_bundle = bool(args.get("critic_bundle", True))
        report = review_gate.evaluate_review(
            ws,
            base=base_ref,
            head=head_ref,
            staged=bool(args.get("staged", False)),
            run_critic=run_critic,
            include_bundle=include_bundle,
            test_cmd=None,
            source="mcp",
        )
        fmt = str(args.get("format") or "json").lower()
        if fmt == "markdown":
            out_text = review_brief.render_markdown(report)
        else:
            out_text = fget("json", json).dumps(report.to_dict(include_bundle=include_bundle), ensure_ascii=False, indent=2)
        return {"content": [{"type": "text", "text": out_text}], "isError": (not report.allowed)}
    except ValueError as e:
        return fget("_input_error", _input_error)(
            "review_gatekeeper",
            str(e),
            fix="Provide valid git refs without leading '-', whitespace, or control characters.",
        )
    except Exception as e:
        return fget("_fallback_error", _fallback_error)("review_gatekeeper", f"review gatekeeper failed: {e}")
