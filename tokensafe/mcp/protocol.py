"""MCP JSON-RPC stdio server, schemas, locking, supervision, and dispatch protocol."""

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
    _DIGEST_CACHE, _FINGERPRINT_EXTS, _FINGERPRINT_SKIP, _QUALITY_AUDIT_CACHE,
    _file_digest, _observe_seed_read_cache, _quality_score_for_budget, _repo_fingerprint, _repo_fingerprint_from_root,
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

from tokensafe.mcp.context_tools import (
    _HELPER_ACTIONS,
    _SESSION_CONTEXT_ACTIONS,
    _ingress_action,
    _project_memory_action,
    _run_compute_action,
    _transcript_recall_action,
    handle_bundle_probe,
    handle_compact_conversation,
    handle_compress_prompt,
    handle_context_budget,
    handle_dict_catalog,
    handle_expand_ref,
    handle_get_mistakes,
    handle_get_token_savings_metrics,
    handle_get_turn_savings,
    handle_guard_inspect,
    handle_optimize_image,
    handle_prune_superseded,
    handle_read_web_page,
    handle_sanitize_command,
    handle_slice_diff,
)
from tokensafe.mcp.edit_tools import (
    _autoscope_edits,
    _structural_edit_target,
    handle_apply_edits,
    handle_edit_file_variants,
)
from tokensafe.mcp.oumv_tools import _OUMV_ACTIONS, handle_oumv_action
from tokensafe.mcp.read_tools import (
    _IMAGE_MIME,
    _IMPORT_SCAN_RE,
    _MAX_IMAGE_BASE64_BYTES,
    _SENSITIVE_HOME_REL_DIRS,
    _SENSITIVE_READ_BASENAMES,
    _SENSITIVE_SYSTEM_DIRS,
    _SKELETON_KEY_VERSION,
    _SYMBOL_MISS_FULL_DECL_LINES,
    _SYMBOL_MISS_HIT_CAP,
    _SYMBOL_MISS_MAX_LINES,
    _SYMBOL_MISS_WINDOW_HITS,
    _SYMBOL_MISS_WINDOW_PAD,
    _blocked_sensitive_read_path,
    _cross_file_declaration,
    _dependency_fingerprint,
    _endpoint_callee_line,
    _endpoint_symbol_index,
    _render_endpoint_slice,
    _render_image_peek,
    _render_symbol_scope_miss,
    _symbol_scope,
    _team_cache_key,
    _team_skeleton_lookup,
    _team_skeleton_prewarm,
    handle_slice_external_type,
    handle_smart_bundle,
    handle_smart_read_file,
)
from tokensafe.mcp.review_tools import handle_review_gatekeeper
from tokensafe.mcp.search_tools import (
    _REPO_MAP_ACTIONS,
    _REPO_MAP_GRAPH_SEEN,
    _REPO_MAP_HINTED,
    _REPO_MAP_PENDING,
    _repo_map_key,
    _search_skeleton_block,
    _warm_delivered_from_search,
    build_dir_tree,
    format_file_size,
    handle_batch_search,
    handle_get_api_surface,
    handle_get_architecture_graph,
    handle_get_import_neighborhood,
    handle_list_dir,
    handle_query_dependency,
    handle_scoped_search,
)


