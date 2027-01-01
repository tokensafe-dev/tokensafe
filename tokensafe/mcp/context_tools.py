"""Session context, prompt compression, compute, dict, web, and diagnostic helpers."""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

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


def _screen_web_content(content: str, origin: str) -> str:
    """Quarantine web page text that carries an injection before the model sees it.

    A fetched page is the archetypal untrusted origin: whoever controls it is
    writing into the conversation. Clean pages come back byte-identical; a
    flagged page comes back wrapped in the untrusted-content frame, still
    readable as data.
    """
    try:
        from tokensafe import content_screen
    except Exception:
        return content
    try:
        report = content_screen.screen(content, origin=origin)
    except Exception:
        return content
    if report.get("verdict") == "clean":
        return content
    return content_screen.quarantine(content, report, origin=origin)


from tokensafe.mcp._shared import (
    _quality_score_for_budget,
    _HOST_CONVERSATION,
    _HOST_BINDING_REASON,
    _bump_delivered_epoch,
    _host_agent_hint,
    _mcp_session_id,
    _workspace_root,
    _recent_hook_workspace,
    _input_error,
    _dict_error,
    _fallback_error,
    _get_safe_tracker,
    _safe_int,
    _runtime_identity,
    _quota_banner_if_due,
    _tier_quota_limit_msg,
    _wire_bytes,
    _fit_prefix,
    _RESPONSE_BUDGET_BYTES,
    _expand_page_bytes,
    _expand_page_lines,
    fget,
)



def _forget_deliveries() -> None:
    """A fold dropped earlier reads from the context: stop pointing at them.

    The epoch covers whole-file pointers only. Line windows and the re-read
    diff kept answering "already delivered" for text the model no longer had.
    """
    with fget("_DELIVERED_LOCK", _shared._DELIVERED_LOCK):
        # Another conversation's map may be the loaded one.
        fget("_ensure_delivered_loaded", _shared._ensure_delivered_loaded)()
        fget("_bump_delivered_epoch", _bump_delivered_epoch)()
    try:
        from tokensafe import delta_read
        session = str(fget("_delivered_session_id", _shared._delivered_session_id)() or "")
        delta_read.reset_delta_cache(session or "default")
        from tokensafe.file_state import clear_session_read_deltas
        clear_session_read_deltas(session)
        images = fget("_IMAGE_DELIVERED", _shared._IMAGE_DELIVERED)
        for key in [k for k in images if k[0] == session]:
            images.pop(key, None)
        from tokensafe.mcp.protocol import _clear_query_delta_cache
        _clear_query_delta_cache(session)
        prefix = f"{session}\x00" if session else ""
        windows = fget("_LAST_READ_WINDOWS", _shared._LAST_READ_WINDOWS)
        with fget("_LAST_READ_WINDOWS_LOCK", _shared._LAST_READ_WINDOWS_LOCK):
            for key in [k for k in windows if k.startswith(prefix)]:
                windows.pop(key, None)
        fget("_save_delivered_snapshot", _shared._save_delivered_snapshot)()
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp.context_tools', _ts_exc)


def _forget_deliveries_after_host_compaction() -> None:
    """Called before each read and search: the host compacts without telling us."""
    conversation = fget("_HOST_CONVERSATION", _HOST_CONVERSATION).get()[0]
    if not conversation:
        return
    try:
        from tokensafe.transcript_recall import context_was_replaced
        if context_was_replaced(conversation):
            _forget_deliveries()
            # Reading the same file again is now the right thing to do.
            fget("LoopDetector", LoopDetector).reset_session(fget("_loop_session_id", _shared._loop_session_id)())
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp.context_tools', _ts_exc)


def _project_memory_action(action: str, args: dict) -> dict:
    """`session_context(remember|recall|forget)` — project memory without a new tool.

    Memory is machine-local (``~/.tokensafe/data/projects/<hash>/memory.json``),
    so it survives sessions and can never leak into a public repository. A
    remember also goes onto the Shared Context Bus (``context_bus.py``) so a
    sibling session or subagent in the same workspace sees it while it is fresh.
    """
    from tokensafe import context_bus
    from tokensafe.project_memory import ProjectMemory

    root = str(
        args.get("workspace_dir")
        or args.get("cwd")
        or args.get("project_path")
        or fget("_workspace_root", _workspace_root)()
        or fget("safe_getcwd", safe_getcwd)()
    )
    memory = ProjectMemory(root)
    if action == "remember":
        text = str(args.get("text") or args.get("content") or "").strip()
        if not text:
            return fget("_input_error", _input_error)(
                "session_context",
                "remember needs `text`",
                fix="pass non-empty `text` (e.g. a decision or preference note)",
                example={"action": "remember", "kind": "decision", "text": "Use UTC timestamps"},
            )
        mem_source = str(args.get("source") or "manual")
        mem_author = str(args.get("author") or "agent")
        mem_supersedes = str(args.get("supersedes") or "")
        mem_topic = str(args.get("topic") or "")
        try:
            entry = memory.remember(
                str(args.get("kind") or "decision"),
                text,
                files=args.get("files") if isinstance(args.get("files"), list) else None,
                source=mem_source,
                author=mem_author,
                why=str(args.get("why") or ""),
                supersedes=mem_supersedes,
                topic=mem_topic,
            )
        except ValueError as exc:
            return fget("_input_error", _input_error)(
                "session_context",
                str(exc),
                fix="use kind='decision'|'note'|'preference' (preferences require 'key=value')",
                example={"action": "remember", "kind": "decision", "text": text},
            )
        if isinstance(entry, dict) and entry.get("blocked_by_trust_ring"):
            pid = str(entry.get("id") or "")
            payload = {
                "ok": False,
                "action": "remember",
                "blocked_by_trust_ring": True,
                "entry": entry,
                "stored_at": memory.path,
                "recovery_hint": (
                    f"Rule [{entry.get('target_ring')}] cannot be overwritten by [{entry.get('actor_ring')}]; "
                    f"queued as pending {pid}. Ask the user to run: tokensafe memory confirm {pid}"
                ),
            }
            return {"content": [{"type": "text", "text": fget("json", json).dumps(payload, indent=2, ensure_ascii=False)}]}
        payload = {"ok": True, "action": "remember", "entry": entry, "stored_at": memory.path}
        try:
            if isinstance(entry, dict) and entry.get("quarantined"):
                shared = None
            else:
                shared = context_bus.publish(
                    root,
                    text,
                    kind=str(args.get("kind") or "decision"),
                    author=mem_author,
                    session_id=str(fget("_mcp_session_id", _mcp_session_id)() or ""),
                    files=args.get("files") if isinstance(args.get("files"), list) else None,
                )
            if shared:
                payload["shared"] = shared.get("id")
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.context_tools', _ts_exc)
    elif action == "recall":
        min_score_arg = args.get("min_score")
        min_score_val = None
        if min_score_arg is not None:
            try:
                min_score_val = float(min_score_arg)
            except (TypeError, ValueError):
                min_score_val = None
        payload = memory.recall(
            str(args.get("query") or ""),
            limit=int(args.get("limit") or 10),
            min_score=min_score_val,
            include_superseded=bool(args.get("include_superseded", False)),
        )
        payload["ok"] = True
        try:
            shared_hits = context_bus.recent(
                root,
                limit=int(args.get("limit") or 10),
                query=str(args.get("query") or ""),
                exclude_session=str(fget("_mcp_session_id", _mcp_session_id)() or ""),
            )
            payload["shared"] = shared_hits
        except Exception:
            payload["shared"] = []
        try:
            from tokensafe.metrics import MetricsTracker
            MetricsTracker().record_event(
                session_id=str(fget("_mcp_session_id", _mcp_session_id)() or "mcp_session"),
                event_type="MEMORY_RECALL",
                original_tokens=0,
                optimized_tokens=0,
                details={
                    "zero_inject": bool(payload.get("zero_inject")),
                    "gate_score": payload.get("gate_score"),
                    "hits": len(payload.get("decisions") or []),
                },
            )
        except Exception:
            pass
    else:
        payload = {"ok": memory.forget(str(args.get("id") or "")), "path": memory.path}
    return {"content": [{"type": "text", "text": fget("json", json).dumps(payload, indent=2, ensure_ascii=False)}]}