FULL_TOOLS = [   {   'annotations': {'readOnlyHint': True},
        'description': 'AST-skeleton file reader: keeps the target function/class body + 1-line 1-hop dependency '
                       'signatures, folds inert code (-90-99% tokens). Relative or absolute paths. Schema files '
                       "(OpenAPI/Prisma/GraphQL/SQL) auto-slice via 'symbol'. For 3+ related symbols use smart_bundle "
                       'instead.',
        'inputSchema': {   'properties': {   'dep_mode': {   'description': "'signature' (default) = 1-line dep "
                                                                            "signatures; 'full' = inline dependency "
                                                                            'bodies',
                                                             'enum': ['signature', 'full'],
                                                             'type': 'string'},
                                             'end_line': {   'description': 'Optional: ending line number',
                                                             'type': 'integer'},
                                             'force_full': {   'description': 'Bypass pointer dedup — use only after '
                                                                              'context compaction or as a fresh '
                                                                              'subagent',
                                                               'type': 'boolean'},
                                             'keys': {'items': {'type': 'string'},
                                                      'description': 'String catalogs (i18n) only: exact '
                                                                     'values for these keys or key prefixes '
                                                                     '("v2.contextPage") instead of the digest',
                                                      'type': 'array'},
                                             'include_deps': {   'description': 'Include 1-hop dependency signatures '
                                                                                '(default true)',
                                                                 'type': 'boolean'},
                                             'path': {   'description': 'File path (relative to workspace or absolute)',
                                                         'type': 'string'},
                                             'start_line': {   'description': 'Optional: starting line number',
                                                               'type': 'integer'},
                                             'symbol': {   'description': 'Optional: function/method/class/component '
                                                                          'or schema model/type/table to extract (omit '
                                                                          'for whole-file skeleton)',
                                                           'type': 'string'}},
                           'required': ['path'],
                           'type': 'object'},
        'name': 'smart_read_file'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Reads 2-8 related symbols across files as ONE merged bundle: per-file skeletons, deduplicated '
                       'shared imports, merged 1-hop dep signatures. Replaces 3+ separate smart_read_file calls in a '
                       'single roundtrip.',
        'inputSchema': {   'properties': {   'dep_mode': {   'description': 'Parity only; bundles always merge '
                                                                            'signatures',
                                                             'enum': ['signature', 'full'],
                                                             'type': 'string'},
                                             'force_full': {   'description': 'Bypass session pointer dedup',
                                                               'type': 'boolean'},
                                             'include_deps': {   'description': 'Include merged 1-hop dep signatures '
                                                                                '(default true)',
                                                                 'type': 'boolean'},
                                             'targets': {   'description': 'Up to 8 {path, symbol} targets; several '
                                                                           'symbols of one file = separate entries',
                                                            'items': {   'properties': {   'path': {   'description': 'File '
                                                                                                                      'path '
                                                                                                                      '(relative '
                                                                                                                      'or '
                                                                                                                      'absolute)',
                                                                                                       'type': 'string'},
                                                                                           'symbol': {   'description': 'Optional '
                                                                                                                        'symbol '
                                                                                                                        'to '
                                                                                                                        'keep '
                                                                                                                        'unfolded',
                                                                                                         'type': 'string'}},
                                                                         'required': ['path'],
                                                                         'type': 'object'},
                                                            'maxItems': 8,
                                                            'type': 'array'}},
                           'required': ['targets'],
                           'type': 'object'},
        'name': 'smart_bundle'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Returns top architectural God Nodes and dependency topology for the target project in < 250 '
                       'tokens without file crawling. Call this BEFORE reading files or searching.',
        'inputSchema': {   'properties': {   'project_path': {   'description': 'Target project root directory. '
                                                                                'IMPORTANT: Always pass the absolute '
                                                                                "directory path (e.g. '/path/to/repo') "
                                                                                'when working in multi-workspace '
                                                                                'setups or repositories outside CWD.',
                                                                 'type': 'string'}},
                           'type': 'object'},
        'name': 'get_architecture_graph'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Generates and returns a compact markdown map of all exported interfaces, classes, and types in '
                       'the project without crawling files.',
        'inputSchema': {   'properties': {   'project_path': {   'description': 'Target project root directory. '
                                                                                'IMPORTANT: Always pass the absolute '
                                                                                "directory path (e.g. '/path/to/repo') "
                                                                                'when working in multi-workspace '
                                                                                'setups or repositories outside CWD.',
                                                                 'type': 'string'}},
                           'type': 'object'},
        'name': 'get_api_surface'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Compresses a verbose developer prompt into an ultra-dense TOCP S-Expression. Runs '
                       'locally with the regex compiler after secret redaction; only in a self-hosted '
                       'deployment (TOKENSAFE_SELF_HOSTED=1, paid tier, BYOK key configured) may a '
                       'long prompt also be distilled by that provider.',
        'inputSchema': {   'properties': {   'prompt': {   'description': 'Natural language request from developer',
                                                           'type': 'string'}},
                           'required': ['prompt'],
                           'type': 'object'},
        'name': 'compress_prompt'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Context Budget HUD & Context Quality Score (Grade S/A/B/C/F): estimates context window usage, '
                       'headroom %, static tool/skill tax, and outputs a unified health grade. Call before large '
                       'multi-step tasks. When warning/critical or Grade C/F, call tokensafe:compact_conversation.',
        'inputSchema': {   'properties': {   'model': {   'description': 'Optional: model name to resolve window size '
                                                                         '(default: env TOKENSAFE_CONTEXT_WINDOW or '
                                                                         '200k)',
                                                          'type': 'string'},
                                             'session_id': {   'description': 'Optional: session identifier (default: '
                                                                              'mcp_session)',
                                                               'type': 'string'},
                                             'transcript_path': {   'description': 'Optional: path to the session '
                                                                                   'JSONL transcript; when provided, '
                                                                                   'REAL history mass is measured '
                                                                                   'instead of the instrumented floor '
                                                                                   '(recommended)',
                                                                    'type': 'string'},
                                             'window_tokens': {   'description': 'Optional: explicit context window '
                                                                                 'size in tokens',
                                                                  'type': 'integer'}},
                           'type': 'object'},
        'name': 'context_budget'},
    {   'annotations': {'destructiveHint': False, 'readOnlyHint': False},
        'description': 'On-demand context compaction: folds a long agent conversation transcript into a Consolidated '
                       'State Ledger with a 3-line Post-Compaction Orientation Digest (Active Goal, Last State, Next '
                       'Focus) so the agent immediately resumes without losing flow. Use when context_budget reports '
                       'warning/critical or Grade C/F.',
        'inputSchema': {   'properties': {   'invocation_num': {   'description': 'Optional: current turn number '
                                                                                  '(default 3; folding requires >= 3 '
                                                                                  'turns)',
                                                                   'type': 'integer'},
                                             'transcript_path': {   'description': 'Path to the JSONL transcript of '
                                                                                   'the current session',
                                                                    'type': 'string'}},
                           'required': ['transcript_path'],
                           'type': 'object'},
        'name': 'compact_conversation'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Per-stage shell command rewrites: prunes lockfiles, caps unbounded git log/show/blame/rg and '
                       'docker/kubectl logs, strips git push progress animations (--no-progress), wraps git commit '
                       'with tokensafe wrap when pre-commit/husky hooks exist, and quiets npm/pip installs, bounds '
                       'cat/curl output. Compound commands (a && b ; c) are optimized per stage without breaking '
                       'operators. Test commands (bun test, pytest, python -m unittest, vitest, jest) are '
                       'automatically wrapped or forced into run-once mode (CI=true, --watch=false, --forceExit) so '
                       'passing suites emit a clean 1-line summary and agents never hang on watch mode. Pass optional '
                       'cwd for test commands to unlock package.json runner detection for opaque yarn/npm test '
                       'scripts.',
        'inputSchema': {   'properties': {   'cmd': {'description': 'Alias for command', 'type': 'string'},
                                             'command': {'description': 'Raw bash command line', 'type': 'string'},
                                             'cwd': {   'description': 'Optional working directory the command will '
                                                                       'run in; enables the package.json peek that '
                                                                       'identifies the runner behind opaque yarn/npm '
                                                                       'test scripts',
                                                        'type': 'string'}},
                           'type': 'object'},
        'name': 'sanitize_command'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Slices unified diffs, omitting lockfiles and minimizing context lines to reduce tokens by up '
                       'to 80%.',
        'inputSchema': {   'properties': {   'diff': {'description': 'Raw git diff text', 'type': 'string'},
                                             'max_context': {   'description': 'Maximum surrounding context lines '
                                                                               '(default: 2)',
                                                                'type': 'integer'}},
                           'required': ['diff'],
                           'type': 'object'},
        'name': 'slice_diff'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Returns cumulative token and cost savings analytics.',
        'inputSchema': {'properties': {}, 'type': 'object'},
        'name': 'get_token_savings_metrics'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Pre-flight security & hygiene audit for commands or code snippets. Detects secret leaks, SQL '
                       'injection, TLS bypass (incl. git-level), CORS wildcard, destructive commands, raw grep, '
                       'in-place stream editing (sed -i, perl -i), and never-terminating streams (tail -f, watch, '
                       'docker attach).',
        'inputSchema': {   'properties': {   'cmd': {'description': 'Alias for command', 'type': 'string'},
                                             'code': {   'description': 'Optional: Code snippet, replacement diff, or '
                                                                        'file content to audit',
                                                         'type': 'string'},
                                             'command': {   'description': 'Optional: Terminal command line to audit',
                                                            'type': 'string'},
                                             'file_path': {   'description': 'Optional: File path being written or '
                                                                             'modified',
                                                              'type': 'string'}},
                           'type': 'object'},
        'name': 'guard_inspect'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Returns a clean, token-efficient directory tree up to depth N without permissions, timestamps, '
                       "or ignored folders (node_modules, .git, dist, .env). Replaces verbose ls -la. Pass '.' for "
                       "project root or a subfolder like 'src'.",
        'inputSchema': {   'properties': {   'depth': {   'description': 'Maximum traversal depth (default: 2, max: 4)',
                                                          'type': 'integer'},
                                             'max_entries': {   'description': 'Maximum entries to display before '
                                                                               'pruning (default: 80)',
                                                                'type': 'integer'},
                                             'path': {   'description': 'Path to the directory (relative to workspace '
                                                                        "or absolute, e.g. '.', './src')",
                                                         'type': 'string'},
                                             'root': {   'description': 'Workspace root for a relative path '
                                                                        '(default: session root)',
                                                         'type': 'string'},
                                             'project_path': {   'description': 'Alias of root',
                                                                  'type': 'string'}},
                           'required': ['path'],
                           'type': 'object'},
        'name': 'list_dir'},
    {   'annotations': {'readOnlyHint': True},
        'description': "Safe, token-bounded symbol/text search replacing raw grep/find (-90% tokens). '|' or \\d in "
                       'query auto-enables regex when use_regex is omitted; false forces literal.',
        'inputSchema': {   'properties': {   'case_sensitive': {   'description': 'Case-sensitive search',
                                                                   'type': 'boolean'},
                                             'cwd': {   'description': 'Base directory',
                                                        'type': 'string'},
                                             'max_results': {   'description': 'default 25, max 100',
                                                                'type': 'integer'},
                                             'path': {   'description': 'Directory to search',
                                                         'type': 'string'},
                                             'project_path': {   'description': 'Root directory',
                                                                 'type': 'string'},
                                             'query': {   'description': 'Text or identifier',
                                                          'type': 'string'},
                                             'mode': {   'description': 'symbol: AST symbols table',
                                                         'enum': ['auto', 'text', 'regex', 'glob', 'fuzzy', 'git', 'symbol'],
                                                         'type': 'string'},
                                             'kind': {   'description': 'symbol mode kind filter',
                                                         'type': 'string'},
                                             'graph_boost': {   'description': 're-rank hits by graph hub score (default true)',
                                                                'type': 'boolean'},
                                             'pattern': {   'description': 'Alias for query',
                                                            'type': 'string'},
                                             'file_path': {   'description': 'Alias for path',
                                                              'type': 'string'},
                                             'regex': {   'description': 'Alias for query',
                                                          'type': 'string'},
                                             'queries': {   'description': 'Batch: up to 20 query items',
                                                           'items': {   'properties': {   'case_sensitive': {'type': 'boolean'},
                                                                                          'glob': {'type': 'string'},
                                                                                          'kind': {'type': 'string'},
                                                                                          'graph_boost': {'type': 'boolean'},
                                                                                          'max_results': {'type': 'integer'},
                                                                                          'path': {'type': 'string'},
                                                                                          'pattern': {'type': 'string'},
                                                                                          'query': {'type': 'string'},
                                                                                          'type': {'enum': ['text', 'regex', 'glob', 'fuzzy', 'git', 'symbol'],
                                                                                                   'type': 'string'},
                                                                                          'use_regex': {'type': 'boolean'}},
                                                                        'type': 'object'},
                                                           'maxItems': 20,
                                                           'type': 'array'},
                                             'scope': {   'description': 'code|config|all; subdir in path',
                                                          'enum': ['code', 'config', 'all'],
                                                          'type': 'string'},
                                             'file_type': {   'description': 'extension (py) or language (python)',
                                                              'type': 'string'},
                                             'glob': {   'description': 'files matching glob (*.tsx)',
                                                          'type': 'string'},
                                             'use_regex': {   'description': 'auto-detect regex when omitted',
                                                              'type': 'boolean'}},
                           'type': 'object'},
        'name': 'scoped_search'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Expands a previously folded or stashed tool, command, file, or MCP result by its 8-character '
                       "hex hash anchor (e.g. 'a1b2c3d4' or '#a1b2c3d4'). Returns the full original text that "
                       'TokenSafe folded.',
        'inputSchema': {   'properties': {   'hash': {   'description': '8-character hex hash from the fold marker '
                                                                        "(e.g. 'a1b2c3d4' or '#a1b2c3d4')",
                                                         'type': 'string'},
                                         'offset': {'type': 'integer',
                                                    'minimum': 0,
                                                    'description': '0-based line offset for paging a large restore'},
                                         'limit': {'type': 'integer',
                                                   'minimum': 1,
                                                   'description': 'maximum lines to return (omit for the rest of the block)'},
                                         'query': {'type': 'string',
                                                   'description': 'Only lines containing every word of this filter (case-insensitive); offset/limit then walk the matches'}},
                           'required': ['hash'],
                           'type': 'object'},
        'name': 'expand_ref'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Fetches a web page URL and converts it to clean, readable Markdown with L1 memory, L2 SQLite '
                       '(web_cache.db), and L3 Team Sync caching (-80-95% tokens compared to raw HTML, 0ms on cache '
                       'hits). Over the response budget it returns a structural map (L<start>-<end> per heading) '
                       'instead of a blind cut: re-call with section=, lines= or query= to read the one part you need.',
        'inputSchema': {   'properties': {   'force_refresh': {   'description': 'If true, bypasses L1/L2/L3 cache and '
                                                                                 'fetches fresh page content from '
                                                                                 'network',
                                                                  'type': 'boolean'},
                                             'lines': {   'description': 'Line range to read from the cached page, '
                                                                         'e.g. "100-140"',
                                                          'type': 'string'},
                                             'query': {   'description': 'Rank the page sections against these terms and '
                                                                         'return the best 1-3 (BM25)',
                                                         'type': 'string'},
                                             'section': {   'description': 'Section title (or its index) to return in '
                                                                           'full, e.g. "Methods"',
                                                            'type': 'string'},
                                             'url': {   'description': 'Web URL to fetch and convert to Markdown',
                                                        'type': 'string'}},
                           'required': ['url'],
                           'type': 'object'},
        'name': 'read_web_page'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Fast targeted lookup of a package in project lockfiles (package-lock.json, bun.lock, '
                       'Cargo.lock, pnpm-lock.yaml) returning exact version and direct dependencies in <20 tokens '
                       'without dumping massive lockfiles.',
        'inputSchema': {   'properties': {   'lockfile_path': {   'description': 'Optional explicit path to lockfile; '
                                                                                 'defaults to nearest lockfile in '
                                                                                 'project',
                                                                  'type': 'string'},
                                             'package_name': {   'description': 'Name of the dependency package to '
                                                                                "inspect (e.g. 'zod', 'react', "
                                                                                "'tokio')",
                                                                 'type': 'string'}},
                           'required': ['package_name'],
                           'type': 'object'},
        'name': 'query_dependency'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Extracts targeted type signatures, interfaces, or class declarations from 3rd-party library '
                       'declaration files (.d.ts) in node_modules without directory crawling or reading multi-megabyte '
                       'bundles.',
        'inputSchema': {   'properties': {   'package_name': {   'description': 'Name of the npm package (e.g. '
                                                                                "'@stripe/stripe-js', 'fastify', "
                                                                                "'zod')",
                                                                 'type': 'string'},
                                             'project_root': {   'description': 'Optional project root directory',
                                                                 'type': 'string'},
                                             'symbol': {   'description': 'Name of the interface, type, or function to '
                                                                          "extract (e.g. 'Stripe', 'FastifyReply')",
                                                           'type': 'string'}},
                           'required': ['package_name', 'symbol'],
                           'type': 'object'},
        'name': 'slice_external_type'},
    {   'annotations': {'destructiveHint': False, 'readOnlyHint': False},
        'description': 'Downscales oversized screenshots/diagrams before passing them to LLM vision endpoints. Resizes '
                       'images exceeding max_edge (default: 1024px) while preserving aspect ratio and crispness, '
                       'keeping the original image intact on disk (-50-75% vision tokens).',
        'inputSchema': {   'properties': {   'image_path': {   'description': 'Absolute or relative path to the image '
                                                                              'file',
                                                               'type': 'string'},
                                             'max_edge': {   'description': 'Maximum width/height in pixels (default: '
                                                                            '1024)',
                                                             'type': 'integer'}},
                           'required': ['image_path'],
                           'type': 'object'},
        'name': 'optimize_image'},
    {   'annotations': {'destructiveHint': False, 'readOnlyHint': False},
        'description': 'Prunes obsolete intermediate tool read outputs in long conversation transcripts that have '
                       'since been modified by subsequent edits or re-read in later steps (-30-40% context mass).',
        'inputSchema': {   'properties': {   'transcript_path': {   'description': 'Path to the JSONL conversation '
                                                                                   'transcript to prune',
                                                                    'type': 'string'}},
                           'required': ['transcript_path'],
                           'type': 'object'},
        'name': 'prune_superseded'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Returns known dead-ends, failed hypotheses, and reverted code changes for this project to '
                       'prevent repeating unsuccessful approaches.',
        'inputSchema': {   'properties': {   'clear': {   'description': 'If true, clears the mistakes ledger',
                                                          'type': 'boolean'},
                                             'project_root': {   'description': 'Optional project root directory '
                                                                                '(defaults to current project)',
                                                                 'type': 'string'}},
                           'type': 'object'},
        'name': 'get_mistakes'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Reports live health and capability status of connected Frontend (tokensafe-ui/React) and '
                       'Backend (FastAPI/Go/Node) OUMV runtimes.',
        'inputSchema': {   'properties': {   'workspace_dir': {   'description': 'Optional workspace root directory',
                                                                  'type': 'string'}},
                           'type': 'object'},
        'name': 'oumv_status'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Progressive semantic context observation across tokensafe-ui, React 18/19 '
                       '(Zustand/Redux/Context/useReducer), Vue 3, and Backend (L0 Pulse ~30t, L1 Surface ~150t, L2 '
                       'Contract ~80t, L3 Source, L4 Traces) without wasting tokens on raw dumps.',
        'inputSchema': {   'properties': {   'level': {   'default': 'L0',
                                                          'description': 'Observation level (L0: Pulse, L1: Surface, '
                                                                         'L2: Contract, L3: Source, L4: Traces)',
                                                          'enum': ['L0', 'L1', 'L2', 'L3', 'L4'],
                                                          'type': 'string'},
                                             'runtime': {   'default': 'auto',
                                                            'description': 'Target runtime (frontend, backend, or '
                                                                           'auto-detect)',
                                                            'enum': ['frontend', 'backend', 'auto'],
                                                            'type': 'string'},
                                             'target': {   'description': "Target component ID, route (e.g. 'POST "
                                                                          "/api/products'), or DOM element "
                                                                          "('#submit-btn')",
                                                           'type': 'string'},
                                             'requestId': {'type': 'string', 'description': 'Optional OUMV requestId (cancellable; echoed by live results)'},
                                             'workspace_dir': {'type': 'string'}},
                           'type': 'object'},
        'name': 'oumv_observe'},
    {   'annotations': {'readOnlyHint': True},
        'description': "Answers 'Why is state X / why is button disabled?' (causality/why_state), performs impact "
                       'analysis: causality merges both runtimes and adds static cross-stack edges (frontend action '
                       '-> backend endpoint) with evidence; impact walks reverse dependencies plus cross-stack '
                       'frontend callers of matching backend endpoints; flow resolves the L2 path from a handler '
                       'through its callees to the client routes it calls.',
        'inputSchema': {   'properties': {   'query': {   'default': 'causality',
                                                          'description': 'Query type (causality, impact, why_state, '
                                                                         'flow)',
                                                          'enum': ['causality', 'impact', 'why_state', 'flow'],
                                                          'type': 'string'},
                                             'runtime': {   'default': 'auto',
                                                            'description': 'Target runtime',
                                                            'enum': ['frontend', 'backend', 'auto'],
                                                            'type': 'string'},
                                             'target': {   'description': 'Target component ID, state key, endpoint, '
                                                                          'or UI element',
                                                           'type': 'string'},
                                             'requestId': {'type': 'string', 'description': 'Optional OUMV requestId (cancellable; echoed by live results)'},
                                             'workspace_dir': {'type': 'string'}},
                           'type': 'object'},
        'name': 'oumv_understand'},
    {   'annotations': {'destructiveHint': False, 'readOnlyHint': False},
        'description': 'Applies Optimistic Concurrency Control (OCC) source edit with Babel AST JSX/TSX syntax guards, '
                       'TypeScript verification, and secret leak prevention. Offline fallback performs an OCC-verified '
                       'direct workspace edit with syntax pre-flight (.py via ast, .js via node --check) and an '
                       'automatic backup of the previous content.',
        'inputSchema': {   'properties': {   'expectedVersion': {   'description': 'Expected version token for '
                                                                                   'optimistic concurrency',
                                                                    'type': 'string'},
                                             'path': {'description': 'File path to modify', 'type': 'string'},
                                             'replacement': {   'description': 'Replacement source code',
                                                                'type': 'string'},
                                             'runtime': {   'default': 'auto',
                                                            'description': "Target runtime environment ('frontend', "
                                                                           "'backend', or 'auto')",
                                                            'enum': ['frontend', 'backend', 'auto'],
                                                            'type': 'string'},
                                             'symbol': {'description': 'Target symbol to edit', 'type': 'string'},
                                             'requestId': {'type': 'string', 'description': 'Optional OUMV requestId (cancellable; echoed by live results)'},
                                             'workspace_dir': {'type': 'string'}},
                           'required': ['path'],
                           'type': 'object'},
        'name': 'oumv_mutate'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Instantly verifies actions in memory (UI synthetic actions, React reducers/Zustand/Redux '
                       'actions, Context updaters, or Backend transactional sandbox) with structured state and surface '
                       'diffs. Without a live runtime it answers a labelled static subset instead of failing: file '
                       'existence, syntax, OCC version, and symbol/route presence (mode OFFLINE_STATIC_VERIFY).',
        'inputSchema': {   'properties': {   'action': {   'default': 'invoke',
                                                           'description': 'Action name (invoke, click, submit, or '
                                                                          'store action)',
                                                           'type': 'string'},
                                             'payload': {   'description': 'Request body or action payload',
                                                            'type': 'object'},
                                             'runtime': {   'default': 'auto',
                                                            'description': "Target runtime environment ('frontend', "
                                                                           "'backend', or 'auto')",
                                                            'enum': ['frontend', 'backend', 'auto'],
                                                            'type': 'string'},
                                             'sandbox': {   'description': 'Transactional sandbox (backend only): '
                                                                           '{"mode": "rollback"} runs the whole '
                                                                           'verify in one transaction and rolls it '
                                                                           'back; the result reports rolledBack, '
                                                                           'rollbackStatus and dbDiff',
                                                            'properties': {   'mode': {'enum': ['rollback'],
                                                                                       'type': 'string'}},
                                                            'required': ['mode'],
                                                            'type': 'object'},
                                             'target': {   'description': "Action target (component ID, e.g. 'cart', "
                                                                          "or 'POST /api/v1/orders' or '#submit-btn')",
                                                           'type': 'string'},
                                             'requestId': {'type': 'string', 'description': 'Optional OUMV requestId (cancellable; echoed by live results)'},
                                             'workspace_dir': {'type': 'string'}},
                           'required': ['target'],
                           'type': 'object'},
        'name': 'oumv_verify'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Unified cross-stack intelligence graph (spec §11): nodes and edges across frontend actions '
                       'and backend endpoints with evidence metadata. Queries: overview (graph summary, optionally '
                       'filtered by target), who_depends_on (which frontend code calls an endpoint), impact (affected '
                       'callers + suggested verification steps).',
        'inputSchema': {   'properties': {   'query': {   'default': 'overview',
                                                          'description': 'Graph query (overview, who_depends_on, impact)',
                                                          'enum': ['overview', 'who_depends_on', 'impact'],
                                                          'type': 'string'},
                                             'target': {   'description': "Target resource (e.g. '/api/orders' or "
                                                                          "'POST /api/orders')",
                                                          'type': 'string'},
                                             'workspace_dir': {'type': 'string'}},
                           'type': 'object'},
        'name': 'oumv_graph'},
    {
        'name': 'apply_edits',
        'annotations': {'readOnlyHint': False, 'destructiveHint': True},
        'description': 'Multi-hunk, multi-file editor (up to 50 files) with optional inline '
                       'verification. target/replacement are ARRAYS OF LINES: a raw newline inside a '
                       'string is unparseable. Dense code (quotes/tabs/backslashes) -> ONE hunk per '
                       'call, or start_line+end_line with no target. Hunks are validated in memory '
                       'first; CRLF line endings and file permissions are preserved.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'edits': {
                    'type': 'array',
                    'maxItems': 50,
                    'items': {
                        'type': 'object',
                        'properties': {
                            'path': {'type': 'string'},
                            'create': {'type': 'string'},
                            'overwrite': {'type': 'boolean'},
                            'hunks': {
                                'type': 'array',
                                'items': {
                                    'type': 'object',
                                    'properties': {
                                        'target': {'type': ['string', 'array'],
                                                   'items': {'type': 'string'},
                                                   'description': 'Exact block as lines; omit it with start_line+end_line'},
                                        'replacement': {'type': ['string', 'array'],
                                                        'items': {'type': 'string'},
                                                        'description': 'Replacement lines, never a raw-newline string'},
                                        'start_line': {'type': 'integer'},
                                        'end_line': {'type': 'integer'},
                                        'replace_all': {'type': 'boolean'},
                                        'match_whitespace': {'type': 'boolean'},
                                        'replacement_file': {'type': 'string'},
                                        'allow_unread_range': {'type': 'boolean'},
                                    },
                                    # A hunk may carry its replacement in replacement_file:
                                    # require one of the two, not 'replacement' alone
                                    # (host rejected replacement_file-only hunks with the
                                    # opaque 'Tool input failed inputSchema validation').
                                    'anyOf': [{'required': ['replacement']},
                                              {'required': ['replacement_file']}],
                                },
                            },
                        },
                        'required': ['path'],
                    },
                },
                'best_effort': {'type': 'boolean'},
                'cwd': {'type': 'string'},
                'dry_run': {'type': 'boolean', 'description': 'Validate every hunk, touch nothing'},
                'verify': {'type': ['string', 'boolean'],
                           'description': 'auto (project test command) | a command | false; bounded by TOKENSAFE_TOOL_TIMEOUT'},
                'strict_verify': {'type': 'boolean', 'description': 'Restore the files when verify fails'},
                'verify_timeout_sec': {'type': 'integer'},
            },
            'examples': [
                {'edits': [{'path': 'a.py',
                            'hunks': [{'target': ['return 1'], 'replacement': ['return 2']}]}]},
                {'edits': [{'path': 'a.py',
                            'hunks': [{'start_line': 10, 'end_line': 12,
                                       'replacement': ['return 3']}]}]},
            ],
            'required': ['edits'],
        },
    },
 {'name': 'edit_file',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Edit one file with hunks (target/replacement or start_line/end_line).',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'hunks': {'type': 'array', 'items': {'type': 'object', 'properties': {'target': {'type': 'string'}, 'replacement': {'type': 'string'}, 'start_line': {'type': 'integer'}, 'end_line': {'type': 'integer'}}}},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'},
                                 'strict_verify': {'type': 'boolean'},
                                 'verify_timeout_sec': {'type': 'integer'}},
                  'required': ['path', 'hunks']}},
 {'name': 'delete_range',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Delete whole lines start..end (1-based, inclusive) without sending source text.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'start': {'type': 'integer'},
                                 'end': {'type': 'integer'},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'}},
                  'required': ['path', 'start', 'end']}},
 {'name': 'move_range',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Move whole lines from..to to sit before line dest in the same file.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'from': {'type': 'integer'},
                                 'to': {'type': 'integer'},
                                 'dest': {'type': 'integer'},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'}},
                  'required': ['path', 'from', 'to', 'dest']}},
 {'name': 'rename_symbol',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Rename a NAME in ONE file (an identifier matching [A-Za-z_$][A-Za-z0-9_$]*); no source '
                 'text in the payload. Version strings and prose are refused — use apply_edits replace_all.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'old': {'type': 'string',
                                          'description': 'Identifier to replace: [A-Za-z_$][A-Za-z0-9_$]*'},
                                 'new': {'type': 'string',
                                          'description': 'New identifier, same shape ([A-Za-z_$][A-Za-z0-9_$]*)'},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'}},
                  'required': ['path', 'old', 'new']}},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Concurrent multi-query search engine: executes up to 20 text, regex, glob, fuzzy, or '
                       'read-only git queries in ONE call (<70ms local) without paying per-command remote check latency.',
        'inputSchema': {   'properties': {   'cwd': {'description': 'Optional working directory', 'type': 'string'},
                                             'queries': {   'description': 'Array of up to 20 search query objects',
                                                            'items': {   'properties': {   'case_sensitive': {   'description': 'Case-sensitive '
                                                                                                                                'search '
                                                                                                                                '(default '
                                                                                                                                'false)',
                                                                                                                 'type': 'boolean'},
                                                                                           'file_type': {   'description': 'Optional '
                                                                                                                           'file '
                                                                                                                           'type '
                                                                                                                           'filter '
                                                                                                                           "(e.g. "
                                                                                                                           "'typescript', "
                                                                                                                           "'python')",
                                                                                                            'type': 'string'},
                                                                                           'glob': {   'description': 'Optional '
                                                                                                                      'glob '
                                                                                                                      'filter '
                                                                                                                      "(e.g. "
                                                                                                                      "'*.ts')",
                                                                                                       'type': 'string'},
                                                                                           'max_results': {   'description': 'Max '
                                                                                                                             'matches '
                                                                                                                             'per '
                                                                                                                             'query '
                                                                                                                             '(default '
                                                                                                                             '25)',
                                                                                                              'type': 'integer'},
                                                                                           'output_mode': {   'description': 'Output '
                                                                                                                             'mode: '
                                                                                                                             'content, '
                                                                                                                             'files_with_matches, '
                                                                                                                             'or '
                                                                                                                             'count',
                                                                                                              'enum': [   'content',
                                                                                                                          'files_with_matches',
                                                                                                                          'count'],
                                                                                                              'type': 'string'},
                                                                                           'path': {   'description': 'Optional '
                                                                                                                      'subpath '
                                                                                                                      'to '
                                                                                                                      'scope '
                                                                                                                      'query',
                                                                                                       'type': 'string'},
                                                                                           'pattern': {   'description': 'Search '
                                                                                                                         'pattern, '
                                                                                                                         'text, '
                                                                                                                         'regex, '
                                                                                                                         'glob, '
                                                                                                                         'or '
                                                                                                                         'read-only '
                                                                                                                         'git '
                                                                                                                         'command '
                                                                                                                         '(alias: '
                                                                                                                         'query)',
                                                                                                          'type': 'string'},
                                                                                           'query': {   'description': 'Alias '
                                                                                                                       'for '
                                                                                                                       'pattern',
                                                                                                        'type': 'string'},
                                                                                           'type': {   'description': 'Query '
                                                                                                                      'type: '
                                                                                                                      'text, '
                                                                                                                      'regex, '
                                                                                                                      'glob, '
                                                                                                                      'fuzzy, '
                                                                                                                      'or '
                                                                                                                      'git',
                                                                                                       'enum': [   'text',
                                                                                                                   'regex',
                                                                                                                   'glob',
                                                                                                                   'fuzzy',
                                                                                                                   'git'],
                                                                                                       'type': 'string'}},
                                                                         'required': [],
                                                                         'type': 'object'},
                                                            'maxItems': 20,
                                                            'type': 'array'}},
                           'required': ['queries'],
                           'type': 'object'},
        'name': 'batch_search'},
 {'name': 'review_gatekeeper',
  'annotations': {'readOnlyHint': False},
  'description': 'Team Review Gatekeeper: Risk Router (Tier 0/1/2), pre-PR gate '
                 '(guard/secrets/syntax/tests/CI) and a 1-screen brief.',
  'inputSchema': {'type': 'object',
                  'properties': {'workspace_dir': {'type': 'string'},
                                 'base': {'type': 'string'},
                                 'head': {'type': 'string'},
                                 'staged': {'type': 'boolean'},
                                 'critic': {'type': 'boolean'},
                                 'critic_bundle': {'type': 'boolean'},
                                 'test_cmd': {'type': 'string'},
                                 'format': {'type': 'string', 'enum': ['json', 'markdown']}}}}]


_LEAN_TOOL_NAMES = frozenset({"smart_read_file", "scoped_search", "apply_edits", "repo_map", "oumv", "session_context"})


def _compress_schema(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _compress_schema(v) for k, v in node.items() if k != "description"}
    if isinstance(node, list):
        return [_compress_schema(v) for v in node]
    return node


def _lean_tool(tool: Dict[str, Any]) -> Dict[str, Any]:
    # Lean pays for parameter names/types only: property prose is dropped from the
    # re-sent schema while the tool description keeps the usage rule. The server
    # accepts the same parameters.
    clone = dict(tool)
    schema = tool.get("inputSchema")
    if isinstance(schema, dict):
        clone["inputSchema"] = _compress_schema(schema)
    return clone


def _tool_profile() -> str:
    """`""` (default), `lean` or `full`. TOKENSAFE_TOOL_PROFILE is an alias."""
    return (
        fget("os", os).environ.get("TOKENSAFE_MCP_PROFILE") or fget("os", os).environ.get("TOKENSAFE_TOOL_PROFILE") or ""
    ).strip().lower()


TOOLS = [{'name': 'smart_read_file',
  'annotations': {'readOnlyHint': True},
  'description': 'AST-skeleton reader. endpoint="POST /api/x" resolves route→handler body + path + lines + version in one call; '
                 'path+symbol for one file; targets=[{path,symbol}] for 2-8 at once; package_name+symbol for .d.ts.',
  'inputSchema': {'type': 'object',
                  'properties': {'endpoint': {'type': 'string',
                                              'description': "'METHOD /path' repo route target"},
                                 'path': {'type': 'string', 'description': 'File path'},
                                 'symbol': {'type': 'string',
                                            'description': "Identifier, 'Type.Method', endpoint or schema "
                                                           'model; a non-declaration returns the enclosing '
                                                           'body'},
                                 'start_line': {'type': 'integer'},
                                 'end_line': {'type': 'integer'},
                                 'dep_mode': {'type': 'string', 'enum': ['signature', 'full', 'none']},
                                 'include_deps': {'type': 'boolean'},
                                 'force_full': {'type': 'boolean'},
                                 'keys': {'type': 'array',
                                          'items': {'type': 'string'},
                                          'description': 'String catalogs (i18n): exact values for these keys or prefixes instead of the digest'},
                                 'if_modified_since': {'type': 'string',
                                                       'description': 'ISO timestamp, nanosecond mtime or version from a '
                                                                      'previous response; an unchanged file returns a one-line stub'},
                                 'diff_since': {'type': 'string',
                                                'description': 'ISO timestamp, ns mtime, or sha256 version from a '
                                                               'previous read; a changed file returns only the hunks'},
                                 'include_image': {'type': 'boolean',
                                                   'description': 'For image paths: attach a downscaled preview'},
                                 'page': {'type': 'integer',
                                          'description': 'PDF page (1-based) with include_image'},
                                 'pages': {'type': 'string',
                                           'description': "PDF pages, e.g. '1-3' or '1,4-6' (default all)"},
                                 'region': {'type': 'string',
                                            'description': 'Image crop x,y,w,h before downscale'},
                                 'max_edge': {'type': 'integer',
                                              'description': 'Image preview max edge (256-1024, default 1024)'},
                                 'targets': {'type': 'array',
                                             'maxItems': 8,
                                             'items': {'type': 'object',
                                                       'properties': {'path': {'type': 'string'},
                                                                      'symbol': {'type': 'string'}},
                                                       'required': ['path']}},
                                 'package_name': {'type': 'string', 'description': '.d.ts npm package'},
                                 'root': {'type': 'string',
                                          'description': 'Workspace root for relative paths (default: session root)'}},
                  'anyOf': [{'required': ['path']}, {'required': ['endpoint']}, {'required': ['package_name']},
                            {'required': ['targets']}]}},
 {'name': 'scoped_search',
  'annotations': {'readOnlyHint': True},
  'description': 'Search replacing grep/find: query+scope, or queries=[{query|pattern,type,path,glob}] batch (max 20). '
                 'include="skeleton" only when you will read that hit file next: otherwise it duplicates the payload you are about to fetch.',
  'inputSchema': {'type': 'object',
                  'properties': {'query': {'type': 'string'},
                                 'pattern': {'type': 'string', 'description': 'Alias for query'},
                                 'file_path': {'type': 'string', 'description': 'Alias for path'},
                                 'regex': {'type': 'string', 'description': 'Alias for query'},
                                 'mode': {'type': 'string',
                                          'enum': ['auto', 'text', 'regex', 'glob', 'fuzzy', 'git', 'symbol'],
                                          'description': 'symbol: AST symbols table'},
                                 'kind': {'type': 'string', 'description': 'symbol mode kind filter'},
                                 'graph_boost': {'type': 'boolean',
                                                 'description': 're-rank hits by graph hub score (default true)'},
                                 'scope': {'type': 'string',
                                           'enum': ['code', 'config', 'all'],
                                           'description': 'code|config|all; subdir in path'},
                                 'file_type': {'type': 'string',
                                               'description': 'extension (py) or language (python)'},
                                 'glob': {'type': 'string', 'description': 'files matching glob (*.tsx)'},
                                 'path': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'root': {'type': 'string', 'description': 'Workspace root'},
                                 'max_results': {'type': 'integer', 'description': 'default 25'},
                                 'per_file': {'type': 'integer'},
                                 'include': {'type': 'string',
                                             'enum': ['skeleton'],
                                             'description': 'skeleton: append top-hit skeletons'},
                                 'skeleton_top': {'type': 'integer',
                                                  'minimum': 1,
                                                  'maximum': 5},
                                 'queries': {'type': 'array',
                                             'maxItems': 20,
                                             'description': 'batch: {pattern, glob?}',
                                             'items': {'type': 'object',
                                                       'properties': {
                                                           'pattern': {'type': 'string'},
                                                           'query': {'type': 'string'},
                                                           'type': {'type': 'string',
                                                                    'enum': ['text', 'regex', 'glob', 'fuzzy', 'git', 'symbol']},
                                                           'kind': {'type': 'string'},
                                                           'path': {'type': 'string'},
                                                           'glob': {'type': 'string'},
                                                           'file_type': {'type': 'string'},
                                                           'scope': {'type': 'string'},
                                                           'case_sensitive': {'type': 'boolean'},
                                                           'graph_boost': {'type': 'boolean'},
                                                           'max_results': {'type': 'integer'},
                                                           'output_mode': {'type': 'string'}
                                                       }}}}}},
 {'name': 'apply_edits',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Edits source in place and returns the verify verdict. Shape: '
                 'edits=[{path, hunks:[{target, replacement}]}], or a {start_line, end_line} '
                 'hunk with no target. Send target/replacement as arrays of lines, never a '
                 'string.',
  'inputSchema': {'type': 'object',
                  'properties': {'edits': {'type': 'array',
                                           'maxItems': 50,
                                           'items': {'type': 'object',
                                                     'properties': {'path': {'type': 'string'},
                                                                    'create': {'type': 'string'},
                                                                    'overwrite': {'type': 'boolean'},
                                                                    'hunks': {'type': 'array',
                                                                              'items': {'type': 'object',
                                                                                        'properties': {'target': {'type': ['string', 'array'],
                                                                                                       'items': {'type': 'string'}},
                                                                                                       'replacement': {'type': ['string', 'array'],
                                                                                                       'items': {'type': 'string'}},
                                                                                                       'start_line': {'type': 'integer'},
                                                                                                       'end_line': {'type': 'integer'},
                                                                                                       'replace_all': {'type': 'boolean'},
                                                                                                       'match_whitespace': {'type': 'boolean'},
                                                                                                       'replacement_file': {'type': 'string'},
                                                                                                       'allow_unread_range': {'type': 'boolean'}},
                                                                                        'anyOf': [{'required': ['replacement']},
                                                                                                  {'required': ['replacement_file']}]}}},
                                                     }},
                                 'path': {'type': 'string',
                                          'description': 'Single-file shorthand: fills the path of every edit '
                                                         'that omits one'},
                                 'dry_run': {'type': 'boolean'},
                                 'best_effort': {'type': 'boolean'},
                                 'cwd': {'type': 'string'},
                                 'root': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'strict_verify': {'type': 'boolean'},
                                 'verify_timeout_sec': {'type': 'integer'}},
                  'examples': [{'edits': [{'path': 'a.py',
                                           'hunks': [{'target': ['return 1'],
                                                      'replacement': ['return 2']}]}]},
                               {'edits': [{'path': 'a.py',
                                           'hunks': [{'start_line': 10, 'end_line': 12,
                                                      'replacement': ['return 3']}]}]}],
                  'required': ['edits']}},
 {'name': 'edit_file',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Edit one file with hunks (target/replacement or start_line/end_line). '
                 'One hunk for dense code; verify defaults to auto.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'hunks': {'type': 'array', 'items': {'type': 'object', 'properties': {'target': {'type': 'string'}, 'replacement': {'type': 'string'}, 'start_line': {'type': 'integer'}, 'end_line': {'type': 'integer'}}}},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'},
                                 'strict_verify': {'type': 'boolean'},
                                 'verify_timeout_sec': {'type': 'integer'}},
                  'required': ['path', 'hunks']}},
 {'name': 'delete_range',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Delete whole lines start..end (1-based, inclusive) without sending source text. '
                 'end clamps to EOF; refuses to delete every line of the file. verify defaults to '
                 'the project test command.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'start': {'type': 'integer'},
                                 'end': {'type': 'integer'},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'}},
                  'required': ['path', 'start', 'end']}},
 {'name': 'move_range',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Move whole lines from..to (1-based, inclusive) to sit before line dest in the '
                 'same file, without sending source text. dest is a line in the ORIGINAL file; '
                 'dest = line_count + 1 appends at EOF; dest inside the block is rejected. verify '
                 'defaults to the project test command.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'from': {'type': 'integer'},
                                 'to': {'type': 'integer'},
                                 'dest': {'type': 'integer'},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'}},
                  'required': ['path', 'from', 'to', 'dest']}},
 {'name': 'rename_symbol',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Rename a NAME in ONE file: a Python/JS identifier matching [A-Za-z_$][A-Za-z0-9_$]* '
                 '(foo, _bar, $x, Type.Method is NOT one). Not for version strings, prose or paths — '
                 'use apply_edits with replace_all for those. Boundary-aware (?<![\\w$])old(?![\\w$]), no '
                 'source text in the payload. Textual, not AST: it also rewrites strings/comments; '
                 'verify defaults to the project test command.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'old': {'type': 'string',
                                          'description': 'Identifier to replace: [A-Za-z_$][A-Za-z0-9_$]* (letters, digits, _ or $); a version like 5.15.0 is refused'},
                                 'new': {'type': 'string',
                                          'description': 'New identifier with the same shape ([A-Za-z_$][A-Za-z0-9_$]*); must differ from old'},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'}},
                  'required': ['path', 'old', 'new']}},
 {'name': 'repo_map',
  'annotations': {'readOnlyHint': True},
  'description': "Structure without crawling: view='graph' (God Nodes), 'api' (exports) or 'tree' "
                 '(directories).',
  'inputSchema': {'type': 'object',
                  'properties': {'view': {'type': 'string', 'enum': ['graph', 'api', 'tree', 'importers']},
                                 'project_path': {'type': 'string',
                                                  'description': 'Absolute path in multi-repo setups'},
                                 'path': {'type': 'string'},
                                 'root': {'type': 'string',
                                          'description': 'Workspace root for relative paths (default: session root)'},
                                 'depth': {'type': 'integer',
                                           'minimum': 1,
                                           'description': 'tree: levels to list (1 = directories only, 2 = include files)'}}}},
 {'name': 'session_context',
  'annotations': {'readOnlyHint': False},
  'description': "Context hygiene: budget, compact, prune, mistakes, metrics, turn, remember, "
                 "recall, forget, recall_transcript, ingress_show, ingress_stats.",
  'inputSchema': {'type': 'object',
                  'properties': {'action': {'type': 'string',
                                            'enum': ['budget', 'compact', 'prune', 'mistakes', 'metrics',
                                                     'turn', 'remember', 'recall', 'forget',
                                                     'recall_transcript', 'ingress_show', 'ingress_stats']},
                                 'model': {'type': 'string',
                                           'description': 'budget: model name'},
                                 'transcript_path': {'type': 'string',
                                                     'description': 'budget/compact/prune: host transcript '
                                                                    'file (prune requires it)'},
                                 'root': {'type': 'string',
                                          'description': 'turn: workspace root for the footer'},
                                 'kind': {'type': 'string',
                                          'enum': ['decision', 'note', 'preference'],
                                          'description': 'remember: kind'},
                                 'text': {'type': 'string',
                                          'description': 'remember: the memory text'},
                                 'files': {'type': 'array',
                                           'items': {'type': 'string'},
                                           'description': 'remember: files touched'},
                                 'why': {'type': 'string',
                                          'description': 'remember: rejected alternative, and why'},
                                 'author': {'type': 'string',
                                            'enum': ['user', 'agent'],
                                            'description': 'remember: who stated it'},
                                 'id': {'type': 'string',
                                        'description': 'forget: entry id; recall_transcript: '
                                                       '<session>:<index> drill-down'},
                                 'hash': {'type': 'string',
                                          'description': 'ingress_show: staged prompt handle'},
                                 'section': {'type': 'integer',
                                             'description': 'ingress_show: section index'},
                                 'max_tokens': {'type': 'integer',
                                                'description': 'ingress_show: section budget '
                                                               '(default 1500)'},
                                 'query': {'type': 'string',
                                           'description': 'recall/recall_transcript: terms'},
                                 'scope': {'type': 'string',
                                           'enum': ['this', 'project', 'all'],
                                           'description': 'recall_transcript: scope'},
                                 'since': {'type': 'string',
                                           'description': 'recall_transcript: ISO lower bound'},
                                 'until': {'type': 'string',
                                           'description': 'recall_transcript: ISO upper bound'},
                                 'limit': {'type': 'integer'},
                                 'workspace_dir': {'type': 'string'}}}},
 {'name': 'oumv',
  'annotations': {'readOnlyHint': False},
  'description': "Runtime graph for React/Vue/Solid/Angular, Gin/Chi, FastAPI/Starlette/Flask/Django, "
                 "Express/Fastify/Next, Elysia, ASP.NET Core, Spring Boot, Laravel/Symfony. brief/observe "
                 "answer structure; understand answers impact; mutate is an OCC edit (expectedVersion=). "
                 "Reads work offline from the static graph; writes need Solo+.",
  'inputSchema': {'type': 'object',
                  'properties': {'action': {'type': 'string',
                                            'enum': ['status',
                                                     'observe',
                                                     'brief',
                                                     'understand',
                                                     'verify',
                                                     'mutate',
                                                     'graph',
                                                     'index',
                                                     'preview',
                                                     'build',
                                                     'cancel']},
                                 'level': {'type': 'string'},
                                 'query': {'type': 'string'},
                                 'target': {'type': 'string'},
                                 'path': {'type': 'string',
                                          'description': 'File to observe (becomes the target, L1 answers for '
                                                         'that file) or the target repo root for status'},
                                 'symbol': {'type': 'string'},
                                 'replacement': {'type': 'string'},
                                 'expectedVersion': {'type': 'string',
                                                     'description': 'OCC token from observe file.version; '
                                                                    'offline mutate enforces it'},
                                 'kinds': {'type': 'array',
                                           'items': {'type': 'string'},
                                           'description': 'index: symbol-kind filter (function, class, ...)'},
                                 'limit': {'type': 'integer'},
                                 'verbose': {'type': 'boolean',
                                             'description': 'status/brief: return the full adapter contract / '
                                                            'full skeleton instead of the compact default'},
                                 'batch': {'type': 'array',
                                           'items': {'type': 'object'},
                                           'description': 'preview: batch edits envelope (wire 1.5.0+)'},
                                 'timeout_ms': {'type': 'integer',
                                                'description': 'preview/build: per-call budget (§3/§14.3)'},
                                 'verify_action': {'type': 'string',
                                                   'enum': ['invoke', 'click', 'submit'],
                                                   'description': 'verify: action kind to verify (default invoke)'},
                                 'payload': {'type': 'object',
                                             'description': 'verify: request body/action payload; may carry '
                                                            "expectedVersion and symbol for the offline static "
                                                            'checks'},
                                 'requestId': {'type': 'string',
                                               'description': 'caller-chosen id for observe/understand/mutate/'
                                                              'verify/preview/build; cancel: id to cancel or '
                                                              "target='last'"},
                                 'workspace_dir': {'type': 'string',
                                                   'description': 'Target repo root; for '
                                                                  'status/observe/understand/verify/graph/index/preview/build/cancel '
                                                                  'also accepted as path'}}}},
 {'name': 'review_gatekeeper',
  'annotations': {'readOnlyHint': False},
  'description': 'Team Review Gatekeeper: deterministic Risk Router (Tier 0/1/2), pre-PR gate '
                 '(guard/secrets/syntax/tests/CI), blast radius, routes and a 1-screen brief. '
                 'run_helper(action="review") stays as an alias.',
  'inputSchema': {'type': 'object',
                  'properties': {'workspace_dir': {'type': 'string',
                                                   'description': 'Target repo root (defaults to the session workspace)'},
                                 'root': {'type': 'string', 'description': 'Alias for workspace_dir'},
                                 'base': {'type': 'string', 'description': 'Base ref (defaults to repo policy base_branch)'},
                                 'head': {'type': 'string', 'description': 'Head ref (default HEAD)'},
                                 'staged': {'type': 'boolean', 'description': 'Review the staged index instead of a range'},
                                 'critic': {'type': 'boolean', 'description': 'Force the optional Gemini critic on/off'},
                                 'critic_bundle': {'type': 'boolean', 'description': 'Include the token-bounded critic bundle'},
                                 'test_cmd': {'type': 'string', 'description': 'Override the repo test_command'},
                                 'format': {'type': 'string',
                                            'enum': ['json', 'markdown'],
                                            'description': 'Output format (default json)'}}}},
 {'name': 'run_helper',
  'annotations': {'readOnlyHint': False},
  'description': "Utilities: guard, review, web, compute, sanitize, diff, expand, deps, compress, "
                 "dict, image, bundle-probe. guard checks a command for destructive patterns; it is "
                 "not a sandbox.",
  'inputSchema': {'type': 'object',
                  'properties': {'action': {'type': 'string',
                                            'enum': ['guard',
                                                     'review',
                                                     'web',
                                                     'compute',
                                                     'sanitize',
                                                     'diff',
                                                     'expand',
                                                     'deps',
                                                     'compress',
                                                     'dict',
                                                     'image',
                                                     'bundle-probe']},
                                 'command': {'type': 'string'},
                                 'code': {'type': 'string'},
                                 'program': {'type': 'string',
                                             'description': 'compute: Python; INPUT={root, files:[{path,text}]}; stdlib only (no os); set RESULT'},
                                 'paths': {'type': 'array',
                                           'items': {'type': 'string'}},
                                 'max_result_bytes': {'type': 'integer'},
                                 'file_path': {'type': 'string'},
                                 'diff': {'type': 'string'},

                                 'package_name': {'type': 'string'},

                                 'lockfile_path': {'type': 'string'},

                                 'url': {'type': 'string'},
                                 'urls': {'type': 'array',
                                          'items': {'type': 'string'}},
                                 'section': {'type': 'string'},
                                 'lines': {'type': 'string'},
                                 'query': {'type': 'string'},
                                 'hash': {'type': 'string'},

                                 'offset': {'type': 'integer',
                                            'minimum': 0},
                                 'limit': {'type': 'integer',
                                           'minimum': 1},
                                 'image_path': {'type': 'string'},
                                 'max_edge': {'type': 'integer'},
                                 'prompt': {'type': 'string'},

                                 'expect': {'type': 'array',
                                            'items': {'type': 'string'}},
                                 'reject': {'type': 'array',
                                            'items': {'type': 'string'}},
                                 'chunks': {'type': 'array',
                                            'items': {'type': 'string'}},
                                 'timeout_ms': {'type': 'integer'}}}}]