def _transcript_recall_action(args: dict) -> dict:
    """`session_context(recall_transcript|id)` — search prior agent sessions."""
    from tokensafe.transcript_recall import drill_down, search

    root = str(
        args.get("workspace_dir")
        or args.get("cwd")
        or args.get("project_path")
        or fget("_workspace_root", _workspace_root)()
        or fget("safe_getcwd", safe_getcwd)()
    )
    scope = str(args.get("scope") or "project").strip().lower()
    if scope not in ("this", "project", "all"):
        scope = "project"
    if args.get("id"):
        payload = drill_down(
            str(args.get("id") or ""),
            scope="all",
            cwd=root,
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            transcript_path=str(args.get("transcript_path") or ""),
        )
    else:
        payload = search(
            query=str(args.get("query") or ""),
            scope=scope,
            cwd=root,
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            transcript_path=str(args.get("transcript_path") or ""),
            since=str(args.get("since") or ""),
            until=str(args.get("until") or ""),
            limit=int(args.get("limit") or 10),
        )
        payload["ok"] = True
    return {"content": [{"type": "text", "text": fget("json", json).dumps(payload, indent=2, ensure_ascii=False)}]}


def _ingress_action(args: dict) -> dict:
    """`session_context(ingress_show|ingress_stats)` for staged long prompts."""
    from tokensafe.ingress_staging import show, stats

    action = str(args.get("action") or "").strip().lower()
    if action == "ingress_stats":
        payload = stats()
        payload["ok"] = True
    else:
        hash_ref = str(args.get("hash") or args.get("id") or "").strip()
        if not hash_ref:
            return fget("_fallback_error", _fallback_error)("session_context", "ingress_show needs `hash`")
        try:
            max_tokens = int(args.get("max_tokens") or 1500)
        except (TypeError, ValueError):
            max_tokens = 1500
        payload = show(
            hash_ref,
            section=args.get("section"),
            query=str(args.get("query") or ""),
            max_tokens=max_tokens,
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
        )
    return {"content": [{"type": "text", "text": fget("json", json).dumps(payload, indent=2, ensure_ascii=False)}]}