def _tighten_apply_edits_schema() -> None:
    """Put the scoping rule where the model reads it on every request.

    The 2026-11-27 matrix left one outlier: the model dropped start_line/end_line,
    got -32011 target_not_unique, and paid a re-read before retrying. The runtime
    now answers with occurrence lines and suggested hunks, and the tool text says
    where the range comes from, so the retry is a one-parameter fix.
    """
    for tool in fget("TOOLS", TOOLS):
        if tool.get("name") != "apply_edits":
            continue
        hunks = tool["inputSchema"]["properties"]["edits"]["items"]["properties"]["hunks"]
        hunks["description"] = (
            "Replacement hunks: each item = `replacement` plus `target` or "
            "`start_line/end_line`; the string form is rejected from 5.15; auto-scopes "
            "to the last read window."
        )
        _density_rule = (
            " Dense code: ONE hunk per call; on 'could not be parsed as JSON' retry "
            "with start_line/end_line and no target."
        )
        if "Dense code" not in str(tool.get("description") or ""):
            tool["description"] = str(tool.get("description") or "") + _density_rule
        hunks["items"]["properties"]["start_line"]["description"] = (
            "1-based first line; from the slice header (// --- Lx-Ly)"
        )
        tool["inputSchema"]["properties"]["allow_unread_range"] = {
            "type": "boolean",
            "description": "Target-less hunks on lines this session never read",
        }
        hunks["items"]["properties"]["allow_unread_range"] = {
            "type": "boolean",
            "description": "Same, per hunk",
        }
        hunks["items"]["properties"]["replacement_file"] = {
            "type": "string",
            "description": "UTF-8 file holding the replacement text (cap 256 KB)",
        }


    for tool in fget("FULL_TOOLS", FULL_TOOLS):
        if tool.get("name") != "apply_edits":
            continue
        rule = (
            " Dense code (quotes/tabs/backslashes): send ONE hunk per call; on a JSON "
            "parse failure retry a line range with no target. Prefer delete_range/"
            "move_range/rename_symbol — they carry no source text."
        )
        if "Dense code" not in str(tool.get("description") or ""):
            tool["description"] = str(tool.get("description") or "") + rule
        full_hunks = tool["inputSchema"]["properties"]["edits"]["items"]["properties"]["hunks"]
        full_hunks["items"]["properties"]["replacement_file"] = {
            "type": "string",
            "description": (
                "UTF-8 file whose content is used as `replacement` (cap 256 KB): "
                "no source text in the payload, no JSON escaping."
            ),
        }
        tool["inputSchema"]["properties"].setdefault("allow_unread_range", {
            "type": "boolean",
            "description": "Target-less hunks only: allow unreceived line ranges.",
        })


_tighten_apply_edits_schema()

def _tighten_run_helper_schema() -> None:
    """`root` names the project for the helpers that resolve one (dict above all).

    The dict root fell back to the server cwd — the installed package dir — and
    the schema offered no way to name the project, so two dict calls in the
    2026-12-04 transcripts dead-ended there and the catalogs were read raw.
    """
    for tool in [*fget("TOOLS", TOOLS), *fget("FULL_TOOLS", FULL_TOOLS)]:
        if tool.get("name") != "run_helper":
            continue
        props = tool["inputSchema"]["properties"]
        props["root"] = {
            "type": "string",
            "description": "Project root for dict/deps/diff/compute when the server cwd is not the project",
        }
        props["cwd"] = {"type": "string", "description": "Alias of root"}
        # The rest of the tool surface calls the same thing project_path or
        # workspace_dir; an agent that reuses that spelling here had it dropped
        # and the helper resolved against the server cwd instead (2026-12-16).
        props["project_path"] = {"type": "string", "description": "Alias of root"}
        props["workspace_dir"] = {"type": "string", "description": "Alias of root"}


_tighten_run_helper_schema()

_TOOL_TITLES = {
    "smart_read_file": "Read file skeleton",
    "smart_bundle": "Read several symbols",
    "get_architecture_graph": "Architecture graph",
    "get_api_surface": "API surface",
    "compress_prompt": "Compress prompt",
    "context_budget": "Context budget",
    "compact_conversation": "Compact conversation",
    "sanitize_command": "Sanitize command",
    "slice_diff": "Slice diff",
    "get_token_savings_metrics": "Savings metrics",
    "get_turn_savings": "Turn savings",
    "get_import_neighborhood": "Import neighborhood",
    "guard_inspect": "Guard inspect",
    "list_dir": "List directory",
    "scoped_search": "Search code",
    "expand_ref": "Expand reference",
    "read_web_page": "Read web page",
    "query_dependency": "Query dependency",
    "slice_external_type": "Slice external type",
    "optimize_image": "Optimize image",
    "prune_superseded": "Prune superseded reads",
    "get_mistakes": "Mistakes ledger",
    "apply_edits": "Apply edits",
    "edit_file": "Edit one file",
    "delete_range": "Delete lines",
    "move_range": "Move lines",
    "rename_symbol": "Rename symbol",
    "batch_search": "Batch search",
    "review_gatekeeper": "Review gatekeeper",
    "repo_map": "Repository map",
    "session_context": "Session context",
    "oumv": "OUMV runtime graph",
    "oumv_status": "OUMV status",
    "oumv_observe": "OUMV observe",
    "oumv_understand": "OUMV understand",
    "oumv_mutate": "OUMV mutate",
    "oumv_verify": "OUMV verify",
    "oumv_graph": "OUMV graph",
    "run_helper": "Run helper",
}


_DESTRUCTIVE_TOOLS = frozenset({
    "apply_edits", "edit_file", "delete_range", "move_range", "rename_symbol",
})


def _label_and_annotate_tools() -> None:
    """Give every advertised tool a title and a spec-accurate destructiveHint.

    Idempotent: FULL_TOOLS also holds the legacy names, and the loop below appends
    TOOLS to it, so a tool can be visited twice.
    """
    for tool in list(fget("TOOLS", TOOLS)) + list(fget("FULL_TOOLS", FULL_TOOLS)):
        name = tool.get("name")
        title = fget("_TOOL_TITLES", _TOOL_TITLES).get(name)
        if not title:
            continue
        # Top-level `title` is the spec's field (annotations.title is deprecated
        # since 2025-06-18); a host renders it instead of the snake_case name.
        if "title" not in tool:
            tool["title"] = title
        annotations = tool.setdefault("annotations", {})
        if name in fget("_DESTRUCTIVE_TOOLS", _DESTRUCTIVE_TOOLS):
            annotations["destructiveHint"] = True
        elif "destructiveHint" not in annotations:
            # Read-only tools are additive by definition; the rest write without
            # deleting, which is exactly what false means.
            annotations["destructiveHint"] = False


_label_and_annotate_tools()

for _tool in TOOLS:
    if not any(existing.get("name") == _tool["name"] for existing in FULL_TOOLS):
        FULL_TOOLS.append(_tool)

def handle_tool_call(name: str, args: dict) -> dict:
    name = fget("_canonical_tool_name", _canonical_tool_name)(name)
    if args is None or not isinstance(args, dict):
        args = {}
    # Bind this call to a host conversation when PreToolUse left a marker for
    # exactly this tool + args. Unbound calls stay empty (the footer says
    # "turn boundary unknown") instead of borrowing another window's data.
    try:
        from tokensafe.host_session import resolve_conversation_details as _resolve_host_conversation
        _bound_conv, _bound_exact, _bound_reason = _resolve_host_conversation(
            name,
            args,
            workspace=str(
                args.get("root") or args.get("cwd") or args.get("workspace_dir")
                or args.get("project_path") or ""
            ) or (fget("_workspace_root", _workspace_root)() or ""),
        )
    except Exception:
        _bound_conv, _bound_exact, _bound_reason = "", False, "resolver_error"
    fget("_HOST_CONVERSATION", _HOST_CONVERSATION).set((_bound_conv, _bound_exact))
    fget("_HOST_BINDING_REASON", _HOST_BINDING_REASON).set(_bound_reason)
    try:
        from tokensafe import call_context as _call_ctx_mod
        _call_ctx = _call_ctx_mod.current()
        if _call_ctx is not None:
            # The transport thread shapes the result after this worker returns;
            # the call object is the only bridge that carries the binding there.
            _call_ctx.host_conversation_id = _bound_conv
    except Exception:
        pass
    try:
        result = fget("_dispatch_tool_call", _dispatch_tool_call)(name, args)
        if name == "smart_read_file" and isinstance(result, dict) and not result.get("isError") and not result.get("_oumv_delegated"):
            content_parts = result.get("content") or []
            text_out = "".join(p.get("text", "") for p in content_parts if isinstance(p, dict))
            path = args.get("path") or args.get("file_path") or args.get("file") or ""
            symbol = (args.get("symbol") or args.get("sym") or args.get("target") or "").strip()
            _, eff_dep_mode = fget("_resolve_dep_mode", _resolve_dep_mode)(args)
            cache_sym = f"{symbol}@{eff_dep_mode}" if (symbol and eff_dep_mode != "signature") else symbol
            is_ranged = args.get("start_line") is not None or args.get("end_line") is not None
            is_quota_truncated = (
                "[TokenSafe Community 500k limit reached:" in text_out
                or "// Quota exceeded" in text_out
                or ("monthly limit (" in text_out and "optimizations paused" in text_out)
            )
            # Same resolution as the read (the call's `root` first): rebuilding the
            # path from the session root recorded worktree B's content under
            # worktree A's file and later served it there as a pointer hit.
            abs_path = fget("_resolve_read_cache_path", _resolve_read_cache_path)(path, args.get("root") or args.get("cwd")) if path else ""
            if abs_path:
                # Our own read is the newest "seen" state for this file. The
                # PostToolUse snapshot only arrives on hosts that deliver MCP
                # calls to the hook, so without this the next native Edit asked
                # "changed on disk" after a read that had just happened.
                try:
                    from tokensafe.file_state import FileState
                    FileState.record_seen(abs_path)
                except Exception:
                    pass
            if text_out and abs_path and not is_ranged and not is_quota_truncated:
                active_ws = fget("_workspace_root", _workspace_root)()
                cur_hash = fget("AgentFirewall", AgentFirewall)._file_content_hash(abs_path)
                # `// [TS: unchanged]` and `// [TS diff ...]` are delta views, not
                # the file body: recording them as delivered content poisons both
                # the pointer cache and the diff baseline.
                is_ts_payload = text_out.startswith(("// [TS:", "// [TS diff"))
                if not is_ts_payload:
                    fget("_remember_delivered", _remember_delivered)(abs_path, symbol, eff_dep_mode, cur_hash)
                    # Never overwrite cached skeleton with a firewall header or pointer hit
                    if not fget("AgentFirewall", AgentFirewall).is_cache_hit_header(text_out):
                        try:
                            fget("AgentFirewall", AgentFirewall).record_cache(
                                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                                file_path=abs_path,
                                content=text_out,
                                symbol=cache_sym,
                                tracker=fget("_get_safe_tracker", _get_safe_tracker)()
                            )
                        except Exception:
                            pass
                        # Raw baseline for the next diff_since read. Only plain
                        # reads qualify; symbol/range responses are not full bodies.
                        if not symbol:
                            try:
                                from tokensafe.read_baseline import store as _store_baseline
                                st = fget("os", os).stat(abs_path)
                                if st.st_size <= 128 * 1024:
                                    with open(abs_path, "r", encoding="utf-8", errors="replace") as fh:
                                        raw_text = fh.read()
                                    _store_baseline(
                                        fget("_mcp_session_id", _mcp_session_id)(),
                                        abs_path,
                                        raw_text,
                                        mtime_ns=st.st_mtime_ns,
                                        sha256=cur_hash,
                                        tracker=fget("_get_safe_tracker", _get_safe_tracker)(),
                                    )
                            except Exception:
                                pass
                try:
                    from tokensafe.adapter_core import get_oumv_read_edit_advisory
                    oumv_note = get_oumv_read_edit_advisory(active_ws or fget("os", os).path.dirname(abs_path), abs_path, fget("_mcp_session_id", _mcp_session_id)())
                    if oumv_note:
                        # Make the one-shot advisory concrete: the warm graph knows
                        # how many importers/callers this file has, so the next
                        # oumv call is an offer with a number, not a slogan.
                        try:
                            root = fget("GraphEngine", GraphEngine).find_project_root(abs_path)
                            warm = fget("GraphEngine", GraphEngine).get_cached(root)
                            if warm is not None:
                                rel = fget("os", os).path.relpath(abs_path, root)
                                summary = warm.get_file_impact_summary(rel, limit=3)
                                counts = summary.get("counts") or {}
                                importers = int(counts.get("importers") or 0)
                                callers = int(counts.get("callers") or 0)
                                if importers or callers:
                                    oumv_note += (
                                        f" Static graph: {importers} importer(s), {callers} caller(s); "
                                        f"call oumv(action='brief', target='{rel}') for the call-site list."
                                    )
                        except Exception:
                            pass
                    if oumv_note and content_parts and isinstance(content_parts[0], dict):
                        content_parts[0]["text"] = f"{oumv_note}\n\n{content_parts[0].get('text', '')}"
                        try:
                            fget("_get_safe_tracker", _get_safe_tracker)().record_event(
                                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                                event_type="OUMV_NUDGE",
                                original_tokens=0,
                                optimized_tokens=0,
                                details={"file": fget("os", os).path.basename(abs_path),
                                         "workspace": fget("os", os).path.basename(active_ws or "")},
                            )
                        except Exception:
                            pass
                except Exception:
                    pass
        return result
    except Exception as e:
        return fget("_fallback_error", _fallback_error)(name, f"{type(e).__name__}: {str(e)}")


def _prepare_dispatch(name: str, args: dict):
    # global synced via gset
    requested_name = name
    oumv_call_meta: Dict[str, str] = {}
    # Route consolidated tools to canonical internal handlers (zero logic duplication).
    if name == "smart_read_file":
        if args.get("targets"):
            name = "smart_bundle"
        elif args.get("package_name") and not (args.get("path") or args.get("file_path") or args.get("file")):
            name = "slice_external_type"
    elif name == "scoped_search":
        # Schema contract: `path` is "Directory path (default project root)",
        # while `queries[].path` is a sub-scope. When the caller passes an
        # absolute directory and no explicit root, promote it to the root.
        # Without this, batch_search validated the path against the machine-wide
        # active-workspace marker (which may belong to another repo or a stale
        # temp dir) and rejected a path that is demonstrably inside the project.
        _raw_path = args.get("path")
        if (
            _raw_path
            and not (args.get("cwd") or args.get("project_path"))
            and fget("os", os).path.isabs(str(_raw_path))
            and fget("os", os).path.isdir(str(_raw_path))
        ):
            args = dict(args, project_path=str(_raw_path))
            args.pop("path", None)
        mode = str(args.get("mode") or "").strip().lower()
        if args.get("queries"):
            name = "batch_search"
        elif mode in ("glob", "fuzzy", "git"):
            q = args.get("query") or args.get("pattern") or args.get("regex") or ""
            if mode == "git":
                # `query` doubles as the git command line here, and a plain search
                # term ("apply_discount") then parsed as subcommand "apply_discount"
                # and was refused by the read-only allowlist — the mode could never
                # run (2026-12-11 audit).
                from tokensafe.batch_search import _is_git_command_safe
                safe, reason, _tokens = _is_git_command_safe(str(q))
                if not safe:
                    return fget("_input_error", _input_error)(
                        "scoped_search",
                        f"mode='git' takes a read-only git command in `query`, not a search term: {reason}",
                        fix="pass a command such as log -S'apply_discount' --oneline, diff, show, blame or status",
                        example={"query": "log -S'apply_discount' --oneline", "mode": "git"},
                    )
            q_spec = {
                "pattern": q,
                "type": mode,
                "case_sensitive": bool(args.get("case_sensitive", False)),
                "max_results": int(args.get("max_results") or 25),
            }
            # `path` is a sub-query scope relative to the project root, never the
            # root itself: joining it twice produced "src/x.py/src/x.py" errors.
            sub_path = args.get("path")
            if sub_path:
                q_spec["path"] = sub_path
            raw_sc = str(args.get("scope") or "").strip()
            # Explicit filters are the typed form; they win over `scope`, which
            # the schema now limits to code|config|all.
            if str(args.get("glob") or "").strip():
                q_spec["glob"] = str(args.get("glob")).strip()
            elif str(args.get("file_type") or "").strip():
                q_spec["file_type"] = str(args.get("file_type")).strip().lstrip(".")
            elif raw_sc.startswith("*.") or "*" in raw_sc:
                q_spec["glob"] = raw_sc
            elif raw_sc and raw_sc.lower() not in ("all", "code", "config"):
                q_spec["file_type"] = raw_sc.lstrip(".")
            rerouted = {"queries": [q_spec]}
            explicit_root = args.get("root") or args.get("cwd") or args.get("project_path")
            if explicit_root:
                rerouted["cwd"] = explicit_root
            args = rerouted
            name = "batch_search"
        elif mode in ("text", "regex") and args.get("use_regex") is None:
            args = dict(args, use_regex=(mode == "regex"))
    elif name == "repo_map":
        view = str(args.get("view") or "graph").strip().lower()
        if view not in fget("_REPO_MAP_ACTIONS", _REPO_MAP_ACTIONS):
            return fget("_input_error", _input_error)(
                "repo_map",
                f"unknown view '{view}' (expected graph|api|tree|importers)",
                fix="pass view='graph'|'api'|'tree'|'importers'",
                example={"view": "graph", "project_path": args.get("project_path") or "."},
            )
        mapped = fget("_REPO_MAP_ACTIONS", _REPO_MAP_ACTIONS)[view]
        if view == "tree" and not args.get("path"):
            args = dict(args, path=args.get("project_path") or ".")
        elif view in ("graph", "api") and not args.get("project_path") and args.get("path"):
            args = dict(args, project_path=args.get("path"))
        elif view == "importers" and not args.get("path"):
            return fget("_input_error", _input_error)(
                "repo_map",
                "importers needs `path` (the file to inspect)",
                fix="pass `path` pointing to a repository file",
                example={"view": "importers", "path": "src/index.ts"},
            )
        name = mapped
        try:
            _rm_key = fget("_repo_map_key", _repo_map_key)()
            if len(fget("_REPO_MAP_PENDING", _REPO_MAP_PENDING)) > 256:
                fget("_REPO_MAP_PENDING", _REPO_MAP_PENDING).clear()
            fget("_REPO_MAP_PENDING", _REPO_MAP_PENDING)[_rm_key] = view
            if view == "graph":
                fget("_REPO_MAP_GRAPH_SEEN", _REPO_MAP_GRAPH_SEEN).add(_rm_key)
        except Exception:
            pass
    elif name == "session_context":
        action = str(args.get("action") or "budget").strip().lower()
        if action in ("remember", "recall", "forget"):
            return fget("_project_memory_action", _project_memory_action)(action, args)
        if action == "recall_transcript":
            return fget("_transcript_recall_action", _transcript_recall_action)(args)
        if action in ("ingress_show", "ingress_stats"):
            return fget("_ingress_action", _ingress_action)(args)
        if action not in fget("_SESSION_CONTEXT_ACTIONS", _SESSION_CONTEXT_ACTIONS):
            return fget("_input_error", _input_error)(
                "session_context",
                f"unknown action '{action}'",
                fix="pass a valid action: budget|compact|prune|mistakes|metrics|turn|remember|recall|forget|recall_transcript|ingress_show|ingress_stats",
                example={"action": "budget"},
            )
        name = fget("_SESSION_CONTEXT_ACTIONS", _SESSION_CONTEXT_ACTIONS)[action]
    elif name == "oumv":
        action = str(args.get("action") or "status").strip().lower()
        if action not in fget("_OUMV_ACTIONS", _OUMV_ACTIONS):
            return fget("_input_error", _input_error)(
                "oumv",
                f"unknown action '{action}'",
                fix="pass a valid action: status|observe|brief|understand|verify|mutate|graph|index|preview|build|cancel",
                example={"action": "status"},
            )
        oumv_call_meta["action"] = action
        # Target-repo routing: the MCP server inherits the host's cwd, so an agent
        # inspecting a second repo (workspace_dir, or `path` for the read actions)
        # used to get the bound workspace's stack back with no error — a silently
        # wrong answer. Resolve the explicit root here and fail closed on a bad one.
        #
        # `path` is overloaded: for observe/understand a *file* path is the thing to
        # observe, while a directory is a workspace root. Treating the file as a root
        # (dirname) produced target:null and a whole-repo dump.
        file_target: Optional[str] = None
        raw_path = str(args.get("path") or "").strip()
        if action in ("observe", "understand", "brief") and raw_path:
            probe_base = str(args.get("workspace_dir") or "").strip() or fget("_oumv_default_workspace", _oumv_default_workspace)() or fget("safe_getcwd", safe_getcwd)()
            probe = raw_path if fget("os", os).path.isabs(raw_path) else fget("os", os).path.join(probe_base, raw_path)
            if fget("os", os).path.isfile(probe):
                file_target = fget("os", os).path.abspath(probe)
        ws, ws_err = fget("_oumv_workspace_arg", _oumv_workspace_arg)(
            args,
            allow_path=(
                not file_target
                and action in ("status", "observe", "brief", "understand", "verify", "graph", "index", "preview", "build", "cancel")
            ),
        )
        if ws_err:
            return fget("_input_error", _input_error)(
                "oumv",
                ws_err,
                fix="pass workspace_dir pointing to the target project root",
                example={"action": action, "workspace_dir": "/abs/path/to/repo"},
            )
        if file_target:
            # NB: no local `from ... import GraphEngine` here — a function-local import
            # shadows the module-level name for the WHOLE of _dispatch_tool_call, and
            # the smart_read_file handler below then raises UnboundLocalError.
            try:
                ws = fget("GraphEngine", GraphEngine).find_project_root(file_target)
            except Exception:
                ws = ws or fget("os", os).path.dirname(file_target)
        if ws:
            args = dict(args, workspace_dir=ws)
            oumv_call_meta["workspace"] = fget("os", os).path.basename(fget("os", os).path.realpath(ws))
            # `status` is a probe, not use: marking it here silenced the
            # read/edit advisory that says "now call brief" (the paidz session
            # called status twice and never briefed).
            if action in ("brief", "observe", "understand", "mutate", "verify"):
                fget("_note_oumv_used", _note_oumv_used)(ws)
        if file_target:
            args = dict(args, target=args.get("target") or file_target)
        mapped = fget("_OUMV_ACTIONS", _OUMV_ACTIONS)[action]
        if action == "verify":
            args = dict(args, action=args.get("verify_action") or "invoke")
        name = mapped
    elif name == "run_helper":
        action = str(args.get("action") or "").strip().lower()
        if action == "compute":
            return fget("_run_compute_action", _run_compute_action)(args)
        if action not in fget("_HELPER_ACTIONS", _HELPER_ACTIONS):
            # Built from the map, not typed by hand: a literal list here drifted
            # to 7 against 11 callable actions (2026-12-11).
            _valid = "|".join(sorted(set(fget("_HELPER_ACTIONS", _HELPER_ACTIONS)) | {"compute"}))
            return fget("_input_error", _input_error)(
                "run_helper",
                f"unknown action '{action}'",
                fix=f"pass a valid action: {_valid}",
                example={"action": "guard", "command": "ls -la"},
            )
        name = fget("_HELPER_ACTIONS", _HELPER_ACTIONS)[action]

    tracker = fget("_get_safe_tracker", _get_safe_tracker)()
    quota = fget("LicenseManager", LicenseManager).check_quota(tracker)
    is_quota_exceeded = bool(quota.get("is_quota_exceeded", False))

    # One zero-value TOOL_CALL marker per invocation (the proof-of-savings
    # footer's step count). Recorded before the handler so a failing tool still
    # counts; `session_context` is meta-work and is skipped so the turn query
    # never counts itself. This is the tracker the handler already uses.
    # Refresh the hook-visible liveness marker first: a crashing tool still
    # proves the server is reachable, and strict PreToolUse enforcement reads it.
    try:
        from tokensafe.protocol_enforcement import mark_mcp_server_alive
        mark_mcp_server_alive(fget("_workspace_root", _workspace_root)() or "")
    except Exception:
        pass
    try:
        from tokensafe.mcp_status import touch
        touch()
    except Exception:
        pass
    if requested_name != "session_context":
        details: Dict[str, Any] = {"tool": requested_name}
        if requested_name == "oumv":
            details.update(oumv_call_meta)
        elif requested_name.startswith("oumv_"):
            details["action"] = requested_name[len("oumv_"):]
            if details["action"] != "status":
                fget("_note_oumv_used", _note_oumv_used)(str(args.get("workspace_dir") or ""))
        elif requested_name == "repo_map":
            # Without the view, graph vs tree is invisible in adoption data.
            details["view"] = str(args.get("view") or "graph").strip().lower()
        elif requested_name == "scoped_search":
            details["mode"] = str(args.get("mode") or "auto").strip().lower()
        elif requested_name == "run_helper":
            details["action"] = str(args.get("action") or "").strip().lower()
        # Whether OUMV could have applied in this workspace at all. The adoption
        # share divides by calls made where an adapter exists: a Python-only repo
        # is told by the brief not to call oumv, so counting its calls as missed
        # adoption reported a failure for a verdict that was already correct.
        # An explicit target repo wins over the bound root, or a call inspecting
        # a React repo from a Python workspace would be filed under the wrong one.
        try:
            from tokensafe.retrofit import workspace_has_oumv_adapter

            scope_root = str(
                args.get("workspace_dir") or args.get("root") or args.get("project_path") or ""
            ).strip() or (fget("_workspace_root", _workspace_root)() or "")
            details["oumv_stack"] = workspace_has_oumv_adapter(scope_root)
        except Exception:
            pass
        try:
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="TOOL_CALL",
                original_tokens=0,
                optimized_tokens=0,
                details=details,
            )
        except Exception:
            pass

    # Observation is free on every plan; the OUMV write profile is licensed, not
    # metered. Refuse exactly where a read-only adapter has no method at all, so
    # a hand-mounted read-write runtime cannot be driven by a free license either.
    if name in fget("oumv_policy", oumv_policy).WRITE_TOOLS and fget("oumv_policy", oumv_policy).current()[0] == fget("oumv_policy", oumv_policy).PROFILE_READ_ONLY:
        return fget("_fallback_error", _fallback_error)(name, fget("oumv_policy", oumv_policy).deny_text(name))
    return (name, args, tracker, quota, is_quota_exceeded)



_TOOL_DISPATCH_TABLE = {
    "smart_read_file": handle_smart_read_file,
    "smart_bundle": handle_smart_bundle,
    "slice_external_type": handle_slice_external_type,
    "get_import_neighborhood": handle_get_import_neighborhood,
    "get_architecture_graph": handle_get_architecture_graph,
    "get_api_surface": handle_get_api_surface,
    "list_dir": handle_list_dir,
    "scoped_search": handle_scoped_search,
    "query_dependency": handle_query_dependency,
    "batch_search": handle_batch_search,
    "edit_file": handle_edit_file_variants,
    "delete_range": handle_edit_file_variants,
    "move_range": handle_edit_file_variants,
    "rename_symbol": handle_edit_file_variants,
    "apply_edits": handle_apply_edits,
    "compress_prompt": handle_compress_prompt,
    "context_budget": handle_context_budget,
    "compact_conversation": handle_compact_conversation,
    "dict_catalog": handle_dict_catalog,
    "sanitize_command": handle_sanitize_command,
    "guard_inspect": handle_guard_inspect,
    "slice_diff": handle_slice_diff,
    "get_token_savings_metrics": handle_get_token_savings_metrics,
    "get_turn_savings": handle_get_turn_savings,
    "expand_ref": handle_expand_ref,
    "read_web_page": handle_read_web_page,
    "bundle_probe": handle_bundle_probe,
    "optimize_image": handle_optimize_image,
    "prune_superseded": handle_prune_superseded,
    "get_mistakes": handle_get_mistakes,
    "review_gatekeeper": handle_review_gatekeeper,
    "review": handle_review_gatekeeper,
}


_QUALIFIED_TOOL_PREFIXES = (
    "mcp__tokensafe__",
    "mcp_tokensafe_tokensafe_",
    "mcp_tokensafe_",
    "tokensafe:",
    "tokensafe_",
)


def _canonical_tool_name(name: str) -> str:
    """Strip a host's server prefix from a tool name when the tail is a real tool.

    Antigravity advertises `mcp_tokensafe_tokensafe_scoped_search` but the
    model calls `mcp__tokensafe__scoped_search`; the server saw 9
    `unknown tool` answers for names a human would call valid (2026-12-16).
    """
    raw = str(name or "").strip()
    if not raw:
        return raw
    known = set(_TOOL_TITLES)
    known.update(_TOOL_DISPATCH_TABLE)
    known.update({"oumv_preview", "oumv_build", "oumv_cancel"})
    if raw in known:
        return raw
    candidate = raw
    for _ in range(4):
        lowered = candidate.lower()
        stripped = candidate
        for prefix in _QUALIFIED_TOOL_PREFIXES:
            if lowered.startswith(prefix):
                stripped = candidate[len(prefix):]
                break
        if stripped == candidate:
            # mcp__<server>__<tool> with an arbitrary server name.
            if lowered.startswith("mcp__"):
                rest = candidate[5:]
                server, sep, tail = rest.partition("__")
                if sep and tail:
                    stripped = tail
            if stripped == candidate:
                break
        if stripped in known:
            return stripped
        if stripped == candidate:
            break
        candidate = stripped
    return raw


def _dispatch_tool_call(name: str, args: dict) -> dict:
    raw_name = str(name or "")
    name = fget("_canonical_tool_name", _canonical_tool_name)(name)
    prep = _prepare_dispatch(name, args)
    if isinstance(prep, dict):
        return prep
    name, args, tracker, quota, is_quota_exceeded = prep
    if name in {
        "oumv_status", "oumv_observe", "oumv_brief", "oumv_understand",
        "oumv_mutate", "oumv_verify", "oumv_graph", "oumv_index",
        "oumv_preview", "oumv_build", "oumv_cancel",
    }:
        return handle_oumv_action(name, args, tracker, quota, is_quota_exceeded)
    handler = _TOOL_DISPATCH_TABLE.get(name)
    if handler is not None:
        return handler(name, args, tracker, quota, is_quota_exceeded)
    # `doctor` counts these: a steady stream of UNKNOWN_TOOL events means the
    # host advertises a tool name the server does not recognise (wrong prefix
    # or a renamed tool), not that the model invented one.
    try:
        if hasattr(tracker, "record_event"):
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="UNKNOWN_TOOL",
                original_tokens=0,
                optimized_tokens=0,
                details={"name": raw_name, "resolved": name},
            )
    except Exception:
        pass
    return fget("_fallback_error", _fallback_error)(name, f"unknown tool '{name}'")


def _execute_with_timeout(tool_name: str, tool_args: dict, timeout: float = MCP_TOOL_TIMEOUT) -> dict:
    """Runs handle_tool_call inside a daemon thread with hard timeout so stdio MCP never freezes."""
    box = {"result": None, "error": None}

    def _runner():
        try:
            box["result"] = fget("handle_tool_call", handle_tool_call)(tool_name, tool_args)
        except Exception as exc:
            box["error"] = f"{type(exc).__name__}: {str(exc)}"

    worker = fget("threading", threading).Thread(target=_runner, daemon=True)
    worker.start()
    worker.join(timeout=timeout)

    if worker.is_alive():
        return fget("_fallback_error", _fallback_error)(tool_name, f"execution exceeded {timeout:.1f}s timeout")
    if box["error"] is not None:
        return fget("_fallback_error", _fallback_error)(tool_name, box["error"])
    if box["result"] is None:
        return fget("_fallback_error", _fallback_error)(tool_name, "empty result returned")
    return box["result"]


_RELOAD_IDLE_ENV = "TOKENSAFE_MCP_RELOAD_IDLE_SEC"


_RELOAD_IDLE_DEFAULT = 900.0


def _watched_paths() -> Tuple[str, ...]:
    """Only the explicit update marker is watched (never the live code files)."""
    try:
        from tokensafe.paths import resolve_data_dir
        return (fget("os", os).path.join(resolve_data_dir(), ".mcp_reload"),)
    except Exception:
        return (fget("os", os).path.join(BASE_DIR, "data", ".mcp_reload"),)


def _get_watched_mtimes() -> Tuple[Optional[float], ...]:
    """Returns the mtimes of the watched update marker."""
    mtimes: List[Optional[float]] = []
    for p in fget("_watched_paths", _watched_paths)():
        try:
            mtimes.append(fget("os", os).path.getmtime(p))
        except OSError:
            mtimes.append(None)
    return tuple(mtimes)


def _auto_reload_enabled() -> bool:
    return fget("os", os).environ.get("TOKENSAFE_MCP_AUTORELOAD", "1").strip().lower() not in ("0", "false", "no")


def _reload_idle_seconds() -> float:
    try:
        return max(0.0, float(fget("os", os).environ.get(fget("_RELOAD_IDLE_ENV", _RELOAD_IDLE_ENV), "") or fget("_RELOAD_IDLE_DEFAULT", _RELOAD_IDLE_DEFAULT)))
    except (TypeError, ValueError):
        return fget("_RELOAD_IDLE_DEFAULT", _RELOAD_IDLE_DEFAULT)


def _reload_due(now: Optional[float] = None) -> bool:
    """True when a pending upgrade may take the server down: armed AND idle."""
    if not fget("_RELOAD_PENDING", _shared._RELOAD_PENDING) or not fget("_auto_reload_enabled", _auto_reload_enabled)():
        return False
    if fget("_in_flight_count", _in_flight_count)() or fget("_write_in_progress", _write_in_progress)():
        # Never take the process down under a running tool call or a write.
        return False
    return (fget("time", time).time() if now is None else now) - fget("_LAST_ACTIVITY", _shared._LAST_ACTIVITY) >= fget("_reload_idle_seconds", _reload_idle_seconds)()


def _start_reload_watchdog(idle_sec: float) -> None:
    """Ends the process only after an armed upgrade and an idle window.

    ``sys.stdin.readline()`` blocks, so the drain check cannot live in the serve
    loop. The thread is a daemon and stops itself when the loop returns.
    """
    def _watch() -> None:
        interval = max(0.2, min(30.0, idle_sec / 4.0 if idle_sec > 0 else 0.2))
        while True:
            fget("time", time).sleep(interval)
            if not fget("_SERVER_ACTIVE", _shared._SERVER_ACTIVE):
                return
            if fget("_reload_due", _reload_due)():
                fget("_exit_for_restart", _exit_for_restart)("", still_due=fget("_reload_due", _reload_due))

    fget("threading", threading).Thread(target=_watch, name="tokensafe-mcp-reload", daemon=True).start()


_PENDING_ROOTS_REQUEST_ID: List[Optional[str]] = [None]


_ROOTS_REQUEST_SEQ = [0]


_STDOUT_LOCK = threading.Lock()


def _write_message(message: Dict[str, Any]) -> bool:
    """Writes one JSON-RPC message as a single line. False when stdout is gone."""
    try:
        data = fget("json", json).dumps(message, ensure_ascii=False) + "\n"
    except Exception:
        return False
    with fget("_STDOUT_LOCK", _STDOUT_LOCK):
        try:
            fget("sys", sys).stdout.write(data)
            fget("sys", sys).stdout.flush()
            return True
        except Exception:
            return False