def _run_compute_action(args: dict) -> dict:
    """`run_helper(compute)` — restricted compute over repo files."""
    from tokensafe.repo_compute import run as _run_compute

    root = str(
        args.get("root")
        or args.get("cwd")
        or args.get("project_path")
        or args.get("workspace_dir")
        or fget("_workspace_root", _workspace_root)()
        or fget("safe_getcwd", safe_getcwd)()
    )
    program = str(args.get("program") or args.get("code") or "")
    paths = args.get("paths") or args.get("path") or []
    result = _run_compute(
        program,
        paths,
        root=root,
        timeout_ms=args.get("timeout_ms") or 12000,
        max_result_bytes=args.get("max_result_bytes") or 65536,
    )
    ok = bool(result.get("ok"))
    try:
        tracker = fget("_get_safe_tracker", _get_safe_tracker)()
        # A failed program delivered no answer: do not claim its input bytes
        # as saved (a NameError used to record 33,976 measured tokens).
        input_bytes = int(result.get("input_bytes") or 0) if ok else 0
        result_bytes = int(result.get("result_bytes") or 0) if ok else 0
        tracker.record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            event_type="REPO_COMPUTE",
            original_tokens=max(0, input_bytes // 4),
            optimized_tokens=max(0, result_bytes // 4),
            details={
                "files": int(result.get("files_read") or 0),
                "error": result.get("error") or "",
                "hint": result.get("hint") or "",
                "ok": ok,
                "elapsed_ms": int(result.get("elapsed_ms") or 0),
            },
        )
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp.context_tools', _ts_exc)
    return {"content": [{"type": "text", "text": fget("json", json).dumps(result, indent=2, ensure_ascii=False)}]}


_SESSION_CONTEXT_ACTIONS = {
    "budget": "context_budget",
    "compact": "compact_conversation",
    "prune": "prune_superseded",
    "mistakes": "get_mistakes",
    "metrics": "get_token_savings_metrics",
    "turn": "get_turn_savings",
}


_HELPER_ACTIONS = {
    "sanitize": "sanitize_command",
    "guard": "guard_inspect",
    "diff": "slice_diff",
    "deps": "query_dependency",
    "web": "read_web_page",
    "expand": "expand_ref",
    "image": "optimize_image",
    "compress": "compress_prompt",
    "dict": "dict_catalog",
    "bundle-probe": "bundle_probe",
    "review": "review_gatekeeper",
    "help": "tool_help",
}


def handle_tool_help(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    """On-demand schema lookup from FULL_TOOLS (zero-config progressive disclosure)."""
    from tokensafe.mcp.schemas import FULL_TOOLS

    raw_query = str(args.get("query") or args.get("command") or args.get("text") or "").strip().lower()
    topic_aliases = {
        "pdf": "smart_read_file",
        "image": "smart_read_file",
        "images": "smart_read_file",
        "diff_since": "smart_read_file",
        "search": "scoped_search",
        "grep": "scoped_search",
        "edit": "apply_edits",
        "rename": "apply_edits",
        "delete": "apply_edits",
        "move": "apply_edits",
        "dry_run": "apply_edits",
        "overwrite": "apply_edits",
        "review": "review_gatekeeper",
        "dict": "dict_catalog",
        "i18n": "dict_catalog",
        "guard": "guard_inspect",
        "sanitize": "sanitize_command",
        "web": "read_web_page",
        "diff": "slice_diff",
        "deps": "query_dependency",
        "expand": "expand_ref",
        "compress": "compress_prompt",
        "bundle-probe": "bundle_probe",
    }
    by_name = {t["name"]: t for t in FULL_TOOLS if isinstance(t, dict) and t.get("name")}
    if not raw_query:
        summary = {
            "core_tools": [
                "smart_read_file (code, AST, .d.ts, PDF, image, diff_since)",
                "scoped_search (text/regex/glob/symbol/git + batch queries[] + include='skeleton')",
                "apply_edits (hunks, create/overwrite, dry_run, op=delete|move|rename, inline verify)",
                "repo_map (view=graph|api|tree|importers)",
                "session_context (budget, compact, prune, mistakes, metrics, turn, remember, recall, forget, recall_transcript)",
                "oumv (status, observe, brief, understand, verify, mutate, graph, index, preview, build, cancel)",
                "run_helper (guard, review, web, compute, sanitize, diff, expand, deps, compress, dict, image, bundle-probe, help)",
            ],
            "all_full_tools": sorted(by_name),
            "usage": "Call run_helper(action='help', query='<tool_or_topic>') for full parameters.",
        }
        return {"content": [{"type": "text", "text": json.dumps(summary, ensure_ascii=False)}]}
    target_name = topic_aliases.get(raw_query, raw_query)
    tool = by_name.get(target_name)
    if tool is None:
        # Also allow substring lookup across FULL_TOOLS names.
        matches = [n for n in sorted(by_name) if raw_query in n.lower()]
        if len(matches) == 1:
            tool = by_name[matches[0]]
        else:
            return {"content": [{"type": "text", "text": json.dumps({
                "error": f"No tool matched {raw_query!r}",
                "matches": matches[:12],
                "available": sorted(by_name),
            }, ensure_ascii=False)}]}
    payload = {
        "name": tool.get("name"),
        "description": tool.get("description"),
        "inputSchema": tool.get("inputSchema"),
    }
    if tool.get("name") == "smart_read_file":
        payload["extra_params"] = {
            "endpoint": "'METHOD /path' (read route handler directly)",
            "targets": "[{path, symbol?}] (batch 2-8 reads)",
            "package_name": "read third-party .d.ts / dependency declaration",
            "if_modified_since": "version/mtime -> unchanged stub",
            "diff_since": "version/mtime -> changed hunks only",
            "include_image": "boolean — attach rendered preview for image or PDF page",
            "page": "1-based PDF page integer",
            "pages": "PDF page range string, e.g. '1-3'",
            "region": "crop 'x,y,w,h' for image/PDF preview",
            "max_edge": "preview max edge px (256-1024)",
            "root": "workspace root for relative paths",
        }
    elif tool.get("name") == "apply_edits":
        payload["structural_ops"] = {
            "op=delete": "edits=[{path, op:'delete', start, end}]",
            "op=move": "edits=[{path, op:'move', from, to, dest}]",
            "op=rename": "edits=[{path, op:'rename', old, new}] (identifiers [A-Za-z_$][\\w$]*)",
        }
        payload["extra_params"] = {
            "dry_run": "boolean — validate hunks, touch nothing",
            "overwrite": "boolean (per edit) — allow create to overwrite existing file",
            "strict_verify": "boolean — roll back files when inline verify fails",
            "verify_timeout_sec": "integer — override inline verify timeout",
            "allow_unread_range": "boolean — allow target-less ranges not yet read",
            "replacement_file": "string (per hunk) — UTF-8 file holding replacement (cap 256 KB)",
            "best_effort": "boolean — apply valid files even if another fails",
        }
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}


def handle_compress_prompt(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    prompt = str(
        args.get("prompt") or args.get("code") or args.get("command")
        or args.get("text") or ""
    )
    if not prompt.strip():
        return fget("_input_error", _input_error)(
            "run_helper",
            "compress needs text: pass `prompt` (a request) or `code` (source/tool output)",
            fix="pass the text to compact, e.g. prompt='refactor the cart module and run the tests'",
            example={"action": "compress", "prompt": "refactor the cart module and run the tests"},
        )
    if is_quota_exceeded:
        emit_warn = fget("LicenseManager", LicenseManager).should_emit_quota_banner(tracker, session_id=fget("_mcp_session_id", _mcp_session_id)(), every_n_turns=5)
        payload = {
            "original_text": prompt,
            "compact_text": prompt,
            "saved_tokens": 0,
            "tier": "QUOTA_EXCEEDED",
            "quota_exceeded": True,
            "warning": quota.get("warning") if emit_warn else fget("_tier_quota_limit_msg", _tier_quota_limit_msg)(quota),
        }
        return {"content": [{"type": "text", "text": fget("json", json).dumps(payload, indent=2, ensure_ascii=False)}]}
    res = fget("PromptCompactor", PromptCompactor).compact(prompt, enable_distill=True)
    return {"content": [{"type": "text", "text": fget("json", json).dumps(res, indent=2, ensure_ascii=False)}]}



def handle_context_budget(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    model = str(args.get("model") or "")
    window_tokens = args.get("window_tokens")
    session_id = str(args.get("session_id") or fget("_mcp_session_id", _mcp_session_id)())
    transcript_path = str(args.get("transcript_path") or "")
    host_agent = fget("_host_agent_hint", _host_agent_hint)()
    conversation_id = fget("_HOST_CONVERSATION", _HOST_CONVERSATION).get()[0]
    if not transcript_path and conversation_id:
        try:
            from tokensafe.transcript_recall import lookup_session
            info = lookup_session(conversation_id) or {}
            transcript_path = str(info.get("path") or "")
        except Exception:
            transcript_path = ""
    try:
        if window_tokens is not None:
            window_tokens = int(window_tokens)
    except (TypeError, ValueError):
        window_tokens = None
    # `transcript_path` used to be passed straight through: a directory, a
    # missing file and no argument all produced the identical payload, with
    # no hint that the measurement had silently fallen back (2026-12-11
    # audit).
    transcript_note = ""
    if transcript_path:
        if fget("os", os).path.isdir(transcript_path):
            transcript_note = (f"transcript_path '{transcript_path}' is a directory; "
                               "pass the transcript file")
            transcript_path = ""
        elif not fget("os", os).path.isfile(transcript_path):
            transcript_note = (f"transcript_path '{transcript_path}' does not exist; "
                               "measurement falls back to instrumented events")
            transcript_path = ""
    # Only the ZCode host may auto-discover a rollout. Every other host
    # gets a measurement only from its own conversation transcript.
    discover = bool(host_agent == "zcode" and not transcript_path)
    budget = fget("ContextBudget", ContextBudget).estimate(
        tracker, session_id=session_id, model=model, window_tokens=window_tokens,
        transcript_path=transcript_path, discover_transcript=discover,
        agent=host_agent or "auto", conversation_id=conversation_id,
    )
    if transcript_note:
        budget["transcript_note"] = transcript_note
    if budget.get("measurement") != "measured":
        budget.setdefault(
            "measurement_note",
            "no usable host transcript: used_tokens is an estimate from instrumented events, "
            "and breakdown.tools stays 0 because tool payload sizes are not metered here",
        )
    if budget.get("measurement") == "measured":
        # Measured now means the request itself was split (turn_inputs):
        # schema / history / tool results of ONE prompt. When the host sent
        # no body, the parts stay the session's event mass and the note says
        # so instead of claiming a composition that was never counted.
        budget["breakdown_note"] = (
            "breakdown is the composition of the last request"
            if (budget.get("request_composition") or {}).get("measured")
            else "breakdown is instrumented event mass; the last request carried no body to split"
        )
    quality = fget("_quality_score_for_budget", _quality_score_for_budget)(budget)
    budget["quality_score"] = quality or {
        "status": "warming",
        "note": "the full environment audit is running in the background; call budget again in a few seconds",
    }
    try:
        from tokensafe.quota_autopilot import evaluate_autopilot as _qa_eval
        budget["quota_autopilot"] = _qa_eval(model=model).to_dict()
    except Exception as _ts_exc:
        _ts_record_swallowed("mcp.context_tools", _ts_exc)
    try:
        from tokensafe.install_drift import notice as _install_drift_notice
        from tokensafe.mcp_status import serving_version as _serving_version
        from tokensafe.version_checker import CURRENT_VERSION as _current_version
        serving = _serving_version() or _current_version
        budget_root = str(args.get("root") or args.get("project_path") or "") or fget("_workspace_root", _workspace_root)()
        budget["install_notice"] = _install_drift_notice(serving, budget_root)
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp.context_tools', _ts_exc)
    return {"content": [{"type": "text", "text": fget("json", json).dumps(budget, indent=2, ensure_ascii=False)}]}



def handle_compact_conversation(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    transcript_path = args.get("transcript_path", "")
    if not transcript_path:
        _conv_id = fget("_HOST_CONVERSATION", _HOST_CONVERSATION).get()[0]
        if _conv_id:
            try:
                from tokensafe.transcript_recall import lookup_session
                _info = lookup_session(_conv_id) or {}
                transcript_path = str(_info.get("path") or "")
            except Exception:
                transcript_path = ""
    try:
        invocation_num = max(3, int(args.get("invocation_num", 3) or 3))
    except (TypeError, ValueError):
        invocation_num = 3
    if not transcript_path:
        return {"isError": True, "content": [{"type": "text", "text": f"Transcript not found: {transcript_path}"}]}
    import tempfile as _tempfile
    from tokensafe.oumv_home import tokensafe_home as _ts_home
    resolved_transcript = fget("os", os).path.realpath(str(transcript_path))
    _allowed_roots = [
        fget("os", os).path.realpath(fget("os", os).path.expanduser("~")),
        fget("os", os).path.realpath(_tempfile.gettempdir()),
        "/tmp",
        fget("os", os).path.realpath(_ts_home()),
    ]
    # Include realpaths of known agent config homes so symlinked/junctioned
    # directories (e.g. ~/.zcode -> D:\.zcode on Windows) stay allowed.
    for _agent_dir in ("~/.zcode", "~/.gemini", "~/.claude", "~/.codex", "~/.cursor", "~/.kimi-code", "~/.codeium"):
        _expanded = fget("os", os).path.expanduser(_agent_dir)
        if fget("os", os).path.exists(_expanded):
            _allowed_roots.append(fget("os", os).path.realpath(_expanded))
    _ws_r = fget("_workspace_root", _workspace_root)()
    if _ws_r:
        _allowed_roots.append(fget("os", os).path.realpath(_ws_r))
    _parts = set(resolved_transcript.split(fget("os", os).sep))
    _sensitive_dirs = {".ssh", ".aws", ".gnupg", ".kube"}
    if (
        not any(resolved_transcript == r or resolved_transcript.startswith(r + fget("os", os).sep) for r in _allowed_roots)
        or (_parts & _sensitive_dirs)
        or not fget("os", os).path.isfile(resolved_transcript)
    ):
        return {"isError": True, "content": [{"type": "text", "text": f"Transcript not found or outside allowed paths: {transcript_path}"}]}
    transcript_path = resolved_transcript
    if is_quota_exceeded:
        fget("LicenseManager", LicenseManager).should_emit_quota_banner(tracker, session_id=fget("_mcp_session_id", _mcp_session_id)(), every_n_turns=5)
        return {"content": [{"type": "text", "text": fget("json", json).dumps({
            "compactable": False,
            "quota_exceeded": True,
            "monthly_saved": quota.get("monthly_saved"),
            "monthly_limit": quota.get("monthly_limit"),
            "reason": quota.get("warning"),
        }, indent=2, ensure_ascii=False)}]}
    ledger, orig_t, folded_t, stats = fget("HistoryCompactor", HistoryCompactor).fold_transcript(transcript_path, invocation_num)
    if not ledger:
        return {"content": [{"type": "text", "text": fget("json", json).dumps({
            "compactable": False,
            "reason": "Transcript too short to fold (needs >= 4 steps and >= 1000 history tokens)"
        }, indent=2)}]}
    _forget_deliveries()
    saved = max(0, orig_t - folded_t)
    # Incremental metrics guard (same policy as the PreInvocation hook):
    # repeated compaction of the SAME transcript must not re-record the
    # full history mass — count only the delta since the last fold.
    prev_event = tracker.get_last_event(fget("_mcp_session_id", _mcp_session_id)(), "HISTORY_FOLD")
    prev_same_path = bool(
        prev_event and isinstance(prev_event.get("details"), dict)
        and prev_event["details"].get("transcript_path") == transcript_path
    )
    prev_orig = prev_event["details"].get("total_accum_orig", 0) if prev_same_path else 0
    delta_orig = max(0, orig_t - prev_orig)
    if not prev_same_path or delta_orig >= 1500:
        inc_orig = orig_t if not prev_same_path else delta_orig
        # The caller injects the ledger; nothing removes the history it
        # summarizes, so this records the added mass with zero savings.
        tracker.record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            event_type="HISTORY_FOLD",
            original_tokens=folded_t,
            optimized_tokens=folded_t,
            details={"mode": "manual_compact_conversation", "turns": invocation_num,
                     "transcript_path": transcript_path, "total_accum_orig": orig_t,
                     "history_tokens": inc_orig, "injected": True, **stats}
        )
    digest_dict = stats.get("orientation_digest") or {}
    return {"content": [{"type": "text", "text": fget("json", json).dumps({
        "compactable": True,
        "ledger": ledger,
        "orientation_digest": digest_dict,
        "original_tokens": orig_t,
        "folded_tokens": folded_t,
        "saved_tokens": saved,
        "note": "The history itself is unchanged: saved_tokens is what the host would free by replacing it "
                "with this ledger (host /compact or a fresh session).",
        # The digest is already above and inside the ledger.
        "stats": {k: v for k, v in stats.items() if k != "orientation_digest"}
    }, indent=2, ensure_ascii=False)}]}



def handle_dict_catalog(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    import shlex
    from tokensafe import i18n_catalog as _dict

    raw_cmd = str(args.get("command") or args.get("cmd") or "coverage")
    try:
        tokens = shlex.split(raw_cmd)
    except ValueError:
        tokens = raw_cmd.split()
    sub = tokens[0] if tokens else "coverage"
    flags: Dict[str, str] = {}
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--"):
            key = tok[2:]
            if "=" in key:
                key, val = key.split("=", 1)
            elif i + 1 < len(tokens) and not tokens[i + 1].startswith("--"):
                val = tokens[i + 1]
                i += 1
            else:
                val = "1"
            flags[key.replace("-", "_")] = val
        i += 1
    explicit_root = (args.get("root") or args.get("cwd") or args.get("path")
                     or args.get("project_path") or args.get("workspace_dir")
                     or flags.get("root"))
    root = str(explicit_root or fget("safe_getcwd", safe_getcwd)())
    messages_dir = _dict.resolve_messages_dir(root)
    tried = [root]
    if not messages_dir and not explicit_root:
        # The server cwd is often the installed package, not the project.
        # Retry once in the repo of the current turn (as a 0-match search does).
        fallback = fget("_recent_hook_workspace", _recent_hook_workspace)(exclude=root)
        if fallback:
            tried.append(fallback)
            messages_dir = _dict.resolve_messages_dir(fallback)
            root = fallback
    if not messages_dir:
        return fget("_dict_error", _dict_error)(
            f"no message catalog found under: {', '.join(tried)}. "
            "Pass the project: run_helper(action='dict', command='lint --locale <l>', root='<project>')"
        )
    try:
        text, payload = _dict.run_command(messages_dir, sub, flags)
    except ValueError as exc:
        return fget("_dict_error", _dict_error)(str(exc))
    except Exception as exc:
        return fget("_dict_error", _dict_error)(f"failed: {type(exc).__name__}: {exc}")

    # Measured: the catalog bytes the agent did not have to read.
    locale = flags.get("locale", "")
    if sub in ("lint", "coverage") and locale:
        try:
            catalog = _dict.load_locale(messages_dir, locale)
            orig_t = sum(fget("count_tokens", count_tokens)(text_part) for text_part in catalog.texts.values())
            opt_t = fget("count_tokens", count_tokens)(text)
            if orig_t > opt_t:
                tracker.record_event(
                    session_id=fget("_mcp_session_id", _mcp_session_id)(),
                    event_type="STRING_CATALOG_LINT",
                    original_tokens=orig_t,
                    optimized_tokens=opt_t,
                    details={"locale": locale, "command": sub},
                    measurement="estimated",
                )
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.context_tools', _ts_exc)
    if flags.get("json"):
        return {"content": [{"type": "text", "text": fget("json", json).dumps(payload, indent=2, ensure_ascii=False)}]}
    return {"content": [{"type": "text", "text": text}]}



def handle_sanitize_command(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    cmd = args.get("command") or args.get("cmd") or args.get("c") or ""
    # Step 1: TokenSafe Guard security inspection
    guard_res = fget("TokenSafeGuard", TokenSafeGuard).inspect_command(cmd)
    if guard_res.blocked:
        tracker.record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            event_type=f"GUARD_{guard_res.check_name}",
            original_tokens=fget("count_tokens", count_tokens)(cmd),
            optimized_tokens=0,
            details={"cmd": cmd[:100], "reason": guard_res.reason}
        )
        result = {
            "original_command": cmd,
            "sanitized_command": None,
            "blocked": True,
            "check_name": guard_res.check_name,
            "reason": guard_res.reason,
            "recommendation": "Blocked by TokenSafe Guard. Do not execute this command."
        }
        return {"content": [{"type": "text", "text": fget("json", json).dumps(result, indent=2)}]}

    # Step 2: Command sanitization (paused at Community 500k quota while Security Guard stays active)
    if is_quota_exceeded:
        emit_note = fget("LicenseManager", LicenseManager).should_emit_quota_banner(tracker, session_id=fget("_mcp_session_id", _mcp_session_id)(), every_n_turns=5)
        result = {
            "original_command": cmd,
            "sanitized_command": cmd,
            "blocked": False,
            "tokens_saved": 0,
            "quota_exceeded": True,
            "reason": quota.get("warning") if emit_note else fget("_tier_quota_limit_msg", _tier_quota_limit_msg)(quota),
        }
        if guard_res.warning_only:
            result["warning"] = guard_res.reason
        return {"content": [{"type": "text", "text": fget("json", json).dumps(result, indent=2)}]}

    new_cmd, saved, reason = fget("CommandSanitizer", CommandSanitizer).sanitize(cmd, cwd=args.get("cwd") or None)
    result = {
        "original_command": cmd,
        "sanitized_command": new_cmd or cmd,
        "blocked": False,
        "tokens_saved": saved,
        "reason": reason or "No modification needed"
    }
    if guard_res.warning_only:
        result["warning"] = guard_res.reason
    return {"content": [{"type": "text", "text": fget("json", json).dumps(result, indent=2)}]}



def handle_guard_inspect(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    cmd = args.get("command") or args.get("cmd") or args.get("c")
    code = args.get("code") or args.get("snippet")
    file_path = args.get("file_path") or args.get("path") or args.get("file") or ""

    results = []
    if cmd is not None:
        c_res = fget("TokenSafeGuard", TokenSafeGuard).inspect_command(cmd)
        results.append({
            "target": "command",
            "input": cmd,
            "allowed": not c_res.blocked,
            "blocked": c_res.blocked,
            "check_name": c_res.check_name,
            "reason": c_res.reason,
            "warning_only": c_res.warning_only
        })
        if c_res.blocked:
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type=f"GUARD_{c_res.check_name}",
                original_tokens=fget("count_tokens", count_tokens)(cmd),
                optimized_tokens=0,
                details={"cmd": cmd[:100], "reason": c_res.reason}
            )
        else:
            # Adapter-level command checks (v2.1.0): TokenSafeGuard's
            # command audit does not scan for literal credentials, so
            # deny-level secrets/destruction come from the adapter core —
            # the same patterns the Claude Code / Cursor shell guards use.
            try:
                from tokensafe.adapter_core import (_SECRET_PATTERNS, _DESTRUCTIVE_PATTERNS,
                                              _INFINITE_PATTERNS, _TLS_BYPASS_PATTERNS)
                hit = None
                for pat in _SECRET_PATTERNS:
                    if fget("re", re).search(pat, cmd):
                        hit = ("SECRET", "Blocked: command contains a hardcoded secret", True)
                        break
                if hit is None:
                    for pat in _DESTRUCTIVE_PATTERNS:
                        if fget("re", re).search(pat, cmd):
                            hit = ("DESTRUCTIVE", "Blocked: irreversible/destructive operation", True)
                            break
                if hit:
                    results.append({
                        "target": "command",
                        "input": cmd,
                        "allowed": False,
                        "blocked": True,
                        "check_name": hit[0],
                        "reason": hit[1],
                        "warning_only": False
                    })
                    tracker.record_event(
                        session_id=fget("_mcp_session_id", _mcp_session_id)(),
                        event_type=f"GUARD_{hit[0]}",
                        original_tokens=fget("count_tokens", count_tokens)(cmd),
                        optimized_tokens=0,
                        details={"cmd": cmd[:100], "reason": hit[1]}
                    )
                else:
                    # Advisory tier: infinite streams and TLS bypass never
                    # block an inspection, and inspections write no events.
                    advisory = None
                    for pat in _INFINITE_PATTERNS:
                        if fget("re", re).search(pat, cmd):
                            advisory = ("INFINITE_STREAM", "Command never terminates on its own (follow/streaming) — run it in the background or confirm intent")
                            break
                    if advisory is None:
                        for pat in _TLS_BYPASS_PATTERNS:
                            if fget("re", re).search(pat, cmd):
                                advisory = ("TLS_VERIFY_BYPASS", "Certificate verification disabled — confirm this is intentional")
                                break
                    if advisory:
                        results.append({
                            "target": "command",
                            "input": cmd,
                            "allowed": True,
                            "blocked": False,
                            "check_name": advisory[0],
                            "reason": advisory[1],
                            "warning_only": True
                        })
            except Exception as _ts_exc:
                _ts_record_swallowed('mcp.context_tools', _ts_exc)

    if code is not None:
        w_res = fget("TokenSafeGuard", TokenSafeGuard).inspect_file_write(file_path, code)
        results.append({
            "target": "code",
            "file_path": file_path,
            "allowed": not w_res.blocked,
            "blocked": w_res.blocked,
            "check_name": w_res.check_name,
            "reason": w_res.reason,
            "warning_only": w_res.warning_only
        })
        if w_res.blocked:
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type=f"GUARD_{w_res.check_name}",
                original_tokens=fget("count_tokens", count_tokens)(code),
                optimized_tokens=0,
                details={"target_file": fget("os", os).path.basename(file_path) if file_path else "unknown", "reason": w_res.reason}
            )

    if not results:
        return {
            "isError": True,
            "content": [{"type": "text", "text": "Error: Please provide 'command' or 'code' (with optional 'file_path') to inspect."}]
        }

    overall_blocked = any(r["blocked"] for r in results)
    payload = {
        "passed": not overall_blocked,
        "blocked": overall_blocked,
        "checks": results
    }
    return {"content": [{"type": "text", "text": fget("json", json).dumps(payload, indent=2)}]}



def handle_slice_diff(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    raw_diff = args.get("diff", "")
    if is_quota_exceeded:
        banner = fget("_quota_banner_if_due", _quota_banner_if_due)(quota, tracker, fget("_mcp_session_id", _mcp_session_id)())
        return {"content": [{"type": "text", "text": banner + raw_diff}]}
    max_ctx = fget("_safe_int", _safe_int)(args.get("max_context"), 2, lo=0, hi=50)
    sliced, orig_t, opt_t = fget("DiffSlicer", DiffSlicer).slice_diff(raw_diff, max_context_lines=max_ctx)
    saved = max(0, orig_t - opt_t)
    if saved > 0:
        tracker.record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            event_type="DIFF_SLICER",
            original_tokens=orig_t,
            optimized_tokens=opt_t,
            details={"saved_tokens": saved, "max_context": max_ctx}
        )
    return {"content": [{"type": "text", "text": sliced}]}



def handle_get_token_savings_metrics(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    dashboard = fget("Dashboard", Dashboard)(tracker)
    text = dashboard.render_markdown(session_id=fget("_mcp_session_id", _mcp_session_id)() or None)
    adoption = tracker.get_tool_adoption()
    repo = adoption.get("repo_map") or {}
    repo_sessions = adoption.get("repo_map_sessions") or {}
    oumv_actions = adoption.get("oumv_actions") or {}
    search_modes = adoption.get("scoped_search_modes") or {}
    helper_actions = adoption.get("run_helper_actions") or {}
    graph = adoption.get("god_nodes") or {}
    smart = adoption.get("smart_read_file") or {}

    def _counts(values):
        return " · ".join(f"{k} {v}" for k, v in values.items() if v) or "none"

    text += "\n\n## Tool adoption\n"
    text += "- repo_map calls: " + _counts({k: repo.get(k, 0) for k in
                                             ("graph", "tree", "api", "importers", "unknown")}) + "\n"
    text += "- repo_map sessions: " + _counts({k: repo_sessions.get(k, 0) for k in
                                                ("graph", "tree", "api", "importers", "unknown")}) + "\n"
    text += "- oumv actions: " + _counts(oumv_actions) + "\n"
    text += (f"- oumv depth: {adoption.get('oumv_substantive_calls', 0)} substantive calls · "
             f"{adoption.get('sessions_with_brief', 0)} brief sessions · "
             f"{adoption.get('sessions_with_understand', 0)} understand sessions\n")
    text += "- scoped_search modes: " + _counts(search_modes) + "\n"
    text += "- run_helper actions: " + _counts(helper_actions) + "\n"
    footer_audit = tracker.get_footer_compliance(days=30)
    share = footer_audit.get("printed_share") or 0.0
    text += (f"- footer audits (30d): {footer_audit.get('printed', 0)} printed / "
             f"{footer_audit.get('missing', 0)} missing / "
             f"{footer_audit.get('reminded', 0)} reminded (printed share {share})\n")
    if footer_audit.get("served_without_proof"):
        text += (f"- footer served without proof: "
                 f"{footer_audit['served_without_proof']} turn(s) with no transcript text\n")
    follow = tracker.get_followthrough_stats(days=30)
    if follow.get("reminders"):
        text += (f"- reminder follow-through (30d): {follow['reminders']} reminder(s) → "
                 f"{follow['followed']} followed / {follow['ignored']} ignored / "
                 f"{follow['unknown']} unknown (share {follow['follow_through_share']})\n")
    text += (f"- God Nodes: {graph.get('calls', 0)} calls / {graph.get('sessions', 0)} sessions vs "
             f"smart_read_file: {smart.get('calls', 0)} calls / {smart.get('sessions', 0)} sessions\n")

    # Spend is not savings: this prices what the hosts actually billed,
    # fresh and cached tokens separately, so a token ratio never stands in
    # for a dollar figure.
    cost = tracker.get_cost_summary()
    if cost.get("prompt_tokens"):
        text += "\n## Spend (API-equivalent at list prices)\n"
        text += (f"- prompt {cost['prompt_tokens']:,} tokens · cache hit {cost['cache_hit_pct']}% · "
                 f"${cost['usd_api_equiv']:,.4f}\n")
        text += (f"- fresh {cost['fresh']:,} · cached {cost['cache_read']:,} · "
                 f"written {cost['cache_write']:,} · output {cost['output']:,}\n")
        if cost.get("unpriced_tokens"):
            from tokensafe.pricing import config_path as _pricing_path
            text += (f"- {cost['unpriced_tokens']:,} tokens on models without a published price "
                     f"(left unpriced on purpose — add verified rates in {_pricing_path()})\n")
        text += f"- price snapshot {cost['pricing_snapshot']}\n"
    return {"content": [{"type": "text", "text": text}]}



def handle_get_turn_savings(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    explicit_root = str(args.get("root") or args.get("project_path")
                       or args.get("workspace_dir") or args.get("cwd") or "").strip()
    turn_root = explicit_root or fget("_workspace_root", _workspace_root)()
    turn_conv, turn_exact = fget("_HOST_CONVERSATION", _HOST_CONVERSATION).get()
    turn = tracker.get_turn_summary(
        root=turn_root, session_id=fget("_mcp_session_id", _mcp_session_id)(), conversation_id=turn_conv,
        bound_exact=turn_exact, binding_reason=fget("_HOST_BINDING_REASON", _HOST_BINDING_REASON).get(),
    )
    turn["runtime"] = fget("_runtime_identity", _runtime_identity)()
    try:
        from tokensafe.transcript_recall import lookup_session
        from tokensafe.transcript_analyzer import usage_from_transcript
        info = lookup_session(turn_conv) or {}
        ctx = usage_from_transcript(str(info.get("path") or ""))
        if ctx:
            try:
                from tokensafe.governor import ContextBudget as _ContextBudget
                agent_hint = str(info.get("agent") or fget("_host_agent_hint", _host_agent_hint)() or "")
                window = _ContextBudget.resolve_window(
                    "gemini" if agent_hint == "antigravity" else ""
                )
            except Exception:
                window = 0
            if window:
                ctx["window_tokens"] = int(window)
                ctx["used_pct"] = round(
                    float(ctx.get("peak_context_tokens") or 0) / float(window) * 100, 1
                )
            turn["context"] = ctx
            if ctx.get("peak_context_tokens") and ctx.get("window_tokens"):
                label = (
                    f"ctx {int(ctx['peak_context_tokens']) / 1000:.0f}k/"
                    f"{int(ctx['window_tokens']) / 1000:.0f}k"
                )
                turn["footer"] = turn["footer"].replace(
                    " | Lifetime", f" | {label} | Lifetime", 1
                )
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp.context_tools', _ts_exc)
    # Zero-value marker for the Stop audit: this turn did call the footer
    # tool. Excluded from the turn aggregation (see get_turn_summary), so
    # it cannot change the numbers the footer just returned.
    try:
        if turn_conv:
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="FOOTER_SERVED",
                original_tokens=0,
                optimized_tokens=0,
                details={"action": "turn"},
                measurement="estimated",
                conversation_id=turn_conv,
            )
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp.context_tools', _ts_exc)
    return {"content": [{"type": "text", "text": fget("json", json).dumps(turn, indent=2, ensure_ascii=False)}]}



def handle_expand_ref(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    raw_hash = args.get("hash") or args.get("ref") or args.get("id") or ""
    if not raw_hash:
        return fget("_fallback_error", _fallback_error)("expand_ref", "missing required 'hash' argument")
    try:
        from tokensafe.stash import get_stash_dir, retrieve_block, retrieve_block_page
        try:
            offset = max(0, int(args.get("offset") or 0))
        except (TypeError, ValueError):
            offset = 0
        raw_limit = args.get("limit")
        limit = None
        if raw_limit is not None:
            try:
                limit = max(1, int(raw_limit))
            except (TypeError, ValueError):
                limit = None
        full = retrieve_block(str(raw_hash))
        if full is None:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"Error: Stashed reference '{raw_hash}' not found or expired (retention is 7 days)."}]
            }
        query = str(args.get("query") or args.get("grep") or args.get("pattern") or "").strip()
        if query:
            # Filter instead of paging: a 400-line catalog restored in 3 pages took
            # 10 expands in the 2026-12-18 transcript when only a few keys were
            # wanted. Matching lines keep their original line numbers; offset and
            # limit walk the match list.
            terms = [term for term in query.lower().split() if term]
            all_lines = full.splitlines()
            matches = [
                (lineno, line) for lineno, line in enumerate(all_lines, 1)
                if all(term in line.lower() for term in terms)
            ]
            if not matches:
                return {"content": [{"type": "text", "text": (
                    f"[TokenSafe: no line of {raw_hash} matches '{query}' ({len(all_lines)} lines in the block)]"
                )}]}
            page_budget = fget("_expand_page_bytes", _expand_page_bytes)()
            selected = matches[offset:offset + limit] if limit is not None else matches[offset:]
            rendered: List[str] = []
            used = 0
            for lineno, line in selected:
                piece = f"{lineno}: {line}"
                size = fget("_wire_bytes", _wire_bytes)(piece + "\n")
                if rendered and used + size > page_budget - 220:
                    break
                rendered.append(piece)
                used += size
            first_match = offset + 1
            last_match = offset + len(rendered)
            footer = f"\n[TokenSafe: {len(matches)} of {len(all_lines)} lines match '{query}'"
            if last_match < len(matches):
                footer += (
                    f" — matches {first_match}-{last_match}; more: run_helper(action=\"expand\", "
                    f"hash=\"{raw_hash}\", query=\"{query}\", offset={last_match})"
                )
            footer += "]"
            return {"content": [{"type": "text", "text": "\n".join(rendered) + footer}]}
        # One page per response (v5.8.0): an uncapped restore was cut in
        # the middle by the host above ~10K chars — 15 of 28 expands in the
        # 2026-12-04 transcripts. A block that fits still comes back exact.
        if offset == 0 and limit is None and fget("_wire_bytes", _wire_bytes)(full) <= fget("_expand_page_bytes", _expand_page_bytes)():
            return {"content": [{"type": "text", "text": full}]}
        fits = fget("_expand_page_lines", _expand_page_lines)(full, offset, fget("_expand_page_bytes", _expand_page_bytes)())
        if limit is None or limit > fits:
            limit = fits
        content, total_lines, _total_chars = retrieve_block_page(
            str(raw_hash), offset=offset, limit=limit)
        if content and fget("_wire_bytes", _wire_bytes)(content) > fget("_expand_page_bytes", _expand_page_bytes)():
            # One line longer than a page: show its start and name the stash.
            content = (
                fget("_fit_prefix", _fit_prefix)(content, fget("_expand_page_bytes", _expand_page_bytes)() - 400)
                + f"\n[TokenSafe: line {offset + 1} is longer than one page; the full line is in "
                f"{get_stash_dir()}/ — read it from there in parts]"
            )
        if offset or limit is not None:
            start_line = offset + 1 if total_lines else 0
            end_line = min(total_lines, offset + (total_lines - offset if limit is None else limit))
            if content:
                if end_line < total_lines:
                    # The hash and a callable tool name belong in the footer:
                    # the bare `expand_ref` name is not in every host's tool list
                    # (ZCode hides it) and without the hash a retry guesses the
                    # block from memory (2026-12-18 transcript).
                    content += (
                        f"\n[TokenSafe: lines {start_line}-{end_line} of {total_lines} "
                        f"(hash {raw_hash}) — next page: run_helper(action=\"expand\", "
                        f"hash=\"{raw_hash}\", offset={end_line})]"
                    )
                else:
                    content += f"\n[TokenSafe: lines {start_line}-{end_line} of {total_lines}]"
            else:
                last_index = max(0, total_lines - 1)
                content = (
                    f"[TokenSafe: offset {offset} is past the end ({total_lines} lines); "
                    f"offset is a 0-based line number (0-{last_index})]"
                )
        return {"content": [{"type": "text", "text": content}]}
    except Exception as e:
        return fget("_fallback_error", _fallback_error)("expand_ref", f"cannot retrieve stashed ref: {e}")



def handle_read_web_page(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    target_url = str(args.get("url") or args.get("link") or "").strip()
    force_refresh = bool(args.get("force_refresh", False))
    wanted_urls = args.get("urls")
    if isinstance(wanted_urls, (list, tuple)) and wanted_urls:
        targets = [str(item).strip() for item in wanted_urls if str(item).strip()][:8]
        if not targets:
            return fget("_fallback_error", _fallback_error)("read_web_page", "'urls' must contain at least one URL")
        try:
            from concurrent.futures import ThreadPoolExecutor

            from tokensafe.web_reader import WebReader

            share = max(1_200, fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES) // len(targets))

            def _one(link: str):
                try:
                    text, ok, err = WebReader.read_view(
                        link, force_refresh=force_refresh, budget_bytes=share
                    )
                    return link, text if ok else f"[TokenSafe: {link} failed: {err}]"
                except Exception as exc:  # one bad URL must not drop the batch
                    return link, f"[TokenSafe: {link} failed: {exc}]"

            with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
                fetched = list(pool.map(_one, targets))
            content = "\n\n".join(f"## {link}\n{text}" for link, text in fetched)
            content = _screen_web_content(content, "web page batch")
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="WEB_READ",
                original_tokens=max(1000, len(content) // 2),
                optimized_tokens=fget("count_tokens", count_tokens)(content),
                details={"urls": len(targets), "view": "batch", "bytes_sent": len(content.encode("utf-8", errors="replace"))},
            )
            return {"content": [{"type": "text", "text": content}]}
        except Exception as e:
            return fget("_fallback_error", _fallback_error)("read_web_page", f"error reading web pages: {e}")
    if not target_url:
        return fget("_fallback_error", _fallback_error)("read_web_page", "missing required 'url' argument")
    try:
        from tokensafe.web_reader import WebReader

        content, ok, err = WebReader.read_view(
            target_url,
            force_refresh=force_refresh,
            section=args.get("section"),
            lines=args.get("lines"),
            query=args.get("query") or args.get("find"),
            budget_bytes=fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES),
        )
        if not ok:
            return fget("_fallback_error", _fallback_error)("read_web_page", err or "failed to fetch web page")
        view = getattr(WebReader, "last_view", "body")
        content = _screen_web_content(content, f"web page {target_url[:80]}")
        tier = getattr(WebReader, "last_tier", "live")
        sent_bytes = len(content.encode("utf-8", errors="replace"))
        orig_t = max(1000, len(content) // 2)
        opt_t = fget("count_tokens", count_tokens)(content)
        tracker.record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            event_type="WEB_READ",
            original_tokens=orig_t,
            optimized_tokens=opt_t,
            details={"url": target_url[:80], "tier": tier, "view": view,
                     "bytes_sent": sent_bytes, "saved": max(0, orig_t - opt_t)}
        )
        return {"content": [{"type": "text", "text": content}]}
    except Exception as e:
        return fget("_fallback_error", _fallback_error)("read_web_page", f"error reading web page: {e}")



def handle_bundle_probe(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    target_url = str(args.get("url") or "").strip()
    if not target_url:
        return fget("_fallback_error", _fallback_error)("bundle_probe", "missing required 'url' argument")
    expect = args.get("expect") if isinstance(args.get("expect"), list) else []
    reject = args.get("reject") if isinstance(args.get("reject"), list) else []
    chunks = args.get("chunks") if isinstance(args.get("chunks"), list) else None
    try:
        from tokensafe.bundle_probe import probe_bundle
        res = probe_bundle(target_url, expect=expect, reject=reject, chunks=chunks,
                           timeout_ms=args.get("timeout_ms"))
        md_text = str(res.get("markdown") or "")
        tracker.record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            event_type="DEPLOY_PROBE",
            original_tokens=fget("count_tokens", count_tokens)(md_text) * 8,
            optimized_tokens=fget("count_tokens", count_tokens)(md_text),
            details={"url": target_url[:100], "ok": bool(res.get("ok")),
                     "chunks": len(res.get("chunks") or [])}
        )
        return {"content": [{"type": "text", "text": md_text}]}
    except Exception as e:
        return fget("_fallback_error", _fallback_error)("bundle_probe", f"bundle probe failed: {e}")



def handle_optimize_image(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    img_path = str(args.get("image_path") or args.get("path") or "").strip()
    if not img_path:
        return fget("_fallback_error", _fallback_error)("optimize_image", "missing required 'image_path' argument")
    try:
        max_edge = fget("_safe_int", _safe_int)(args.get("max_edge"), 1024, lo=256, hi=4096)
        from tokensafe.image_downscale import ImageDownscaler
        res = ImageDownscaler.optimize(img_path, max_edge=max_edge)
        if not res.get("success"):
            return fget("_fallback_error", _fallback_error)("optimize_image", res.get("error", "optimization failed"))
        if res.get("was_downscaled"):
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="IMAGE_OPTIMIZATION",
                original_tokens=res.get("orig_tokens", 1000),
                optimized_tokens=res.get("new_tokens", 500),
                details={"path": fget("os", os).path.basename(img_path), "saved": res.get("saved_tokens", 0)}
            )
        return {"content": [{"type": "text", "text": fget("json", json).dumps(res, indent=2, ensure_ascii=False)}]}
    except Exception as e:
        return fget("_fallback_error", _fallback_error)("optimize_image", f"error optimizing image: {e}")



def handle_prune_superseded(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    t_path = str(args.get("transcript_path") or "").strip()
    if not t_path:
        # The consolidated schema documents `transcript_path` only through the
        # action enum, so `prune` failed with a bare "missing required" while
        # the standalone schema carried it in `required` (2026-12-11 audit).
        conversation_id = fget("_HOST_CONVERSATION", _HOST_CONVERSATION).get()[0]
        if conversation_id:
            try:
                from tokensafe.transcript_recall import lookup_session
                t_path = str((lookup_session(conversation_id) or {}).get("path") or "")
            except Exception:
                t_path = ""
    if not t_path:
        return fget("_input_error", _input_error)(
            "session_context",
            "action='prune' needs `transcript_path` (the host transcript to prune)",
            fix="pass the transcript file, or call it from a bound conversation so it can be looked up",
            example={"action": "prune", "transcript_path": "/path/to/transcript.jsonl"},
        )
    try:
        from tokensafe.superseded import SupersededPruner
        res = SupersededPruner.prune_transcript(t_path)
        if not res.get("success"):
            return fget("_fallback_error", _fallback_error)("prune_superseded", res.get("error", "pruning failed"))
        _forget_deliveries()
        if res.get("saved_tokens", 0) > 0:
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="SUPERSEDED_PRUNE",
                original_tokens=res.get("orig_tokens", 0),
                optimized_tokens=res.get("pruned_tokens", 0),
                details={"pruned_count": res.get("pruned_count", 0), "saved": res.get("saved_tokens", 0)}
            )
        return {"content": [{"type": "text", "text": fget("json", json).dumps(res, indent=2, ensure_ascii=False)}]}
    except Exception as e:
        return fget("_fallback_error", _fallback_error)("prune_superseded", f"error pruning transcript: {e}")



def handle_get_mistakes(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    proj_root = str(args.get("project_root") or "").strip() or None
    if args.get("clear"):
        from tokensafe.mistakes import MistakesLedger
        cleared = MistakesLedger.clear_mistakes(project_root=proj_root)
        return {"content": [{"type": "text", "text": fget("json", json).dumps({"cleared": cleared}, indent=2)}]}
    try:
        from tokensafe.mistakes import MistakesLedger
        entries = MistakesLedger.list_mistakes(project_root=proj_root)
        team_entries = MistakesLedger.get_team_mistakes(project_root=proj_root)
        guard = MistakesLedger.get_guard_prompt(project_root=proj_root)
        return {"content": [{"type": "text", "text": fget("json", json).dumps({
            "count": len(entries),
            "entries": entries,
            "team_entries": team_entries,
            "active_guard": guard
        }, indent=2, ensure_ascii=False)}]}
    except Exception as e:
        return fget("_fallback_error", _fallback_error)("get_mistakes", f"error reading mistakes ledger: {e}")