def _request_client_roots() -> None:
    """Sends `roots/list` to the client (MCP roots capability).

    The answer is handled in the serve loop; until it arrives the previous
    precedence applies (session scope, spawn cwd, then the marker)."""
    fget("_ROOTS_REQUEST_SEQ", _ROOTS_REQUEST_SEQ)[0] += 1
    req_id = f"tokensafe-roots-{fget('_ROOTS_REQUEST_SEQ', _ROOTS_REQUEST_SEQ)[0]}"
    fget("_PENDING_ROOTS_REQUEST_ID", _PENDING_ROOTS_REQUEST_ID)[0] = req_id
    if not fget("_write_message", _write_message)({"jsonrpc": "2.0", "id": req_id, "method": "roots/list"}):
        fget("_PENDING_ROOTS_REQUEST_ID", _PENDING_ROOTS_REQUEST_ID)[0] = None


def _mcp_workers() -> int:
    return int(fget("_env_float", _env_float)("TOKENSAFE_MCP_WORKERS", 8, 1, 64))


def _queue_wait_seconds() -> float:
    """How long a call may wait for its workspace write lock / a worker slot."""
    return fget("_env_float", _env_float)("TOKENSAFE_MCP_QUEUE_WAIT_SEC", 180.0, 0.05, 3600.0)


def _drain_seconds() -> float:
    """Grace period for in-flight calls after stdin EOF."""
    return fget("_env_float", _env_float)("TOKENSAFE_MCP_DRAIN_SEC", 5.0, 0.0, 600.0)


_ACTIVE_LOCK = threading.RLock()


_ACTIVE_CALLS: Dict[str, "_ToolCall"] = {}


_LIVE_RUNNERS: Dict[int, "_ToolCall"] = {}


_WS_LOCKS: Dict[str, "_RWLock"] = {}


_WS_LOCKS_GUARD = threading.Lock()


_OUMV_WRITE_ACTIONS = frozenset({"mutate", "preview"})


_OUMV_SHARED_ACTIONS = frozenset({"build", "verify"})


_WRITE_DRAIN_MARGIN_SEC = 10.0


_WRITE_IO_EXIT_WAIT_SEC = 30.0


class _RWLock:
    """Per-workspace reader/writer lock with writer preference.

    Writers (apply_edits, oumv mutate/preview, dict apply) are exclusive; the
    shared side (oumv build, oumv verify) admits any number of holders at once
    but never alongside a writer. A waiting writer blocks new readers, so a
    stream of verifies cannot starve a write. Acquisition polls `abort` so a
    queued call that was cancelled or timed out leaves the queue.
    """

    def __init__(self) -> None:
        self._cond = fget("threading", threading).Condition(fget("threading", threading).Lock())
        self.readers = 0
        self.writer = False
        self.waiting_writers = 0

    def acquire_read(self, abort=lambda: False) -> bool:
        with self._cond:
            while self.writer or self.waiting_writers:
                if abort():
                    return False
                self._cond.wait(0.05)
            self.readers += 1
            return True

    def release_read(self) -> None:
        with self._cond:
            self.readers -= 1
            self._cond.notify_all()

    def acquire_write(self, abort=lambda: False) -> bool:
        with self._cond:
            self.waiting_writers += 1
            try:
                while self.writer or self.readers:
                    if abort():
                        return False
                    self._cond.wait(0.05)
                self.writer = True
                return True
            finally:
                self.waiting_writers -= 1
                # A writer that gave up must wake readers it was holding off.
                self._cond.notify_all()

    def release_write(self) -> None:
        with self._cond:
            self.writer = False
            self._cond.notify_all()

    def acquire(self, mode: str, abort=lambda: False) -> bool:
        return self.acquire_write(abort) if mode == "write" else self.acquire_read(abort)

    def release(self, mode: str) -> None:
        if mode == "write":
            self.release_write()
        else:
            self.release_read()


def _call_key(msg_id: Any) -> str:
    try:
        return fget("json", json).dumps(msg_id, sort_keys=True)
    except Exception:
        return repr(msg_id)


def _workspace_lock(root: str) -> "_RWLock":
    with fget("_WS_LOCKS_GUARD", _WS_LOCKS_GUARD):
        lock = fget("_WS_LOCKS", _WS_LOCKS).get(root)
        if lock is None:
            lock = fget("_RWLock", _RWLock)()
            fget("_WS_LOCKS", _WS_LOCKS)[root] = lock
        return lock


def _is_write_call(tool_name: str, args: dict) -> bool:
    if tool_name in ("apply_edits", "edit_file", "delete_range", "move_range", "rename_symbol"):
        return not bool(args.get("dry_run"))
    if tool_name == "oumv":
        return str(args.get("action") or "").strip().lower() in fget("_OUMV_WRITE_ACTIONS", _OUMV_WRITE_ACTIONS)
    if tool_name in ("oumv_mutate", "oumv_preview"):
        return True
    if tool_name == "run_helper" and str(args.get("action") or "").strip().lower() != "dict":
        return False
    if tool_name in ("run_helper", "dict_catalog"):
        cmd = str(args.get("command") or "")
        return bool(fget("re", re).search(r"(^|\s)apply(\s|$)", cmd)) and "--dry-run" not in cmd
    return False


def _is_shared_call(tool_name: str, args: dict) -> bool:
    """oumv build / verify: observe the workspace, so they wait out a write."""
    if tool_name in ("oumv_build", "oumv_verify"):
        action = "build" if tool_name == "oumv_build" else "verify"
    elif tool_name == "oumv":
        action = str(args.get("action") or "").strip().lower()
    else:
        return False
    if action not in fget("_OUMV_SHARED_ACTIONS", _OUMV_SHARED_ACTIONS):
        return False
    # An explicitly static verify reads the source only, like observe.
    return not (action == "verify" and str(args.get("runtime") or "").strip().lower() == "static")


def _lock_roots(tool_name: str, args: dict, mode: str) -> List[str]:
    """Workspace roots a call locks (sorted, realpath'd).

    Each target path maps to its project root (the same marker walk the graph
    uses), so `root=sub/dir` and an absolute path into the same repo share one
    lock. When nothing names a path, the server's workspace is the root.
    """
    base = str(
        args.get("workspace_dir") or args.get("root") or args.get("cwd") or args.get("project_path") or ""
    ).strip()
    fallback = fget("_workspace_root", _workspace_root)() or fget("safe_getcwd", safe_getcwd)()
    if base and not fget("os", os).path.isabs(base):
        base = fget("os", os).path.join(fallback, base)
    base = base or fallback
    targets: List[str] = []
    if tool_name in ("apply_edits", "edit_file", "delete_range", "move_range", "rename_symbol"):
        top = str(args.get("path") or "").strip()
        if top:
            targets.append(top)
        for edit in args.get("edits") or []:
            if isinstance(edit, dict) and str(edit.get("path") or "").strip():
                targets.append(str(edit["path"]).strip())
    elif mode == "write":
        for key in ("path", "target"):
            value = str(args.get(key) or "").strip()
            if value and ("/" in value or fget("os", os).sep in value or "." in fget("os", os).path.basename(value)):
                targets.append(value)
                break
    else:
        # build/verify: `target` is a route or a symbol, never a lock path. A
        # `path` only counts when no workspace was named.
        value = str(args.get("path") or "").strip()
        if value and not str(args.get("workspace_dir") or "").strip():
            targets.append(value)
    roots = set()
    for target in targets or [base]:
        absolute = target if fget("os", os).path.isabs(target) else fget("os", os).path.join(base, target)
        try:
            roots.add(fget("os", os).path.realpath(fget("GraphEngine", GraphEngine).find_project_root(absolute)))
        except Exception:
            roots.add(fget("os", os).path.realpath(fget("os", os).path.dirname(absolute) or absolute))
    return sorted(roots)


def _write_lock_roots(tool_name: str, args: dict) -> List[str]:
    """Workspace roots a call writes (sorted, realpath'd); [] for anything else."""
    if not fget("_is_write_call", _is_write_call)(tool_name, args):
        return []
    return fget("_lock_roots", _lock_roots)(tool_name, args, "write")


def _lock_plan(tool_name: str, args: dict) -> Tuple[str, List[str]]:
    """("write", roots) | ("read", roots) for build/verify | ("", []) for reads."""
    if fget("_is_write_call", _is_write_call)(tool_name, args):
        return "write", fget("_lock_roots", _lock_roots)(tool_name, args, "write")
    if fget("_is_shared_call", _is_shared_call)(tool_name, args):
        return "read", fget("_lock_roots", _lock_roots)(tool_name, args, "read")
    return "", []


def _oumv_call_request_id(tool_name: str, args: dict) -> Tuple[dict, Optional[str]]:
    """Gives an oumv call a transport-known requestId (spec §2.1).

    The gateway echoes a caller-supplied id on every runtime RPC, so the
    transport can forward `oumv/cancel` for exactly this call when the client
    cancels it or it times out. `cancel` itself takes requestId as its target.
    """
    if tool_name == "oumv":
        action = str(args.get("action") or "status").strip().lower()
        if action == "cancel":
            return args, None
    elif not (tool_name.startswith("oumv_") and tool_name != "oumv_cancel"):
        return args, None
    rid = fget("_oumv_request_id", _oumv_request_id)(args)
    if not rid:
        import uuid as _uuid
        rid = str(_uuid.uuid4())
        args = dict(args, requestId=rid)
    return args, rid


class _ToolCall:
    """State of one in-flight tools/call."""

    def __init__(self, msg_id: Any, tool_name: str, args: dict):
        self.msg_id = msg_id
        self.key = fget("_call_key", _call_key)(msg_id)
        self.tool_name = tool_name
        self.args = args
        self.oumv_request_id: Optional[str] = None
        self.lock = fget("threading", threading).Lock()
        self.changed = fget("threading", threading).Event()
        self.started = False
        self.abandoned = False
        self.done = False
        self.cancelled = False
        self.finished = False  # answered, dropped, or abandoned: no response may follow
        self.slot_held = False
        self.result: Any = None
        self.error: Optional[str] = None
        self.interrupted = False  # the handler stopped itself via check_cancelled()
        self.lock_mode = ""  # "write" | "read" (build/verify) | "" (no workspace lock)
        self.holds_write = False
        self.locks_released = False
        self.timeout = fget("MCP_TOOL_TIMEOUT", MCP_TOOL_TIMEOUT)
        self.started_at: Optional[float] = None  # time.monotonic() when the handler started
        self.thread_id: Optional[int] = None
        self.ctx = fget("_call_context", _call_context).CallContext(tool_name)

    def release_slot(self) -> None:
        with self.lock:
            held, self.slot_held = self.slot_held, False
        if held and fget("_WORKER_SLOTS", _shared._WORKER_SLOTS) is not None:
            fget("_WORKER_SLOTS", _shared._WORKER_SLOTS).release()

    def write_pending(self) -> bool:
        """Holds the write side and its bytes may not all be on disk yet."""
        return self.holds_write and not self.ctx.write_phase_done


def _forward_oumv_cancel(request_id: Optional[str]) -> None:
    if not request_id:
        return
    try:
        from tokensafe.oumv_gateway import OUMVGateway
        OUMVGateway.cancel_inflight(request_id)
    except Exception:
        pass


def _release_write_when_written(call: _ToolCall, acquired: List["_RWLock"]) -> None:
    """Drops the exclusive workspace lock once the bytes are on disk.

    `apply_edits` marks `write_phase_done` before its inline verify runs. A verify
    is a read: holding the write side for its whole 120 s budget made every
    parallel build/verify in that workspace wait or fail with "another write is
    still running". The per-file locks are already released at the same point;
    this is the workspace-level counterpart.
    """
    while not call.ctx.write_phase_done and not call.done:
        fget("time", time).sleep(0.02)
    if not call.ctx.write_phase_done:
        return
    with call.lock:
        if call.locks_released:
            return
        call.locks_released = True
        call.holds_write = False
    for lock in acquired:
        lock.release("write")


def _run_call(call: _ToolCall, roots: List[str]) -> None:
    """Runner thread: workspace locks (write or shared) -> worker slot -> handler.

    The workspace locks are held until the handler really returns, also after
    the supervisor answered with a timeout, so a write that outlived its budget
    still excludes the next write and every build/verify of that workspace.
    """
    mode = call.lock_mode
    acquired: List["_RWLock"] = []
    abort = lambda: call.abandoned  # noqa: E731
    try:
        for root in roots:
            lock = fget("_workspace_lock", _workspace_lock)(root)
            if not lock.acquire(mode, abort):
                return
            acquired.append(lock)
        if mode == "write" and roots:
            call.holds_write = True
        slots = fget("_WORKER_SLOTS", _shared._WORKER_SLOTS)
        while slots is not None and not slots.acquire(timeout=0.05):
            if call.abandoned:
                return
        with call.lock:
            call.slot_held = slots is not None
            if call.abandoned:
                start = False
            else:
                call.started = start = True
                call.started_at = fget("time", time).monotonic()
                call.thread_id = fget("threading", threading).get_ident()
                call.ctx.deadline = call.started_at + call.timeout
        if not start:
            call.release_slot()
            return
        with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
            fget("_LIVE_RUNNERS", _LIVE_RUNNERS)[id(call)] = call
        call.changed.set()
        if mode == "write" and roots:
            fget("threading", threading).Thread(
                target=fget("_release_write_when_written", _release_write_when_written),
                args=(call, acquired),
                name=f"tokensafe-mcp-downgrade-{call.key[:24]}",
                daemon=True,
            ).start()
        try:
            with fget("_call_context", _call_context).bind(call.ctx):
                call.result = fget("handle_tool_call", handle_tool_call)(call.tool_name, call.args)
        except fget("_call_context", _call_context).CallCancelled:
            call.interrupted = True
        except Exception as exc:
            call.error = f"{type(exc).__name__}: {str(exc)}"
        finally:
            call.release_slot()
    finally:
        with call.lock:
            released = call.locks_released
            call.locks_released = True
            call.holds_write = False
        if not released:
            for lock in reversed(acquired):
                lock.release(mode)
        with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
            fget("_LIVE_RUNNERS", _LIVE_RUNNERS).pop(id(call), None)
        call.done = True
        call.changed.set()


def _finish_call(call: _ToolCall, result: Optional[dict]) -> None:
    """Writes the call's single response, unless it was cancelled or the server closed.

    The cancellation check and the write happen under one lock: once a
    `notifications/cancelled` was processed, no result for that id is written.
    """
    # global synced via gset
    with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
        if fget("_ACTIVE_CALLS", _ACTIVE_CALLS).get(call.key) is call:
            del fget("_ACTIVE_CALLS", _ACTIVE_CALLS)[call.key]
        if call.finished:
            return
        call.finished = True
        if result is None or call.cancelled or fget("_SERVER_CLOSED", _shared._SERVER_CLOSED):
            return
        fget("_write_message", _write_message)({"jsonrpc": "2.0", "id": call.msg_id, "result": result})
        gset("_LAST_ACTIVITY", fget("time", time).time())


def _call_conversation(call: Any) -> str:
    try:
        return str(getattr(call.ctx, "host_conversation_id", "") or "")
    except Exception:
        return ""


_FOOTER_PIGGYBACK_TOOLS_SKIP = ("session_context", "expand_ref")


def _footer_piggyback_enabled() -> bool:
    return os.environ.get("TOKENSAFE_FOOTER_PIGGYBACK", "1").strip().lower() not in ("0", "false", "no", "off")


def _attach_turn_footer(shaped: Any, tool_name: str, conversation_id: str) -> Any:
    """Put the turn footer into the tool result, so no extra round-trip is needed.

    The model had to call `session_context(action='turn')` after its last tool
    just to receive the ⚡ line it then had to quote (398 such calls in the
    84-session ZCode sample). The footer depends only on what has happened so
    far, so it can ride on any result: the model quotes the one in the last
    result it saw. Identical text across results is a prefix-cache hit, so the
    repeated line is not paid at full price; `TOKENSAFE_FOOTER_PIGGYBACK=0`
    turns it off.
    """
    if not conversation_id or tool_name in _FOOTER_PIGGYBACK_TOOLS_SKIP:
        return shaped
    if not isinstance(shaped, dict) or shaped.get("isError"):
        return shaped
    content = shaped.get("content")
    if not isinstance(content, list):
        return shaped
    texts = [b for b in content if isinstance(b, dict) and b.get("type") == "text"]
    if not texts:
        return shaped
    if any("⚡ **TokenSafe**" in str(b.get("text") or "") for b in texts):
        return shaped
    try:
        tracker = fget("_get_safe_tracker", _get_safe_tracker)()
        if tracker is None:
            from tokensafe.metrics import MetricsTracker
            tracker = MetricsTracker()
        summary = tracker.get_turn_summary(conversation_id=conversation_id)
        footer = str(summary.get("footer") or "")
    except Exception:
        return shaped
    if not footer:
        return shaped
    last = texts[-1]
    last["text"] = str(last.get("text") or "") + "\n\n" + footer
    return shaped


def _shape_result(tool_name: str, raw: Any, tool_args: Optional[Dict[str, Any]] = None,
                  conversation_id: str = "") -> dict:
    redacted = fget("_redact_result_secrets", _redact_result_secrets)(raw)
    if fget("_is_expand_call", _is_expand_call)(tool_name, tool_args):
        # `expand_ref` restores exactly the bytes a fold marker pointed at. Capping
        # it folds the same content again, so the caller is told to expand a result
        # that is already a fold marker: an endless loop instead of the payload.
        return redacted
    shaped = fget("_cap_mcp_output_size", _cap_mcp_output_size)(redacted, tool_name=tool_name, tool_args=tool_args)
    # A lossy fold is a real saving for the prompt even though it needs
    # expand_ref to restore: record it as estimated, bound to the host call.
    try:
        _before = "".join(
            str(block.get("text") or "")
            for block in (redacted.get("content") or [])
            if isinstance(block, dict)
        )
        _after = "".join(
            str(block.get("text") or "")
            for block in (shaped.get("content") or [])
            if isinstance(block, dict)
        )
        if _after and len(_after) < len(_before):
            from tokensafe.tokenizer import count_tokens as _count_tokens
            from tokensafe.metrics import MetricsTracker as _MetricsTracker
            _MetricsTracker().record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="MCP_FOLD",
                original_tokens=_count_tokens(_before),
                optimized_tokens=_count_tokens(_after),
                measurement="estimated",
                details={"tool": tool_name},
                conversation_id=conversation_id or None,
            )
    except Exception:
        pass
    if fget("_canonical_tool_name", _canonical_tool_name)(tool_name) == "smart_read_file":
        text = "".join(
            str(block.get("text") or "")
            for block in (shaped.get("content") or [])
            if isinstance(block, dict)
        )
        if "[TokenSafe folded: #" in text or "TokenSafe Zero-Spill Guard" in text:
            fget("_forget_delivered_for_read", _forget_delivered_for_read)(tool_args)
    if _footer_piggyback_enabled():
        shaped = _attach_turn_footer(shaped, tool_name, conversation_id)
    return shaped


_FAILED_CALLS: "OrderedDict[str, Tuple[int, str, float]]" = OrderedDict()


_FAILED_CALLS_LOCK = threading.Lock()


_FAILED_CALLS_MAX = 256


_ANTI_STUCK_WINDOW_S = 1800.0


_ANTI_STUCK_ERROR_CHARS = 2000


def _call_fingerprint(tool_name: str, tool_args: Any) -> str:
    try:
        payload = fget("json", json).dumps([tool_name, tool_args], sort_keys=True, default=str, ensure_ascii=False)
    except Exception:
        payload = f"{tool_name}:{tool_args!r}"
    return fget("hashlib", hashlib).sha1(payload.encode("utf-8", "replace")).hexdigest()[:16]


def _result_error_text(result: Any) -> str:
    if not isinstance(result, dict) or not result.get("isError"):
        return ""
    parts = [str(b.get("text") or "") for b in (result.get("content") or []) if isinstance(b, dict)]
    # An error with no text is still the same error on the repeat.
    return "\n".join(parts).strip()[:fget("_ANTI_STUCK_ERROR_CHARS", _ANTI_STUCK_ERROR_CHARS)] or "(no message)"


def _anti_stuck_mark(tool_name: str, tool_args: Any, result: Any) -> Any:
    """Prefixes the second identical failing call with an Anti-Stuck line.

    An identical call that just failed with the same error cannot succeed when
    repeated, so the second failure gets a first line that says so and a row in
    the project mistakes ledger (source `mcp_repeat`). A success or a different
    error resets the counter. The counter lives in this MCP process.
    """
    error_text = fget("_result_error_text", _result_error_text)(result)
    key = fget("_call_fingerprint", _call_fingerprint)(tool_name, tool_args)
    with fget("_FAILED_CALLS_LOCK", _FAILED_CALLS_LOCK):
        if not error_text:
            fget("_FAILED_CALLS", _FAILED_CALLS).pop(key, None)
            return result
        now = fget("time", time).monotonic()
        prev = fget("_FAILED_CALLS", _FAILED_CALLS).get(key)
        same = bool(prev and now - prev[2] <= fget("_ANTI_STUCK_WINDOW_S", _ANTI_STUCK_WINDOW_S) and prev[1] == error_text)
        repeat = (prev[0] + 1) if same else 1
        fget("_FAILED_CALLS", _FAILED_CALLS)[key] = (repeat, error_text, now)
        fget("_FAILED_CALLS", _FAILED_CALLS).move_to_end(key)
        while len(fget("_FAILED_CALLS", _FAILED_CALLS)) > fget("_FAILED_CALLS_MAX", _FAILED_CALLS_MAX):
            fget("_FAILED_CALLS", _FAILED_CALLS).popitem(last=False)
    if repeat < 2:
        return result
    note = (
        f"[TokenSafe Anti-Stuck] This exact {tool_name} call has now failed {repeat}x in a row "
        "with the same result: repeating it cannot succeed. Change the call — follow the "
        "'Next:' step in the error when there is one."
    )
    marked = dict(result) if isinstance(result, dict) else {"isError": True}
    content = [dict(b) if isinstance(b, dict) else b for b in (marked.get("content") or [])]
    if content and isinstance(content[0], dict):
        content[0]["text"] = note + "\n" + str(content[0].get("text") or "")
    else:
        content = [{"type": "text", "text": note}]
    marked["content"] = content
    fget("_record_anti_stuck_event", _record_anti_stuck_event)(tool_name, repeat)
    try:
        args = tool_args if isinstance(tool_args, dict) else {}
        target = next((str(args[k]) for k in ("path", "file_path", "command") if args.get(k)), tool_name)
        from tokensafe.mistakes import MistakesLedger
        MistakesLedger.record_failure(
            summary=f"{tool_name} failed {repeat}x in a row with the same arguments",
            file_path=target,
            source="mcp_repeat",
            details=error_text[:500],
            project_root=fget("_workspace_root", _workspace_root)(),
        )
    except Exception:
        pass
    return marked


def _record_anti_stuck_event(tool_name: str, repeat: int) -> None:
    try:
        from tokensafe.metrics import MetricsTracker
        MetricsTracker().record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            event_type="ANTI_STUCK",
            original_tokens=0,
            optimized_tokens=0,
            details={"tool": tool_name, "repeat": repeat},
        )
    except Exception:
        pass


def _supervise_call(call: _ToolCall) -> None:
    """Supervisor thread: waits for the runner, enforces timeout and cancellation."""
    tool_name = call.tool_name
    result: Optional[dict] = None
    try:
        timeout = fget("_tool_timeout", _tool_timeout)(tool_name, call.args)
        call.timeout = timeout
        try:
            call.lock_mode, roots = fget("_lock_plan", _lock_plan)(tool_name, call.args)
        except Exception:
            call.lock_mode, roots = "", []
        runner = fget("threading", threading).Thread(
            target=fget("_run_call", _run_call), args=(call, roots), name=f"tokensafe-mcp-run-{call.key[:24]}", daemon=True
        )
        runner.start()

        # 1. Queued: behind a write (or build/verify) of the same workspace or a full pool.
        deadline = fget("time", time).monotonic() + fget("_queue_wait_seconds", _queue_wait_seconds)()
        while True:
            call.changed.clear()
            with call.lock:
                if call.started:
                    break
                if call.cancelled or call.abandoned or fget("time", time).monotonic() >= deadline:
                    call.abandoned = True
                    break
            call.changed.wait(max(0.0, min(0.5, deadline - fget("time", time).monotonic())))
        if call.abandoned:
            if not call.cancelled:
                if call.lock_mode == "write":
                    reason = "another write, build or verify of this workspace is still running"
                elif call.lock_mode == "read":
                    reason = "a write to this workspace is still running"
                else:
                    reason = "all MCP worker slots stayed busy"
                result = fget("_shape_result", _shape_result)(tool_name, fget("_fallback_error", _fallback_error)(
                    tool_name, f"{reason} (queued {fget('_queue_wait_seconds', _queue_wait_seconds)():.1f}s); nothing was run",
                    hint="retry after the running call finishes",
                ), call.args, conversation_id=fget("_call_conversation", _call_conversation)(call))
            return

        # 2. Running: the tool's own budget starts once it actually runs
        #    (call.ctx.deadline, set by the runner when the handler starts).
        while True:
            call.changed.clear()
            if call.done or call.cancelled:
                break
            remaining = (call.ctx.deadline or 0.0) - fget("time", time).monotonic()
            if remaining <= 0:
                break
            call.changed.wait(min(0.5, remaining))
        if call.cancelled:
            call.ctx.cancel("cancelled by the client")
            return
        if not call.done or call.interrupted:
            # Stop waiting; the handler cannot be killed. It is told to stop at
            # its next check_cancelled(), a live OUMV runtime is asked to stop,
            # and the worker slot is handed to the next call (the workspace lock
            # stays with the runner until it returns).
            call.ctx.cancel("timeout")
            if call.oumv_request_id:
                fget("threading", threading).Thread(
                    target=fget("_forward_oumv_cancel", _forward_oumv_cancel), args=(call.oumv_request_id,), daemon=True
                ).start()
            call.release_slot()
            result = fget("_shape_result", _shape_result)(tool_name, fget("_fallback_error", _fallback_error)(tool_name, f"execution exceeded {timeout:.1f}s timeout"), call.args, conversation_id=fget("_call_conversation", _call_conversation)(call))
            return
        if call.error is not None:
            result = fget("_shape_result", _shape_result)(tool_name, fget("_fallback_error", _fallback_error)(tool_name, call.error), call.args, conversation_id=fget("_call_conversation", _call_conversation)(call))
        elif call.result is None:
            result = fget("_shape_result", _shape_result)(tool_name, fget("_fallback_error", _fallback_error)(tool_name, "empty result returned"), call.args, conversation_id=fget("_call_conversation", _call_conversation)(call))
        else:
            # Before shaping: the note stays inside the wire budget, and the failure
            # text is compared before any fold marker is added.
            result = fget("_shape_result", _shape_result)(tool_name, fget("_anti_stuck_mark", _anti_stuck_mark)(tool_name, call.args, call.result), call.args, conversation_id=fget("_call_conversation", _call_conversation)(call))
    except Exception as exc:
        fallback = fget("_fallback_error", _fallback_error)(tool_name, f"{type(exc).__name__}: {str(exc)}")
        try:
            result = fget("_shape_result", _shape_result)(tool_name, fallback, call.args)
        except Exception:
            result = fallback
    finally:
        # Telemetry first: the call stays registered (and EOF drain waits for it)
        # until nothing of it touches the data dir any more.
        try:
            from tokensafe.telemetry_sync import TelemetrySync
            TelemetrySync.sync_background(throttle_seconds=5.0)
        except Exception:
            pass
        fget("_finish_call", _finish_call)(call, result)



def _start_tool_call(msg_id: Any, params: dict) -> None:
    """Registers a tools/call and hands it to a supervisor; never blocks the read loop."""
    tool_name = str(params.get("name") or "")
    raw_tool_args = params.get("arguments")
    try:
        tool_args = raw_tool_args if isinstance(raw_tool_args, dict) else {}
        if not tool_args and raw_tool_args:
            # Self-healing: hosts on small/local models intermittently send
            # arguments as a malformed JSON string — repair before failing.
            from tokensafe.json_repair import parse_tool_arguments
            tool_args = parse_tool_arguments(raw_tool_args) or {}
        tool_args, oumv_rid = fget("_oumv_call_request_id", _oumv_call_request_id)(tool_name, tool_args)
    except Exception as e:
        fget("_write_message", _write_message)({
            "jsonrpc": "2.0", "id": msg_id,
            "result": fget("_shape_result", _shape_result)(tool_name, fget("_fallback_error", _fallback_error)(tool_name, f"{type(e).__name__}: {str(e)}")),
        })
        return
    call = fget("_ToolCall", _ToolCall)(msg_id, tool_name, tool_args)
    call.oumv_request_id = oumv_rid
    with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
        fget("_ACTIVE_CALLS", _ACTIVE_CALLS)[call.key] = call
    fget("threading", threading).Thread(
        target=fget("_supervise_call", _supervise_call), args=(call,), name=f"tokensafe-mcp-call-{call.key[:24]}", daemon=True
    ).start()


def _cancel_call(request_id: Any) -> bool:
    """Handles `notifications/cancelled`: the call gets no response (MCP spec).

    The handler is told to stop at its next `check_cancelled()`; an in-flight
    oumv call is also cancelled at the runtime (`oumv/cancel`), forwarded off the
    read loop. Unknown or already-answered ids are ignored.
    """
    if request_id is None:
        return False
    with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
        call = fget("_ACTIVE_CALLS", _ACTIVE_CALLS).get(fget("_call_key", _call_key)(request_id))
        if call is None or call.finished:
            return False
        call.cancelled = True
    call.ctx.cancel("cancelled by the client")
    call.changed.set()
    if call.oumv_request_id:
        fget("threading", threading).Thread(target=fget("_forward_oumv_cancel", _forward_oumv_cancel), args=(call.oumv_request_id,), daemon=True).start()
    return True


def _in_flight_count() -> int:
    with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
        return len(fget("_ACTIVE_CALLS", _ACTIVE_CALLS))


def _write_in_progress_locked() -> bool:
    """Caller holds _ACTIVE_LOCK. A write whose bytes may not all be on disk."""
    if fget("_call_context", _call_context).write_io_count():
        return True
    return any(c.write_pending() for c in fget("_LIVE_RUNNERS", _LIVE_RUNNERS).values())


def _write_in_progress() -> bool:
    with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
        return fget("_write_in_progress_locked", _write_in_progress_locked)()


def _write_await_deadline(call: _ToolCall) -> float:
    """How long EOF waits for a started write: its own timeout plus a margin."""
    started = call.started_at if call.started_at is not None else fget("time", time).monotonic()
    return started + call.timeout + fget("_WRITE_DRAIN_MARGIN_SEC", _WRITE_DRAIN_MARGIN_SEC)


def _drain_calls(grace: float) -> None:
    """After EOF: finish what must finish, drop what may be dropped, then close.

    - A write that has not started (queued behind a lock or a worker slot) is
      cancelled with no response: nothing of it ran.
    - A started write (holding the write side of its workspace lock) is awaited
      until its bytes are on disk (apply_edits: the write phase, not the verify
      after it), bounded by its own timeout + _WRITE_DRAIN_MARGIN_SEC. This
      includes a write whose caller was already answered with a timeout.
    - Every other call (reads, build/verify, a write already in its verify) gets
      `grace` seconds; a late result is dropped and the handler told to stop.
    - The process never exits while an atomic write/rename is in progress.
    """
    # global synced via gset
    read_deadline = fget("time", time).monotonic() + max(0.0, grace)
    queued_writes: List[fget("_ToolCall", _ToolCall)] = []
    with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
        for call in list(fget("_ACTIVE_CALLS", _ACTIVE_CALLS).values()):
            # Classified from the arguments: the supervisor may not have set
            # lock_mode yet when EOF follows the request immediately.
            try:
                is_write = fget("_is_write_call", _is_write_call)(call.tool_name, call.args)
            except Exception:
                is_write = call.lock_mode == "write"
            if not is_write:
                continue
            with call.lock:
                if call.started:
                    continue
                call.abandoned = True
            call.finished = True
            fget("_ACTIVE_CALLS", _ACTIVE_CALLS).pop(call.key, None)
            queued_writes.append(call)
    for call in queued_writes:
        call.changed.set()

    while True:
        now = fget("time", time).monotonic()
        with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
            writes_pending = [
                c for c in fget("_LIVE_RUNNERS", _LIVE_RUNNERS).values() if c.write_pending() and now < fget("_write_await_deadline", _write_await_deadline)(c)
            ]
            others = [c for c in fget("_ACTIVE_CALLS", _ACTIVE_CALLS).values() if not c.write_pending()]
            # A write whose bytes are on disk gets one grace window to hand its
            # reply back (apply_edits marks the write phase done just before it
            # returns): the drain used to sweep it the instant write_phase_done
            # flipped, so a slow scheduler lost a response for work already done.
            replying = [
                c for c in others
                if c.ctx.write_phase_done_at is not None and now < c.ctx.write_phase_done_at + max(0.0, grace)
            ]
            replying_ids = {id(c) for c in replying}
            others = [c for c in others if id(c) not in replying_ids]
            if now >= read_deadline and others:
                # Grace is over: late results of reads (and of a write that is
                # past its write phase, e.g. in its verify) are dropped.
                for c in others:
                    c.finished = True
                    fget("_ACTIVE_CALLS", _ACTIVE_CALLS).pop(c.key, None)
            if now >= read_deadline:
                for c in others:
                    with c.lock:
                        c.abandoned = True
                    c.ctx.cancel("server closing")
                    c.changed.set()
                others = []
            answered = not fget("_ACTIVE_CALLS", _ACTIVE_CALLS)
        if not writes_pending and not replying and (answered or (now >= read_deadline and not others)):
            break
        fget("time", time).sleep(0.02)

    with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
        gset("_SERVER_CLOSED", True)
        pending = list(fget("_ACTIVE_CALLS", _ACTIVE_CALLS).values())
        fget("_ACTIVE_CALLS", _ACTIVE_CALLS).clear()
    for call in pending:
        # A call still queued never starts; one already running is not killed,
        # but it is told to stop and its late result is never written.
        with call.lock:
            call.abandoned = True
        call.ctx.cancel("server closing")
        call.changed.set()
    # Never let the process end between a temp-file write and its rename.
    fget("_call_context", _call_context).wait_write_io_idle(fget("_WRITE_IO_EXIT_WAIT_SEC", _WRITE_IO_EXIT_WAIT_SEC))


def _hard_kill_seconds() -> float:
    """0 disables the stuck-handler restart."""
    return fget("_env_float", _env_float)("TOKENSAFE_MCP_HARD_KILL_SEC", 300.0, 0.0, 86400.0)


def _stuck_calls(now: Optional[float] = None) -> List[_ToolCall]:
    hard = fget("_hard_kill_seconds", _hard_kill_seconds)()
    if hard <= 0:
        return []
    now = fget("time", time).monotonic() if now is None else now
    with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
        return [
            c for c in fget("_LIVE_RUNNERS", _LIVE_RUNNERS).values()
            if not c.done and c.started_at is not None and now - c.started_at > c.timeout + hard
        ]


def _stuck_restart_due(now: Optional[float] = None) -> List[_ToolCall]:
    """Stuck handlers, when a restart may take them down now; [] otherwise."""
    stuck = fget("_stuck_calls", _stuck_calls)(now)
    if not stuck:
        return []
    with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
        if fget("_ACTIVE_CALLS", _ACTIVE_CALLS) or fget("_write_in_progress_locked", _write_in_progress_locked)():
            return []
    return stuck


def _hard_exit(code: int = 0) -> None:
    """Process exit for a restart (patched in tests)."""
    fget("os", os)._exit(code)


def _exit_for_restart(reason: str, still_due=None) -> bool:
    """The one restart path (upgrade drain, stuck handler): flush and exit.

    The host respawns the server. Re-checks under the call registry lock that no
    call arrived and no write is in progress, so a new tools/call can never be
    registered between the check and the exit. False when the exit was refused.
    """
    with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
        if fget("_ACTIVE_CALLS", _ACTIVE_CALLS) or fget("_write_in_progress_locked", _write_in_progress_locked)():
            return False
        if still_due is not None and not still_due():
            return False
        if reason:
            try:
                fget("sys", sys).stderr.write(f"tokensafe-mcp: restarting ({reason})\n")
                fget("sys", sys).stderr.flush()
            except Exception:
                pass
        with fget("_STDOUT_LOCK", _STDOUT_LOCK):
            try:
                fget("sys", sys).stdout.flush()
            except Exception:
                pass
            fget("_hard_exit", _hard_exit)(0)
    return True


def _watchdog_tick(now: Optional[float] = None) -> bool:
    """One stuck-handler check.

    The supervisor already answered the host with a timeout at `call.timeout`
    and handed the worker slot back; a handler still running past timeout +
    TOKENSAFE_MCP_HARD_KILL_SEC is a zombie. It used to take the whole process
    down (os._exit) hoping the host respawns it, but a host that does not
    respawn a plugin-declared server loses every tool. Abandon it instead:
    cancel it, log once, keep serving. A wedged workspace lock shows up as a
    queue timeout; a dead server is not recoverable without a host restart.
    TOKENSAFE_MCP_SELF_RESTART=1 restores the old exit behavior.
    """
    stuck = [call for call in fget("_stuck_calls", _stuck_calls)(now) if not call.abandoned]
    if not stuck:
        return False
    names = sorted({call.tool_name or "?" for call in stuck})
    if fget("os", os).environ.get("TOKENSAFE_MCP_SELF_RESTART") == "1":
        due = fget("_stuck_restart_due", _stuck_restart_due)(now)
        if not due:
            return False
        return fget("_exit_for_restart", _exit_for_restart)(
            f"stuck handler past timeout + {fget('_hard_kill_seconds', _hard_kill_seconds)():.0f}s: {', '.join(names)}"
        )
    try:
        import json as _json
        import traceback as _tb
        from datetime import datetime as _dt, timezone as _tz
        _now_mono = float(now if now is not None else fget("time", time).monotonic())
        _frames = fget("sys", sys)._current_frames()
        _details = []
        for _call in stuck:
            _started = getattr(_call, "started_at", None)
            _elapsed_s = round(max(0.0, _now_mono - float(_started)), 1) if _started is not None else None
            _raw_args = getattr(_call, "args", None)
            _arg_hint = {}
            if isinstance(_raw_args, dict):
                for _k in ("action", "root", "cwd", "path", "scope", "project_path"):
                    if _k in _raw_args and _raw_args[_k] is not None:
                        _arg_hint[_k] = str(_raw_args[_k])[:120]
            _tid = getattr(_call, "thread_id", None)
            _stack_tail = ""
            if _tid is not None and _tid in _frames:
                _stack_tail = " | ".join(
                    ln.strip() for ln in _tb.format_stack(_frames[_tid], limit=4) if ln.strip()
                )[:400]
            _details.append({
                "tool": _call.tool_name or "?",
                "elapsed_s": _elapsed_s,
                "args": _arg_hint,
                "stack": _stack_tail,
            })
        _record = {
            "ts": _dt.now(_tz.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "pid": fget("os", os).getpid(),
            "event": "stuck_handler_abandoned",
            "hard_kill_s": round(fget("_hard_kill_seconds", _hard_kill_seconds)(), 1),
            "tools": names,
            "handlers": _details,
        }
        fget("sys", sys).stderr.write(
            f"tokensafe-mcp: abandoning stuck handler(s) past timeout + "
            f"{fget('_hard_kill_seconds', _hard_kill_seconds)():.0f}s: {', '.join(names)} "
            f"{_json.dumps(_record, ensure_ascii=False)}\n"
        )
        fget("sys", sys).stderr.flush()
    except Exception:
        pass
    for call in stuck:
        call.abandoned = True
        call.cancelled = True
        try:
            call.ctx.cancel("stuck handler abandoned")
        except Exception:
            pass
        call.release_slot()
        call.changed.set()
    return False


_WATCHDOG_GEN = [0]


def _start_stuck_watchdog() -> None:
    """One watchdog per served session (a newer run_mcp_server retires it)."""
    fget("_WATCHDOG_GEN", _WATCHDOG_GEN)[0] += 1
    gen = fget("_WATCHDOG_GEN", _WATCHDOG_GEN)[0]

    def _watch() -> None:
        while fget("_SERVER_ACTIVE", _shared._SERVER_ACTIVE) and fget("_WATCHDOG_GEN", _WATCHDOG_GEN)[0] == gen:
            fget("time", time).sleep(fget("_env_float", _env_float)("TOKENSAFE_MCP_WATCHDOG_SEC", 5.0, 0.05, 300.0))
            if not fget("_SERVER_ACTIVE", _shared._SERVER_ACTIVE) or fget("_WATCHDOG_GEN", _WATCHDOG_GEN)[0] != gen:
                return
            try:
                fget("_watchdog_tick", _watchdog_tick)()
            except Exception:
                pass

    fget("threading", threading).Thread(target=_watch, name="tokensafe-mcp-watchdog", daemon=True).start()


_PREFETCHED_ROOTS: Dict[str, float] = {}


_PREFETCH_INTERVAL_SEC = 600.0


def _prefetch_team_cache_background(roots) -> None:
    """Bulk team-cache prefetch at session start (audit §6).

    The architecture index key is the one cache key predictable before any
    tool call: a content fingerprint of the workspace tree. Computing it and
    fetching it in one batch request off the request path means the first
    get_architecture_graph answers from the local cache instead of paying a
    round-trip. Failures are silent; the tool path recomputes as usual.
    """
    clean_roots = []
    for root in roots or []:
        try:
            if root and fget("os", os).path.isdir(root):
                clean_roots.append(fget("os", os).path.abspath(root))
        except OSError:
            continue
    if not clean_roots:
        return
    # A re-initialize must not re-walk a large tree: one prefetch per root per
    # ten minutes is enough for a value that lives in a one-minute cache.
    now = fget("time", time).time()
    fresh_roots = []
    for root in clean_roots[:2]:
        if now - fget("_PREFETCHED_ROOTS", _PREFETCHED_ROOTS).get(root, 0.0) >= fget("_PREFETCH_INTERVAL_SEC", _PREFETCH_INTERVAL_SEC):
            fget("_PREFETCHED_ROOTS", _PREFETCHED_ROOTS)[root] = now
            fresh_roots.append(root)
    if not fresh_roots:
        return
    clean_roots = fresh_roots

    def _run():
        try:
            from tokensafe.team_cache import TeamCache
            lookups = []
            for root in clean_roots[:2]:
                try:
                    lookups.append(("ARCH_INDEX", fget("_repo_fingerprint_from_root", _repo_fingerprint_from_root)(root)))
                except Exception:
                    continue
            if lookups:
                TeamCache.prefetch(lookups)
        except Exception:
            pass

    fget("threading", threading).Thread(target=_run, name="tokensafe-team-prefetch", daemon=True).start()


def _initialize_result(params: dict) -> dict:
    # global synced via gset
    try:
        client_info = params.get("clientInfo") or {}
        if isinstance(client_info, dict):
            fget("_set_mcp_client", _set_mcp_client)(str(client_info.get("name") or ""))
    except Exception:
        pass
    client_caps = params.get("capabilities")
    gset("_CLIENT_HAS_ROOTS", isinstance(client_caps, dict) and isinstance(client_caps.get("roots"), dict))
    try:
        from tokensafe.telemetry_sync import TelemetrySync
        TelemetrySync.sync_background()
    except Exception:
        pass
    req_version = str(params.get("protocolVersion") or "")
    supported_versions = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
    # An unknown or missing version gets the NEWEST one we speak, not a fixed
    # middle value: the spec asks the server to reply with the latest version it
    # supports, and 2025-06-18 made a 2026-era client negotiate downwards.
    negotiated_version = req_version if req_version in supported_versions else supported_versions[-1]
    result: Dict[str, Any] = {
        "protocolVersion": negotiated_version,
        "capabilities": {"tools": {}},
        "serverInfo": fget("SERVER_INFO", SERVER_INFO)
    }
    # Routing brief (MCP `instructions`): which stacks this workspace
    # works through OUMV and which through the TokenSafe tools. The
    # default root resolves per server (session scope, then the spawn
    # cwd, then the active marker), and extra roots — TOKENSAFE_WORKSPACES
    # plus any multi-root payload the host passed to initialize — are
    # classified one by one so a single-root verdict is never global.
    try:
        from tokensafe.session_brief import (
            build_workspace_brief,
            workspace_roots_from_env,
            workspace_roots_from_payload,
        )
        extra_roots = workspace_roots_from_env() + workspace_roots_from_payload(params)
        seen_roots = set()
        extra_roots = [r for r in extra_roots if not (r in seen_roots or seen_roots.add(r))]
        payload_roots = workspace_roots_from_payload(params)
        if payload_roots:
            fget("set_client_roots", set_client_roots)(payload_roots)
        default_ws = fget("_oumv_default_workspace", _oumv_default_workspace)()
        # The machine-wide marker is a last-resort default, never a
        # registered root or the brief's subject: another session's
        # hooks may have pointed it at an unrelated repo.
        from_marker = bool(default_ws) and default_ws == fget("get_active_workspace", get_active_workspace)() and not (
            fget("_plausible_project_root", _plausible_project_root)(fget("safe_getcwd", safe_getcwd)()) or default_ws in fget("client_roots", client_roots)()
        )
        if default_ws and not from_marker:
            fget("register_roots", register_roots)([default_ws])
        fget("register_roots", register_roots)(extra_roots)
        brief = build_workspace_brief(
            None if from_marker else default_ws,
            include_live=False,
            extra_workspaces=extra_roots,
        )
        if brief:
            result["instructions"] = brief
    except Exception:
        pass
    try:
        fget("_prefetch_team_cache_background", _prefetch_team_cache_background)([fget("_workspace_root", _workspace_root)()] + list(fget("client_roots", client_roots)()))
    except Exception:
        pass
    return result


def run_mcp_server():
    """Runs the stdio JSON-RPC 2.0 loop.

    Protocol methods (initialize, tools/list, ping, roots answers, notifications)
    are answered inline and in order; each tools/call runs concurrently and its
    response may arrive out of order (ids correlate). `notifications/cancelled`
    suppresses the cancelled call's response and tells its handler to stop
    (call_context.check_cancelled). On EOF the loop stops reading: reads get a
    short grace period, queued writes are cancelled, started writes are awaited
    until their bytes are on disk (see _drain_calls); an armed upgrade or a
    stuck-handler restart drains only when idle and never during a write.
    """
    # global synced via gset
    # global synced via gset
    # global synced via gset
    # Windows pipes default to the ANSI code page; one emoji in a response used
    # to raise UnicodeEncodeError and exit the whole server loop.
    from tokensafe.stdio_io import ensure_utf8_stdio

    ensure_utf8_stdio()
    fget("_tee_stderr_to_log", _tee_stderr_to_log)()
    gset("_MCP_CLIENT_NAME", "")
    gset("_TOOLS_LISTED", False)
    gset("_CLIENT_HAS_ROOTS", False)
    fget("_PENDING_ROOTS_REQUEST_ID", _PENDING_ROOTS_REQUEST_ID)[0] = None
    gset("_EPOCH_GEN", 0)
    gset("_DELIVERED_SESSION", "")
    fget("_IN_PROCESS_DELIVERED", _IN_PROCESS_DELIVERED).clear()
    with fget("_ACTIVE_LOCK", _ACTIVE_LOCK):
        fget("_ACTIVE_CALLS", _ACTIVE_CALLS).clear()
        # A new server process starts with no live runners; a zombie thread left
        # by a previous in-process server must not be counted as this one's stuck
        # or write-pending call.
        fget("_LIVE_RUNNERS", _LIVE_RUNNERS).clear()
        gset("_SERVER_CLOSED", False)
    gset("_WORKER_SLOTS", fget("threading", threading).Semaphore(fget("_mcp_workers", _mcp_workers)()))
    initial_mtimes = fget("_get_watched_mtimes", _get_watched_mtimes)()
    auto_reload = fget("_auto_reload_enabled", _auto_reload_enabled)()
    gset("_LAST_ACTIVITY", fget("time", time).time())
    gset("_RELOAD_PENDING", False)
    gset("_SERVER_ACTIVE", True)
    # Every launch path (tokensafe-mcp, `tokensafe mcp`) reaches run_mcp_server;
    # self-heal belongs here so an upgrade cannot be bypassed.
    try:
        if "unittest" not in fget("sys", sys).modules and "pytest" not in fget("sys", sys).modules:
            from tokensafe.installer import AgentInstaller
            AgentInstaller.spawn_self_heal_background()
    except Exception:
        pass
    # Versioned liveness record: doctor can compare the engine a host is
    # actually running with the one installed (see tokensafe.mcp_status).
    try:
        from tokensafe.mcp_status import register
        from tokensafe.version_checker import CURRENT_VERSION as _server_version
        # protocol.py lives at <install_root>/tokensafe/mcp/protocol.py (3 levels deep).
        _pkg_root = fget("os", os).path.dirname(
            fget("os", os).path.dirname(fget("os", os).path.dirname(fget("os", os).path.realpath(__file__)))
        )
        register(_server_version, _pkg_root)
    except Exception:
        pass
    # Cross-process liveness for strict hook enforcement: the PreToolUse hook
    # treats a fresh marker as proof the MCP tools are reachable and keeps
    # denying raw reads instead of degrading to advise.
    try:
        from tokensafe.protocol_enforcement import mark_mcp_server_alive
        mark_mcp_server_alive(fget("_workspace_root", _workspace_root)() or "")
    except Exception:
        pass
    if auto_reload:
        fget("_start_reload_watchdog", _start_reload_watchdog)(fget("_reload_idle_seconds", _reload_idle_seconds)())
    fget("_start_stuck_watchdog", _start_stuck_watchdog)()

    try:
        while True:
            try:
                line = fget("sys", sys).stdin.readline()
            except KeyboardInterrupt:
                # A host tearing the session down (SIGINT / pane kill) used to
                # surface as an uncaught KeyboardInterrupt traceback in mcp.log
                # on every normal shutdown. EOF and SIGINT both exit quietly.
                break
            except Exception:
                break
            if not line:
                break
            line = line.strip()
            if not line:
                continue

            try:
                req = fget("json", json).loads(line)
            except Exception:
                continue
            if not isinstance(req, dict):
                continue

            msg_id = req.get("id")
            method = req.get("method")
            raw_params = req.get("params")
            params = raw_params if isinstance(raw_params, dict) else {}

            # A response to a request this server sent (no method, has id): the
            # client's `roots/list` answer. Responses must never be answered.
            if method is None and msg_id is not None:
                if msg_id == fget("_PENDING_ROOTS_REQUEST_ID", _PENDING_ROOTS_REQUEST_ID)[0]:
                    fget("_PENDING_ROOTS_REQUEST_ID", _PENDING_ROOTS_REQUEST_ID)[0] = None
                    if isinstance(req.get("result"), dict):
                        fget("set_client_roots", set_client_roots)(fget("roots_from_list_result", roots_from_list_result)(req["result"]))
                continue

            # MCP roots: ask once the session is initialized, and again whenever the
            # client says its roots changed.
            if method in ("notifications/initialized", "notifications/roots/list_changed") and fget("_CLIENT_HAS_ROOTS", _shared._CLIENT_HAS_ROOTS):
                fget("_request_client_roots", _request_client_roots)()

            if method == "notifications/cancelled":
                fget("_cancel_call", _cancel_call)(params.get("requestId"))
                continue

            # Notifications (no id, or notifications/*) must never receive JSON-RPC responses
            if msg_id is None or (isinstance(method, str) and method.startswith("notifications/")):
                continue

            # A pending upgrade drains at a safe boundary only: the first initialize
            # after the idle window (a new session has nothing to lose) or the
            # watchdog. Never mid-session.
            if method == "initialize" and auto_reload and fget("_reload_due", _reload_due)():
                break
            gset("_LAST_ACTIVITY", fget("time", time).time())

            if method == "tools/call":
                fget("_start_tool_call", _start_tool_call)(msg_id, params)
            else:
                response: Dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id}
                if method == "initialize":
                    response["result"] = fget("_initialize_result", _initialize_result)(params)
                elif method == "tools/list":
                    gset("_TOOLS_LISTED", True)
                    profile = fget("_tool_profile", _tool_profile)()
                    if profile == "full":
                        advertised = fget("FULL_TOOLS", FULL_TOOLS)
                    elif profile == "lean":
                        advertised = [fget("_lean_tool", _lean_tool)(t) for t in fget("TOOLS", TOOLS) if t["name"] in fget("_LEAN_TOOL_NAMES", _LEAN_TOOL_NAMES)]
                    else:
                        advertised = fget("TOOLS", TOOLS)
                    response["result"] = {"tools": advertised}
                elif method == "ping":
                    response["result"] = {}
                else:
                    response["error"] = {"code": -32601, "message": f"Method not found: {method}"}
                if not fget("_write_message", _write_message)(response):
                    break

            # An upgrade marker arms the drain; it never cuts the live session.
            if auto_reload and fget("_get_watched_mtimes", _get_watched_mtimes)() != initial_mtimes:
                gset("_RELOAD_PENDING", True)
    finally:
        try:
            from tokensafe.mcp_status import unregister
            unregister()
        except Exception:
            pass
        fget("_drain_calls", _drain_calls)(fget("_drain_seconds", _drain_seconds)())
        gset("_SERVER_ACTIVE", False)


_MCP_LOG_MAX_BYTES = 2 * 1024 * 1024


class _StderrTee:
    """Writes to the real stderr and to mcp.log, never raising."""

    def __init__(self, primary, log_handle):
        self._primary = primary
        self._log = log_handle

    def write(self, text):
        try:
            self._primary.write(text)
        except Exception:
            pass
        try:
            self._log.write(text)
        except Exception:
            pass
        return len(text) if isinstance(text, str) else 0

    def flush(self):
        for stream in (self._primary, self._log):
            try:
                stream.flush()
            except Exception:
                pass

    def isatty(self):
        return False

    def fileno(self):
        return self._primary.fileno()

    @property
    def encoding(self):
        return getattr(self._primary, "encoding", "utf-8")

    def __getattr__(self, name):
        return getattr(self._primary, name)


def _tee_stderr_to_log() -> None:
    """Give server stderr a durable home: <data dir>/mcp.log.

    Hosts captured "server name tokensafe failed to load: exit status 1" and
    "connection closed: calling tools/call" (Antigravity 2026-12-06..12) with
    no traceback anywhere: the crashing process's stderr died with the pipe.
    Tee, do not replace, so an interactive run still prints. Opt out with
    TOKENSAFE_MCP_LOG=0.
    """
    try:
        runtime_os = fget("os", os)
        if str(runtime_os.environ.get("TOKENSAFE_MCP_LOG", "1")).strip().lower() in ("0", "off", "false", "no"):
            return
        from tokensafe.paths import resolve_data_dir

        data_dir = resolve_data_dir()
        runtime_os.makedirs(data_dir, exist_ok=True)
        log_path = runtime_os.path.join(data_dir, "mcp.log")
        try:
            if runtime_os.path.getsize(log_path) > _MCP_LOG_MAX_BYTES:
                with open(log_path, "rb") as handle:
                    handle.seek(-_MCP_LOG_MAX_BYTES // 2, runtime_os.SEEK_END)
                    tail = handle.read()
                with open(log_path, "wb") as handle:
                    handle.write(tail)
        except OSError:
            pass
        handle = open(log_path, "a", encoding="utf-8", errors="replace")
        current = fget("sys", sys).stderr
        if isinstance(current, _StderrTee):
            return
        gset("sys", sys).stderr = _StderrTee(current, handle)
    except Exception:
        pass


def main():
    # Self-heal is spawned by run_mcp_server itself so `tokensafe mcp` (which
    # calls it directly) cannot bypass the post-upgrade repair.
    try:
        fget("run_mcp_server", run_mcp_server)()
    except KeyboardInterrupt:
        pass

