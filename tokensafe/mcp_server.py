"""
Universal Model Context Protocol (MCP) Server for Token Optimizer.
Provides MCP stdio JSON-RPC 2.0 interface compatible with Claude Desktop, Cursor, Windsurf, Cline, and Zed.
Exposes tools for smart file reading, dependency prefetching, prompt compression, and command sanitizing.
"""

import sys
import os
import stat
import time
import json
import re
import hashlib
import contextvars
import threading
import traceback
import fnmatch
import atexit
from collections import OrderedDict
from typing import List, Tuple, Optional, Any, Dict

# Ensure project root in sys.path
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from tokensafe import call_context as _call_context
# Warm the process-wide SSL context on the main thread before any lazily
# imported module can build one inside a worker (OpenSSL teardown race).
from tokensafe import ssl_context as _ssl_context  # noqa: F401
from tokensafe.compactor import PromptCompactor
from tokensafe.skeletonizer import Skeletonizer
from tokensafe.slicer import ToolSlicer
from tokensafe.schema_slicer import SchemaSlicer
from tokensafe.dependency_prefetcher import DependencyPrefetcher
from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe.loop_detector import LoopDetector
from tokensafe.metrics import MetricsTracker
from tokensafe.dashboard import Dashboard
from tokensafe.graph_engine import GraphEngine
from tokensafe.tokenizer import count_tokens
from tokensafe.history_compactor import HistoryCompactor
from tokensafe.team_cache import TeamCache
from tokensafe.governor import ContextBudget
from tokensafe.agent_firewall import AgentFirewall
from tokensafe.diff_slicer import DiffSlicer
from tokensafe.guard import TokenSafeGuard
from tokensafe.scoped_search import ScopedSearch
from tokensafe.binary_files import is_binary_file, describe_binary
from tokensafe import route_index
from tokensafe import oumv_policy
from tokensafe.license_manager import LicenseManager
from tokensafe.paths import get_active_workspace, is_installed_package_dir, is_plugin_or_system_dir, safe_getcwd
from tokensafe.workspace_roots import (
    known_roots,
    client_roots,
    primary_client_root,
    rebase_edits,
    register_roots,
    resolve_input_path,
    roots_from_list_result,
    set_client_roots,
)
from tokensafe.win_paths import is_within
from tokensafe.session_context import current_root, current_session_id

SERVER_INFO = {
    "name": "tokensafe-mcp",
    "version": "5.14.4"
}

# MCP client attribution: the initialize handshake carries clientInfo, which
# lets every session-scoped metric name the REAL agent instead of a shared
# anonymous bucket (see METRICS.md by_agent).
_MCP_CLIENT_NAME = ""
# The host conversation bound to the current MCP tool call. The stdio server
# never receives conversationId from the host; PreToolUse writes a marker
# (tokensafe.host_session) and this is the resolved value for this call.
_HOST_CONVERSATION: "contextvars.ContextVar[Tuple[str, bool]]" = contextvars.ContextVar(
    "tokensafe_host_conversation", default=("", False)
)
# Why the binding succeeded or failed (tool_marker, tool_marker_pid,
# prompt_marker, ambiguous_prompt_marker, no_marker). The footer carries this
# so "unknown" is diagnosable instead of a generic guess.
_HOST_BINDING_REASON: "contextvars.ContextVar[str]" = contextvars.ContextVar(
    "tokensafe_host_binding_reason", default=""
)
_TOOLS_LISTED = False
_EPOCH_GEN = 0
_IN_PROCESS_DELIVERED: "OrderedDict[Tuple[str, str, str], Tuple[str, int]]" = OrderedDict()
_KNOWN_POINTER_CLIENTS = (
    "antigravity", "claude", "cursor", "windsurf", "cline", "roo",
    "codex", "zcode", "kimi", "copilot", "gemini", "zed", "vscode",
)

# A pointer is only honest when this session already received the exact bytes and
# no fold has happened since. The in-process map alone forgets both facts when a
# session is resumed tomorrow (the host restores history, the server restarts),
# so the (hash, epoch) pair is snapshotted per session on disk.
_DELIVERED_SESSION = ""
_DELIVERED_MAX_ENTRIES = 400
# Every read records a delivery; rewriting the snapshot each time cost one
# JSON dump + fsync per read. Writes are coalesced: at most one per
# _DELIVERED_FLUSH_DELAY seconds, flushed by a timer and at exit. A lost
# unflushed entry only costs a full read instead of a pointer. Epoch bumps
# (which must never be lost) are written at once.
_DELIVERED_FLUSH_DELAY = 1.0
_DELIVERED_LOCK = threading.RLock()
_delivered_dirty = False
_delivered_last_write = 0.0
_delivered_timer: Optional[threading.Timer] = None


def _delivered_snapshot_path(session_id: str) -> str:
    from tokensafe.paths import resolve_data_dir
    digest = hashlib.sha256(str(session_id or "").encode("utf-8")).hexdigest()[:16]
    return os.path.join(resolve_data_dir(), "delivered", f"{digest}.json")


def _delivered_key(path: str, symbol: str, dep_mode: str) -> str:
    return "\x00".join((str(path or ""), str(symbol or ""), str(dep_mode or "")))


def _ensure_delivered_loaded() -> None:
    """Loads this session's delivered snapshot once per process."""
    # Tool calls run concurrently: two reads must not clear and reload the map
    # (and the epoch) under each other. The lock is reentrant.
    with _DELIVERED_LOCK:
        _ensure_delivered_loaded_locked()


def _ensure_delivered_loaded_locked() -> None:
    global _EPOCH_GEN, _DELIVERED_SESSION
    session_id = str(_delivered_session_id() or "")
    if _DELIVERED_SESSION == session_id:
        return
    if _delivered_dirty:
        _save_delivered_snapshot()
    _DELIVERED_SESSION = session_id
    _IN_PROCESS_DELIVERED.clear()
    try:
        with open(_delivered_snapshot_path(session_id), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return
    if not isinstance(data, dict):
        return
    try:
        _EPOCH_GEN = int(data.get("epoch") or 0)
    except (TypeError, ValueError):
        _EPOCH_GEN = 0
    for raw_key, content_hash in (data.get("entries") or {}).items():
        parts = str(raw_key).split("\x00")
        if len(parts) != 3 or not content_hash:
            continue
        _IN_PROCESS_DELIVERED[(parts[0], parts[1], parts[2])] = (str(content_hash), _EPOCH_GEN)


def _save_delivered_snapshot() -> None:
    """Writes the snapshot now."""
    global _delivered_dirty, _delivered_last_write
    with _DELIVERED_LOCK:
        _delivered_dirty = False
        _delivered_last_write = time.monotonic()
        session_id = _DELIVERED_SESSION
        if not session_id:
            return
        try:
            entries = {}
            for (path, symbol, dep_mode), delivered in list(_IN_PROCESS_DELIVERED.items())[-_DELIVERED_MAX_ENTRIES:]:
                if isinstance(delivered, tuple) and delivered and delivered[-1] == _EPOCH_GEN:
                    entries[_delivered_key(path, symbol, dep_mode)] = delivered[0]
            payload = json.dumps({"epoch": _EPOCH_GEN, "entries": entries}, ensure_ascii=False)
            from tokensafe.atomic_io import write_text_atomic
            write_text_atomic(_delivered_snapshot_path(session_id), payload)
        except Exception:
            pass


def _flush_delivered_snapshot() -> None:
    """Writes pending deliveries, if any (timer, exit, tests)."""
    global _delivered_timer
    with _DELIVERED_LOCK:
        timer = _delivered_timer
        _delivered_timer = None
        if _delivered_dirty:
            _save_delivered_snapshot()
    if timer is not None:
        # A manual/exit flush supersedes the scheduled one. Left running, that
        # stale timer fires early and writes in the middle of the next batch,
        # which both defeats the debounce window and made the coalescing test
        # order-dependent under load.
        timer.cancel()


def _schedule_delivered_save() -> None:
    global _delivered_dirty, _delivered_timer
    with _DELIVERED_LOCK:
        _delivered_dirty = True
        elapsed = time.monotonic() - _delivered_last_write
        if elapsed >= _DELIVERED_FLUSH_DELAY:
            _save_delivered_snapshot()
            return
        if _delivered_timer is None:
            timer = threading.Timer(_DELIVERED_FLUSH_DELAY - elapsed, _flush_delivered_snapshot)
            timer.daemon = True
            _delivered_timer = timer
            timer.start()


atexit.register(_flush_delivered_snapshot)


def _read_cache_key(path: str) -> str:
    """The one key every read cache uses for a file: the absolute path read.

    The delivered map, the firewall cache and the diff baseline must agree on
    it, and it must name the file that was actually read. Keying by a path
    rebuilt from the session root (or by the caller's relative path) made a
    read of `app.py` in worktree B count as delivered for `app.py` in worktree
    A, which then answered with a pointer to content it never showed. Symlinks
    stay as spelled, matching resolve_input_path's logical-path contract.
    """
    raw = str(path or "")
    return os.path.abspath(raw) if raw else ""


def _resolve_read_cache_path(path: str, root: Any = None) -> str:
    """Resolves a smart_read_file `path` exactly as the read itself did.

    The read resolves against the call's `root` (else the session root), so
    the post-read cache bookkeeping must too; returns "" when it cannot tell
    which file was read, so nothing is recorded under a guessed key.
    """
    raw = str(path or "").strip()
    if not raw:
        return ""
    if os.path.isabs(raw):
        return _read_cache_key(raw)
    try:
        resolved, _meta_info, err = resolve_input_path(
            raw,
            base=[root, _workspace_root()],
            mode="read",
            must_exist=True,
        )
    except Exception:
        return ""
    if err or not resolved:
        return ""
    return _read_cache_key(resolved)


def _remember_delivered(abs_path: str, symbol: str, dep_mode: str, content_hash: str) -> None:
    """Records that this session received these exact bytes (and persists it)."""
    if not content_hash:
        return
    with _DELIVERED_LOCK:
        _ensure_delivered_loaded()
        key = (abs_path, symbol, dep_mode)
        _IN_PROCESS_DELIVERED.pop(key, None)
        _IN_PROCESS_DELIVERED[key] = (content_hash, _EPOCH_GEN)
        # Only the newest entries are ever persisted; keep memory bounded too.
        while len(_IN_PROCESS_DELIVERED) > _DELIVERED_MAX_ENTRIES:
            _IN_PROCESS_DELIVERED.popitem(last=False)
        _schedule_delivered_save()


def _forget_delivered_for_read(tool_args: Optional[Dict[str, Any]]) -> None:
    """Drop the pointer for a read whose response the guard just folded.

    Delivery is recorded before `_shape_result` applies the Zero-Spill cap. If
    the cap then removes the body, a later read must not answer "reuse the
    content returned earlier" — the model never saw that middle. Dropping the
    one key (not the whole epoch) keeps every other pointer intact.
    """
    args = dict(tool_args or {})
    path = args.get("path") or args.get("file_path") or args.get("file") or ""
    if not path:
        return
    symbol = str(args.get("symbol") or args.get("sym") or args.get("target") or "").strip()
    try:
        _inc_deps, dep_mode = _resolve_dep_mode(args)
        abs_path = _resolve_read_cache_path(path, args.get("root") or args.get("cwd"))
    except Exception:
        return
    if not abs_path:
        return
    with _DELIVERED_LOCK:
        _ensure_delivered_loaded()
        if _IN_PROCESS_DELIVERED.pop((abs_path, symbol, dep_mode), None) is not None:
            _schedule_delivered_save()
    # The Zero-Spill fold removed part (or all) of a range/symbol/endpoint
    # body. Invalidating every delivered window for this file is deliberately
    # conservative: a later read may re-deliver some bytes, but it can never
    # answer "already delivered" for lines the model did not receive.
    try:
        key = os.path.realpath(abs_path)
        with _LAST_READ_WINDOWS_LOCK:
            _LAST_READ_WINDOWS.pop(key, None)
            _READ_SNAPSHOTS.pop(key, None)
    except Exception:
        pass


def _bump_delivered_epoch() -> None:
    """A fold rewrote the history: earlier deliveries are no longer in context."""
    global _EPOCH_GEN
    with _DELIVERED_LOCK:
        _EPOCH_GEN += 1
        _IN_PROCESS_DELIVERED.clear()
        _save_delivered_snapshot()


def _set_mcp_client(name: str):
    global _MCP_CLIENT_NAME
    clean = re.sub(r"[^a-z0-9_-]", "", str(name or "").lower())[:30]
    _MCP_CLIENT_NAME = clean


def _host_agent_hint() -> str:
    """Best-effort host name from the MCP clientInfo name.

    Only used to decide whether the budget may scan the ZCode rollout folder;
    a wrong guess can only make the measurement unknown, never foreign.
    """
    name = (_MCP_CLIENT_NAME or "").lower()
    for agent in ("antigravity", "zcode", "claude", "cursor", "windsurf",
                  "cline", "kimi", "copilot", "codex", "zed"):
        if agent in name:
            return "claude" if agent == "claude" else agent
    return ""


def _mcp_session_id() -> str:
    """Metrics key for the current call.

    An explicit session scope (ACP agent server, in-process loop, tests) wins:
    one process can own several sessions, and mixing their metrics or pointer
    caches together is what the legacy global client name did."""
    scoped = current_session_id()
    if scoped:
        return scoped
    return f"mcp:{_MCP_CLIENT_NAME}" if _MCP_CLIENT_NAME else "mcp_session"


def _delivered_session_id() -> str:
    """Session key for the "already delivered" snapshot.

    `mcp:<client>` is shared by every window of that client, so a new
    conversation in the same data directory was answered with a Pointer Hit for
    a file it had never read (2026-12-11 audit). The host conversation id is
    used whenever the per-call marker bound this call; the client-wide key
    remains the fallback for hosts that send no binding at all.
    """
    conversation, _bound = _HOST_CONVERSATION.get()
    if conversation:
        return f"conv:{conversation}"
    return _mcp_session_id()


_LAST_GOOD_WORKSPACE: Optional[str] = None


def _remember_workspace_root(path: Optional[str]) -> Optional[str]:
    global _LAST_GOOD_WORKSPACE
    if path:
        try:
            _LAST_GOOD_WORKSPACE = os.path.realpath(path)
        except Exception:
            _LAST_GOOD_WORKSPACE = path
    return path


def _cwd_is_workspace(path: Optional[str]) -> bool:
    """A spawn cwd that can be used as the project root.

    Scratch space is allowed here on purpose: the host may legitimately launch
    the server in a temp benchmark workspace. Installed package/venv dirs are
    not: the npm launcher lives in `node_modules/tokensafe`, and treating that
    as the root made every real repo look foreign."""
    return bool(path) and os.path.isdir(path) and not is_plugin_or_system_dir(str(path)) \
        and not is_installed_package_dir(str(path))


def _workspace_root() -> Optional[str]:
    """Project root for relative-path resolution.

    Precedence: session scope, a usable spawn cwd, the roots the client
    declared for this connection, the newest hook TURN_START, then the
    machine-wide marker. The marker is rewritten by the hooks of *every*
    concurrent session, so it stays last. A cwd is skipped when it is a
    system/plugin dir or the installed package itself; when the package is
    replaced under a live server, `safe_getcwd()` returns "" instead of
    raising and the client root takes over."""
    scoped = current_root()
    if scoped and os.path.isdir(scoped):
        return _remember_workspace_root(scoped)
    cwd = safe_getcwd()
    if _cwd_is_workspace(cwd):
        return _remember_workspace_root(cwd)
    # A GUI host spawns the server with cwd `/` or inside the plugin package:
    # the roots the client declared outrank a cwd we already rejected.
    client_root = primary_client_root()
    if client_root:
        return _remember_workspace_root(client_root)
    recent = _recent_hook_workspace()
    if recent:
        return _remember_workspace_root(recent)
    marker = get_active_workspace()
    if marker:
        return _remember_workspace_root(marker)
    # Nothing live named a root (deleted cwd, no client roots, no marker): the
    # last root this process resolved is a better answer than a rejected cwd.
    return _LAST_GOOD_WORKSPACE


def _recent_hook_workspace(exclude: str = "") -> str:
    """Another repo whose hook wrote a TURN_START in the last 10 minutes.

    One MCP server can be shared by several host windows; its cwd then belongs
    to the first workspace while later calls come from another repo. A 0-match
    search is the moment to retry against the hook-recorded workspace, but only
    when a recent TURN_START proves that repo is live (a stale marker must never
    redirect a search).
    """
    try:
        from tokensafe.metrics import MetricsTracker
        ws = MetricsTracker().get_recent_turn_start_root(
            exclude_root=exclude, max_age_min=10.0
        )
        if ws and os.path.isdir(ws) and not is_plugin_or_system_dir(ws):
            return ws
    except Exception:
        pass
    return ""


# Roots already nudged in this server process: one note per foreign repo, so a
# 50-file migration outside the session root does not repeat it 50 times.
_FOREIGN_ROOT_NOTIFIED: set = set()

# Sessions/repos where the oumv tool was called in this server process.
# apply_edits reads it to record whether the edit was oumv-informed; the
# metric is per MCP connection, not per chat.
_OUMV_USED_SESSIONS: set = set()


def _oumv_session_key(workspace: str = "") -> tuple:
    try:
        return (_mcp_session_id(), os.path.realpath(str(workspace or "")))
    except Exception:
        return (_mcp_session_id(), str(workspace or ""))


def _note_oumv_used(workspace: str = "") -> None:
    try:
        if len(_OUMV_USED_SESSIONS) > 256:
            _OUMV_USED_SESSIONS.clear()
        _OUMV_USED_SESSIONS.add(_oumv_session_key(workspace))
    except Exception:
        pass


def _oumv_used_in_session(workspace: str = "") -> bool:
    try:
        return _oumv_session_key(workspace) in _OUMV_USED_SESSIONS
    except Exception:
        return False


# repo_map adoption: a tree call on an unexamined repo gets one God Nodes
# hint; a graph call (or a previous hint) suppresses it for this conversation.
_REPO_MAP_PENDING: Dict[tuple, str] = {}
_REPO_MAP_GRAPH_SEEN: set = set()
_REPO_MAP_HINTED: set = set()


def _repo_map_key() -> tuple:
    try:
        conv = _HOST_CONVERSATION.get()[0]
    except Exception:
        conv = ""
    return (_mcp_session_id(), conv or _workspace_root() or "")


def _foreign_root_note(cwd: str) -> str:
    """One-shot OUMV nudge when an edit targets a repo outside the session root.

    The routing brief already says this, but sess_ba3e8135 edited five repos in
    3,394 calls and still made zero `oumv` calls: the text is ignored at the
    moment of the edit. The note rides the tool result instead, once per root,
    and only when that root actually has an OUMV-supported stack.
    """
    try:
        primary = os.path.realpath(_workspace_root() or "")
        target = os.path.realpath(str(cwd or ""))
    except Exception:
        return ""
    # A package/venv primary is not a project root; without this guard every
    # repo edited by a host-spawned server was called "foreign".
    if not _cwd_is_workspace(primary) or not target:
        return ""
    if target == primary or is_within(primary, target):
        return ""
    key = (_mcp_session_id(), primary, target)
    if key in _FOREIGN_ROOT_NOTIFIED:
        return ""
    try:
        from tokensafe.oumv_gateway import OUMVGateway
        if OUMVGateway.was_recently_used(target):
            return ""
        from tokensafe.retrofit import detect_project_stack_cached
        stack = detect_project_stack_cached(target)
    except Exception:
        return ""
    profile = next(
        (kind for kind in ("frontend", "backend")
         if isinstance((stack.get(kind) or {}).get("oumv_supported"), bool)
         and (stack.get(kind) or {}).get("oumv_supported")),
        "",
    )
    if not profile:
        return ""
    detected = stack.get(profile) or {}
    label = "/".join(
        str(detected.get(key) or "?") for key in ("provider", "framework")
    )
    if len(_FOREIGN_ROOT_NOTIFIED) > 64:
        _FOREIGN_ROOT_NOTIFIED.clear()
    _FOREIGN_ROOT_NOTIFIED.add(key)
    return (
        f"  ⇢ `{target}` is outside this session's root (`{primary}`) and has an "
        f"OUMV-supported stack ({label}): call the oumv tool with "
        f"action='brief', target='<file|symbol>', workspace_dir='{target}' before a first read "
        f"(action='status' only when the root/stack is unknown)."
    )


def _plausible_project_root(path: Optional[str]) -> bool:
    """True when a directory can act as this server's workspace root.

    Rejects missing/non-dirs, system/plugin dirs, installed packages/venvs and
    OS scratch space — the same classes of roots the lifecycle hooks refuse
    for the active marker."""
    if not path or not os.path.isdir(path):
        return False
    if is_plugin_or_system_dir(path) or is_installed_package_dir(path):
        return False
    try:
        from tokensafe.paths import is_transient_dir
        if is_transient_dir(path):
            return False
    except Exception:
        pass
    return True


def _oumv_default_workspace() -> Optional[str]:
    """Default workspace for an oumv call that carries no explicit root.

    Precedence: session scope (ACP agent, in-process loop) > this server's own
    spawn cwd > the machine-wide active marker. The marker is rewritten by the
    hooks of EVERY concurrent session, so in multi-root setups it can name a
    repo the caller never asked about; the MCP server is started by the host
    with cwd in the primary workspace, which is per-server and race-free.
    """
    scoped = current_root()
    # Session scope is bound explicitly by our own in-process agent / ACP server
    # (benchmark and smoke workspaces legitimately live in temp dirs), so only
    # existence and system-dir checks apply here.
    if scoped and os.path.isdir(scoped) and not is_plugin_or_system_dir(scoped):
        return _remember_workspace_root(scoped)
    cwd = safe_getcwd()
    if _plausible_project_root(cwd):
        return _remember_workspace_root(cwd)
    client_root = primary_client_root()
    if client_root:
        return _remember_workspace_root(client_root)
    marker = get_active_workspace()
    if marker:
        return _remember_workspace_root(marker)
    return _LAST_GOOD_WORKSPACE or (cwd or None)


def _client_supports_pointers() -> bool:
    """Out-of-the-box capability detection (zero env vars): returns True once the
    MCP client has fetched tools/list (seeing force_full) or identified as an
    interactive AI coding host."""
    if _TOOLS_LISTED:
        return True
    return bool(_MCP_CLIENT_NAME and any(k in _MCP_CLIENT_NAME for k in _KNOWN_POINTER_CLIENTS))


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
        'inputSchema': {   'properties': {   'case_sensitive': {   'description': 'Case-sensitive search (default '
                                                                                  'false)',
                                                                   'type': 'boolean'},
                                             'cwd': {   'description': 'Base directory for a relative path '
                                                                       '(defaults to the active project)',
                                                        'type': 'string'},
                                             'max_results': {   'description': 'Max matching lines (default 25, max '
                                                                               '100)',
                                                                'type': 'integer'},
                                             'path': {   'description': 'Directory to search (alias for project_path; '
                                                                        'relative or absolute)',
                                                         'type': 'string'},
                                             'project_path': {   'description': 'Optional root directory (defaults to '
                                                                                'current project)',
                                                                 'type': 'string'},
                                             'query': {   'description': 'Text, identifier, or symbol name',
                                                          'type': 'string'},
                                             'pattern': {   'description': 'Alias for query',
                                                            'type': 'string'},
                                             'file_path': {   'description': 'Alias for path',
                                                              'type': 'string'},
                                             'regex': {   'description': 'Alias for query; regex mode when use_regex is omitted',
                                                          'type': 'string'},
                                             'queries': {   'description': 'Batch mode (same contract as batch_search): '
                                                                           'up to 20 {query|pattern, type, path, glob, '
                                                                           'max_results} items in ONE call',
                                                           'items': {   'properties': {   'case_sensitive': {'type': 'boolean'},
                                                                                          'glob': {'type': 'string'},
                                                                                          'max_results': {'type': 'integer'},
                                                                                          'path': {'type': 'string'},
                                                                                          'pattern': {'type': 'string'},
                                                                                          'query': {'type': 'string'},
                                                                                          'type': {'enum': ['text', 'regex', 'glob', 'fuzzy', 'git'],
                                                                                                   'type': 'string'},
                                                                                          'use_regex': {'type': 'boolean'}},
                                                                        'type': 'object'},
                                                           'maxItems': 20,
                                                           'type': 'array'},
                                             'scope': {   'description': "Which files to search: 'code', 'config' "
                                                                         "or 'all' (default 'all'). A subdirectory "
                                                                         "goes in `path`; an extension or glob in "
                                                                         "`file_type`/`glob`.",
                                                          'enum': ['code', 'config', 'all'],
                                                          'type': 'string'},
                                             'file_type': {   'description': "Only files of this type: an extension "
                                                                             "('py', 'rs') or a language name "
                                                                             "(python, rust, typescript)",
                                                              'type': 'string'},
                                             'glob': {   'description': "Only files matching this glob ('*.tsx')",
                                                          'type': 'string'},
                                             'use_regex': {   'description': "Omit = auto-detect ('|', \\d → regex); "
                                                                             'false = literal; true = regex',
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
                                                   'description': 'maximum lines to return (omit for the rest of the block)'}},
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
    {   'annotations': {'readOnlyHint': False, 'destructiveHint': True},
        'description': 'Atomic or best-effort multi-hunk and multi-file code editor (up to 50 files) with optional '
                       'inline verification command (e.g. npm test, pytest). Multi-line target/replacement MUST be '
                       'arrays of lines — a raw newline inside a JSON string makes the call unparseable; for a big '
                       'block omit target and use start_line+end_line. Validates hunks in-memory before disk write '
                       'and preserves CRLF/permissions.',
        'inputSchema': {   'properties': {   'best_effort': {   'description': 'If true, commits valid files while '
                                                                               'returning drift hints for failed files',
                                                                'type': 'boolean'},
                                             'cwd': {'description': 'Optional working directory', 'type': 'string'},
                                             'dry_run': {   'description': 'If true, validates all hunks without touching '
                                                                           'disk. Use it first when the file reports a '
                                                                           'high static impact (many importers)',
                                                            'type': 'boolean'},
                                             'edits': {   'description': 'Array of up to 50 file edit objects',
                                                          'items': {   'properties': {   'create': {   'description': 'Optional '
                                                                                                                     'content '
                                                                                                                     'for newly '
                                                                                                                     'created '
                                                                                                                     'file',
                                                                                                       'type': 'string'},
                                                                                         'hunks': {   'description': 'Array of '
                                                                                                                     'replacement '
                                                                                                                     'hunks',
                                                                                                      'items': {   'properties': {   'end_line': {   'description': 'Optional '
                                                                                                                                                                     '1-based '
                                                                                                                                                                     'end '
                                                                                                                                                                     'line '
                                                                                                                                                                     'bound',
                                                                                                                                                             'type': 'integer'},
                                                                                                                                     'match_whitespace': {   'description': 'Match '
                                                                                                                                                                            'the '
                                                                                                                                                                            'target '
                                                                                                                                                                            'block '
                                                                                                                                                                            'ignoring '
                                                                                                                                                                            'whitespace/indentation',
                                                                                                                                                             'type': 'boolean'},
                                                                                                                                     'replace_all': {   'description': 'Replace '
                                                                                                                                                                       'all '
                                                                                                                                                                       'occurrences',
                                                                                                                                                        'type': 'boolean'},
                                                                                                                                     'replacement': {   'description': 'Replacement '
                                                                                                                                                                       'text: an array '
                                                                                                                                                                       'of lines for '
                                                                                                                                                                       'multi-line '
                                                                                                                                                                       '(never raw '
                                                                                                                                                                       'newlines in a '
                                                                                                                                                                       'string)',
                                                                                                                                                        'type': ['string', 'array'],
                                                                                                                                                        'items': {'type': 'string'}},
                                                                                                                                     'start_line': {   'description': 'Optional '
                                                                                                                                                                       '1-based '
                                                                                                                                                                       'start '
                                                                                                                                                                       'line '
                                                                                                                                                                       'bound',
                                                                                                                                                                       'type': 'integer'},
                                                                                                                                     'target': {   'description': 'Exact '
                                                                                                                                                                  'block: an array '
                                                                                                                                                                  'of lines for '
                                                                                                                                                                  'multi-line; omit '
                                                                                                                                                                  'it with '
                                                                                                                                                                  'start_line+end_line '
                                                                                                                                                                  'to replace '
                                                                                                                                                                  'those lines',
                                                                                                                                                   'type': ['string', 'array'],
                                                                                                                                                   'items': {'type': 'string'}}},
                                                                                                                   'required': ['replacement'],
                                                                                                                   'type': 'object'},
                                                                                                      'type': 'array'},
                                                                                         'overwrite': {   'description': 'Allow '
                                                                                                                         'overwriting '
                                                                                                                         'existing '
                                                                                                                         'file '
                                                                                                                         'with '
                                                                                                                         'create',
                                                                                                          'type': 'boolean'},
                                                                                         'path': {   'description': 'File '
                                                                                                                    'path '
                                                                                                                    '(relative '
                                                                                                                    'or '
                                                                                                                    'absolute)',
                                                                                                     'type': 'string'}},
                                                                       'required': ['path'],
                                                                       'type': 'object'},
                                                          'maxItems': 50,
                                                          'type': 'array'},
                                             'verify': {   'description': 'Command run after applying edits. '
                                                                          'Omitted = "auto": the project-declared '
                                                                          'test command (package.json scripts via '
                                                                          'its lockfile manager, tox/nox/poetry/uv, '
                                                                          'Makefile, composer, mvnw/gradlew, go, '
                                                                          'cargo, dotnet). true = "auto", false = '
                                                                          '"off". The run is bounded by '
                                                                          'TOKENSAFE_TOOL_TIMEOUT (default 30 s).',
                                                           'type': ['string', 'boolean']},
                                             'strict_verify': {   'description': 'Restore the edited files when verify '
                                                                                 'fails (default false: the edits stay '
                                                                                 'and the verdict is reported)',
                                                                  'type': 'boolean'},
                                             'verify_timeout_sec': {   'description': 'Verification timeout in seconds '
                                                                                      '(default min(120, '
                                                                                      'TOKENSAFE_TOOL_TIMEOUT-5); hard '
                                                                                      'cap 120)',
                                                                       'type': 'integer'}},
                           'examples': [
                               {'edits': [{'path': 'src/app.py', 'hunks': [{
                                   'target': ['def f():', '    return 1'],
                                   'replacement': ['def f():', '    return 2'],
                               }]}]},
                               {'edits': [{'path': 'src/app.py', 'hunks': [{
                                   'start_line': 10, 'end_line': 12,
                                   'replacement': ['new line 1', 'new line 2'],
                               }]}]},
                           ],
                           'required': ['edits'],
                           'type': 'object'},
        'name': 'apply_edits'},
 {'name': 'edit_file',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Single-file editor: the flat apply_edits form (path + hunks). Dense code as ONE '
                 'hunk per call; on a JSON parse failure retry a line range with no target.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'hunks': {'type': 'array', 'items': {'type': 'object'}},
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

# Compact MCP surface (default): 12 consolidated tools. Every one is re-sent in
# every request, so the surface is a per-call rent: ~6.0k tokens of schema for
# these 12, ~4.1k for the lean 6, against ~0.4k for a plain read/grep agent
# (measured 2026-12-11; `tokensafe eval` prints `schema_tokens` per arm).
# Every legacy tool name remains callable in _dispatch_tool_call for backward
# compatibility. Set TOKENSAFE_MCP_PROFILE=full to expose FULL_TOOLS in
# tools/list, or =lean for the six tools a code session uses:
# read / search / edit / map / oumv / footer.
# session_context is not optional: hiding it made lean users print
# "MCP not attached" even though the tool was callable by name.
_LEAN_TOOL_NAMES = frozenset({"smart_read_file", "scoped_search", "apply_edits", "repo_map", "oumv", "session_context"})


def _tool_profile() -> str:
    """`""` (default), `lean` or `full`. TOKENSAFE_TOOL_PROFILE is an alias."""
    return (
        os.environ.get("TOKENSAFE_MCP_PROFILE") or os.environ.get("TOKENSAFE_TOOL_PROFILE") or ""
    ).strip().lower()
# The same surface, slimmed: every enum kept, prose and unused optional
# parameters dropped (the runtime still accepts them). This schema is re-sent
# in every request of every session.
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
                                 'dep_mode': {'type': 'string', 'enum': ['signature', 'full']},
                                 'include_deps': {'type': 'boolean'},
                                 'force_full': {'type': 'boolean'},
                                 'if_modified_since': {'type': 'string',
                                                       'description': 'ISO timestamp, nanosecond mtime or version from a '
                                                                      'previous response; an unchanged file returns a one-line stub'},
                                 'diff_since': {'type': 'string',
                                                'description': 'ISO timestamp, ns mtime, or sha256 version from a '
                                                               'previous read; a changed file returns only the hunks'},
                                 'include_image': {'type': 'boolean',
                                                   'description': 'For image paths: attach a downscaled preview'},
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
                                 'pattern': {'type': 'string',
                                             'description': 'Alias for query (the handler accepts it)'},
                                 'file_path': {'type': 'string', 'description': 'Alias for path'},
                                 'regex': {'type': 'string',
                                           'description': "Alias for query; regex mode when mode/use_regex is omitted"},
                                 'mode': {'type': 'string',
                                          'enum': ['auto', 'text', 'regex', 'glob', 'fuzzy', 'git'],
                                          'description': 'auto|text|regex|glob|fuzzy|git'},
                                 'scope': {'type': 'string',
                                           'enum': ['code', 'config', 'all'],
                                           'description': 'Which files to search. A subdirectory goes in `path`; '
                                                          'a file extension or glob goes in `file_type`/`glob`.'},
                                 'file_type': {'type': 'string',
                                               'description': "Only files of this type: an extension ('py', 'rs') "
                                                              'or a language name (python, rust, typescript)'},
                                 'glob': {'type': 'string',
                                          'description': "Only files matching this glob ('*.tsx'): the open-ended "
                                                         'form of scope'},
                                 'path': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'root': {'type': 'string',
                                          'description': 'Workspace root for relative paths (default: session root)'},
                                 'max_results': {'type': 'integer', 'description': 'default 25'},
                                 'per_file': {'type': 'integer'},
                                 'include': {'type': 'string',
                                             'enum': ['skeleton'],
                                             'description': 'include="skeleton": append the skeleton of the top hit files, so a search plus a read fit in one call'},
                                 'skeleton_top': {'type': 'integer',
                                                  'minimum': 1,
                                                  'maximum': 5,
                                                  'description': 'How many hit files get a skeleton (default 3; only with include="skeleton")'},
                                 'queries': {'type': 'array',
                                             'maxItems': 20,
                                             'description': 'batch items: {pattern, type?, path?, glob?}',
                                             'items': {'type': 'object',
                                                       'properties': {
                                                           'pattern': {'type': 'string'},
                                                           'query': {'type': 'string'},
                                                           'type': {'type': 'string'},
                                                           'path': {'type': 'string'},
                                                           'glob': {'type': 'string'},
                                                           'file_type': {'type': 'string'},
                                                           'scope': {'type': 'string'},
                                                           'case_sensitive': {'type': 'boolean'},
                                                           'max_results': {'type': 'integer'},
                                                           'output_mode': {'type': 'string'}
                                                       }}}}}},
 {'name': 'apply_edits',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Edits source in place and returns the verify verdict in the same call. '
                 'Shape: edits=[{path, hunks:[{target, replacement}]}] or a {start_line, end_line, '
                 'replacement} block; send replacement as arrays of lines, never a string. '
                 'The hunk rules are on `hunks`.',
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
                                                                                                       'match_whitespace': {'type': 'boolean'}},
                                                                                        'required': ['replacement']}}},
                                                     }},
                                 'path': {'type': 'string',
                                          'description': 'Single-file shorthand: fills the path of every edit '
                                                         'that omits one'},
                                 'dry_run': {'type': 'boolean'},
                                 'best_effort': {'type': 'boolean'},
                                 'cwd': {'type': 'string',
                                         'description': 'Repo root for relative edit paths; absolute paths '
                                                        'inside a known root are rebased automatically'},
                                 'root': {'type': 'string', 'description': 'Alias of cwd'},
                                 'verify': {'type': ['string', 'boolean'],
                                            'description': "Command run after the edit. Omitted = 'auto' "
                                                           "(the project's declared test command; true is the "
                                                           "same). 'off'/false/none/skip disable it. A string "
                                                           "names an allowlisted command."},
                                 'strict_verify': {'type': 'boolean',
                                                   'description': 'Restore the edited files when verify '
                                                                  'fails (default false: the edits stay and the '
                                                                  'verdict is reported)'},
                                 'verify_timeout_sec': {'type': 'integer',
                                                        'description': 'Verification timeout in seconds '
                                                                       '(default min(120, '
                                                                       'TOKENSAFE_TOOL_TIMEOUT-5); hard cap '
                                                                       '120)'}},
                  'examples': [
                      {'edits': [{'path': 'src/app.py', 'hunks': [{
                          'target': ['def f():', '    return 1'],
                          'replacement': ['def f():', '    return 2'],
                      }]}]},
                      {'edits': [{'path': 'src/app.py', 'hunks': [{
                          'start_line': 10, 'end_line': 12,
                          'replacement': ['new line 1', 'new line 2'],
                      }]}]},
                  ],
                  'required': ['edits']}},
 {'name': 'edit_file',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Single-file editor: the flat apply_edits form (path + hunks). Send dense code '
                 '(quotes/tabs/backslashes) as ONE hunk per call; if the host reports "could not be '
                 'parsed as JSON", retry with start_line/end_line + replacement and no target. verify '
                 'defaults to the project test command.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'hunks': {'type': 'array', 'items': {'type': 'object'}},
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
  'description': "Context hygiene: 'budget' (score S-F), 'compact' (fold transcript), 'prune' (drop "
                 "superseded reads), 'mistakes', 'metrics', 'turn' (per-turn footer numbers), "
                 "'remember' (store a decision/note/preference), "
                 "'recall' (read project memory), 'forget' (remove one entry by id), "
                 "'recall_transcript' (BM25 search over prior session transcripts), "
                 "'ingress_show' (exact section of a staged long prompt), 'ingress_stats'.",
  'inputSchema': {'type': 'object',
                  'properties': {'action': {'type': 'string',
                                            'enum': ['budget', 'compact', 'prune', 'mistakes', 'metrics',
                                                     'turn', 'remember', 'recall', 'forget',
                                                     'recall_transcript', 'ingress_show', 'ingress_stats']},
                                 'model': {'type': 'string',
                                           'description': 'budget: model name, for its window size'},
                                 'transcript_path': {'type': 'string',
                                                     'description': ('budget/compact/prune: the host transcript file. '
                                                                     'Required by prune; a directory or a missing path '
                                                                     'is reported, and budget then falls back to an estimate')},
                                 'root': {'type': 'string',
                                          'description': "turn: workspace root for the footer (default: MCP "
                                                         "server root; pass it when the server cwd is another repo)"},
                                 'kind': {'type': 'string',
                                          'enum': ['decision', 'note', 'preference'],
                                          'description': 'remember: what kind of memory to store'},
                                 'text': {'type': 'string',
                                          'description': 'remember: the memory text (preferences as key=value)'},
                                 'files': {'type': 'array',
                                           'items': {'type': 'string'},
                                           'description': 'remember: files this decision touches'},
                                 'why': {'type': 'string',
                                          'description': 'remember: the reason behind a decision (what was rejected and why)'},
                                 'author': {'type': 'string',
                                            'enum': ['user', 'agent'],
                                            'description': 'remember: who stated it; user outranks agent in recall'},
                                 'id': {'type': 'string',
                                        'description': 'forget: entry id; recall_transcript: <session>:<index> drill-down'},
                                 'hash': {'type': 'string',
                                          'description': 'ingress_show: staged prompt handle (e.g. a1b2c3d4)'},
                                 'section': {'type': 'integer',
                                             'description': 'ingress_show: section index (omit for the index list)'},
                                 'max_tokens': {'type': 'integer',
                                                'description': 'ingress_show: section budget (default 1500, max 6000)'},
                                 'query': {'type': 'string',
                                           'description': 'recall: optional filter; recall_transcript: search terms'},
                                 'scope': {'type': 'string',
                                           'enum': ['this', 'project', 'all'],
                                           'description': 'recall_transcript: transcript scope (default project)'},
                                 'since': {'type': 'string',
                                           'description': 'recall_transcript: ISO lower bound'},
                                 'until': {'type': 'string',
                                           'description': 'recall_transcript: ISO upper bound'},
                                 'limit': {'type': 'integer'},
                                 'workspace_dir': {'type': 'string'}}}},
 {'name': 'oumv',
  'annotations': {'readOnlyHint': False},
  'description': "Model-aware runtime graph for the stacks listed in the OUMV brief (React/Vue/Solid/Angular, "
                 "Go Gin/Chi, FastAPI/Starlette/Flask/Django, Express/Fastify/Next.js, Elysia, ASP.NET Core, "
                 "Spring Boot, Laravel/Symfony). 'brief' and 'observe' answer structure without a first read; "
                 "'understand' answers an impact query (query='impact'); 'mutate' is an OCC edit "
                 "(expectedVersion=). Reads work offline through the static graph when the live runtime is "
                 "disconnected; writes need Solo+ (read-only on guest/free).",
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
                                               'description': 'observe/understand/mutate/verify/preview/build: '
                                                              'optional caller-chosen id sent to the runtime '
                                                              '(a uuid is generated otherwise; live results echo '
                                                              'it as requestId). cancel: the id to cancel; or '
                                                              "pass target='last' for the most recent in-flight "
                                                              'request'},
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
  'description': "Utilities. 'guard' checks a command against the protocol and destructive patterns; it is not a "
                 "sandbox and does not vet every credential or download. Others: 'review', 'web', 'compute', "
                 "'sanitize', 'diff', 'expand', 'deps', 'compress', 'dict', 'image', 'bundle-probe'.",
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
                                 'command': {'type': 'string',
                                             'description': 'sanitize/guard/compress: shell command or text'},
                                 'code': {'type': 'string',
                                          'description': 'compress: source or tool output'},
                                 'program': {'type': 'string',
                                             'description': ("compute: restricted Python source. INPUT = "
                                                             "{\"root\": abs, \"files\": [{\"path\", \"text\"}]}; "
                                                             "assign RESULT. Allowed imports: json, re, math, "
                                                             "statistics, collections, itertools, functools, "
                                                             "operator, string, datetime, decimal, fractions, "
                                                             "heapq, bisect, textwrap, unicodedata")},
                                 'paths': {'type': 'array',
                                           'items': {'type': 'string'},
                                           'description': ("compute: repo-relative globs/files (max 200); "
                                                           "their contents arrive in INPUT[\"files\"]")},
                                 'max_result_bytes': {'type': 'integer',
                                                      'description': 'compute: JSON result cap (default 64 KiB)'},
                                 'file_path': {'type': 'string',
                                               'description': 'image/dict/diff: target file'},
                                 'diff': {'type': 'string',
                                          'description': 'diff: raw patch text'},

                                 'package_name': {'type': 'string',
                                                  'description': 'deps: required; package to look up'},
                                 'lockfile_path': {'type': 'string',
                                                   'description': 'deps: explicit lockfile (default: from root)'},

                                 'url': {'type': 'string',
                                         'description': 'web: URL to fetch (or urls: list of URLs)'},
                                 'urls': {'type': 'array',
                                          'items': {'type': 'string'},
                                          'description': 'web: fetch several URLs in parallel (shared budget)'},
                                 'section': {'type': 'string',
                                             'description': 'web: section title (or index) to return in full'},
                                 'lines': {'type': 'string',
                                           'description': 'web: line range to read, e.g. "100-140"'},
                                 'query': {'type': 'string',
                                           'description': 'web: rank page sections against these terms (BM25)'},
                                 'hash': {'type': 'string',
                                          'description': 'expand: fold-marker handle'},

                                 'offset': {'type': 'integer',
                                            'minimum': 0,
                                            'description': 'expand: 0-based line offset for paging a large restore'},
                                 'limit': {'type': 'integer',
                                           'minimum': 1,
                                           'description': 'expand: max lines per page (omit: as many as fit one response)'},
                                 'image_path': {'type': 'string',
                                                'description': 'image: file to downscale'},
                                 'max_edge': {'type': 'integer',
                                              'description': 'image: max edge in px (1024)'},
                                 'prompt': {'type': 'string',
                                            'description': 'compress: request text'},

                                 'expect': {'type': 'array',
                                            'items': {'type': 'string'},
                                            'description': 'bundle-probe: strings that must be present'},
                                 'reject': {'type': 'array',
                                            'items': {'type': 'string'},
                                            'description': 'bundle-probe: strings that must be absent'},
                                 'chunks': {'type': 'array',
                                            'items': {'type': 'string'},
                                            'description': 'bundle-probe: explicit chunk URLs (default: auto-discover from the entry)'},
                                 'timeout_ms': {'type': 'integer',
                                                'description': 'bundle-probe/compute: total budget (default 6000/5000, max 15000)'}}}}]


def _tighten_apply_edits_schema() -> None:
    """Put the scoping rule where the model reads it on every request.

    The 2026-11-27 matrix left one outlier: the model dropped start_line/end_line,
    got -32011 target_not_unique, and paid a re-read before retrying. The runtime
    now answers with occurrence lines and suggested hunks, and the tool text says
    where the range comes from, so the retry is a one-parameter fix.
    """
    for tool in TOOLS:
        if tool.get("name") != "apply_edits":
            continue
        hunks = tool["inputSchema"]["properties"]["edits"]["items"]["properties"]["hunks"]
        hunks["description"] = (
            "Replacement hunks. Each item is an object with `replacement` and either "
            "`target` (exact text) or both `start_line`+`end_line` (replaces exactly those "
            "lines: the cheapest edit, no old text to emit); never place a bare "
            "`{end_line: N}` object in this array. Send `replacement` as an array of lines: "
            "the string form is deprecated and is rejected from 5.15. Copy start_line/end_line "
            "from the read slice header (`// --- Lx-Ly`): a target that occurs more than once "
            "is rejected with the occurrence lines and a scoped retry, and a ranged hunk is "
            "never ambiguous. A target that misses gets a diff and the exact lines to retry "
            "on. The tool auto-scopes when the last read window contains exactly one occurrence."
        )
        _density_rule = (
            " Dense code (quotes/tabs/backslashes): send ONE hunk per call. Prefer "
            "delete_range/move_range/rename_symbol for structural changes — they carry no "
            "source text. If the host reports 'could not be parsed as JSON', retry with "
            "start_line/end_line + replacement and no target."
        )
        if "Dense code" not in str(tool.get("description") or ""):
            tool["description"] = str(tool.get("description") or "") + _density_rule
        hunks["items"]["properties"]["target"]["description"] = (
            "Exact text to replace. Omit it and give both start_line and end_line to "
            "replace exactly those lines"
        )
        hunks["items"]["properties"]["start_line"]["description"] = (
            "1-based first line to search; take it from the slice header (// --- Lx-Ly)"
        )
        hunks["items"]["properties"]["end_line"]["description"] = (
            "1-based last line to search, or of the lines to replace when target is omitted"
        )
        hunks["items"]["properties"]["match_whitespace"]["description"] = (
            "Apply at the block equal to target modulo whitespace (blank lines, indentation, "
            "trailing space) instead of failing; only when exactly one block matches"
        )
        tool["inputSchema"]["properties"]["allow_unread_range"] = {
            "type": "boolean",
            "description": (
                "Target-less hunks only: allow replacing lines this session never "
                "received. The default refuses such a hunk with the exact coverage "
                "and a fix; set true only after force_full/expand recovered the text."
            ),
        }
        hunks["items"]["properties"]["allow_unread_range"] = {
            "type": "boolean",
            "description": (
                "Same as the top-level flag, for one hunk. The error text names the "
                "hunk that needs it."
            ),
        }
        hunks["items"]["properties"]["replacement_file"] = {
            "type": "string",
            "description": (
                "Path (absolute, or relative to cwd) to a UTF-8 file whose content is "
                "used as `replacement`. Use it for code with quotes and backslashes: "
                "the payload then carries no source text and cannot fail JSON parsing. "
                "Cap 256 KB; write the file with Write first."
            ),
        }


    for tool in FULL_TOOLS:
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
    for tool in TOOLS:
        if tool.get("name") != "run_helper":
            continue
        props = tool["inputSchema"]["properties"]
        props["root"] = {
            "type": "string",
            "description": "Project root for dict/deps/diff/compute when the server cwd is not the project",
        }
        props["cwd"] = {"type": "string", "description": "Alias of root"}


_tighten_run_helper_schema()


# Human labels for the tool picker. The MCP review criteria want a `title` on
# every tool, and a host shows it instead of the snake_case name.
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
# Tools that overwrite or delete what the user already has. The spec reads
# destructiveHint=false as "additive only", so a tool that rewrites lines or
# renames identifiers is destructive even though it keeps a backup.
_DESTRUCTIVE_TOOLS = frozenset({
    "apply_edits", "edit_file", "delete_range", "move_range", "rename_symbol",
})


def _label_and_annotate_tools() -> None:
    """Give every advertised tool a title and a spec-accurate destructiveHint.

    Idempotent: FULL_TOOLS also holds the legacy names, and the loop below appends
    TOOLS to it, so a tool can be visited twice.
    """
    for tool in list(TOOLS) + list(FULL_TOOLS):
        name = tool.get("name")
        title = _TOOL_TITLES.get(name)
        if not title:
            continue
        # Top-level `title` is the spec's field (annotations.title is deprecated
        # since 2025-06-18); a host renders it instead of the snake_case name.
        if "title" not in tool:
            tool["title"] = title
        annotations = tool.setdefault("annotations", {})
        if name in _DESTRUCTIVE_TOOLS:
            annotations["destructiveHint"] = True
        elif "destructiveHint" not in annotations:
            # Read-only tools are additive by definition; the rest write without
            # deleting, which is exactly what false means.
            annotations["destructiveHint"] = False


_label_and_annotate_tools()

# The full profile is the legacy-compatible surface, so it has to be a superset
# of the default one: a host that reconnects with TOKENSAFE_MCP_PROFILE=full
# would otherwise lose a consolidated tool and make the documented call fail
# (`unknown tool: session_context` once; `repo_map` and `run_helper` were
# missing from the list the same way until 5.14.1).
for _tool in TOOLS:
    if not any(existing.get("name") == _tool["name"] for existing in FULL_TOOLS):
        FULL_TOOLS.append(_tool)

def format_file_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.1f} MB"

def build_dir_tree(dir_path: str, max_depth: int = 2, max_entries: int = 80) -> str:
    """
    Builds a clean, compact markdown tree for dir_path.
    Ignores heavy folders (node_modules, dist, .git, etc.) and redacts sensitive files (.env*).
    """
    IGNORE_DIRS = {
        'node_modules', '.git', 'dist', 'build', '.next', 'coverage',
        '__pycache__', '.turbo', '.vite', '.output', 'data',
        '.venv', 'venv', '.cache', '.idea', '.vscode',
        'Library', 'Applications', 'Movies', 'Music', 'Pictures'
    }
    IGNORE_FILES = {
        '*.lock', '*.lockb', '*.map', '.DS_Store', 'Thumbs.db', 'package-lock.json',
        'pnpm-lock.yaml', 'yarn.lock', 'Cargo.lock', 'composer.lock'
    }
    SECRET_FILES = {
        '.env', '.env.local', '.env.production', '.env.staging', '.env.development'
    }

    if not os.path.exists(dir_path):
        return f"Error: Directory not found: {dir_path}"
    if not os.path.isdir(dir_path):
        return f"Error: Path is not a directory: {dir_path}"

    dirs_ignore_dots = {
        ".git", ".hg", ".svn", ".venv", ".cache", ".idea", ".vscode",
        ".next", ".turbo", ".pytest_cache", ".mypy_cache", ".DS_Store",
        ".system_generated", ".Trash",
    }
    safe_dot_prefixes = (".env.example", ".env.sample", ".env.template")

    base_name = os.path.basename(os.path.abspath(dir_path)) or dir_path
    lines = [f"📁 **{base_name}/** (max depth: {max_depth})"]
    entries_count = 0
    start_time = time.monotonic()
    visited_real_dirs = {os.path.realpath(dir_path)}

    def _traverse(curr_dir: str, prefix: str, current_depth: int):
        nonlocal entries_count
        if current_depth > max_depth or entries_count >= max_entries:
            return
        if time.monotonic() - start_time > 3.0:
            return

        try:
            items = sorted(os.listdir(curr_dir))
        except Exception as e:
            lines.append(f"{prefix}└── [Permission Denied: {e}]")
            return

        dirs = []
        files = []
        for it in items:
            full_p = os.path.join(curr_dir, it)
            if os.path.isdir(full_p):
                if it in IGNORE_DIRS or it in dirs_ignore_dots:
                    continue
                if it.startswith('.') and it not in (".github", ".gitlab", ".claude", ".gemini", ".agents", ".cursor", ".vscode-test"):
                    continue
                dirs.append(it)
            else:
                if it in SECRET_FILES or it.startswith(".env.") and not it.endswith((".example", ".sample", ".template")):
                    files.append(it)
                    continue
                if any(fnmatch.fnmatch(it, pat) for pat in IGNORE_FILES):
                    continue
                if it.startswith('.') and it not in ('.gitignore', '.gitattributes', '.dockerignore', '.editorconfig', '.npmrc', '.nvmrc', '.python-version', '.prettierrc', '.eslintrc', '.eslintrc.json', '.eslintrc.js') and not any(it.startswith(p) for p in safe_dot_prefixes):
                    continue
                files.append(it)

        all_items = [(d, True) for d in dirs] + [(f, False) for f in files]
        total_items = len(all_items)

        for i, (name, is_dir) in enumerate(all_items):
            if entries_count >= max_entries:
                lines.append(f"{prefix}└── ... ({total_items - i} more items omitted for token efficiency)")
                break

            is_last = (i == total_items - 1)
            pointer = "└── " if is_last else "├── "
            extension_prefix = "    " if is_last else "│   "
            item_path = os.path.join(curr_dir, name)

            if is_dir:
                entries_count += 1
                real_sub = os.path.realpath(item_path)
                if real_sub in visited_real_dirs:
                    lines.append(f"{prefix}{pointer}📁 {name}/ [symlink cycle]")
                    continue
                lines.append(f"{prefix}{pointer}📁 {name}/")
                visited_real_dirs.add(real_sub)
                _traverse(item_path, prefix + extension_prefix, current_depth + 1)
            else:
                if name in SECRET_FILES or (name.startswith(".env.") and not name.endswith((".example", ".sample", ".template"))):
                    lines.append(f"{prefix}{pointer}🔒 {name} [PROTECTED SECRET]")
                    entries_count += 1
                    continue
                try:
                    sz = os.path.getsize(item_path)
                    sz_str = format_file_size(sz)
                except Exception:
                    sz_str = ""
                entries_count += 1
                size_label = f" ({sz_str})" if sz_str else ""
                lines.append(f"{prefix}{pointer}{name}{size_label}")

    _traverse(dir_path, "", 1)
    lines.append("\n*Pruned noisy directories (node_modules, dist, .git) & lockfiles to conserve tokens.*")
    return "\n".join(lines)

_REPO_MARKER_NAMES = ("package.json", "pyproject.toml", "go.mod", "Cargo.toml", "pom.xml",
                      "build.gradle", "composer.json", "Gemfile", "mix.exs", "CMakeLists.txt")


def _multi_repo_children(path: str, limit: int = 40) -> List[str]:
    """Child directories that are repositories themselves, when `path` is not.

    `path` counts as a project when it carries a marker or a `.git` of its own;
    a folder of repositories carries neither and is reported instead of being
    crawled as one giant graph.
    """
    try:
        entries = sorted(os.listdir(path))
    except OSError:
        return []
    if any(name in entries for name in _REPO_MARKER_NAMES) or ".git" in entries:
        return []
    children: List[str] = []
    for name in entries:
        if name.startswith("."):
            continue
        child = os.path.join(path, name)
        if not os.path.isdir(child):
            continue
        try:
            child_entries = set(os.listdir(child))
        except OSError:
            continue
        if ".git" in child_entries or any(marker in child_entries for marker in _REPO_MARKER_NAMES):
            children.append(name)
            if len(children) >= limit:
                break
    return children


def _resolve_project_root(args: dict) -> Tuple[Optional[str], Optional[str]]:
    """
    Safely resolves the target project root without falling back to system root dirs or plugin dirs.
    """
    target = args.get("root") or args.get("project_path") or args.get("root_dir") or args.get("path") or args.get("directory")
    active_ws = _workspace_root()

    if target:
        if not os.path.isabs(target):
            if active_ws and os.path.isdir(os.path.join(active_ws, target)):
                target_abs = os.path.abspath(os.path.join(active_ws, target))
            else:
                resolved, _meta, _resolve_err = resolve_input_path(
                    target, base=active_ws, mode="read", must_exist=True
                )
                target_abs = resolved or os.path.abspath(target)
        else:
            target_abs = os.path.abspath(target)

        if os.path.isfile(target_abs):
            target_abs = os.path.dirname(target_abs)
        if is_plugin_or_system_dir(target_abs):
            return None, f"Error: Refusing to scan system root or plugin directory '{target}'. Please provide a specific project directory."
        if not os.path.isdir(target_abs):
            return None, f"Error: project_path not found or not a directory: '{target}'."
        repo_children = _multi_repo_children(target_abs)
        if repo_children:
            # A folder that only CONTAINS repositories has no graph of its own:
            # indexing it crawled nine repos at once and ran past the 30 s tool
            # timeout (2026-12-11 audit). Naming the children is one cheap
            # answer that points at the right call.
            return None, (
                f"Error: '{os.path.basename(target_abs)}' is a folder of {len(repo_children)} "
                f"repositories, not a project. Pass one of: "
                + ", ".join(repo_children[:8])
                + (" …" if len(repo_children) > 8 else "")
                + f". Example: project_path='{os.path.join(target_abs, repo_children[0])}'"
            )
        return target_abs, None

    # Check active workspace recorded by lifecycle hooks
    if active_ws and not is_plugin_or_system_dir(active_ws) and os.path.isdir(active_ws):
        return active_ws, None

    # Check environment variables
    for env_var in ("AGY_PROJECT_PATH", "WORKSPACE_FOLDER", "PROJECT_DIR"):
        candidate = os.environ.get(env_var)
        if candidate:
            cand_abs = os.path.abspath(candidate)
            if not is_plugin_or_system_dir(cand_abs) and os.path.isdir(cand_abs):
                return cand_abs, None

    # Check cwd (only if it is not inside an agent plugin or system root directory)
    cwd = safe_getcwd()
    if cwd:
        cwd_abs = os.path.abspath(cwd)
        if not is_plugin_or_system_dir(cwd_abs) and os.path.isdir(cwd_abs):
            return cwd_abs, None

    # Hint with active projects if found under ~/Documents/projects
    projects_dir = os.path.expanduser("~/Documents/projects")
    if os.path.isdir(projects_dir):
        try:
            subdirs = [d for d in os.listdir(projects_dir) if not d.startswith(".") and os.path.isdir(os.path.join(projects_dir, d))]
            if subdirs:
                examples = ", ".join([f"'{d}'" for d in subdirs[:4]])
                return None, f"Error: Please specify 'project_path' explicitly. Available projects in ~/Documents/projects: {examples}. Example: project_path='{os.path.join(projects_dir, subdirs[0])}'"
        except Exception:
            pass

    return None, "Error: Invalid or root project_path. Please specify an explicit 'project_path' pointing to your project directory (e.g. project_path='/path/to/project')."


def _shared_batch_root(paths: List[str], real_cwd: str) -> Optional[str]:
    """Narrowest project directory that contains every absolute sub-query path.

    Batch search is one root per call. When every explicit sub-query path lives
    outside the current root but inside one repo, that repo IS the root: rebasing
    there beats failing the call (agents batch a second checkout this way). Paths
    that share only a wide parent — the directory that also holds the current
    root, or two sibling repos — return None so the caller keeps the split rule.
    """
    try:
        shared = os.path.commonpath(paths)
    except ValueError:
        return None
    if os.path.isfile(shared):
        shared = os.path.dirname(shared)
    from tokensafe.win_paths import is_system_root

    if not shared or is_system_root(shared) or not os.path.isdir(shared):
        return None

    def _swallows_cwd(candidate: str) -> bool:
        try:
            return os.path.commonpath([real_cwd, candidate]) == candidate
        except ValueError:
            return False

    if _swallows_cwd(shared):
        return None
    # Prefer the enclosing project root, so a batch of sub-paths searches its
    # repo instead of just their common sub-directory.
    try:
        from tokensafe.graph_engine import GraphEngine
        shared = GraphEngine.find_project_root(shared)
    except Exception:
        pass
    if not os.path.isdir(shared) or _swallows_cwd(shared) or is_plugin_or_system_dir(shared):
        return None
    return shared


def _oumv_request_id(args: dict) -> Optional[str]:
    """Caller-supplied OUMV requestId (spec §2.1), or None to have one generated."""
    raw = args.get("requestId") if isinstance(args, dict) else None
    value = str(raw or "").strip()
    return value[:128] or None


def _oumv_workspace_arg(args: dict, allow_path: bool = False) -> Tuple[Optional[str], Optional[str]]:
    """Validated workspace root for an OUMV call; falls back to a per-server default.

    The MCP server inherits the host process cwd, so without this an explicit
    target repo was either dropped (unadvertised property) or ignored, and the
    answer described the bound workspace. A root that does not exist now fails
    closed instead of reporting another repo's stack. With no explicit root the
    default is the session scope or this server's own cwd — not the machine-wide
    marker another concurrent session may have just rewritten.
    """
    raw = str(args.get("workspace_dir") or "").strip()
    if not raw and allow_path:
        raw = str(args.get("path") or "").strip()
    if not raw:
        return _oumv_default_workspace(), None
    if os.path.isabs(raw):
        ws = os.path.abspath(raw)
    else:
        # A relative repo name resolves against this server's workspace or the
        # one registered root that contains it; ambiguity is an error, never a
        # silent pick between open folders.
        resolved, _meta, resolve_err = resolve_input_path(
            raw, base=_oumv_default_workspace(), mode="read", must_exist=True
        )
        if not resolved:
            return None, resolve_err
        ws = resolved
    if os.path.isfile(ws):
        ws = os.path.dirname(ws)
    if not os.path.isdir(ws):
        return None, f"workspace_dir not found or not a directory: '{raw}'"
    if is_plugin_or_system_dir(ws):
        return None, f"refusing to use system root or plugin dir as workspace: '{ws}'"
    return ws, None


MCP_TOOL_TIMEOUT = float(os.environ.get("TOKENSAFE_MCP_TIMEOUT", "8.0"))
# A cold AST crawl of a large monorepo takes ~15 s and is cached afterwards. Cutting
# it at the transport default failed the first repo_map/observe/read of every session
# (2026-11-28 paidz: repo_map, smart_read_file and oumv all died at 8 s while one
# crawl held the graph lock).
MCP_GRAPH_TIMEOUT = float(os.environ.get("TOKENSAFE_MCP_GRAPH_TIMEOUT", "30.0"))
_GRAPH_TOOLS = {
    "repo_map",
    "get_architecture_graph",
    "oumv",
    "smart_read_file",
    "smart_bundle",
    "slice_external_type",
}


def _input_error(
    tool_name: str,
    reason: str,
    *,
    fix: str,
    example: Optional[Dict[str, Any]] = None,
) -> dict:
    """Actionable error for caller-fixable bad arguments; never suggests abandoning the tool."""
    clean_reason = (reason or "invalid input").strip()
    clean_fix = (fix or "check the tool parameters and retry").strip()
    lines = [f"✖ {tool_name}: {clean_reason}", f"Fix: {clean_fix}"]
    if example is not None:
        lines.append(f"Retry with: {json.dumps(example, ensure_ascii=False)}")
    try:
        _get_safe_tracker().record_event(
            session_id=_mcp_session_id(),
            event_type="COMMAND_SHAPE",
            original_tokens=0,
            optimized_tokens=0,
            details={"tool": tool_name, "error_class": "invalid_input", "invalid_input": True},
        )
    except Exception:
        pass
    return {"isError": True, "content": [{"type": "text", "text": "\n".join(lines)}]}

def _apply_edit_miss_kind(error: str) -> str:
    """Class of one failed apply_edits hunk, for the meter."""
    if "whitespace_only" in error:
        return "whitespace_only"
    if "content_differs" in error:
        return "content_differs"
    if "occurs" in error or "places" in error:
        return "ambiguous"
    if "not found" in error:
        return "not_found"
    return "other"


def _dict_error(message: str) -> dict:
    """An error of run_helper(action='dict') that does not point at a raw read.

    `_fallback_error` advises "fall back to standard read_file"; for a string
    catalog that is the most expensive way to get a value, and the digest trap
    of the 2026-12-04 transcripts ended exactly there.
    """
    return {
        "isError": True,
        "content": [{"type": "text", "text": f"⚠️ TokenSafe run_helper(action='dict'): {message}"}],
    }


def _fallback_error(tool_name: str, reason: str, hint: str = "") -> dict:
    """Returns a non-blocking, actionable error telling the AI model to try another approach."""
    clean_reason = (reason or "unknown error").strip()
    tail = f" Hint: {hint.strip()}" if hint and hint.strip() else ""
    return {
        "isError": True,
        "content": [{
            "type": "text",
            "text": (
                f"⚠️ TokenSafe MCP tool '{tool_name}' could not complete ({clean_reason}). "
                "Try an alternative approach instead of repeating this exact call: "
                "narrow the target 'path'/'project_path' or 'depth', inspect a specific file with 'smart_read_file', "
                "or fall back to standard 'read_file' / bounded 'run_command'."
                + tail
            )
        }]
    }


class _NoOpTracker:
    """Fallback metrics tracker if SQLite DB is temporarily unavailable or locked."""
    db_path = ""
    def record_event(self, *args, **kwargs):
        return 0
    def get_summary(self, *args, **kwargs):
        return {}
    def get_last_event(self, *args, **kwargs):
        return None
    def get_monthly_saved_tokens(self, *args, **kwargs):
        return 0
    def get_oumv_adoption(self, *args, **kwargs):
        return {}


class _SafeTrackerProxy:
    """Wraps MetricsTracker so transient SQLite errors never interrupt MCP tool output."""
    def __init__(self, inner):
        self._inner = inner
        self.db_path = getattr(inner, "db_path", "")

    def record_event(self, *args, **kwargs):
        try:
            if not kwargs.get("conversation_id"):
                _conv = _HOST_CONVERSATION.get()[0]
                if _conv:
                    kwargs["conversation_id"] = _conv
        except Exception:
            pass
        try:
            return self._inner.record_event(*args, **kwargs)
        except Exception:
            return 0

    def get_monthly_saved_tokens(self, *args, **kwargs):
        try:
            return self._inner.get_monthly_saved_tokens(*args, **kwargs)
        except Exception:
            return 0

    def get_last_event(self, *args, **kwargs):
        try:
            return self._inner.get_last_event(*args, **kwargs)
        except Exception:
            return None

    def get_summary(self, *args, **kwargs):
        try:
            return self._inner.get_summary(*args, **kwargs)
        except Exception:
            return {}

    def get_recent_events(self, *args, **kwargs):
        try:
            return self._inner.get_recent_events(*args, **kwargs)
        except Exception:
            return []

    def get_oumv_adoption(self, *args, **kwargs):
        try:
            return self._inner.get_oumv_adoption(*args, **kwargs)
        except Exception:
            return {}

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _get_safe_tracker():
    try:
        return _SafeTrackerProxy(MetricsTracker())
    except Exception:
        return _NoOpTracker()


_SKELETON_KEY_VERSION = "v2"
_IMPORT_SCAN_RE = re.compile(
    r"(?m)^\s*(?:from\s+([A-Za-z_][\w\.]*)\s+import|import\s+([A-Za-z_][\w\.]*)"
    r"|import\s+[^;\n]*?from\s+[\'\"]([^\'\"]+)[\'\"]"
    r"|require\(\s*[\'\"]([^\'\"]+)[\'\"]\s*\))"
)


def _dependency_fingerprint(abs_path: str, repo_root: str) -> str:
    """Hash of the 1-hop imports that feed a skeleton.

    The cache key used to name only the file itself, so editing an imported
    module returned a skeleton built from the old dependency. Relative imports
    and top-level Python modules are resolved and hashed (bounded to 20).
    """
    try:
        with open(abs_path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(200_000)
    except OSError:
        return ""
    specifiers = set()
    for match in _IMPORT_SCAN_RE.finditer(text):
        for group in match.groups():
            if group:
                specifiers.add(group)
    parts = []
    base = os.path.dirname(abs_path)
    suffixes = ("", ".py", ".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.js")
    for spec in sorted(specifiers)[:20]:
        if spec.startswith("."):
            candidates = [os.path.normpath(os.path.join(base, spec))]
        else:
            rel = spec.replace(".", os.sep)
            candidates = [os.path.join(repo_root, rel)]
        resolved = ""
        for candidate in candidates:
            for suffix in suffixes:
                probe = candidate + suffix
                if os.path.isfile(probe):
                    resolved = probe
                    break
            if resolved:
                break
        if resolved:
            try:
                parts.append(
                    f"{os.path.basename(resolved)}:{AgentFirewall._file_content_hash(resolved)[:8]}"
                )
            except Exception:
                continue
    if not parts:
        return ""
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:8]


def _team_cache_key(path: str, symbol: str, dep_mode: str = "signature") -> str:
    """Builds a portable, content-hash-validated key shared across machines."""
    abs_path = os.path.abspath(path)
    repo_root = GraphEngine.find_project_root(abs_path)
    try:
        rel_path = os.path.relpath(abs_path, repo_root).replace("\\", "/")
    except ValueError:
        rel_path = os.path.basename(abs_path)
    content_hash = AgentFirewall._file_content_hash(abs_path)[:16]
    deps = _dependency_fingerprint(abs_path, repo_root)
    return f"{rel_path}::{symbol or ''}::{dep_mode}::{_SKELETON_KEY_VERSION}:{content_hash}:{deps}"


def _team_skeleton_lookup(path: str, symbol: str, dep_mode: str = "signature") -> Optional[str]:
    """Team cache pre-warm lookup: returns a teammate's cached skeleton or None.

    Never blocks the caller for more than ~450ms: the HTTP timeout matches
    the thread join so discarded timeouts don't inflate cloud hit_count.
    Non-team installs skip the network entirely."""
    try:
        if dep_mode != "signature":
            return None
        is_team, lic_key = TeamCache._is_team_tier()
        if not is_team:
            return None
        # §6 heuristic: for a small file the local skeleton is cheaper than an L3
        # round trip, so the network is only consulted for non-trivial sources.
        try:
            floor = int(os.environ.get("TOKENSAFE_L3_MIN_SKELETON_BYTES", "8192"))
            if os.path.getsize(path) < floor:
                return None
        except (OSError, ValueError):
            pass
        cache_key = _team_cache_key(path, symbol, dep_mode=dep_mode)
        box: dict = {}

        def _fetch():
            try:
                box["value"] = TeamCache.get("SKELETON", cache_key, timeout=0.45, lic_key=lic_key)
            except Exception:
                pass

        t = threading.Thread(target=_fetch, daemon=True)
        t.start()
        t.join(0.45)
        value = box.get("value")
        if not value:
            return None
        # Fail closed: legacy entries may carry a target body (or 1-hop bodies).
        # Re-skeletonize every hit so only declarations ever reach the caller.
        try:
            ext = os.path.splitext(path)[1]
            return Skeletonizer.skeletonize_code(value, ext, keep_symbols=None, collapse_imports=True) or None
        except Exception:
            return None
    except Exception:
        return None


def _team_skeleton_prewarm(
    path: str,
    symbol: str,
    skeleton_text: str,
    tokens_saved: int,
    dep_mode: str = "signature",
):
    """Publishes a freshly built skeleton to the team cache (async, team tier only).

    Teammate B's later smart_read_file on the same symbol hits the cache instead
    of re-reading and re-skeletonizing the file. Only a signature-only rendering
    is ever published: a target body or a 1-hop dependency body in L3 would move
    source code across machines (audit P0-4).
    """
    if dep_mode != "signature":
        return
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as _sf:
            raw_code = _sf.read()
        ext = os.path.splitext(path)[1]
        signature_only = Skeletonizer.skeletonize_code(
            raw_code, ext, keep_symbols=None, collapse_imports=True
        )
        if not signature_only:
            return
        cache_key = _team_cache_key(path, symbol, dep_mode=dep_mode)
        TeamCache.put("SKELETON", cache_key, signature_only, tokens_saved=tokens_saved)
    except Exception:
        pass


def _safe_int(value, default: int, lo: Optional[int] = None, hi: Optional[int] = None) -> int:
    if value is None or isinstance(value, bool):
        n = default
    else:
        try:
            n = int(value)
        except (TypeError, ValueError):
            n = default
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n



# Line windows this session actually delivered per file. A batch hunk with no
# start_line/end_line can be scoped to one of them when a target repeats: the
# agent just read those lines, so an occurrence outside them is not the one it
# means. Only a window containing exactly one occurrence qualifies — the tool
# never chooses between two candidates.
_LAST_READ_WINDOWS: Dict[str, List[Tuple[int, int]]] = {}
_LAST_READ_WINDOWS_LOCK = threading.Lock()
_MAX_READ_WINDOWS = 8
_IMAGE_DELIVERED: Dict[Tuple[str, str], int] = OrderedDict()
_MAX_IMAGE_DELIVERED = 200
# The file's lines when its windows were recorded: windows are always line
# numbers in THIS snapshot. Once the file changes (apply_edits, the agent's own
# Edit tool, a formatter), the windows are carried to the new line numbers by a
# line diff, so a window read at 100-140 follows its text after 30 lines are
# inserted above it instead of pointing at whatever now sits at 100-140.
_READ_SNAPSHOTS: Dict[str, Tuple[Tuple[int, int], List[str]]] = {}
_MAX_READ_SNAPSHOTS = 64


def _file_signature(path: str) -> Optional[Tuple[int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _remap_windows(windows: List[Tuple[int, int]], old: List[str], new: List[str]) -> List[Tuple[int, int]]:
    """Carries 1-based line windows from `old` to `new` lines.

    Unchanged lines move with their text; a boundary on a replaced line snaps to
    the edge of the replacement; a window whose every line was deleted is dropped.
    """
    if old == new:
        return list(windows)
    import difflib
    opcodes = difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()

    def _map(line: int, is_start: bool) -> int:
        idx = line - 1
        for tag, i1, i2, j1, j2 in opcodes:
            if i1 <= idx < i2:
                if tag == "equal":
                    return j1 + (idx - i1) + 1
                return j1 + 1 if is_start else j2
        # Past the end of the old file: clamp to the new end.
        return len(new) if not is_start else len(new) + 1

    out: List[Tuple[int, int]] = []
    for start, end in windows:
        end = min(end, len(old))
        if start > end:
            continue
        new_start, new_end = _map(start, True), _map(end, False)
        if new_start <= new_end and (new_start, new_end) not in out:
            out.append((new_start, new_end))
    return out


def _sync_read_windows(key: str, lines: Optional[List[str]] = None) -> List[Tuple[int, int]]:
    """Returns `key`'s windows expressed in the file's current lines.

    Caller holds _LAST_READ_WINDOWS_LOCK. `lines` may pass the current content
    when the caller already read it; otherwise the file is read only when its
    signature differs from the snapshot's.
    """
    windows = _LAST_READ_WINDOWS.get(key) or []
    snap = _READ_SNAPSHOTS.get(key)
    signature = _file_signature(key)
    if lines is None:
        if snap is not None and signature is not None and snap[0] == signature:
            return list(windows)
        try:
            with open(key, "r", encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        except OSError:
            return list(windows)
    if snap is not None and windows and snap[1] != lines:
        windows = _remap_windows(windows, snap[1], lines)
        _LAST_READ_WINDOWS[key] = windows
    _READ_SNAPSHOTS.pop(key, None)
    _READ_SNAPSHOTS[key] = (signature or (0, 0), lines)
    while len(_READ_SNAPSHOTS) > _MAX_READ_SNAPSHOTS:
        stale = next(iter(_READ_SNAPSHOTS))
        _READ_SNAPSHOTS.pop(stale, None)
        _LAST_READ_WINDOWS.pop(stale, None)
    return list(windows)


def _remember_symbol_window(path: str, symbol: str) -> None:
    """Record the declaration a symbol read delivered, as a line window.

    A symbol read is a read: without this, `apply_edits` on those lines reports
    "0 of N delivered this session" and a structural tool bypasses the guard
    for a body the caller never saw.
    """
    if not path or not symbol:
        return
    try:
        graph, rel_path = _graph_for_read(path)
        target = _symbol_declaration(graph, rel_path, symbol)
        if target is None:
            return
        _remember_read_window(path, int(target.line_start), int(target.line_end))
    except Exception:
        pass


def _remember_read_window(path: str, start: Any, end: Any) -> None:
    try:
        first, last = int(start), int(end)
    except (TypeError, ValueError):
        return
    if not path or first < 1 or last < first:
        return
    try:
        key = os.path.realpath(path)
    except OSError:
        key = os.path.abspath(path)
    with _LAST_READ_WINDOWS_LOCK:
        # Bring older windows up to the current file first, so every stored
        # window shares one coordinate system (the snapshot taken here).
        _sync_read_windows(key)
        windows = _LAST_READ_WINDOWS.setdefault(key, [])
        entry = (first, last)
        if entry in windows:
            windows.remove(entry)
        windows.append(entry)
        del windows[:-_MAX_READ_WINDOWS]


def _remember_rendered_windows(path: str, text: str) -> None:
    """Records every `// --- Lx-Ly` slice header in a rendered read (symbol hits,
    cross-file inlines). The header names the file when it is not the one read."""
    for match in re.finditer(r"// --- L(\d+)-L(\d+)(?: \(([^,()]+),)?", text or ""):
        target = os.path.join(os.path.dirname(path), match.group(3)) if match.group(3) else path
        _remember_read_window(target, match.group(1), match.group(2))


def _invalidate_read_windows(path: str, ranges: List[Tuple[int, int]]) -> None:
    """Drops remembered windows that intersect an edit's new line ranges.

    Called after apply_edits so a later read cannot answer "already delivered"
    for lines the model has never seen in their current form.
    """
    if not ranges:
        return
    try:
        key = os.path.realpath(path)
    except OSError:
        key = os.path.abspath(path)
    with _LAST_READ_WINDOWS_LOCK:
        windows = _LAST_READ_WINDOWS.get(key) or []
        kept = [
            w for w in windows
            if not any(not (w[1] < r[0] or w[0] > r[1]) for r in ranges)
        ]
        if kept:
            _LAST_READ_WINDOWS[key] = kept
        else:
            _LAST_READ_WINDOWS.pop(key, None)


def _slice_coverage(path: str, start: Any, end: Any) -> Tuple[List[Tuple[int, int]], int]:
    """Merged already-delivered ranges intersecting [start, end], and the size."""
    try:
        first, last = int(start), int(end)
    except (TypeError, ValueError):
        return [], 0
    if first < 1 or last < first:
        return [], 0
    try:
        key = os.path.realpath(path)
    except OSError:
        key = os.path.abspath(path)
    with _LAST_READ_WINDOWS_LOCK:
        snap = _READ_SNAPSHOTS.get(key)
        signature = _file_signature(key)
        changed = bool(snap is not None and signature is not None and snap[0] != signature)
        windows = _sync_read_windows(key)
    if changed:
        # The bytes moved after these windows were delivered (apply_edits,
        # a formatter, an external writer). The agent's copy is stale: never
        # answer "already delivered" for a file whose content changed.
        return [], last - first + 1
    covered: List[Tuple[int, int]] = []
    for window_start, window_end in windows:
        lo, hi = max(first, window_start), min(last, window_end)
        if lo <= hi:
            covered.append((lo, hi))
    covered.sort()
    merged: List[Tuple[int, int]] = []
    for lo, hi in covered:
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged, last - first + 1


def _slice_dedup_response(path: str, start: Any, end: Any) -> Optional[str]:
    """A pointer (or just the uncovered remainder) for an overlapping slice.

    An agent can read one 1,700-line file as 17 overlapping windows; each one
    looks like new work. Above 80% coverage the response names the delivered
    ranges and returns only the gaps; an exact duplicate is a pure pointer.
    `force_full=true` bypasses this, so recovering from compaction stays possible.
    """
    covered, requested = _slice_coverage(path, start, end)
    if not covered or not requested:
        return None
    covered_lines = sum(hi - lo + 1 for lo, hi in covered)
    if covered_lines < requested * 0.8:
        return None
    name = os.path.basename(path)
    ranges = ", ".join(f"{lo}-{hi}" for lo, hi in covered)
    first, last = int(start), int(end)
    if covered_lines >= requested:
        return (
            f"// [TokenSafe: lines {ranges} of {name} were already delivered this "
            f"session — reuse the earlier slice; pass force_full=true to read them again.]"
        )
    gaps: List[Tuple[int, int]] = []
    cursor = first
    for lo, hi in covered:
        if cursor < lo:
            gaps.append((cursor, lo - 1))
        cursor = max(cursor, hi + 1)
    if cursor <= last:
        gaps.append((cursor, last))
    parts = [
        f"// [TokenSafe: lines {ranges} of {name} already delivered; returning only the uncovered lines]"
    ]
    for lo, hi in gaps:
        chunk, err = _read_line_slice(path, lo, hi)
        if err:
            return None
        # The gap was just delivered; record it so a later overlapping read
        # does not re-deliver it (the old 80% branch returned the gap without
        # remembering it and undercounted coverage).
        _remember_read_window(path, lo, hi)
        parts.append(f"// --- L{lo}-L{hi}\n{(chunk or '').rstrip()}")
    return "\n".join(parts)


def _autoscope_edits(edits: Any, cwd: str) -> Tuple[Any, List[str]]:
    """Scopes unambiguous hunks to the window the agent last read.

    Returns (edits, notes). A hunk is touched only when it has no range, its
    target repeats in the file, and exactly one remembered window contains it.
    """
    if not isinstance(edits, list):
        return edits, []
    notes: List[str] = []
    out: List[Any] = []
    for edit in edits:
        if not isinstance(edit, dict) or not isinstance(edit.get("hunks"), list) or not edit.get("path"):
            out.append(edit)
            continue
        rel = str(edit.get("path"))
        abs_path = rel if os.path.isabs(rel) else os.path.join(cwd, rel)
        key = os.path.realpath(abs_path)
        with _LAST_READ_WINDOWS_LOCK:
            has_windows = bool(_LAST_READ_WINDOWS.get(key))
        if not has_windows:
            out.append(edit)
            continue
        try:
            with open(abs_path, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError:
            out.append(edit)
            continue
        lines = content.splitlines()
        # Windows were recorded against the file as it was read; if it changed
        # since (an earlier apply_edits inserted lines above them), move them
        # with their text before scoping, or a hunk lands on another occurrence.
        with _LAST_READ_WINDOWS_LOCK:
            windows = _sync_read_windows(key, lines)
        if not windows:
            out.append(edit)
            continue
        new_hunks: List[Any] = []
        changed = False
        for hunk in edit["hunks"]:
            if not isinstance(hunk, dict) or not isinstance(hunk.get("target"), str) or not hunk["target"]:
                new_hunks.append(hunk)
                continue
            if hunk.get("start_line") is not None or hunk.get("end_line") is not None:
                new_hunks.append(hunk)
                continue
            target = hunk["target"]
            if content.count(target) <= 1:
                new_hunks.append(hunk)
                continue
            candidates = []
            for start, end in windows:
                if start > len(lines):
                    continue
                window_text = "\n".join(lines[start - 1:min(end, len(lines))])
                if window_text.count(target) == 1:
                    candidates.append((start, min(end, len(lines))))
            if len(candidates) == 1:
                scoped = dict(hunk)
                scoped["start_line"], scoped["end_line"] = candidates[0]
                new_hunks.append(scoped)
                changed = True
                notes.append(
                    f"`{rel}`: hunk auto-scoped to lines {candidates[0][0]}-{candidates[0][1]} "
                    "(the target repeats; it occurs once in the window last read)"
                )
            else:
                new_hunks.append(hunk)
        if changed:
            clone = dict(edit)
            clone["hunks"] = new_hunks
            out.append(clone)
        else:
            out.append(edit)
    return out, notes


def _read_line_slice(path: str, start_line: Optional[int], end_line: Optional[int]) -> Tuple[Optional[str], Optional[str]]:
    """Reads 1-based [start_line..end_line] using bounded iteration. Returns (content, err_msg)."""
    if start_line is not None and start_line < 1:
        start_line = 1
    if end_line is not None and end_line < 1:
        return None, "end_line must be >= 1"
    if start_line is not None and end_line is not None and start_line > end_line:
        return None, f"start_line ({start_line}) cannot be greater than end_line ({end_line})"

    s = 1 if start_line is None else start_line
    selected: List[str] = []
    total_seen = 0
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for idx, line in enumerate(f, 1):
            total_seen = idx
            if idx < s:
                continue
            if end_line is not None and idx > end_line:
                break
            selected.append(line)
    if s > total_seen and total_seen > 0:
        return None, f"start_line {s} is beyond end of file ({total_seen} lines)"
    return "".join(selected), None


_SYMBOL_MISS_MAX_LINES = 200
_SYMBOL_MISS_HIT_CAP = 8
_SYMBOL_MISS_FULL_DECL_LINES = 60   # a declaration up to this size is shown whole
_SYMBOL_MISS_WINDOW_PAD = 8         # otherwise: ±lines around each hit
_SYMBOL_MISS_WINDOW_HITS = 3


def _symbol_scope(graph: Any, rel_path: str, symbol: str, code: str) -> Dict[str, Any]:
    """Resolve what `symbol` means for *this* file before any skeleton is built.

    A `symbol` is not always a declaration in the file the caller pointed at: it may
    be a method of a type that lives elsewhere, or plain text inside an anonymous
    closure (Go `r.POST("/x", func(c *gin.Context) { ... })`, Express handlers,
    decorators). Skeletonizing then folds away everything while the header still
    claims "Full body" — the caller pays for the call, gets nothing actionable and
    re-reads the whole file, which is strictly worse than not calling at all.

    Returns {status, decls, hit_lines, enclosing, elsewhere}:
      declared   — a declaration by that name lives here (the skeleton keeps its body)
      body_here  — no declaration here, but the text occurs inside one (closure case)
      absent     — the text does not occur here at all
    """
    decls: List[Tuple[str, int, int]] = []          # every declaration in this file
    matched_here = False
    elsewhere: Optional[Tuple[str, int, int, str]] = None
    # The graph keys methods as `path::Class::method` while callers write
    # `Class.method`; comparing the raw halves made every method read fall
    # through to the text probe, which answered with the body of whichever
    # function merely mentioned the name. Normalise both sides once.
    wanted = _symbol_norm(symbol)
    bare = wanted.rsplit(".", 1)[-1]
    for key, sym in getattr(graph, "symbols", {}).items():
        qualified = _symbol_norm(key.split("::", 1)[-1])
        matches = (sym.name == bare or qualified == wanted
                   or qualified.endswith("." + bare))
        if sym.file_path == rel_path:
            decls.append((qualified or sym.name, sym.line_start, sym.line_end))
            matched_here = matched_here or matches
        elif matches and elsewhere is None:
            elsewhere = (sym.file_path, sym.line_start, sym.line_end, sym.name)

    decls.sort(key=lambda d: d[1])
    plan: Dict[str, Any] = {
        "status": "absent",
        "decls": decls,
        "hit_lines": [],
        "enclosing": None,
        "elsewhere": elsewhere,
    }
    if matched_here:
        plan["status"] = "declared"
        return plan

    try:
        pattern = re.compile(rf"\b{re.escape(symbol)}\b")
    except re.error:
        return plan
    # A caller's "symbol" is often a compound target rather than an identifier:
    # "POST /api/products", "GET /orders/{id}", "@app.route('/x')". Probe the
    # whole string first, then narrower predicates (all tokens on one line, the
    # path token, then identifiers) so an endpoint target anchors on the exact
    # route registration instead of on every line containing the HTTP verb.
    parts = [p for p in re.split(r"[\s\"'`(),;]+", symbol) if p]
    verbs = [p for p in parts if p.upper() in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")]
    paths = [p for p in parts if p.startswith("/")]
    bare_names = [p for p in parts if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{2,}", p)]
    # dotted targets ("Type.Method") resolve to the member first, the type second
    member_names = [seg for p in parts for seg in reversed(p.split(".")) if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{2,}", seg)]
    name_parts = member_names + bare_names

    def _is_identifier(value: str) -> bool:
        return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value))

    def _word(value: str) -> Any:
        return lambda line, q=value: re.search(rf"\b{re.escape(q)}\b", line) is not None

    predicates: List[Tuple[str, Any]] = []
    if _is_identifier(symbol):
        predicates.append((symbol, _word(symbol)))
    else:
        predicates.append((symbol, lambda line, q=symbol: q in line))
    if paths and verbs:
        predicates.append((
            f"{verbs[0]} \"{paths[0]}\"",
            lambda line, v=verbs[0], q=paths[0]: v in line and f'"{q}"' in line,
        ))
    for p in paths:
        predicates.append((f'"{p}"', lambda line, q=p: f'"{q}"' in line))
    if len(parts) > 1:
        predicates.append((" ".join(parts), lambda line, ps=parts: all(p in line for p in ps)))
    for p in paths:
        predicates.append((p, lambda line, q=p: q in line))
    for p in dict.fromkeys(name_parts):
        predicates.append((p, _word(p)))

    matched_probe = None
    for label, predicate in predicates:
        hits = []
        for idx, line in enumerate(code.splitlines(), 1):
            if predicate(line):
                hits.append(idx)
                if len(hits) >= _SYMBOL_MISS_HIT_CAP:
                    break
        if hits:
            plan["hit_lines"] = hits
            matched_probe = label
            break
    plan["probe"] = matched_probe
    if not plan["hit_lines"]:
        return plan

    first = plan["hit_lines"][0]
    best: Optional[Tuple[str, int, int]] = None
    for name, start, end in decls:  # innermost declaration wins
        if start <= first <= end and (best is None or (end - start) < (best[2] - best[1])):
            best = (name, start, end)
    plan["enclosing"] = best
    plan["status"] = "body_here"
    return plan


def _cross_file_declaration(plan: Dict[str, Any], from_path: str) -> Tuple[str, str]:
    """(header, body) for the one declaration that lives in another file.

    A miss used to end with "call smart_read_file(path=..., symbol=...)" — which
    the measured runs did, or worse, replaced with a raw read of the whole file.
    When the declaration is small the answer fits in this response, so the
    follow-up call disappears.
    """
    elsewhere = plan.get("elsewhere")
    if not elsewhere:
        return "", ""
    rel, start, end, name = elsewhere
    if end < start or (end - start + 1) > _SYMBOL_MISS_FULL_DECL_LINES:
        return "", ""
    try:
        root = GraphEngine.find_project_root(from_path)
        full = os.path.join(root, rel)
        if os.path.getsize(full) > 2_000_000:
            return "", ""
        with open(full, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except (OSError, ValueError):
        return "", ""
    if start > len(lines):
        return "", ""
    version = route_index.file_version(full)
    header = f"// --- L{start}-L{end} ({rel}, {name}, ver={version})"
    return header, "\n".join(lines[start - 1:end])


def _render_symbol_scope_miss(plan: Dict[str, Any], path: str, symbol: str, code: str) -> str:
    """Honest, actionable replacement for a skeleton that folded the requested symbol away."""
    base = os.path.basename(path)
    hits = ", ".join(f"L{n}" for n in plan["hit_lines"]) or "none"
    probe = plan.get("probe")
    probe_note = f" (matched '{probe}')" if probe and probe != symbol else ""
    elsewhere = plan["elsewhere"]
    decl_header, decl_body = _cross_file_declaration(plan, path)
    pointer = ""
    if elsewhere and not decl_body:
        r, es, ee, _n = elsewhere
        pointer = (
            f"\n// ['{symbol}' is declared in {r} L{es}-L{ee} — call smart_read_file(path=\"{r}\", symbol=\"{symbol}\")"
            f" if you need that declaration instead]"
        )
    tail = f"\n{decl_header}\n{decl_body}" if decl_body else ""

    if plan["status"] == "absent":
        decl_txt = ", ".join(f"{n} L{s}-L{e}" for n, s, e in plan["decls"][:12]) or "none indexed"
        head = f"// [TS: '{symbol}' does not occur in {base}"
        if decl_body:
            head += f"; declared in {elsewhere[0]} L{elsewhere[1]}-L{elsewhere[2]}, shown below]"
        else:
            head += f". Declarations here: {decl_txt}]"
        return f"{head}{pointer}{tail}"

    lines = code.splitlines()
    enclosing = plan["enclosing"]
    windows: List[Tuple[int, int]] = []

    if enclosing and (enclosing[2] - enclosing[1] + 1) <= _SYMBOL_MISS_FULL_DECL_LINES:
        name, start, end = enclosing
        windows = [(start, end)]
        head = (
            f"// [TS: '{symbol}' at {base} {hits}{probe_note} inside {name} L{start}-L{end}"
            f" — full declaration below]"
        )
    else:
        pad = _SYMBOL_MISS_WINDOW_PAD
        for hit in plan["hit_lines"][:_SYMBOL_MISS_WINDOW_HITS]:
            windows.append((max(1, hit - pad), min(len(lines), hit + pad)))
        windows.sort()
        merged: List[Tuple[int, int]] = []
        for s, e in windows:
            if merged and s <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        windows = merged
        where = f"inside {enclosing[0]} L{enclosing[1]}-L{enclosing[2]}" if enclosing else "outside any declaration"
        head = (
            f"// [TS: '{symbol}' is not a declaration in {base}; hits {hits}{probe_note} {where}"
            f" — ±{pad} lines per hit]"
        )

    if not windows:
        return f"{head}{pointer}{tail}"

    budget = _SYMBOL_MISS_MAX_LINES
    chunks: List[str] = []
    for i, (s, e) in enumerate(windows):
        if budget <= 0:
            chunks.append(f"// [... {len(windows) - i} more window(s) suppressed; request start_line/end_line]")
            break
        e = min(e, s + budget - 1)
        budget -= (e - s + 1)
        # Always print the range: it is the `start_line`/`end_line` the caller needs
        # when the snippet they edit occurs more than once in the file.
        chunks.append(f"// --- L{s}-L{e}")
        chunks.append("\n".join(lines[s - 1:e]))
        if e < windows[i][1]:
            chunks.append("// [window truncated]")

    return f"{head}{pointer}\n" + "\n".join(chunks) + tail


def _resolve_dep_mode(args: dict) -> Tuple[bool, str]:
    raw_inc = args.get("include_deps")
    inc_deps = True if raw_inc is None else bool(raw_inc)
    if not inc_deps:
        return False, "none"
    raw_mode = str(args.get("dep_mode") or "").strip().lower()
    if raw_mode in ("signature", "full"):
        return True, raw_mode
    return True, "signature"


def _graph_for_read(path: str) -> Tuple[Any, str]:
    """Graph used by a read: the project graph only when it is already warm.

    A cold crawl of a vendor/monorepo root can exceed the host's tool deadline,
    while a symbol read only needs the target file's declarations. A warm graph
    keeps cross-file dependency signatures; a cold one gets a one-file graph
    (one parse, no directory walk).
    """
    abs_path = os.path.abspath(path)
    try:
        root = GraphEngine.find_project_root(abs_path)
        if GraphEngine.is_warm(root):
            return GraphEngine.for_file(path)
        # A small project (fixture repo, script dir) is cheap to crawl and keeps
        # cross-file symbols; a vendor/monorepo root is not.
        if GraphEngine._crawl_is_bounded(root, max_files=200, max_sec=0.25):
            return GraphEngine.for_file(path)
    except Exception:
        pass
    return GraphEngine.for_file_local(abs_path), os.path.basename(abs_path)


def _endpoint_symbol_index(graph: Any) -> Dict[str, List[Tuple[str, str, int, int]]]:
    """name -> [(file, qualified, start, end)] for resolving named route handlers."""
    index: Dict[str, List[Tuple[str, str, int, int]]] = {}
    for key, sym in getattr(graph, "symbols", {}).items():
        qualified = key.split("::", 1)[-1]
        index.setdefault(sym.name, []).append(
            (sym.file_path, qualified, sym.line_start, sym.line_end)
        )
    return index


def _endpoint_callee_line(
    names: List[str], hit: Any, index: Dict[str, List[Tuple[str, str, int, int]]], limit: int = 2
) -> str:
    """`name -> path Ls-Le` for the handler's cross-file callees, capped.

    This is the second half of the one-call promise: the route call says where
    the work continues, so the follow-up read is a direct path+symbol hit
    instead of another search. Callees in the handler's own top-level directory
    come first — a framework helper three trees away is not where the fix lives.
    """
    top = lambda file: file.split("/", 1)[0].lower()
    ranked: List[Tuple[int, str]] = []
    for name in names:
        entries = index.get(name) or []
        if len(entries) != 1:
            continue
        file, _qualified, start, end = entries[0]
        if file == hit.file:
            continue
        ranked.append((0 if top(file) == top(hit.file) else 1, f"{name} → {file} L{start}-L{end}"))
    ranked.sort()
    return "; ".join(entry for _rank, entry in ranked[:limit])


def _render_endpoint_slice(
    endpoint: Any,
    prefer_path: str,
    tracker: Any,
    max_lines: int = 160,
    fallback_on_miss: bool = False,
) -> Optional[str]:
    """Route → handler body in one response: path, line range, whole-file version."""
    verb, route = endpoint
    root = _workspace_root() or safe_getcwd()
    if not root:
        return None
    root = os.path.abspath(root)
    if prefer_path:
        # The caller named the file: its own project root is the honest scan root,
        # even when the MCP workspace points somewhere else.
        try:
            root = GraphEngine.find_project_root(prefer_path)
        except Exception:
            pass
    graph = None
    files: Optional[List[str]] = None
    try:
        graph = GraphEngine.get_instance(root)
        files = list(graph.file_stats.keys())
        # Routes are already extracted into the graph; use them as file hints so
        # the endpoint slice does not re-parse every candidate in the repo.
        hints = []
        for rel_hint, eps in getattr(graph, "file_endpoints", {}).items():
            for ep in eps:
                ep_route = str(ep[0] or "")
                if ep_route and (ep_route == route or ep_route.endswith(route) or route.endswith(ep_route)):
                    hints.append(rel_hint)
                    break
        if hints:
            seen_hints = set()
            ordered = []
            for rel_hint in hints + [f for f in files if f not in hints]:
                if rel_hint in seen_hints:
                    continue
                seen_hints.add(rel_hint)
                ordered.append(rel_hint)
            files = ordered
    except Exception:
        files = None
    prefer_rel = ""
    if prefer_path and files is not None:
        try:
            root_real = os.path.realpath(root)
            real = os.path.realpath(prefer_path)
            if real == root_real or real.startswith(root_real + os.sep):
                prefer_rel = os.path.relpath(real, root_real).replace("\\", "/")
                files = [prefer_rel] + [f for f in files if f != prefer_rel]
        except ValueError:
            prefer_rel = ""
    hits, scanned = route_index.find_registrations(root, verb, route, files=files)
    label = f"{verb} {route}".strip()
    if prefer_rel and hits:
        # The caller named a file: expand it first even though the repo answer is
        # sorted independently of the caller's context.
        hits.sort(key=lambda h: (h.file != prefer_rel, not h.exact, h.file, h.line))
    if not hits:
        if fallback_on_miss:
            return None
        others, _ = route_index.find_registrations(root, "", route, files=files, max_hits=3)
        if others:
            verbs = ", ".join(sorted({f"{h.verb} {h.route} L{h.line} in {h.file}" for h in others}))
            return (
                f"// [TS endpoint: no registration for '{label}' — the path exists as {verbs};"
                f" retry with one of those verbs]"
            )
        return (
            f"// [TS endpoint: no registration for '{label}' among {scanned} code files."
            f" Find the literal with scoped_search(query=\"{route}\") or pass the file path.]"
        )
    index = _endpoint_symbol_index(graph) if graph is not None else {}
    entries: List[str] = []
    total = 0
    for pos, hit in enumerate(hits, 1):
        full = os.path.join(root, hit.file)
        version = route_index.file_version(full)
        prefix = f"[{pos}] " if len(hits) > 1 else ""
        head = (
            f"// [TS endpoint {prefix}{verb} {route} → {hit.file} L{hit.line}-L{hit.end_line} "
            f"ver={version} via {hit.via}]"
        )
        body_lines, first, last = hit.body, hit.line, hit.end_line
        body_file = hit.file
        if hit.handler_kind == "named" and hit.handler:
            short = hit.handler.split(".")[-1]
            decls = [d for d in index.get(short, []) if d[0] != hit.file] or index.get(short, [])
            if decls:
                file, _qualified, start, end = decls[0]
                try:
                    with open(os.path.join(root, file), "r", encoding="utf-8", errors="replace") as handle:
                        src = handle.read().splitlines()
                    body_lines, first, last = src[start - 1:end], start, end
                    body_file = file
                    head = (
                        f"// [TS endpoint {prefix}{verb} {route} → handler {short} in {file} "
                        f"L{start}-L{end} ver={route_index.file_version(os.path.join(root, file))}]"
                    )
                except OSError:
                    pass
        if total + (last - first + 1) > max_lines:
            entries.append(f"// [... {len(hits) - pos + 1} more registration(s) suppressed; pass path= to pick one]")
            break
        total += last - first + 1
        entries.append(head)
        names = hit.callees() if hit.handler_kind == "inline" else route_index.extract_callees("\n".join(body_lines))
        callees = _endpoint_callee_line(names, hit, index)
        if callees:
            entries.append(f"// calls: {callees}")
        entries.append(f"// --- L{first}-L{last}")
        entries.extend(body_lines)
        # Do not record an endpoint body as a delivered range: this is a
        # synthesized view, and _shape_result may fold it after this point.
        # A later ranged read must still be allowed to fetch the raw file.
    delivered = "\n".join(entries) + "\n"
    if tracker is not None:
        try:
            orig_chars = 0
            for file in {h.file for h in hits}:
                orig_chars += os.path.getsize(os.path.join(root, file))
            tracker.record_event(
                session_id=_mcp_session_id(),
                event_type="ENDPOINT_SLICE",
                original_tokens=max(1, orig_chars // 4),
                optimized_tokens=count_tokens(delivered),
                details={"endpoint": label, "hits": len(hits), "scanned": scanned},
            )
        except Exception:
            pass
    return delivered


_FINGERPRINT_EXTS = (".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go",
                    ".rs", ".java", ".kt", ".cs", ".php", ".rb", ".swift", ".c", ".h",
                    ".cc", ".cpp", ".hpp", ".vue", ".svelte", ".astro")
_FINGERPRINT_SKIP = {".git", "node_modules", "dist", "build", ".venv", "venv", "__pycache__",
                    "target", "vendor", ".next", ".tokensafe"}
_DIGEST_CACHE: Dict[str, str] = {}


def _file_digest(path: str, size: int) -> str:
    import hashlib
    try:
        st = os.stat(path)
        key = f"{path}:{st.st_mtime_ns}:{size}"
        cached = _DIGEST_CACHE.get(key)
        if cached is not None:
            return cached
    except OSError:
        key = ""
    h = hashlib.sha256()
    try:
        remaining = 2 * 1024 * 1024
        with open(path, "rb") as handle:
            while remaining > 0:
                chunk = handle.read(min(65536, remaining))
                if not chunk:
                    break
                h.update(chunk)
                remaining -= len(chunk)
        if size > 2 * 1024 * 1024:
            h.update(f"size:{size}".encode("utf-8", "ignore"))
    except OSError:
        pass
    digest = h.hexdigest()[:16]
    if key:
        if len(_DIGEST_CACHE) > 20000:
            _DIGEST_CACHE.clear()
        _DIGEST_CACHE[key] = digest
    return digest


def _repo_fingerprint_from_root(root: str) -> str:
    """Content-addressed repo fingerprint for the Shared Team Symbol Index.
    Relative paths plus a digest of each source file: a size-preserving edit no
    longer reuses a stale teammate graph, and clones with identical trees still
    hit because neither mtimes nor absolute paths participate."""
    import hashlib
    root = os.path.abspath(root or "")
    h = hashlib.sha256()
    h.update(os.path.basename(root).encode("utf-8", "ignore"))
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in _FINGERPRINT_SKIP and not d.startswith(".git"))
        for name in sorted(filenames):
            if not name.endswith(_FINGERPRINT_EXTS):
                continue
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            rel = os.path.relpath(full, root)
            h.update(f"{rel}:{st.st_size}:{_file_digest(full, st.st_size)};".encode("utf-8", "ignore"))
            seen += 1
            if seen >= 20000:
                break
        if seen >= 20000:
            break
    return h.hexdigest()[:40]


def _repo_fingerprint(graph) -> str:
    """Fingerprint an already-indexed graph by re-reading the tree digest."""
    return _repo_fingerprint_from_root(getattr(graph, "root_dir", "") or "")


def _default_read_text(abs_path: str):
    """Render the symbol-less read: AST skeleton, else bounded raw text.

    Returns (text, original_tokens, skeleton_tokens, source) with source being
    "skeleton" or "raw". `oumv observe` calls this too, so the text it delivers
    (and seeds into the read cache) is byte-identical to a real read.
    """
    try:
        skel_path, orig_t, skel_t = Skeletonizer.get_skeleton_file(abs_path, target_symbol=None)
        if skel_path and os.path.exists(skel_path):
            with open(skel_path, "r", encoding="utf-8", errors="replace") as f:
                return f.read(), orig_t, skel_t, "skeleton"
    except Exception:
        pass
    try:
        size = os.path.getsize(abs_path)
    except OSError:
        return "", 0, 0, "raw"
    try:
        prefetch_block, _ = DependencyPrefetcher.prefetch_for_file(abs_path)
    except Exception:
        prefetch_block = ""
    max_raw_bytes = 512 * 1024
    with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read(max_raw_bytes) if size > max_raw_bytes else f.read()
    if size > max_raw_bytes:
        content += f"\n// [TokenSafe: file truncated at 512KB ({size:,} bytes total). Use start_line/end_line or symbol to inspect specific sections.]\n"
    return (prefetch_block or "") + content, 0, 0, "raw"


def _observe_seed_read_cache(res, level, target, path_arg, workspace_dir) -> None:
    """Hand the file text `oumv observe` just delivered to the read cache.

    A pointer is only honest when the content reached the model: observe attaches
    the same skeleton a read would return (``file.skeleton``), records it in the
    firewall cache and marks it delivered. A later `smart_read_file(path)` then
    answers with a ~40-token pointer instead of the body. L0 stays a pulse.
    """
    if not isinstance(res, dict) or str(level or "").upper() == "L0":
        return
    if res.get("targetKind") != "file" or not res.get("targetResolved"):
        return
    ws = workspace_dir or _oumv_default_workspace() or safe_getcwd()
    candidates = []
    for raw in (target, path_arg):
        raw = str(raw or "").strip()
        if raw:
            candidates.append(raw if os.path.isabs(raw) else os.path.join(ws, raw))
    file_info = res.get("file") or {}
    rel = str(file_info.get("path") or "").strip()
    if rel:
        candidates.append(rel if os.path.isabs(rel) else os.path.join(ws, rel))
    abs_path = next((_read_cache_key(c) for c in candidates if c and os.path.isfile(c)), None)
    if not abs_path:
        return
    content, _orig_t, _skel_t, source = _default_read_text(abs_path)
    if not content or len(content) > AgentFirewall._MAX_CONTENT_CHARS:
        return
    file_info = res.setdefault("file", {})
    file_info["skeleton"] = content
    file_info["skeletonSource"] = source
    cur_hash = AgentFirewall._file_content_hash(abs_path)
    _remember_delivered(abs_path, "", "signature", cur_hash)
    try:
        AgentFirewall.record_cache(
            session_id=_mcp_session_id(),
            file_path=abs_path,
            content=content,
            symbol="",
            tracker=_get_safe_tracker(),
        )
    except Exception:
        pass



def _project_memory_action(action: str, args: dict) -> dict:
    """`session_context(remember|recall|forget)` — project memory without a new tool.

    Memory is machine-local (``~/.tokensafe/data/projects/<hash>/memory.json``),
    so it survives sessions and can never leak into a public repository.
    """
    from tokensafe.project_memory import ProjectMemory

    root = str(
        args.get("workspace_dir")
        or args.get("cwd")
        or args.get("project_path")
        or _workspace_root()
        or safe_getcwd()
    )
    memory = ProjectMemory(root)
    if action == "remember":
        text = str(args.get("text") or args.get("content") or "").strip()
        if not text:
            return _input_error(
                "session_context",
                "remember needs `text`",
                fix="pass non-empty `text` (e.g. a decision or preference note)",
                example={"action": "remember", "kind": "decision", "text": "Use UTC timestamps"},
            )
        try:
            entry = memory.remember(
                str(args.get("kind") or "decision"),
                text,
                files=args.get("files") if isinstance(args.get("files"), list) else None,
                author=str(args.get("author") or "agent"),
                why=str(args.get("why") or ""),
            )
        except ValueError as exc:
            return _input_error(
                "session_context",
                str(exc),
                fix="use kind='decision'|'note'|'preference' (preferences require 'key=value')",
                example={"action": "remember", "kind": "decision", "text": text},
            )
        payload = {"ok": True, "action": "remember", "entry": entry, "stored_at": memory.path}
    elif action == "recall":
        payload = memory.recall(str(args.get("query") or ""), limit=int(args.get("limit") or 10))
        payload["ok"] = True
    else:
        payload = {"ok": memory.forget(str(args.get("id") or "")), "path": memory.path}
    return {"content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}]}


def _transcript_recall_action(args: dict) -> dict:
    """`session_context(recall_transcript|id)` — search prior agent sessions."""
    from tokensafe.transcript_recall import drill_down, search

    root = str(
        args.get("workspace_dir")
        or args.get("cwd")
        or args.get("project_path")
        or _workspace_root()
        or safe_getcwd()
    )
    scope = str(args.get("scope") or "project").strip().lower()
    if scope not in ("this", "project", "all"):
        scope = "project"
    if args.get("id"):
        payload = drill_down(
            str(args.get("id") or ""),
            scope="all",
            cwd=root,
            session_id=_mcp_session_id(),
            transcript_path=str(args.get("transcript_path") or ""),
        )
    else:
        payload = search(
            query=str(args.get("query") or ""),
            scope=scope,
            cwd=root,
            session_id=_mcp_session_id(),
            transcript_path=str(args.get("transcript_path") or ""),
            since=str(args.get("since") or ""),
            until=str(args.get("until") or ""),
            limit=int(args.get("limit") or 10),
        )
        payload["ok"] = True
    return {"content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}]}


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
            return _fallback_error("session_context", "ingress_show needs `hash`")
        try:
            max_tokens = int(args.get("max_tokens") or 1500)
        except (TypeError, ValueError):
            max_tokens = 1500
        payload = show(
            hash_ref,
            section=args.get("section"),
            query=str(args.get("query") or ""),
            max_tokens=max_tokens,
            session_id=_mcp_session_id(),
        )
    return {"content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}]}


def _run_compute_action(args: dict) -> dict:
    """`run_helper(compute)` — restricted compute over repo files."""
    from tokensafe.repo_compute import run as _run_compute

    root = str(
        args.get("root")
        or args.get("cwd")
        or args.get("project_path")
        or _workspace_root()
        or safe_getcwd()
    )
    program = str(args.get("program") or args.get("code") or "")
    paths = args.get("paths") or args.get("path") or []
    result = _run_compute(
        program,
        paths,
        root=root,
        timeout_ms=args.get("timeout_ms") or 5000,
        max_result_bytes=args.get("max_result_bytes") or 65536,
    )
    ok = bool(result.get("ok"))
    try:
        tracker = _get_safe_tracker()
        # A failed program delivered no answer: do not claim its input bytes
        # as saved (a NameError used to record 33,976 measured tokens).
        input_bytes = int(result.get("input_bytes") or 0) if ok else 0
        result_bytes = int(result.get("result_bytes") or 0) if ok else 0
        tracker.record_event(
            session_id=_mcp_session_id(),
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
    except Exception:
        pass
    return {"content": [{"type": "text", "text": json.dumps(result, indent=2, ensure_ascii=False)}]}


_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".gif": "image/gif",
}
_MAX_IMAGE_BASE64_BYTES = 512 * 1024


def _render_image_peek(path: str, args: dict, tracker=None) -> dict:
    """Return a text metadata block plus a downscaled MCP image block."""
    import base64

    force_full = bool(args.get("force_full"))
    dedupe_key = None
    if not force_full:
        try:
            digest = AgentFirewall._file_content_hash(path)
        except Exception:
            digest = ""
        if digest:
            dedupe_key = (_mcp_session_id(), digest)
            if dedupe_key in _IMAGE_DELIVERED:
                try:
                    if tracker is not None:
                        tracker.record_event(
                            session_id=_mcp_session_id(),
                            event_type="IMAGE_DEDUPE",
                            original_tokens=300,
                            optimized_tokens=0,
                            details={"file": os.path.basename(path), "sha256": digest[:16]},
                        )
                except Exception:
                    pass
                return {"content": [{"type": "text", "text": f"// [TokenSafe: image {os.path.basename(path)} already delivered this session — pass force_full=true to re-read.]"}]}

    from tokensafe.image_downscale import ImageDownscaler

    try:
        max_edge = int(args.get("max_edge") or 1024)
    except (TypeError, ValueError):
        max_edge = 1024
    max_edge = max(256, min(max_edge, 1024))
    meta = ImageDownscaler.optimize(path, max_edge=max_edge)
    if not meta.get("success"):
        return _fallback_error("smart_read_file", str(meta.get("error") or "image optimization failed"))
    optimized = str(meta.get("optimized_path") or path)
    dims = meta.get("dimensions") or meta.get("new_dimensions") or (0, 0)
    width, height = (int(dims[0]), int(dims[1])) if isinstance(dims, (list, tuple)) and len(dims) >= 2 else (0, 0)
    tokens = int(meta.get("estimated_tokens") or meta.get("new_tokens") or 0)
    blob = b""
    for edge in (max_edge, 768, 512):
        candidate_meta = meta if edge == max_edge else ImageDownscaler.optimize(path, max_edge=edge)
        candidate = str(candidate_meta.get("optimized_path") or path)
        try:
            with open(candidate, "rb") as fh:
                blob = fh.read()
        except OSError:
            blob = b""
        if blob and len(base64.b64encode(blob)) <= _MAX_IMAGE_BASE64_BYTES:
            optimized = candidate
            if edge != max_edge:
                dims = candidate_meta.get("dimensions") or candidate_meta.get("new_dimensions") or dims
                tokens = int(candidate_meta.get("estimated_tokens") or candidate_meta.get("new_tokens") or tokens)
            break
    if not blob:
        return _fallback_error("smart_read_file", "image could not be read")
    ext = os.path.splitext(optimized)[1].lower() or os.path.splitext(path)[1].lower()
    mime = _IMAGE_MIME.get(ext, "application/octet-stream")
    text = (
        f"// [TS image] {os.path.basename(path)} "
        f"({width}x{height}, {mime}, {len(blob):,} bytes, ~{tokens} vision tokens)"
    )
    encoded = base64.b64encode(blob).decode("ascii")
    if len(encoded) <= _MAX_IMAGE_BASE64_BYTES:
        payload = {
            "content": [
                {"type": "text", "text": text},
                {"type": "image", "data": encoded, "mimeType": mime},
            ]
        }
    else:
        payload = {
            "content": [{
                "type": "text",
                "text": f"{text}\nPreview omitted: encoded image exceeds 512 KiB.",
            }]
        }
    try:
        if tracker is not None:
            tracker.record_event(
                session_id=_mcp_session_id(),
                event_type="IMAGE_PEEK",
                original_tokens=tokens,
                optimized_tokens=tokens,
                details={"file": os.path.basename(path), "bytes": len(blob), "mime": mime},
            )
    except Exception:
        pass
    if dedupe_key is not None:
        _IMAGE_DELIVERED[dedupe_key] = 1
        while len(_IMAGE_DELIVERED) > _MAX_IMAGE_DELIVERED:
            _IMAGE_DELIVERED.popitem(last=False)
    return payload


def _runtime_identity() -> Dict[str, Any]:
    """Which engine file is actually serving this call.

    A host can keep an older plugin copy alive after a repair; the footer then
    reports the old behavior even though the installed package is fixed. The
    hash makes that visible instead of requiring a process inspection.
    """
    try:
        path = os.path.realpath(__file__)
        with open(path, "rb") as handle:
            digest = hashlib.sha256(handle.read()).hexdigest()[:16]
    except Exception:
        path, digest = __file__, ""
    try:
        from tokensafe.version_checker import CURRENT_VERSION
        version = CURRENT_VERSION
    except Exception:
        version = ""
    return {"path": path, "sha256": digest, "version": version}


def handle_tool_call(name: str, args: dict) -> dict:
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
            ) or (_workspace_root() or ""),
        )
    except Exception:
        _bound_conv, _bound_exact, _bound_reason = "", False, "resolver_error"
    _HOST_CONVERSATION.set((_bound_conv, _bound_exact))
    _HOST_BINDING_REASON.set(_bound_reason)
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
        result = _dispatch_tool_call(name, args)
        if name == "smart_read_file" and isinstance(result, dict) and not result.get("isError") and not result.get("_oumv_delegated"):
            content_parts = result.get("content") or []
            text_out = "".join(p.get("text", "") for p in content_parts if isinstance(p, dict))
            path = args.get("path") or args.get("file_path") or args.get("file") or ""
            symbol = (args.get("symbol") or args.get("sym") or args.get("target") or "").strip()
            _, eff_dep_mode = _resolve_dep_mode(args)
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
            abs_path = _resolve_read_cache_path(path, args.get("root") or args.get("cwd")) if path else ""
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
                active_ws = _workspace_root()
                cur_hash = AgentFirewall._file_content_hash(abs_path)
                # `// [TS: unchanged]` and `// [TS diff ...]` are delta views, not
                # the file body: recording them as delivered content poisons both
                # the pointer cache and the diff baseline.
                is_ts_payload = text_out.startswith(("// [TS:", "// [TS diff"))
                if not is_ts_payload:
                    _remember_delivered(abs_path, symbol, eff_dep_mode, cur_hash)
                    # Never overwrite cached skeleton with a firewall header or pointer hit
                    if not AgentFirewall.is_cache_hit_header(text_out):
                        try:
                            AgentFirewall.record_cache(
                                session_id=_mcp_session_id(),
                                file_path=abs_path,
                                content=text_out,
                                symbol=cache_sym,
                                tracker=_get_safe_tracker()
                            )
                        except Exception:
                            pass
                        # Raw baseline for the next diff_since read. Only plain
                        # reads qualify; symbol/range responses are not full bodies.
                        if not symbol:
                            try:
                                from tokensafe.read_baseline import store as _store_baseline
                                st = os.stat(abs_path)
                                if st.st_size <= 128 * 1024:
                                    with open(abs_path, "r", encoding="utf-8", errors="replace") as fh:
                                        raw_text = fh.read()
                                    _store_baseline(
                                        _mcp_session_id(),
                                        abs_path,
                                        raw_text,
                                        mtime_ns=st.st_mtime_ns,
                                        sha256=cur_hash,
                                        tracker=_get_safe_tracker(),
                                    )
                            except Exception:
                                pass
                try:
                    from tokensafe.adapter_core import get_oumv_read_edit_advisory
                    oumv_note = get_oumv_read_edit_advisory(active_ws or os.path.dirname(abs_path), abs_path, _mcp_session_id())
                    if oumv_note:
                        # Make the one-shot advisory concrete: the warm graph knows
                        # how many importers/callers this file has, so the next
                        # oumv call is an offer with a number, not a slogan.
                        try:
                            root = GraphEngine.find_project_root(abs_path)
                            warm = GraphEngine.get_cached(root)
                            if warm is not None:
                                rel = os.path.relpath(abs_path, root)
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
                            _get_safe_tracker().record_event(
                                session_id=_mcp_session_id(),
                                event_type="OUMV_NUDGE",
                                original_tokens=0,
                                optimized_tokens=0,
                                details={"file": os.path.basename(abs_path),
                                         "workspace": os.path.basename(active_ws or "")},
                            )
                        except Exception:
                            pass
                except Exception:
                    pass
        return result
    except Exception as e:
        return _fallback_error(name, f"{type(e).__name__}: {str(e)}")


def _quota_banner_if_due(quota: dict, tracker, session_id: str) -> str:
    """Emits a concise quota CTA on turn #1 of exceedance and every 5 turns."""
    if not quota.get("is_quota_exceeded"):
        return ""
    if LicenseManager.should_emit_quota_banner(tracker, session_id=session_id, every_n_turns=5):
        return f"// {quota.get('warning', '')}\n"
    return ""


def _tier_quota_limit_msg(quota: dict) -> str:
    """Returns a concise description of the active tier's quota limit and activation CTA."""
    tier = str(quota.get("tier") or "guest").lower()
    limit = int(quota.get("monthly_limit") or (50000 if tier == "guest" else 500000))
    tier_name = "Guest 50k" if tier == "guest" else "Community 500k"
    cta = "Run 'tokensafe login' in your terminal for 500,000 free tokens/month." if tier == "guest" else "Upgrade to Solo: https://tokensafe.dev/pricing"
    return f"{tier_name} monthly limit ({limit:,} tokens) reached; optimizations paused ({cta})."


_REPO_MAP_ACTIONS = {
    "graph": "get_architecture_graph",
    "api": "get_api_surface",
    "tree": "list_dir",
    "importers": "get_import_neighborhood",
}
_SESSION_CONTEXT_ACTIONS = {
    "budget": "context_budget",
    "compact": "compact_conversation",
    "prune": "prune_superseded",
    "mistakes": "get_mistakes",
    "metrics": "get_token_savings_metrics",
    "turn": "get_turn_savings",
}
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
def _oumv_primary_mode() -> str:
    return (os.environ.get("TOKENSAFE_OUMV_PRIMARY", "").strip().lower() or "auto")


def _oumv_read_mode() -> str:
    """How a file/symbol read may be served from the OUMV graph.

    `static` (default) delegates when the stack is supported and the graph is
    warm, live bridge or not: the protocol promised OUMV-first reads and the
    2026-12-10 session showed 46 plain reads against 1 explicit oumv call
    because delegation required a live dev server. `live` restores the old
    gate; `off` disables read delegation entirely.
    """
    value = (os.environ.get("TOKENSAFE_OUMV_READ", "").strip().lower() or "static")
    return value if value in ("static", "live", "off") else "static"


def _oumv_workspace_from_args(args: Dict[str, Any]) -> str:
    return str(args.get("root") or args.get("cwd") or "") or (_workspace_root() or "")


def _oumv_live(workspace: str) -> bool:
    try:
        from tokensafe.oumv_gateway import OUMVGateway
        return bool(OUMVGateway.get_live_ports(workspace))
    except Exception:
        return False


def _oumv_supported_path(workspace: str, abs_path: str) -> bool:
    try:
        from tokensafe.retrofit import is_path_in_supported_oumv_scope
        return bool(is_path_in_supported_oumv_scope(workspace, abs_path, use_cache=True))
    except Exception:
        return False


def _quota_paused_result(tool: str, quota: Dict[str, Any], what: str) -> dict:
    """A tool that cannot answer at all while the monthly limit is reached.

    A normal (`isError: false`) result carrying only a banner reads to an agent
    as "the tool returned no data", so a caller retried the same call instead of
    understanding the quota state (2026-12-11 audit). This is an error with a
    machine-readable code; tools that can still degrade (a capped search, a raw
    diff) keep answering normally.
    """
    warning = str(quota.get("warning") or "").strip()
    text = f"{warning}\n\n{what} is paused: {_tier_quota_limit_msg(quota)}".strip()
    return {
        "isError": True,
        "content": [{"type": "text", "text": text}],
        "structuredContent": {
            "error": "quota_exceeded",
            "tool": tool,
            "tier": quota.get("tier"),
            "monthly_saved": quota.get("monthly_saved"),
            "monthly_limit": quota.get("monthly_limit"),
        },
    }


def _oumv_cold_graph_response(tool: str, workspace: str, detail: str) -> dict:
    """Answer while the graph is still being built, instead of timing out.

    `brief`/`index` build the graph synchronously inside the call. On a cold
    repo that ran past the 30 s tool timeout while the warm `graph` action
    answered in 77 ms (2026-12-11 audit). Warming runs in the background and the
    caller retries, which is one cheap round trip instead of a dead call.
    """
    _oumv_warm_async(workspace)
    payload = {
        "workspace": workspace,
        "status": "warming",
        "action": tool,
        "retry": f"call the same action again in a few seconds; indexing {os.path.basename(workspace)} in the background",
        "detail": detail,
    }
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": False, "_oumv_warming": True}


def _oumv_await_warm(workspace: str, seconds: float = 2.5) -> bool:
    """Give a cold graph a short chance to finish before answering "warming".

    A small or medium repo builds its graph well inside the tool budget, so
    short-circuiting every cold graph to "warming" turned a working answer into
    a retry loop. Only a repo that cannot finish in the window is asked to
    retry; the build continues in the background either way.
    """
    import time as _time
    deadline = _time.monotonic() + max(0.0, float(seconds))
    _oumv_warm_async(workspace)
    while _time.monotonic() < deadline:
        if _oumv_graph_warm(workspace):
            return True
        _time.sleep(0.05)
    return _oumv_graph_warm(workspace)


def _oumv_graph_warm(workspace: str) -> bool:
    try:
        from tokensafe.graph_engine import GraphEngine
        return bool(GraphEngine.is_warm(workspace))
    except Exception:
        return False


def _oumv_warm_async(workspace: str) -> None:
    try:
        from tokensafe.graph_engine import GraphEngine
        GraphEngine.warm_async(workspace)
    except Exception:
        pass


def _oumv_brief_text(workspace: str, rel_path: str, symbol: str) -> str:
    """Compact OUMV brief, or "" when it cannot replace the read."""
    try:
        from tokensafe.oumv_brief import build_brief
        brief = build_brief(workspace, rel_path, symbol=symbol or None)
        if not isinstance(brief, dict) or brief.get("error") or brief.get("targetResolved") is False:
            return ""
        text = json.dumps(brief, ensure_ascii=False)
        if len(text.encode("utf-8")) > 16_000:
            return ""
        # Never hand the model an absolute checkout path from a delegated brief.
        text = text.replace(os.path.realpath(workspace), ".")
        return text
    except Exception:
        return ""


def _oumv_observe_text(endpoint: str, workspace: str) -> str:
    try:
        from tokensafe.oumv_gateway import OUMVGateway
        payload = OUMVGateway.observe(level="L3", target=endpoint, workspace_dir=workspace)
        if not isinstance(payload, dict) or payload.get("error") or payload.get("runtimeError"):
            return ""
        if (payload.get("evidence") or {}).get("provenance") != "runtime":
            return ""
        text = json.dumps(payload, ensure_ascii=False)
        return text if len(text.encode("utf-8")) <= 200_000 else ""
    except Exception:
        return ""


def _oumv_record_delegated(tracker: Any, action: str, target: str,
                           original: int, optimized: int, fallback: bool = False,
                           provenance: str = "static") -> None:
    try:
        tracker.record_event(
            session_id=_mcp_session_id(),
            event_type="OUMV_DELEGATED",
            original_tokens=max(0, int(original or 0)),
            optimized_tokens=max(0, int(optimized or 0)),
            measurement="measured",
            details={"action": action, "target": target[:160],
                     "live": provenance == "live", "provenance": provenance,
                     "fallback": bool(fallback)},
        )
    except Exception:
        pass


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
}


def _parse_if_modified_since(value: Any) -> Optional[tuple]:
    """Parse a read version stamp into ``(mtime_ns, unit_ns, size_or_None)``.

    Accepted forms (None when unparseable):
    - ``<mtime_ns>:<size>``: the exact version token the read stubs hand out;
    - a bare integer: nanoseconds (~1.7e18), milliseconds (~1.7e12) or
      seconds (~1.7e9) — ``unit_ns`` is that precision;
    - an ISO timestamp: second precision without a fraction, otherwise the
      precision of its fraction digits (at most microseconds).

    ``unit_ns`` is what makes the comparison honest: a stamp only knows the
    mtime to its own precision, so equality is checked at that precision.
    """
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        token = re.fullmatch(r"(?:version[=:\s]\s*)?(\d+):(\d+)", raw, re.IGNORECASE)
        if token:
            return (int(token.group(1)), 1, int(token.group(2)))
        if raw.isdigit():
            number = int(raw)
            # Heuristic: seconds are ~1.7e9, milliseconds ~1.7e12, ns ~1.7e18.
            if number > 10**15:
                return (number, 1, None)
            if number > 10**11:
                return (number * 1_000_000, 1_000_000, None)
            return (number * 1_000_000_000, 1_000_000_000, None)
        from datetime import datetime

        iso = raw.replace("Z", "+00:00")
        fraction = re.search(r"([T ]\d{2}:\d{2}:\d{2})[.,](\d+)", iso)
        digits = min(len(fraction.group(2)), 6) if fraction else 0
        if fraction:
            # Python < 3.11 fromisoformat only takes exactly 3 or 6 fraction
            # digits after a '.': normalize to 6 before parsing.
            iso = iso[:fraction.start()] + fraction.group(1) + "." + fraction.group(2)[:6].ljust(6, "0") + iso[fraction.end():]
        parsed = datetime.fromisoformat(iso)
        unit = 10 ** (9 - digits)
        # Integer arithmetic: float timestamp() * 1e9 is off by hundreds of ns.
        whole = int(parsed.replace(microsecond=0).timestamp())
        ns = whole * 1_000_000_000 + parsed.microsecond * 1_000
        return (ns, unit, None)
    except Exception:
        return None


def _stamp_matches(st: os.stat_result, stamp: Optional[tuple]) -> bool:
    """True only when the file's mtime EQUALS the stamp, at the stamp's precision.

    "Not newer" is not "unchanged": `git checkout`, a backup restore or `cp -p`
    moves the mtime backwards while the bytes differ. A stamp carrying a size
    must match the size too.
    """
    if not stamp:
        return False
    since_ns, unit, size = stamp
    unit = max(1, int(unit or 1))
    if st.st_mtime_ns // unit != int(since_ns) // unit:
        return False
    return size is None or int(size) == st.st_size


def _version_token(st: os.stat_result) -> str:
    """The exact version a later `if_modified_since`/`diff_since` can pass back."""
    return f"{st.st_mtime_ns}:{st.st_size}"


def _parse_diff_since(value: Any) -> Optional[tuple]:
    """Parse `diff_since` into ('time', stamp) or ('hash', hex)."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    lower = raw.lower()
    if lower.startswith("sha256:"):
        return ("hash", lower[7:])
    if lower.startswith("ver="):
        return ("hash", lower[4:])
    if raw.isdigit() or re.fullmatch(r"\d+:\d+", raw):
        parsed = _parse_if_modified_since(raw)
        return ("time", parsed) if parsed is not None else None
    if re.fullmatch(r"[0-9a-fA-F]{8,64}", raw):
        return ("hash", lower)
    parsed = _parse_if_modified_since(raw)
    return ("time", parsed) if parsed is not None else None


def _render_diff_read(
    baseline: str,
    current: str,
    rel: str,
    stamp: str,
    max_hunks: int = 5,
    max_lines: int = 400,
) -> tuple:
    """Render a bounded unified diff, or (None, stats) when it would not pay off."""
    import difflib

    old_lines = baseline.splitlines()
    new_lines = current.splitlines()
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
            n=3,
            lineterm="",
        )
    )
    hunks = sum(1 for line in diff_lines if line.startswith("@@"))
    added = sum(1 for line in diff_lines if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in diff_lines if line.startswith("-") and not line.startswith("---"))
    changed = added + removed
    stats = {"hunks": hunks, "added": added, "removed": removed, "lines": len(diff_lines)}
    if not diff_lines:
        return "", stats
    # A diff that touches most of the file is not a delta view; the caller is
    # better served by a normal (skeleton) read.
    if changed > max(20, int(len(new_lines) * 0.4)):
        return None, stats
    if hunks > max_hunks or len(diff_lines) > max_lines:
        return None, stats
    header = (
        f"// [TS diff since {stamp}] {rel} "
        f"(+{added}/-{removed}, {hunks} hunk{'s' if hunks != 1 else ''})\n"
    )
    return header + "\n".join(diff_lines), stats


def _structural_edit_target(tool_name: str, args: dict):
    """Resolve one file for the structural editors (same root rules as apply_edits)."""
    raw_path = str(args.get("path") or "").strip()
    if not raw_path:
        return None, None, None, _input_error(
            tool_name, "missing required 'path'",
            fix="pass the file path, e.g. src/app.py",
            example={"path": "src/app.py", "root": _workspace_root() or "/abs/repo"},
        )
    raw_cwd = args.get("root") or args.get("cwd")
    active_ws = _workspace_root()
    if raw_cwd and not os.path.isabs(str(raw_cwd)) and active_ws and os.path.isdir(os.path.join(active_ws, str(raw_cwd))):
        raw_cwd = os.path.abspath(os.path.join(active_ws, str(raw_cwd)))
    rebased, abs_base, abs_err = rebase_edits([{"path": raw_path}], cwd=raw_cwd)
    if abs_err:
        return None, None, None, _input_error(
            tool_name, abs_err,
            fix="pass `root`/`cwd` pointing to one repository root with a repo-relative path",
            example={"root": active_ws or "/abs/repo", "path": "src/app.py"},
        )
    rel_path = str(rebased[0].get("path") or raw_path)
    if abs_base:
        cwd = abs_base
    elif raw_cwd:
        cwd = os.path.abspath(str(raw_cwd))
    else:
        # `path` here is the FILE being edited, never a project directory.
        # _resolve_project_root treats a top-level `path` as the project and
        # converts a file to its dirname, so passing it through made the root
        # the file's own directory and applied the relative path twice
        # (<root>/src/src/app.py): rename_symbol/move_range/delete_range/
        # edit_file failed with "file not found" for any path with a directory
        # (bare filenames and absolute paths happened to work). Resolve the
        # root from the workspace only.
        root_args = {k: v for k, v in args.items()
                     if k not in ("path", "file", "filename", "target_file", "directory")}
        cwd, err = _resolve_project_root(root_args)
        if err or not cwd:
            return None, None, None, _input_error(
                tool_name, err or "unspecified project workspace cwd",
                fix="pass `root` or `cwd` pointing to the repository root directory",
                example={"root": _workspace_root() or "/abs/path/to/repo", "path": "src/app.py"},
            )
    if is_plugin_or_system_dir(cwd):
        return None, None, None, _input_error(
            tool_name, f"refusing to run {tool_name} in system root or plugin dir '{cwd}'",
            fix="pass `root`/`cwd` pointing to your project repository",
        )
    abs_path = rel_path if os.path.isabs(rel_path) else os.path.join(cwd, rel_path)
    return cwd, rel_path, abs_path, None


def _search_skeleton_block(matches, base_dir, budget_bytes, top_n):
    """Opt-in skeletons for the top hit files of a search.

    Returns ``(block, warmed)``. The block is empty when nothing fit; ``warmed``
    carries ``(abs_path, text)`` pairs so the caller records exactly the text that
    was delivered — the pointer path must never claim content the model did not
    see (it would answer the next read with "already delivered").
    """
    if not matches or top_n <= 0 or budget_bytes <= 200:
        return "", []
    files: List[str] = []
    for match in matches:
        if not isinstance(match, dict):
            continue
        rel = str(match.get("file") or match.get("path") or "").strip()
        if not rel or rel in files:
            continue
        files.append(rel)
        if len(files) >= top_n:
            break
    if not files:
        return "", []
    parts: List[str] = ["\n\n### Skeletons for the top hit files"]
    used = len(parts[0].encode("utf-8", errors="replace"))
    warmed: List[Any] = []
    for rel in files:
        abs_path = rel if os.path.isabs(rel) else os.path.join(base_dir, rel)
        try:
            text, _orig_t, _skel_t, _source = _default_read_text(abs_path)
        except Exception:
            continue
        if not text:
            continue
        block = f"\n\n#### {rel}\n{text}"
        cost = len(block.encode("utf-8", errors="replace"))
        if used + cost > budget_bytes:
            break
        parts.append(block)
        used += cost
        warmed.append((abs_path, text))
    if len(parts) == 1:
        return "", []
    return "".join(parts), warmed


def _warm_delivered_from_search(warmed) -> None:
    """Records search-delivered skeletons so the follow-up read is a pointer hit."""
    if not warmed:
        return
    try:
        from tokensafe.agent_firewall import AgentFirewall
    except Exception:
        return
    session_id = _mcp_session_id()
    for abs_path, text in warmed:
        try:
            _remember_delivered(
                abs_path, "", "signature", AgentFirewall._file_content_hash(abs_path)
            )
            AgentFirewall.record_cache(session_id=session_id, file_path=abs_path, content=text)
        except Exception:
            continue


def _dispatch_tool_call(name: str, args: dict) -> dict:
    global _EPOCH_GEN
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
            and os.path.isabs(str(_raw_path))
            and os.path.isdir(str(_raw_path))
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
                    return _input_error(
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
        if view not in _REPO_MAP_ACTIONS:
            return _input_error(
                "repo_map",
                f"unknown view '{view}' (expected graph|api|tree|importers)",
                fix="pass view='graph'|'api'|'tree'|'importers'",
                example={"view": "graph", "project_path": args.get("project_path") or "."},
            )
        mapped = _REPO_MAP_ACTIONS[view]
        if view == "tree" and not args.get("path"):
            args = dict(args, path=args.get("project_path") or ".")
        elif view in ("graph", "api") and not args.get("project_path") and args.get("path"):
            args = dict(args, project_path=args.get("path"))
        elif view == "importers" and not args.get("path"):
            return _input_error(
                "repo_map",
                "importers needs `path` (the file to inspect)",
                fix="pass `path` pointing to a repository file",
                example={"view": "importers", "path": "src/index.ts"},
            )
        name = mapped
        try:
            _rm_key = _repo_map_key()
            if len(_REPO_MAP_PENDING) > 256:
                _REPO_MAP_PENDING.clear()
            _REPO_MAP_PENDING[_rm_key] = view
            if view == "graph":
                _REPO_MAP_GRAPH_SEEN.add(_rm_key)
        except Exception:
            pass
    elif name == "session_context":
        action = str(args.get("action") or "budget").strip().lower()
        if action in ("remember", "recall", "forget"):
            return _project_memory_action(action, args)
        if action == "recall_transcript":
            return _transcript_recall_action(args)
        if action in ("ingress_show", "ingress_stats"):
            return _ingress_action(args)
        if action not in _SESSION_CONTEXT_ACTIONS:
            return _input_error(
                "session_context",
                f"unknown action '{action}'",
                fix="pass a valid action: budget|compact|prune|mistakes|metrics|turn|remember|recall|forget|recall_transcript|ingress_show|ingress_stats",
                example={"action": "budget"},
            )
        name = _SESSION_CONTEXT_ACTIONS[action]
    elif name == "oumv":
        action = str(args.get("action") or "status").strip().lower()
        if action not in _OUMV_ACTIONS:
            return _input_error(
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
            probe_base = str(args.get("workspace_dir") or "").strip() or _oumv_default_workspace() or safe_getcwd()
            probe = raw_path if os.path.isabs(raw_path) else os.path.join(probe_base, raw_path)
            if os.path.isfile(probe):
                file_target = os.path.abspath(probe)
        ws, ws_err = _oumv_workspace_arg(
            args,
            allow_path=(
                not file_target
                and action in ("status", "observe", "brief", "understand", "verify", "graph", "index", "preview", "build", "cancel")
            ),
        )
        if ws_err:
            return _input_error(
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
                ws = GraphEngine.find_project_root(file_target)
            except Exception:
                ws = ws or os.path.dirname(file_target)
        if ws:
            args = dict(args, workspace_dir=ws)
            oumv_call_meta["workspace"] = os.path.basename(os.path.realpath(ws))
            # `status` is a probe, not use: marking it here silenced the
            # read/edit advisory that says "now call brief" (the paidz session
            # called status twice and never briefed).
            if action in ("brief", "observe", "understand", "mutate", "verify"):
                _note_oumv_used(ws)
        if file_target:
            args = dict(args, target=args.get("target") or file_target)
        mapped = _OUMV_ACTIONS[action]
        if action == "verify":
            args = dict(args, action=args.get("verify_action") or "invoke")
        name = mapped
    elif name == "run_helper":
        action = str(args.get("action") or "").strip().lower()
        if action == "compute":
            return _run_compute_action(args)
        if action not in _HELPER_ACTIONS:
            # Built from the map, not typed by hand: a literal list here drifted
            # to 7 against 11 callable actions (2026-12-11).
            _valid = "|".join(sorted(set(_HELPER_ACTIONS) | {"compute"}))
            return _input_error(
                "run_helper",
                f"unknown action '{action}'",
                fix=f"pass a valid action: {_valid}",
                example={"action": "guard", "command": "ls -la"},
            )
        name = _HELPER_ACTIONS[action]

    tracker = _get_safe_tracker()
    quota = LicenseManager.check_quota(tracker)
    is_quota_exceeded = bool(quota.get("is_quota_exceeded", False))

    # One zero-value TOOL_CALL marker per invocation (the proof-of-savings
    # footer's step count). Recorded before the handler so a failing tool still
    # counts; `session_context` is meta-work and is skipped so the turn query
    # never counts itself. This is the tracker the handler already uses.
    # Refresh the hook-visible liveness marker first: a crashing tool still
    # proves the server is reachable, and strict PreToolUse enforcement reads it.
    try:
        from tokensafe.protocol_enforcement import mark_mcp_server_alive
        mark_mcp_server_alive(_workspace_root() or "")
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
                _note_oumv_used(str(args.get("workspace_dir") or ""))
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
            ).strip() or (_workspace_root() or "")
            details["oumv_stack"] = workspace_has_oumv_adapter(scope_root)
        except Exception:
            pass
        try:
            tracker.record_event(
                session_id=_mcp_session_id(),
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
    if name in oumv_policy.WRITE_TOOLS and oumv_policy.current()[0] == oumv_policy.PROFILE_READ_ONLY:
        return _fallback_error(name, oumv_policy.deny_text(name))

    if name == "smart_read_file":
        path = args.get("path") or args.get("file_path") or args.get("file") or ""
        symbol = args.get("symbol") or args.get("sym") or args.get("target") or ""
        inc_deps, eff_dep_mode = _resolve_dep_mode(args)
        force_full = bool(args.get("force_full", False))
        start_line = args.get("start_line")
        end_line = args.get("end_line")
        # Clamp explicit line ranges to sane bounds so bad indices can never produce
        # empty output or negative-index slicing artifacts.
        try:
            if start_line is not None and not isinstance(start_line, bool):
                start_line = int(start_line)
            elif isinstance(start_line, bool):
                raise TypeError("start_line cannot be bool")
            if end_line is not None and not isinstance(end_line, bool):
                end_line = int(end_line)
            elif isinstance(end_line, bool):
                raise TypeError("end_line cannot be bool")
        except (TypeError, ValueError):
            return _input_error(
                "smart_read_file",
                "start_line/end_line must be integers",
                fix="pass integer line numbers for start_line and end_line",
                example={"path": str(args.get("path") or "src/app.py"), "start_line": 1, "end_line": 80},
            )

        if end_line is not None and end_line < 1:
            return _input_error(
                "smart_read_file",
                "end_line must be >= 1",
                fix="pass a positive 1-based end_line (>= 1)",
                example={"path": str(args.get("path") or "src/app.py"), "start_line": 1, "end_line": 80},
            )
        if start_line is not None:
            start_line = max(1, start_line)

        # A route target ("POST /api/products") is resolved across the repo in one
        # call: registration site → handler body → path + line range + version.
        # Without this the caller spent two calls to find the file and a third to
        # read the handler (measured: 6.3 discovery calls per edit in matrix v4).
        endpoint_target = str(args.get("endpoint") or "").strip()
        if not endpoint_target:
            endpoint_target = str(symbol or "").strip()
        endpoint = route_index.parse_endpoint(endpoint_target) if endpoint_target else None
        if endpoint and _oumv_primary_mode() != "off":
            oumv_ws = _oumv_workspace_from_args(args)
            if _oumv_live(oumv_ws):
                observed = _oumv_observe_text(endpoint_target, oumv_ws)
                if observed:
                    _oumv_record_delegated(tracker, "observe", endpoint_target, 0, 0)
                    return {"content": [{"type": "text", "text":
                        f"// [TS: oumv observe L3 endpoint]\n{observed}"}], "_oumv_delegated": True}
        if endpoint:
            rendered = _render_endpoint_slice(endpoint, path, tracker, fallback_on_miss=bool(path))
            if rendered is not None:
                return {"content": [{"type": "text", "text": rendered}]}

        active_ws = _workspace_root()
        if path:
            resolved, _meta_info, resolve_err = resolve_input_path(
                path,
                base=[args.get("root") or args.get("cwd"), active_ws],
                mode="read",
                must_exist=True,
            )
            if resolve_err:
                return _input_error(
                    "smart_read_file",
                    f"File not found: {path}. {resolve_err}",
                    fix="pass a valid repository-relative path with root='/abs/repo' or an existing absolute path",
                    example={"path": path, "root": active_ws or "/abs/repo"},
                )
            path = resolved

        if not path or not os.path.exists(path):
            return _input_error(
                "smart_read_file",
                f"File not found: {path or '<empty>'}",
                fix="pass `path` (or `endpoint` / `targets` / `package_name`+`symbol`) pointing to an existing file",
                example={"path": "src/app.py", "symbol": "main"},
            )
        if is_plugin_or_system_dir(path):
            return _input_error(
                "smart_read_file",
                f"refusing to read from system root or plugin dir '{path}'",
                fix="pass a file inside your project workspace instead of a system or plugin directory",
            )
        try:
            st = os.stat(path)
            if not stat.S_ISREG(st.st_mode):
                return _input_error(
                    "smart_read_file",
                    f"path is not a regular file: {path}",
                    fix="pass a file path (use repo_map(view='tree', path=...) to inspect directories)",
                    example={"path": f"{path}/<filename>"},
                )
        except OSError as e:
            return _fallback_error("smart_read_file", f"cannot stat path: {e}")

        # Image/binary gate must run before any text path (if_modified_since,
        # diff_since, baselines): a PNG with diff_since was previously opened
        # as UTF-8 text before this guard was reached.
        from tokensafe.image_downscale import IMAGE_EXTENSIONS as _IMAGE_EXTENSIONS

        if os.path.splitext(path)[1].lower() in _IMAGE_EXTENSIONS:
            if not args.get("include_image"):
                return _input_error(
                    "smart_read_file",
                    f"'{os.path.basename(path)}' is an image; pass include_image=true to attach a downscaled preview",
                    fix="set include_image=true to inspect an image file",
                    example={"path": path, "include_image": True},
                )
            return _render_image_peek(path, args, tracker)

        if is_binary_file(path):
            return _fallback_error(
                "smart_read_file",
                f"'{os.path.basename(path)}' appears to be a binary file ({describe_binary(path)})",
            )

        # Cheap delta read: when the caller already has this file and passes the
        # mtime/timestamp it saw, an unchanged file answers with one line instead
        # of re-emitting a slice. Explicit symbol/range requests bypass this.
        ims_raw = args.get("if_modified_since")
        if ims_raw and not symbol and start_line is None and end_line is None and not force_full:
            # Equality at the stamp's own precision (an ISO stamp without a
            # fraction matches 10:00:00.812 as 10:00:00), never "not newer": a
            # restored file has an OLDER mtime and different bytes.
            unchanged = _stamp_matches(st, _parse_if_modified_since(ims_raw))
            if unchanged:
                try:
                    rel = os.path.relpath(path, active_ws) if active_ws else path
                except ValueError:
                    rel = path
                from datetime import datetime

                mtime_iso = datetime.fromtimestamp(st.st_mtime_ns / 1_000_000_000).isoformat(timespec="seconds")
                return {
                    "content": [{
                        "type": "text",
                        "text": (
                            f"// [TS: unchanged] {rel} (mtime {mtime_iso}, size {st.st_size:,}, "
                            f"version {_version_token(st)})\n"
                            "Reuse the content returned earlier; if your context was compacted, re-call "
                            "smart_read_file without if_modified_since or with force_full=true."
                        ),
                    }]
                }

        # Diff-on-change: when a raw baseline exists for this session, a changed
        # file returns only the unified-diff hunks instead of a full body.
        diff_raw = args.get("diff_since")
        if diff_raw and not symbol and start_line is None and end_line is None and not force_full:
            parsed_diff = _parse_diff_since(diff_raw)
            if parsed_diff:
                try:
                    rel = os.path.relpath(path, active_ws) if active_ws else path
                except ValueError:
                    rel = path
                if rel.startswith(".."):
                    rel = os.path.basename(path)
                kind, diff_value = parsed_diff
                raw_diff = str(diff_raw).strip()
                if kind == "time":
                    unchanged = _stamp_matches(st, diff_value)
                    current_hash = ""
                else:
                    current_hash = AgentFirewall._file_content_hash(path)
                    unchanged = bool(diff_value) and current_hash.startswith(diff_value)
                if unchanged:
                    from datetime import datetime

                    mtime_iso = datetime.fromtimestamp(st.st_mtime_ns / 1_000_000_000).isoformat(timespec="seconds")
                    return {
                        "content": [{
                            "type": "text",
                            "text": (
                                f"// [TS: unchanged] {rel} (mtime {mtime_iso}, size {st.st_size:,}, "
                                f"version {_version_token(st)})\n"
                                "No diff: the file matches the version you already have."
                            ),
                        }]
                    }
                from tokensafe.read_baseline import get as _get_read_baseline

                baseline = _get_read_baseline(_mcp_session_id(), path, tracker=tracker)
                hash_matches = (
                    kind != "hash"
                    or str((baseline or {}).get("sha256") or "").startswith(diff_value)
                )
                if baseline and baseline.get("content") is not None and hash_matches:
                    try:
                        with open(path, "r", encoding="utf-8", errors="replace") as fh:
                            current_text = fh.read()
                    except OSError:
                        current_text = ""
                    if current_text:
                        rendered_diff, diff_stats = _render_diff_read(
                            str(baseline.get("content") or ""),
                            current_text,
                            rel,
                            raw_diff,
                        )
                        if rendered_diff is not None:
                            tracker.record_event(
                                session_id=_mcp_session_id(),
                                event_type="DIFF_READ",
                                original_tokens=count_tokens(current_text),
                                optimized_tokens=count_tokens(rendered_diff),
                                details={"file": rel, **diff_stats},
                            )
                            if rendered_diff == "":
                                return {
                                    "content": [{
                                        "type": "text",
                                        "text": f"// [TS: unchanged] {rel} (no textual diff)",
                                    }]
                                }
                            return {"content": [{"type": "text", "text": rendered_diff}]}
                        tracker.record_event(
                            session_id=_mcp_session_id(),
                            event_type="DIFF_READ_FALLBACK",
                            original_tokens=count_tokens(current_text),
                            optimized_tokens=0,
                            details={"file": rel, **diff_stats},
                        )


        # (image/binary gate runs earlier, before any text read)

        # Bloated lockfiles (package-lock.json, Cargo.lock, poetry.lock, pnpm-lock.yaml):
        # Extract compact dependency bill with reversible hash anchor instead of a 30k token dump.
        from tokensafe.format_parsers.lockfiles import LockfileReducer
        if LockfileReducer.is_lockfile(path) and start_line is None and end_line is None:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    raw_lock_text = f.read()
                reduced_lock, was_reduced = LockfileReducer.reduce(raw_lock_text, os.path.basename(path))
                if was_reduced:
                    orig_t = count_tokens(raw_lock_text)
                    opt_t = count_tokens(reduced_lock)
                    tracker.record_event(
                        session_id=_mcp_session_id(),
                        event_type="LOCKFILE_REDUCE",
                        original_tokens=orig_t,
                        optimized_tokens=opt_t,
                        details={"file": os.path.basename(path), "saved": orig_t - opt_t}
                    )
                    return {"content": [{"type": "text", "text": reduced_lock}]}
            except Exception:
                pass

        # Tabular and database dump files (CSV, TSV, SQL, HAR):
        # Extract schema, data types, and sample rows instead of dumping 10k rows into context.
        from tokensafe.format_parsers.tabular import TabularReducer
        if TabularReducer.is_tabular_or_dump(path) and start_line is None and end_line is None:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    raw_data_text = f.read()
                ext_lower = os.path.splitext(path)[1].lower()
                if ext_lower in (".csv", ".tsv"):
                    reduced_tab, was_reduced = TabularReducer.reduce_csv(raw_data_text)
                elif ext_lower == ".sql":
                    reduced_tab, was_reduced = TabularReducer.reduce_sql_dump(raw_data_text)
                elif ext_lower == ".har":
                    reduced_tab, was_reduced = TabularReducer.reduce_har(raw_data_text)
                else:
                    reduced_tab, was_reduced = raw_data_text, False

                if was_reduced:
                    orig_t = count_tokens(raw_data_text)
                    opt_t = count_tokens(reduced_tab)
                    tracker.record_event(
                        session_id=_mcp_session_id(),
                        event_type="TABULAR_REDUCE",
                        original_tokens=orig_t,
                        optimized_tokens=opt_t,
                        details={"file": os.path.basename(path), "saved": orig_t - opt_t}
                    )
                    return {"content": [{"type": "text", "text": reduced_tab}]}
            except Exception:
                pass

        # String catalogs (i18n messages): 100% payload, AST folding cannot help.
        # A digest + reversible anchor replaces the whole file — unless the caller
        # named a line range: that is a read (v5.8.0; the digest used to come back
        # for it too, while advising exactly that ranged read).
        from tokensafe.format_parsers.i18n_strings import StringCatalogReducer
        if StringCatalogReducer.is_string_catalog(path) and start_line is None and end_line is None:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    raw_cat_text = f.read()
                reduced_cat, was_cat = StringCatalogReducer.reduce(raw_cat_text, path)
                if was_cat:
                    orig_t = count_tokens(raw_cat_text)
                    opt_t = count_tokens(reduced_cat)
                    tracker.record_event(
                        session_id=_mcp_session_id(),
                        event_type="STRING_CATALOG_REDUCE",
                        original_tokens=orig_t,
                        optimized_tokens=opt_t,
                        details={"file": os.path.basename(path), "saved": orig_t - opt_t}
                    )
                    return {"content": [{"type": "text", "text": reduced_cat}]}
            except Exception:
                pass

        # Kubernetes manifests (.yaml / .yml with multiple resources):
        if path.lower().endswith((".yaml", ".yml")) and start_line is None and end_line is None:
            from tokensafe.format_parsers.docker_k8s import ContainerAndK8sReducer
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    raw_k8s_text = f.read()
                reduced_k8s, was_k8s = ContainerAndK8sReducer.reduce_k8s_yaml(raw_k8s_text)
                if was_k8s:
                    orig_t = count_tokens(raw_k8s_text)
                    opt_t = count_tokens(reduced_k8s)
                    tracker.record_event(
                        session_id=_mcp_session_id(),
                        event_type="K8S_MANIFEST_REDUCE",
                        original_tokens=orig_t,
                        optimized_tokens=opt_t,
                        details={"file": os.path.basename(path), "saved": orig_t - opt_t}
                    )
                    return {"content": [{"type": "text", "text": reduced_k8s}]}
            except Exception:
                pass

        # Structured NDJSON / JSON log files (.ndjson, .log, .jsonl):
        if path.lower().endswith((".ndjson", ".log", ".jsonl")) and start_line is None and end_line is None:
            from tokensafe.format_parsers.json_log import JSONLogReducer
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    raw_log_text = f.read()
                if JSONLogReducer.is_ndjson_log(raw_log_text):
                    reduced_log, was_log = JSONLogReducer.reduce(raw_log_text)
                    if was_log:
                        orig_t = count_tokens(raw_log_text)
                        opt_t = count_tokens(reduced_log)
                        tracker.record_event(
                            session_id=_mcp_session_id(),
                            event_type="JSON_LOG_REDUCE",
                            original_tokens=orig_t,
                            optimized_tokens=opt_t,
                            details={"file": os.path.basename(path), "saved": orig_t - opt_t}
                        )
                        return {"content": [{"type": "text", "text": reduced_log}]}
            except Exception:
                pass

        # Game-engine assets (.tscn/.tres/.unity/.prefab/.meta): declarative trees
        # with no AST to fold — a structural digest beats a full 4k-line dump, and a
        # symbol returns the exact node/object block instead of the whole scene.
        from tokensafe.format_parsers.game_assets import GameAssetSlicer
        game_kind = GameAssetSlicer.detect(path)
        if game_kind and start_line is None and end_line is None:
            sliced_game, ginfo = GameAssetSlicer.slice_file(os.path.abspath(path), symbol or "")
            if sliced_game:
                orig_t = st.st_size // 4
                sliced_t = count_tokens(sliced_game)
                tracker.record_event(
                    session_id=_mcp_session_id(),
                    event_type="GAME_ASSET_SLICE",
                    original_tokens=orig_t,
                    optimized_tokens=sliced_t,
                    details={"kind": game_kind, "mode": ginfo.get("mode"),
                             "target": (symbol or "")[:120]}
                )
                return {"content": [{"type": "text", "text": sliced_game}]}

        # Heavy declarative schema files (OpenAPI/Swagger/Prisma/GraphQL/SQL DDL):
        # generic AST skeletonization does not apply — route to the schema slicer.
        # `symbol` carries the target (a spec path, model, type or table); an empty
        # symbol yields a compact overview instead of a 20k-50k token dump.
        schema_kind = SchemaSlicer.detect(os.path.abspath(path))
        if schema_kind and start_line is None and end_line is None:
            sliced, sinfo = SchemaSlicer.slice_file(os.path.abspath(path), target=(symbol or ""))
            if sliced:
                orig_t = st.st_size // 4
                sliced_t = count_tokens(sliced)
                tracker.record_event(
                    session_id=_mcp_session_id(),
                    event_type="SCHEMA_SLICE",
                    original_tokens=orig_t,
                    optimized_tokens=sliced_t,
                    details={"kind": sinfo.get("kind"), "mode": sinfo.get("mode"), "target": (symbol or "")[:120]}
                )
                header = f"// [TokenSafe Schema Slice: {sinfo.get('kind')} | mode={sinfo.get('mode')} | target='{(symbol or '')[:80]}']\n"
                return {"content": [{"type": "text", "text": header + sliced}]}

        # Community 500k quota reached: soft-degrade to bounded raw read (disable Graph/AST/Pointer/Team Cache)
        if is_quota_exceeded:
            if start_line is not None or end_line is not None:
                raw_chunk, err = _read_line_slice(path, start_line, end_line)
                if err:
                    return _fallback_error("smart_read_file", err)
            else:
                cap = 250
                raw_lines: List[str] = []
                total_seen = 0
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    for idx, line in enumerate(f, 1):
                        total_seen = idx
                        if idx <= cap:
                            raw_lines.append(line)
                raw_chunk = "".join(raw_lines)
                if total_seen > cap:
                    raw_chunk += f"\n// [TokenSafe {_tier_quota_limit_msg(quota)} Showing raw lines 1-{cap} of {total_seen}. AST/graph slicing & pointer dedup are paused.]\n"
            banner = _quota_banner_if_due(quota, tracker, _mcp_session_id())
            return {"content": [{"type": "text", "text": banner + (raw_chunk or "")}]}

        abs_path = _read_cache_key(path)
        sym_clean = (symbol or "").strip()
        cache_sym = f"{sym_clean}@{eff_dep_mode}" if (sym_clean and eff_dep_mode != "signature") else sym_clean

        if start_line is None and end_line is None:
            cur_hash = AgentFirewall._file_content_hash(abs_path)
            with _DELIVERED_LOCK:
                _ensure_delivered_loaded()
                delivered = _IN_PROCESS_DELIVERED.get((abs_path, sym_clean, eff_dep_mode))
                already_here = bool(delivered and cur_hash and delivered == (cur_hash, _EPOCH_GEN))
            allow_pointer = (not force_full) and _client_supports_pointers() and already_here
            is_hit, cached_text, saved_dedup = AgentFirewall.check_cache(
                _mcp_session_id(),
                abs_path,
                symbol=cache_sym,
                tracker=tracker,
                allow_pointer=allow_pointer,
            )
            if is_hit and cached_text:
                if cur_hash and not already_here:
                    _remember_delivered(abs_path, sym_clean, eff_dep_mode, cur_hash)
                return {"content": [{"type": "text", "text": cached_text}]}

        # Check loop detector (skip when force_full explicitly recovers from a pointer)
        if not force_full:
            is_loop, repeats, msg = LoopDetector.check_loop(_mcp_session_id(), "smart_read_file", args)
            if is_loop:
                return {"isError": True, "content": [{"type": "text", "text": f"⚠️ {msg}"}]}

        # OUMV-first on a supported stack with a live bridge: a compact brief
        # replaces a whole-file/symbol read. Ranged, delta, quota and special
        # reducers returned above; a cold graph is left to TokenSafe.
        if (_oumv_primary_mode() != "off" and not force_full
                and start_line is None and end_line is None
                and inc_deps and eff_dep_mode == "signature"
                and abs_path and os.path.isfile(abs_path)
                and os.path.getsize(abs_path) <= 512 * 1024):
            oumv_ws = _oumv_workspace_from_args(args)
            read_mode = _oumv_read_mode()
            supported = _oumv_supported_path(oumv_ws, abs_path)
            live_bridge = _oumv_live(oumv_ws) if supported else False
            warm = _oumv_graph_warm(oumv_ws) if supported else False
            may_delegate = supported and read_mode != "off" and (
                (read_mode == "live" and live_bridge) or (read_mode == "static" and warm))
            if may_delegate:
                if not _oumv_graph_warm(oumv_ws):
                    _oumv_warm_async(oumv_ws)
                else:
                    try:
                        rel_path = os.path.relpath(os.path.realpath(abs_path), os.path.realpath(oumv_ws))
                    except Exception:
                        rel_path = os.path.basename(abs_path)
                    brief_text = _oumv_brief_text(oumv_ws, rel_path, sym_clean)
                    if brief_text:
                        try:
                            with open(abs_path, "r", encoding="utf-8", errors="replace") as _raw_handle:
                                raw_tokens = count_tokens(_raw_handle.read())
                        except Exception:
                            raw_tokens = max(1, os.path.getsize(abs_path) // 4)
                        brief_tokens = count_tokens(brief_text)
                        _oumv_record_delegated(
                            tracker, "brief", rel_path, raw_tokens, brief_tokens,
                            provenance="live" if live_bridge else "static")
                        return {"content": [{"type": "text", "text":
                            f"// [TS: oumv brief {rel_path}]\n{brief_text}"}], "_oumv_delegated": True}

        # Explicit line range (handles single-bound start_line or end_line as well as both)
        if start_line is not None or end_line is not None:
            if not force_full and not sym_clean:
                deduped = _slice_dedup_response(path, start_line, end_line)
                if deduped is not None:
                    return {"content": [{"type": "text", "text": deduped}]}
            content, err = _read_line_slice(path, start_line, end_line)
            if err:
                example = {"path": path, "start_line": 1, "end_line": 80}
                if (
                    isinstance(start_line, int) and isinstance(end_line, int)
                    and end_line > 0 and start_line > end_line
                ):
                    # The caller's own bounds, in order (v5.8.0): "lines 1-80" sent a
                    # start=200/end=100 request nowhere near what it asked for.
                    example = {"path": path, "start_line": end_line, "end_line": start_line}
                return _input_error(
                    "smart_read_file",
                    err,
                    fix="adjust start_line/end_line to valid 1-based bounds within the file (start_line <= end_line)",
                    example=example,
                )
            requested_lines = (content or "").splitlines()
            slice_first = start_line if start_line is not None else 1
            requested_last = slice_first + len(requested_lines) - 1 if requested_lines else max(1, slice_first - 1)
            prefetch_block = ""
            if not sym_clean or eff_dep_mode == "full":
                prefetch_block, _ = DependencyPrefetcher.prefetch_for_file(path)
            # One response, filled from the top and cut at the end (v5.8.0): 51
            # ranged reads in the 2026-12-04 transcripts came back as 20 head +
            # 15 tail lines with a hole in the middle. The prelude goes first.
            range_hash = ""
            if _wire_bytes(content or "") > _RESPONSE_BUDGET_BYTES:
                try:
                    from tokensafe.stash import stash_block
                    _hash8, _ = stash_block(content or "", source="range_continuation")
                    range_hash = _hash8 or ""
                except Exception:
                    range_hash = ""
            prefetch_block, page_text, cut = _page_range_slice(
                prefetch_block, os.path.basename(path), slice_first, content or "", range_hash
            )
            slice_last = cut - 1 if cut else requested_last
            # Only the delivered lines count as read: hunk auto-scoping and the
            # slice dedup must not trust a line the caller never saw.
            _remember_read_window(path, slice_first, slice_last)
            range_label = f"{slice_first}-{slice_last}" if requested_lines else str(slice_first)
            continuation = ""
            if cut:
                continuation = _slice_continuation(cut, requested_last, range_hash)
            delivered = (
                (prefetch_block or "")
                + f"// [TOCP Raw Slice: lines {range_label} of {os.path.basename(path)}]\n"
                + page_text
                + continuation
            )
            if continuation and _wire_bytes(delivered) > _RESPONSE_BUDGET_BYTES:
                # The expand hash is a bonus; the response budget is hard.
                continuation = _slice_continuation(cut, requested_last)
                delivered = (
                    (prefetch_block or "")
                    + f"// [TOCP Raw Slice: lines {range_label} of {os.path.basename(path)}]\n"
                    + page_text
                    + continuation
                )
            # A requested line range is a read, not an optimization: the caller already
            # knew what it wanted and any agent does the same with offset/limit. Charging
            # the whole file as the counterfactual credited 257k tokens to a 30-line read
            # of a 29k-line file (measured in the lifetime aggregate) and hid regressions.
            delivered_tokens = count_tokens(delivered)
            tracker.record_event(
                session_id=_mcp_session_id(),
                event_type="RAW_SLICE",
                original_tokens=delivered_tokens,
                optimized_tokens=delivered_tokens,
                details={"file": os.path.basename(path), "lines": range_label,
                         "symbol": sym_clean[:120], "counterfactual": "same_range",
                         "paged": bool(cut)}
            )
            return {"content": [{"type": "text", "text": delivered}]}

        if symbol:
            # Resolve the symbol against this file's declarations *before* skeletonizing.
            # A miss used to fall through to a whole-file skeleton whose header claimed
            # "Full body" — the caller then re-read the file anyway (measured in the
            # OUMV agent matrix: smart_read_file saved zero read tokens).
            scope_plan = None
            raw_for_scope = ""
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as _sf:
                    raw_for_scope = _sf.read()
                graph_for_scope, rel_for_scope = _graph_for_read(path)
                scope_plan = _symbol_scope(graph_for_scope, rel_for_scope, symbol, raw_for_scope)
            except Exception:
                scope_plan = None
            if scope_plan and scope_plan["status"] in ("body_here", "absent"):
                anchored = _render_symbol_scope_miss(scope_plan, path, symbol, raw_for_scope)
                _remember_rendered_windows(path, anchored)
                tracker.record_event(
                    session_id=_mcp_session_id(),
                    event_type="SYMBOL_TEXT_ANCHOR",
                    original_tokens=count_tokens(raw_for_scope),
                    optimized_tokens=count_tokens(anchored),
                    details={
                        "file": os.path.basename(path),
                        "symbol": symbol,
                        "resolution": scope_plan["status"],
                        "hits": len(scope_plan["hit_lines"]),
                        "enclosing": (scope_plan["enclosing"] or ("", 0, 0))[0],
                    }
                )
                return {"content": [{"type": "text", "text": anchored}]}

            # Team pre-warm hit: a teammate already skeletonized this symbol
            team_skel = _team_skeleton_lookup(path, symbol, dep_mode=eff_dep_mode)
            if team_skel:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    raw_code = f.read()
                orig_t = count_tokens(raw_code)
                skel_t = count_tokens(team_skel)
                tracker.record_event(
                    session_id=_mcp_session_id(),
                    event_type="TEAM_CACHE_HIT",
                    original_tokens=orig_t,
                    optimized_tokens=skel_t,
                    details={"file": os.path.basename(path), "symbol": symbol, "dep_mode": eff_dep_mode, "source": "team_cache"}
                )
                prefetch_block = ""
                if eff_dep_mode == "full":
                    prefetch_block, _ = DependencyPrefetcher.prefetch_for_file(path)
                header = f"// [TokenSafe Team-Cached Skeleton for '{symbol}' | shared by a teammate]\n"
                _remember_symbol_window(path, symbol)
                return {"content": [{"type": "text", "text": (prefetch_block or "") + header + team_skel}]}

            try:
                graph, rel_path = _graph_for_read(path)
                graph_skel = graph.graph_guided_skeletonize(
                    path,
                    target_symbol=symbol,
                    include_deps=inc_deps,
                    dep_mode=eff_dep_mode,
                    collapse_imports=(eff_dep_mode != "full"),
                )
                if graph_skel:
                    with open(path, "r", encoding="utf-8", errors="replace") as f:
                        raw_code = f.read()
                    orig_t = count_tokens(raw_code)
                    skel_t = count_tokens(graph_skel)
                    saved = max(0, orig_t - skel_t)
                    tracker.record_event(
                        session_id=_mcp_session_id(),
                        event_type="GRAPH_SKELETON",
                        original_tokens=orig_t,
                        optimized_tokens=skel_t,
                        details={
                            "file": os.path.basename(path),
                            "symbol": symbol,
                            "saved_tokens": saved,
                            "include_deps": inc_deps,
                            "dep_mode": eff_dep_mode,
                        }
                    )
                    if not inc_deps:
                        dep_label = "Surgical single-symbol isolation"
                    elif eff_dep_mode == "full":
                        dep_label = "Full body + 1-hop dependencies"
                    else:
                        dep_label = "Full body + 1-hop signature deps"
                    # Never claim a body the renderer did not keep: the audit
                    # measured "Full body" on answers that had none.
                    _missing = _declaration_missing_note(path, symbol, graph_skel)
                    if _missing:
                        dep_label = _missing
                    header = f"// [TokenSafe Graph-Guided Skeleton for '{symbol}' | {dep_label}]\n"
                    _team_skeleton_prewarm(path, symbol, graph_skel, saved, dep_mode=eff_dep_mode)
                    prefetch_block = ""
                    if eff_dep_mode == "full":
                        prefetch_block, _ = DependencyPrefetcher.prefetch_for_file(path)
                    _remember_symbol_window(path, symbol)
                    return {"content": [{"type": "text", "text": (prefetch_block or "") + header + graph_skel}]}
            except Exception:
                pass

            overwrite, metrics = ToolSlicer.optimize_read_file({"Path": path}, context_hint=symbol)
            if overwrite:
                s_line = overwrite["StartLine"]
                e_line = overwrite["EndLine"]
                content, _ = _read_line_slice(path, s_line, e_line)
                prefetch_block = ""
                if eff_dep_mode == "full":
                    prefetch_block, _ = DependencyPrefetcher.prefetch_for_file(path)
                header = f"// [TOCP Targeted Window: lines {s_line}-{e_line} for '{symbol}']\n"
                _remember_read_window(path, s_line, e_line)
                return {"content": [{"type": "text", "text": (prefetch_block or "") + header + (content or "")}]}

        # AST skeleton or bounded raw, rendered by the same helper `oumv observe`
        # uses to seed the read cache — one renderer means a pointer always refers
        # to text the model actually received.
        content, orig_t, skel_t, source = _default_read_text(path)
        if source == "skeleton" and orig_t > skel_t:
            tracker.record_event(
                session_id=_mcp_session_id(),
                event_type="AST_SKELETON",
                original_tokens=orig_t,
                optimized_tokens=skel_t,
                details={"target_file": os.path.basename(path), "saved_tokens": orig_t - skel_t}
            )
        return {"content": [{"type": "text", "text": content}]}

    elif name == "smart_bundle":
        targets = args.get("targets")
        if not isinstance(targets, list) or not targets:
            return _input_error(
                "smart_read_file",
                "missing required 'targets' array of {path, symbol} objects",
                fix="pass a non-empty `targets` list of {path, symbol} objects",
                example={"targets": [{"path": "src/a.py", "symbol": "Foo"}]},
            )
        if len(targets) > 8:
            return _input_error(
                "smart_read_file",
                "too many targets (max 8)",
                fix="split `targets` into batches of at most 8 items",
            )
        if is_quota_exceeded:
            LicenseManager.should_emit_quota_banner(tracker, session_id=_mcp_session_id(), every_n_turns=5)
            return _quota_paused_result("smart_read_file (targets)", quota, "smart_bundle")

        inc_deps, _eff_dep_mode = _resolve_dep_mode(args)
        max_tokens = _safe_int(os.environ.get("TOKENSAFE_BUNDLE_MAX_TOKENS"), 6000, lo=1000, hi=50000)

        active_ws = _workspace_root()
        # `root`/`cwd` were ignored here: a relative target joined the session
        # root (possibly another repo) and then the process cwd (`/` for a
        # GUI-spawned server), answering "File(s) not found: /pkg/x.py".
        explicit_root = args.get("root") or args.get("cwd")
        bundle_bases = [explicit_root, active_ws]
        by_file: Dict[str, List[str]] = {}
        unresolved: List[str] = []
        for t in targets:
            if not isinstance(t, dict) or not str(t.get("path") or "").strip():
                return _input_error(
                    "smart_read_file",
                    "each target must be {path: str, symbol?: str}",
                    fix="ensure every item in `targets` is an object with a non-empty `path`",
                    example={"targets": [{"path": "src/a.py", "symbol": "Foo"}]},
                )
            raw_p = str(t["path"]).strip()
            if os.path.isabs(raw_p):
                target_p = os.path.abspath(raw_p)
            else:
                resolved_p, _meta_info, _resolve_err = resolve_input_path(
                    raw_p, base=bundle_bases, mode="read", must_exist=True
                )
                if not resolved_p:
                    unresolved.append(raw_p)
                    continue
                target_p = resolved_p
            if is_plugin_or_system_dir(target_p):
                return _input_error(
                    "smart_read_file",
                    f"refusing to read from system root or plugin dir '{raw_p}'",
                    fix="pass project file paths inside your workspace",
                )
            by_file.setdefault(target_p, []).append(str(t.get("symbol") or "").strip())

        missing = unresolved + [p for p in by_file if not os.path.isfile(p)]
        if missing:
            base_note = next(
                (b for b in bundle_bases if b and os.path.dirname(os.path.abspath(str(b))) != os.path.abspath(str(b))),
                None,
            )
            where = (
                f" (relative paths resolved against '{os.path.abspath(str(base_note))}')"
                if unresolved and base_note
                else (" (no root: pass 'root' or 'cwd' with repo-relative paths)" if unresolved else "")
            )
            return {"isError": True, "content": [{"type": "text", "text": f"File(s) not found: {', '.join(missing)}{where}"}]}

        bundle_max_bytes = 512 * 1024
        file_sections: List[Tuple[str, str, List[str]]] = []  # (abs_path, skeleton, import_lines)
        dep_lines: List[str] = []
        seen_dep_lines: set = set()
        orig_tokens_est = 0

        _imp_line_re = re.compile(r"^\s*(?:import\s|from\s+\S+\s+import\b|use\s|using\s|#include|require(?:_relative)?\s|extern crate\s).*$", re.MULTILINE)

        for p, symbols in by_file.items():
            try:
                st_b = os.stat(p)
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    code = f.read(bundle_max_bytes)
            except OSError as e:
                return _fallback_error("smart_bundle", f"cannot read {p}: {e}")
            orig_tokens_est += max(200, st_b.st_size // 4)
            ext = os.path.splitext(p)[1].lower()
            keep = {s for s in symbols if s} or None
            skel = Skeletonizer.skeletonize_code(code, ext, keep_symbols=keep)
            imp_lines = sorted({m.group(0).strip() for m in _imp_line_re.finditer(skel)})
            file_sections.append((p, skel, imp_lines))

            if inc_deps and keep:
                try:
                    graph, rel = _graph_for_read(p)
                    if graph and rel:
                        with graph.snapshot():
                            for sym in keep:
                                # A class target's call edges live on its methods:
                                # resolve every qual key under the target symbol.
                                keys = [k for k in graph.symbols if k == f"{rel}::{sym}" or k.startswith(f"{rel}::{sym}::")]
                                for key in keys[:12]:
                                    qual = key[len(rel) + 2:]
                                    nb = graph.get_neighborhood(qual, target_file=rel)
                                    for dep_key in sorted(nb.get("one_hop", [])):
                                        dep_sym = graph.symbols.get(dep_key)
                                        if not dep_sym:
                                            continue
                                        line = f"  {qual} -> {dep_key.split('::', 1)[-1]}: {dep_sym.signature.strip()[:160]}"
                                        if line not in seen_dep_lines:
                                            seen_dep_lines.add(line)
                                            dep_lines.append(line)
                except Exception:
                    pass

        # Shared imports: lines present in 2+ files are emitted once
        from collections import Counter
        imp_counter = Counter()
        for _p, _skel, imps in file_sections:
            imp_counter.update(set(imps))
        shared = sorted({ln for ln, cnt in imp_counter.items() if cnt >= 2 and len(ln) > 4})

        parts: List[str] = []
        if shared:
            parts.append("// [Shared imports — deduplicated across files]")
            parts.extend(f"  {ln}" for ln in shared[:40])
        for p, skel, imps in file_sections:
            body = skel
            if shared:
                body = "\n".join(ln for ln in body.splitlines() if ln.strip() not in shared)
            parts.append(f"\n// ===== {os.path.basename(p)} ({len(by_file[p])} symbol target(s)) =====")
            parts.append(body)
        if dep_lines:
            parts.append("\n// [Merged 1-hop dependency signatures (deduplicated)]")
            parts.extend(dep_lines)
        bundle = "\n".join(parts)

        bundle_t = count_tokens(bundle)
        if bundle_t > max_tokens and dep_lines:
            # Graceful degradation: drop the merged dependency signatures first
            deps_idx = bundle.find("\n// [Merged 1-hop dependency signatures")
            if deps_idx > 0:
                bundle = bundle[:deps_idx] + (
                    f"\n// [TokenSafe smart_bundle: dependency signatures omitted (output cap {max_tokens} tokens)"
                    " — narrow the 'targets' list for deeper detail.]"
                )
            bundle_t = count_tokens(bundle)
        if bundle_t > max_tokens:
            bundle += f"\n// [TokenSafe smart_bundle: output exceeds the {max_tokens}-token cap — narrow the 'targets' list.]"

        tracker.record_event(
            session_id=_mcp_session_id(),
            event_type="BUNDLE",
            original_tokens=min(orig_tokens_est, 200000),
            optimized_tokens=bundle_t,
            details={"files": len(by_file), "targets": len(targets), "shared_imports": len(shared), "dep_lines": len(dep_lines)}
        )
        return {"content": [{"type": "text", "text": bundle}]}

    elif name == "compress_prompt":
        # `code`/`command` are documented inputs of this action but were never
        # read: a caller asking to compress source got the empty PASS_THROUGH
        # payload, which reads like "nothing to save" (2026-12-11 audit).
        prompt = str(
            args.get("prompt") or args.get("code") or args.get("command")
            or args.get("text") or ""
        )
        if not prompt.strip():
            return _input_error(
                "run_helper",
                "compress needs text: pass `prompt` (a request) or `code` (source/tool output)",
                fix="pass the text to compact, e.g. prompt='refactor the cart module and run the tests'",
                example={"action": "compress", "prompt": "refactor the cart module and run the tests"},
            )
        if is_quota_exceeded:
            emit_warn = LicenseManager.should_emit_quota_banner(tracker, session_id=_mcp_session_id(), every_n_turns=5)
            payload = {
                "original_text": prompt,
                "compact_text": prompt,
                "saved_tokens": 0,
                "tier": "QUOTA_EXCEEDED",
                "quota_exceeded": True,
                "warning": quota.get("warning") if emit_warn else _tier_quota_limit_msg(quota),
            }
            return {"content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}]}
        res = PromptCompactor.compact(prompt, enable_distill=True)
        return {"content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}]}

    elif name == "context_budget":
        model = str(args.get("model") or "")
        window_tokens = args.get("window_tokens")
        session_id = str(args.get("session_id") or _mcp_session_id())
        transcript_path = str(args.get("transcript_path") or "")
        host_agent = _host_agent_hint()
        conversation_id = _HOST_CONVERSATION.get()[0]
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
            if os.path.isdir(transcript_path):
                transcript_note = (f"transcript_path '{transcript_path}' is a directory; "
                                   "pass the transcript file")
                transcript_path = ""
            elif not os.path.isfile(transcript_path):
                transcript_note = (f"transcript_path '{transcript_path}' does not exist; "
                                   "measurement falls back to instrumented events")
                transcript_path = ""
        # Only the ZCode host may auto-discover a rollout. Every other host
        # gets a measurement only from its own conversation transcript.
        discover = bool(host_agent == "zcode" and not transcript_path)
        budget = ContextBudget.estimate(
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
        quality = _quality_score_for_budget(budget)
        budget["quality_score"] = quality or {
            "status": "warming",
            "note": "the full environment audit is running in the background; call budget again in a few seconds",
        }
        return {"content": [{"type": "text", "text": json.dumps(budget, indent=2, ensure_ascii=False)}]}

    elif name == "compact_conversation":
        transcript_path = args.get("transcript_path", "")
        try:
            invocation_num = max(3, int(args.get("invocation_num", 3) or 3))
        except (TypeError, ValueError):
            invocation_num = 3
        if not transcript_path or not os.path.exists(transcript_path):
            return {"isError": True, "content": [{"type": "text", "text": f"Transcript not found: {transcript_path}"}]}
        if is_quota_exceeded:
            LicenseManager.should_emit_quota_banner(tracker, session_id=_mcp_session_id(), every_n_turns=5)
            return {"content": [{"type": "text", "text": json.dumps({
                "compactable": False,
                "quota_exceeded": True,
                "monthly_saved": quota.get("monthly_saved"),
                "monthly_limit": quota.get("monthly_limit"),
                "reason": quota.get("warning"),
            }, indent=2, ensure_ascii=False)}]}
        ledger, orig_t, folded_t, stats = HistoryCompactor.fold_transcript(transcript_path, invocation_num)
        if not ledger:
            return {"content": [{"type": "text", "text": json.dumps({
                "compactable": False,
                "reason": "Transcript too short to fold (needs >= 4 steps and >= 1000 history tokens)"
            }, indent=2)}]}
        _bump_delivered_epoch()
        saved = max(0, orig_t - folded_t)
        # Incremental metrics guard (same policy as the PreInvocation hook):
        # repeated compaction of the SAME transcript must not re-record the
        # full history mass — count only the delta since the last fold.
        prev_event = tracker.get_last_event(_mcp_session_id(), "HISTORY_FOLD")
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
                session_id=_mcp_session_id(),
                event_type="HISTORY_FOLD",
                original_tokens=folded_t,
                optimized_tokens=folded_t,
                details={"mode": "manual_compact_conversation", "turns": invocation_num,
                         "transcript_path": transcript_path, "total_accum_orig": orig_t,
                         "history_tokens": inc_orig, "injected": True, **stats}
            )
        digest_dict = stats.get("orientation_digest") or {}
        return {"content": [{"type": "text", "text": json.dumps({
            "compactable": True,
            "ledger": ledger,
            "orientation_digest": digest_dict,
            "original_tokens": orig_t,
            "folded_tokens": folded_t,
            "saved_tokens": saved,
            "note": "Inject this ledger and 3-line orientation digest as a system message to resume flow instantly.",
            "stats": stats
        }, indent=2, ensure_ascii=False)}]}

    elif name == "dict_catalog":
        # String-catalog audit (lint/coverage/show/apply): the deterministic
        # alternative to reading 18 catalog files per locale.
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
        explicit_root = args.get("root") or args.get("cwd") or args.get("path") or flags.get("root")
        root = str(explicit_root or safe_getcwd())
        messages_dir = _dict.resolve_messages_dir(root)
        tried = [root]
        if not messages_dir and not explicit_root:
            # The server cwd is often the installed package, not the project.
            # Retry once in the repo of the current turn (as a 0-match search does).
            fallback = _recent_hook_workspace(exclude=root)
            if fallback:
                tried.append(fallback)
                messages_dir = _dict.resolve_messages_dir(fallback)
                root = fallback
        if not messages_dir:
            return _dict_error(
                f"no message catalog found under: {', '.join(tried)}. "
                "Pass the project: run_helper(action='dict', command='lint --locale <l>', root='<project>')"
            )
        try:
            text, payload = _dict.run_command(messages_dir, sub, flags)
        except ValueError as exc:
            return _dict_error(str(exc))
        except Exception as exc:
            return _dict_error(f"failed: {type(exc).__name__}: {exc}")

        # Measured: the catalog bytes the agent did not have to read.
        locale = flags.get("locale", "")
        if sub in ("lint", "coverage") and locale:
            try:
                catalog = _dict.load_locale(messages_dir, locale)
                orig_t = sum(count_tokens(text_part) for text_part in catalog.texts.values())
                opt_t = count_tokens(text)
                if orig_t > opt_t:
                    tracker.record_event(
                        session_id=_mcp_session_id(),
                        event_type="STRING_CATALOG_LINT",
                        original_tokens=orig_t,
                        optimized_tokens=opt_t,
                        details={"locale": locale, "command": sub},
                        measurement="estimated",
                    )
            except Exception:
                pass
        if flags.get("json"):
            return {"content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}]}
        return {"content": [{"type": "text", "text": text}]}

    elif name == "sanitize_command":
        cmd = args.get("command") or args.get("cmd") or args.get("c") or ""
        # Step 1: TokenSafe Guard security inspection
        guard_res = TokenSafeGuard.inspect_command(cmd)
        if guard_res.blocked:
            tracker.record_event(
                session_id=_mcp_session_id(),
                event_type=f"GUARD_{guard_res.check_name}",
                original_tokens=count_tokens(cmd),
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
            return {"content": [{"type": "text", "text": json.dumps(result, indent=2)}]}

        # Step 2: Command sanitization (paused at Community 500k quota while Security Guard stays active)
        if is_quota_exceeded:
            emit_note = LicenseManager.should_emit_quota_banner(tracker, session_id=_mcp_session_id(), every_n_turns=5)
            result = {
                "original_command": cmd,
                "sanitized_command": cmd,
                "blocked": False,
                "tokens_saved": 0,
                "quota_exceeded": True,
                "reason": quota.get("warning") if emit_note else _tier_quota_limit_msg(quota),
            }
            if guard_res.warning_only:
                result["warning"] = guard_res.reason
            return {"content": [{"type": "text", "text": json.dumps(result, indent=2)}]}

        new_cmd, saved, reason = CommandSanitizer.sanitize(cmd, cwd=args.get("cwd") or None)
        result = {
            "original_command": cmd,
            "sanitized_command": new_cmd or cmd,
            "blocked": False,
            "tokens_saved": saved,
            "reason": reason or "No modification needed"
        }
        if guard_res.warning_only:
            result["warning"] = guard_res.reason
        return {"content": [{"type": "text", "text": json.dumps(result, indent=2)}]}

    elif name == "guard_inspect":
        cmd = args.get("command") or args.get("cmd") or args.get("c")
        code = args.get("code") or args.get("snippet")
        file_path = args.get("file_path") or args.get("path") or args.get("file") or ""

        results = []
        if cmd is not None:
            c_res = TokenSafeGuard.inspect_command(cmd)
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
                    session_id=_mcp_session_id(),
                    event_type=f"GUARD_{c_res.check_name}",
                    original_tokens=count_tokens(cmd),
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
                        if re.search(pat, cmd):
                            hit = ("SECRET", "Blocked: command contains a hardcoded secret", True)
                            break
                    if hit is None:
                        for pat in _DESTRUCTIVE_PATTERNS:
                            if re.search(pat, cmd):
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
                            session_id=_mcp_session_id(),
                            event_type=f"GUARD_{hit[0]}",
                            original_tokens=count_tokens(cmd),
                            optimized_tokens=0,
                            details={"cmd": cmd[:100], "reason": hit[1]}
                        )
                    else:
                        # Advisory tier: infinite streams and TLS bypass never
                        # block an inspection, and inspections write no events.
                        advisory = None
                        for pat in _INFINITE_PATTERNS:
                            if re.search(pat, cmd):
                                advisory = ("INFINITE_STREAM", "Command never terminates on its own (follow/streaming) — run it in the background or confirm intent")
                                break
                        if advisory is None:
                            for pat in _TLS_BYPASS_PATTERNS:
                                if re.search(pat, cmd):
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
                except Exception:
                    pass

        if code is not None:
            w_res = TokenSafeGuard.inspect_file_write(file_path, code)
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
                    session_id=_mcp_session_id(),
                    event_type=f"GUARD_{w_res.check_name}",
                    original_tokens=count_tokens(code),
                    optimized_tokens=0,
                    details={"target_file": os.path.basename(file_path) if file_path else "unknown", "reason": w_res.reason}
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
        return {"content": [{"type": "text", "text": json.dumps(payload, indent=2)}]}

    elif name == "slice_diff":
        raw_diff = args.get("diff", "")
        if is_quota_exceeded:
            banner = _quota_banner_if_due(quota, tracker, _mcp_session_id())
            return {"content": [{"type": "text", "text": banner + raw_diff}]}
        max_ctx = _safe_int(args.get("max_context"), 2, lo=0, hi=50)
        sliced, orig_t, opt_t = DiffSlicer.slice_diff(raw_diff, max_context_lines=max_ctx)
        saved = max(0, orig_t - opt_t)
        if saved > 0:
            tracker.record_event(
                session_id=_mcp_session_id(),
                event_type="DIFF_SLICER",
                original_tokens=orig_t,
                optimized_tokens=opt_t,
                details={"saved_tokens": saved, "max_context": max_ctx}
            )
        return {"content": [{"type": "text", "text": sliced}]}

    elif name == "get_token_savings_metrics":
        dashboard = Dashboard(tracker)
        text = dashboard.render_markdown()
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
                text += (f"- {cost['unpriced_tokens']:,} tokens on models without a published price "
                         f"(left unpriced on purpose)\n")
            text += f"- price snapshot {cost['pricing_snapshot']}\n"
        return {"content": [{"type": "text", "text": text}]}

    elif name == "get_turn_savings":
        # Compact footer source: three numbers, no dashboard payload. An explicit
        # root wins over the server cwd (multi-repo windows share one process);
        # get_turn_summary falls back to the newest recent TURN_START and labels it.
        explicit_root = str(args.get("root") or args.get("project_path") or "").strip()
        turn_root = explicit_root or _workspace_root()
        turn_conv, turn_exact = _HOST_CONVERSATION.get()
        turn = tracker.get_turn_summary(
            root=turn_root, session_id=_mcp_session_id(), conversation_id=turn_conv,
            bound_exact=turn_exact, binding_reason=_HOST_BINDING_REASON.get(),
        )
        turn["runtime"] = _runtime_identity()
        try:
            from tokensafe.transcript_recall import lookup_session
            from tokensafe.transcript_analyzer import usage_from_transcript
            info = lookup_session(turn_conv) or {}
            ctx = usage_from_transcript(str(info.get("path") or ""))
            if ctx:
                try:
                    from tokensafe.governor import ContextBudget as _ContextBudget
                    agent_hint = str(info.get("agent") or _host_agent_hint() or "")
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
        except Exception:
            pass
        # Zero-value marker for the Stop audit: this turn did call the footer
        # tool. Excluded from the turn aggregation (see get_turn_summary), so
        # it cannot change the numbers the footer just returned.
        try:
            if turn_conv:
                tracker.record_event(
                    session_id=_mcp_session_id(),
                    event_type="FOOTER_SERVED",
                    original_tokens=0,
                    optimized_tokens=0,
                    details={"action": "turn"},
                    measurement="estimated",
                    conversation_id=turn_conv,
                )
        except Exception:
            pass
        return {"content": [{"type": "text", "text": json.dumps(turn, indent=2, ensure_ascii=False)}]}

    elif name == "get_import_neighborhood":
        target_abs, err = _resolve_project_root(args)
        if err or not target_abs:
            return {
                "isError": True,
                "content": [{"type": "text", "text": err or "Error: Invalid project_path."}]
            }
        target_file = str(args.get("path") or args.get("file_path") or "").strip()
        if not target_file:
            return _input_error(
                "repo_map",
                "importers needs `path` (the file to inspect)",
                fix="pass `path` pointing to a repository file",
                example={"view": "importers", "path": "src/index.ts"},
            )
        graph = GraphEngine.get_instance(target_abs)
        limit = args.get("limit")
        try:
            limit = int(limit) if limit is not None else 40
        except (TypeError, ValueError):
            limit = 40
        payload = graph.get_import_neighborhood(target_file, limit=limit)
        payload["project_root"] = graph.root_dir
        return {"content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}]}

    elif name == "get_architecture_graph":
        target_abs, err = _resolve_project_root(args)
        if err or not target_abs:
            return {
                "isError": True,
                "content": [{"type": "text", "text": err or "Error: Invalid project_path."}]
            }
        if is_quota_exceeded:
            LicenseManager.should_emit_quota_banner(tracker, session_id=_mcp_session_id(), every_n_turns=5)
            return {"content": [{"type": "text", "text": json.dumps({
                "quota_exceeded": True,
                "monthly_saved": quota.get("monthly_saved"),
                "monthly_limit": quota.get("monthly_limit"),
                "fallback": "Use free list_dir / scoped_search or activate a Solo/Team license: tokensafe activate <key>",
                "warning": quota.get("warning"),
            }, indent=2, ensure_ascii=False)}]}
        topo_tokens = 250

        # Shared Team Symbol Index: look the repo up *before* indexing it. The
        # fingerprint is a tree digest, so this walk is far cheaper than building
        # the AST graph and the saving is real rather than reported after the fact.
        fp = _repo_fingerprint_from_root(target_abs)
        team_cached = None
        # §6 heuristic: a warm local graph answers for free, so the L3 prefetch
        # would only add latency. Cold roots still get the cross-machine index.
        if not GraphEngine.is_warm(target_abs):
            try:
                raw_cached = TeamCache.get("arch_index", fp)
                if raw_cached:
                    team_cached = json.loads(raw_cached)
            except Exception:
                team_cached = None
        if isinstance(team_cached, dict) and team_cached.get("god_nodes") is not None:
            payload = dict(team_cached)
            payload["source"] = "team_symbol_index"
            hit_text = json.dumps(payload, indent=2, ensure_ascii=False)
            hit_original = 20000
            files_hint = int(payload.get("total_files") or 0)
            if files_hint > 0:
                hit_original = min(50000, max(5000, min(80, files_hint) * 600))
            tracker.record_event(
                session_id=_mcp_session_id(),
                event_type="TEAM_CACHE_HIT",
                original_tokens=hit_original,
                optimized_tokens=topo_tokens,
                details={"source": "team_symbol_index"}
            )
            return {"content": [{"type": "text", "text": hit_text}]}

        graph = GraphEngine.get_instance(target_abs)
        # Cap estimated crawl tokens to max 50,000 to prevent runaway spikes on large/root dirs
        capped_files = min(80, len(graph.file_symbols))
        est_crawl_tokens = min(50000, max(5000, capped_files * 600))
        god_nodes = graph.get_god_nodes(7)
        banner = graph.format_topology_banner()
        payload = {
            # Never share the contributor's absolute path: the payload travels to
            # teammates (and through the cache).
            "project": os.path.basename(graph.root_dir),
            "banner": banner,
            "total_files": len(graph.file_symbols),
            "total_symbols": len(graph.symbols),
            "god_nodes": god_nodes
        }
        tracker.record_event(
            session_id=_mcp_session_id(),
            event_type="GRAPH_TOPOLOGY",
            original_tokens=est_crawl_tokens,
            optimized_tokens=topo_tokens,
            details={"hubs_count": len(god_nodes), "indexed_files": len(graph.file_symbols)}
        )
        try:
            TeamCache.put("arch_index", fp, json.dumps(payload, ensure_ascii=False, default=str))
        except Exception:
            pass
        return {"content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}]}

    elif name == "get_api_surface":
        target_abs, err = _resolve_project_root(args)
        if err or not target_abs:
            return {
                "isError": True,
                "content": [{"type": "text", "text": err or "Error: Invalid project_path."}]
            }
        if is_quota_exceeded:
            LicenseManager.should_emit_quota_banner(tracker, session_id=_mcp_session_id(), every_n_turns=5)
            return _quota_paused_result(
                "repo_map (api)", quota, "API surface map generation")
        # Shared Team Symbol Index surface variant (separate key from the graph
        # payload): consult it *before* building the graph. Indexing first made a
        # cold cache hit pay the full crawl it was supposed to avoid.
        fp = _repo_fingerprint_from_root(target_abs) + ":surface"
        team_cached_md = None
        if not GraphEngine.is_warm(target_abs):
            try:
                team_cached_md = TeamCache.get("arch_index", fp)
            except Exception:
                team_cached_md = None
        if team_cached_md:
            tracker.record_event(
                session_id=_mcp_session_id(),
                event_type="TEAM_CACHE_HIT",
                original_tokens=count_tokens(team_cached_md),
                optimized_tokens=count_tokens(team_cached_md),
                details={"source": "team_symbol_index", "type": "API_SURFACE"}
            )
            return {"content": [{"type": "text", "text": team_cached_md}]}

        graph = GraphEngine.get_instance(target_abs)
        # Cap estimated crawl tokens to max 60,000
        capped_files = min(100, len(graph.file_symbols))
        est_orig_tokens = min(60000, max(10000, capped_files * 600))

        surface_md = graph.generate_api_surface()
        surface_tokens = count_tokens(surface_md)
        tracker.record_event(
            session_id=_mcp_session_id(),
            event_type="GRAPH_TOPOLOGY",
            original_tokens=est_orig_tokens,
            optimized_tokens=surface_tokens,
            details={"type": "API_SURFACE", "symbols_count": len(graph.symbols)}
        )
        try:
            TeamCache.put("arch_index", fp, surface_md[:200000])
        except Exception:
            pass
        return {"content": [{"type": "text", "text": surface_md}]}

    elif name == "list_dir":
        path = args.get("path") or args.get("directory") or ""
        # `root` is the same repo-scope argument every other file tool accepts;
        # omitting it here made repo_map(view='tree', root=..., path=...) join a
        # relative path to the server cwd instead of the requested repo.
        explicit_root = (
            args.get("root") or args.get("project_path") or args.get("root_dir")
        )
        if not path and not explicit_root:
            return _input_error(
                "list_dir",
                "missing required 'path' argument",
                fix="pass `path` (or `project_path`/`root`) pointing to a directory",
                example={"path": "."},
            )

        # An explicit project_path is the base for a relative path. Before this,
        # `path` shadowed it and joined to the session workspace, so repo_map
        # view='tree' on a second repo reported "directory not found".
        active_ws = _workspace_root()

        def _abs_candidate(value: str) -> str:
            if os.path.isabs(value):
                return os.path.abspath(value)
            if active_ws and os.path.isdir(os.path.join(active_ws, value)):
                return os.path.abspath(os.path.join(active_ws, value))
            resolved, _meta, _resolve_err = resolve_input_path(
                value, base=active_ws, mode="read", must_exist=False
            )
            return resolved or os.path.abspath(value)

        base_dir = _abs_candidate(str(explicit_root)) if explicit_root else None
        if base_dir and not os.path.isdir(base_dir):
            return _input_error(
                "list_dir",
                f"project_path not found or not a directory: '{explicit_root}'",
                fix="pass an existing directory path in `project_path` or `root`",
                example={"path": ".", "project_path": "/abs/path/to/repo"},
            )

        if not path:
            abs_path = base_dir
        elif os.path.isabs(path):
            abs_path = os.path.abspath(path)
        elif base_dir:
            abs_path = os.path.abspath(os.path.join(base_dir, path))
        else:
            abs_path = _abs_candidate(path)

        if not os.path.isdir(abs_path):
            where = f" (resolved from '{path}' under '{base_dir}')" if base_dir and not os.path.isabs(path) else ""
            return _input_error(
                "list_dir",
                f"directory not found: {abs_path}{where}",
                fix="pass an existing directory in `path` (with `root` if relative to another repo)",
                example={"path": ".", "root": str(base_dir or active_ws or "/abs/repo")},
            )
        if is_plugin_or_system_dir(abs_path):
            return _input_error(
                "list_dir",
                f"refusing to inspect system root or plugin dir '{path}'",
                fix="pass a directory inside your project workspace",
            )
        system_roots = {"/", "/Users", "/home", "/root", os.path.expanduser("~")}
        raw_depth = args.get("depth")
        if raw_depth is not None and not isinstance(raw_depth, bool):
            try:
                if int(raw_depth) < 1:
                    # depth=0/-1 used to be clamped to 1 in silence, so the answer
                    # looked like the request was honoured.
                    return _input_error(
                        "repo_map",
                        f"depth must be >= 1 (got {raw_depth})",
                        fix="pass depth=1 for one level, depth=2 to include files",
                        example={"view": "tree", "depth": 2},
                    )
            except (TypeError, ValueError):
                return _input_error(
                    "repo_map",
                    f"depth must be an integer (got {raw_depth!r})",
                    fix="pass depth=1 for one level, depth=2 to include files",
                    example={"view": "tree", "depth": 2},
                )
        depth = _safe_int(raw_depth, 2, lo=1, hi=4)
        if abs_path in system_roots:
            # Do not walk entire home dir or filesystem root deeply
            depth = 1
        max_entries = _safe_int(args.get("max_entries"), 80, lo=10, hi=150)

        tree_output = build_dir_tree(abs_path, max_depth=depth, max_entries=max_entries)
        try:
            _rm_key = _repo_map_key()
            if (_REPO_MAP_PENDING.pop(_rm_key, "") == "tree"
                    and _rm_key not in _REPO_MAP_GRAPH_SEEN
                    and _rm_key not in _REPO_MAP_HINTED):
                _REPO_MAP_HINTED.add(_rm_key)
                tree_output += ("\n↳ God Nodes: call repo_map(view='graph', project_path=...) "
                                "for the highest-centrality symbols.\n")
                tracker.record_event(
                    session_id=_mcp_session_id(),
                    event_type="REPO_MAP_HINT",
                    original_tokens=0,
                    optimized_tokens=0,
                    details={"view": "tree"},
                )
        except Exception:
            pass
        tree_tokens = count_tokens(tree_output)
        # Estimate equivalent tokens from multiple verbose ls -la calls (at least ~800 tokens)
        est_orig_tokens = tree_tokens * 6  # counterfactual multiplier, labelled estimated; no constant floor
        tracker.record_event(
            session_id=_mcp_session_id(),
            event_type="DIR_LIST",
            original_tokens=est_orig_tokens,
            optimized_tokens=tree_tokens,
            details={"path": os.path.basename(abs_path) or abs_path, "depth": depth, "tokens_saved": est_orig_tokens - tree_tokens}
        )
        return {"content": [{"type": "text", "text": tree_output}]}

    elif name == "scoped_search":
        query_alias_regex = bool(args.get("regex")) and not (
            args.get("query") or args.get("q") or args.get("pattern") or args.get("text")
        )
        query = (args.get("query") or args.get("q") or args.get("pattern")
                 or args.get("text") or args.get("regex") or "")
        if not query:
            return _input_error(
                "scoped_search",
                "missing required 'query' argument",
                fix="pass a non-empty `query` string (or `queries=[...]` for batch search)",
                example={"query": "MySymbol", "scope": "code"},
            )

        raw_scope = str(args.get("scope") or "all").strip()
        raw_path = (args.get("project_path") or args.get("path") or args.get("root_dir")
                    or args.get("directory") or args.get("file_path"))
        active_ws = _workspace_root()

        # `cwd` is the single-mode base as well, not just batch mode: agents editing a
        # repo outside the session workspace pass cwd + a repo-relative path, and
        # anchoring that path to the active workspace used to surface as a bare
        # "Invalid project path" for a directory that exists under cwd.
        raw_cwd = args.get("root") or args.get("cwd")
        if raw_cwd:
            if not os.path.isabs(str(raw_cwd)) and active_ws and os.path.isdir(os.path.join(active_ws, str(raw_cwd))):
                base_dir = os.path.abspath(os.path.join(active_ws, str(raw_cwd)))
            else:
                base_dir = os.path.abspath(str(raw_cwd))
            if not os.path.isdir(base_dir):
                return _input_error(
                    "scoped_search",
                    f"invalid 'cwd': '{raw_cwd}' is not a directory",
                    fix="pass an existing repository root directory in `root`/`cwd`",
                    example={"query": query, "root": active_ws or "/abs/repo"},
                )
        else:
            base_dir = active_ws

        # 1. Resolve base directory safely without scanning plugin or system roots
        single_file: Optional[str] = None
        if raw_path:
            if not os.path.isabs(raw_path):
                # A FILE path used to join `cwd` only when the join was a
                # directory and otherwise fell back to the process cwd, which is
                # `/` for a GUI-spawned server: `tokensafe/x.py` became
                # `/tokensafe/x.py`. Files and directories now resolve the same
                # way: explicit cwd/root, then the session root, never `/`.
                resolved, _meta_info, _resolve_err = resolve_input_path(
                    raw_path, base=[base_dir, active_ws], mode="read", must_exist=True
                )
                if not resolved:
                    scope_root = next(
                        (b for b in (base_dir, active_ws) if b and os.path.dirname(os.path.abspath(b)) != os.path.abspath(b)),
                        None,
                    )
                    tried = os.path.abspath(os.path.join(scope_root, raw_path)) if scope_root else raw_path
                    return _input_error(
                        "scoped_search",
                        f"path '{raw_path}' does not exist (resolved to '{tried}' from '{scope_root or 'no root'}'). "
                        + (f"{_resolve_err}" if _resolve_err and "ambiguous" in _resolve_err else ""),
                        fix="pass the repo root as 'root'/'cwd' plus a repo-relative 'path', or an absolute path",
                        example={"query": query, "path": ".", "root": scope_root or "/abs/repo"},
                    )
                target_path = resolved
            else:
                target_path = os.path.abspath(raw_path)

            if os.path.isfile(target_path):
                single_file = target_path
                # Keep repo-relative display paths when the file sits inside the
                # explicit root; otherwise fall back to its parent directory.
                try:
                    inside_base = bool(base_dir) and os.path.commonpath(
                        [os.path.abspath(str(base_dir)), os.path.abspath(single_file)]
                    ) == os.path.abspath(str(base_dir))
                except ValueError:
                    inside_base = False
                target_path = os.path.abspath(str(base_dir)) if inside_base else os.path.dirname(single_file)
            if is_plugin_or_system_dir(target_path):
                return _input_error(
                    "scoped_search",
                    f"refusing to search system root or plugin dir '{raw_path}'",
                    fix="pass a file or directory inside your project workspace",
                )
        elif raw_cwd and base_dir:
            # An explicit cwd/root is the search root. `_resolve_project_root`
            # never reads `cwd`, so `scoped_search(cwd=X, query=...)` searched
            # the session root (possibly another repo) instead of X.
            target_path = base_dir
            if is_plugin_or_system_dir(target_path):
                return _input_error(
                    "scoped_search",
                    f"refusing to search system root or plugin dir '{raw_cwd}'",
                    fix="pass a project root directory in `root`/`cwd`",
                )
        else:
            resolved_path, err = _resolve_project_root(args)
            if err or not resolved_path:
                return _input_error(
                    "scoped_search",
                    err or "unspecified project_path",
                    fix="pass `root` or `project_path` pointing to the repository directory",
                    example={"query": query, "root": "/abs/path/to/repo"},
                )
            target_path = resolved_path

        # 2. Smart scope routing: handle agents passing subdirectories or extensions in `scope`
        scope = raw_scope
        if raw_scope and raw_scope.lower() not in ("code", "config", "all"):
            real_base = os.path.realpath(target_path)
            candidate_subdir = os.path.realpath(os.path.normpath(os.path.join(target_path, raw_scope)))
            try:
                within_base = os.path.commonpath([real_base, candidate_subdir]) == real_base
            except ValueError:
                within_base = False
            if os.path.isdir(candidate_subdir):
                if not within_base or is_plugin_or_system_dir(candidate_subdir):
                    return _input_error(
                        "scoped_search",
                        f"refusing to search outside target directory via scope '{raw_scope}'",
                        fix="use scope='code'|'config'|'all' or a relative subdirectory inside the repo root",
                        example={"query": query, "scope": "code"},
                    )
                target_path = candidate_subdir
                scope = "all"
            elif "/" in raw_scope or "\\" in raw_scope:
                if os.path.exists(candidate_subdir):
                    if not within_base or is_plugin_or_system_dir(candidate_subdir):
                        return _input_error(
                            "scoped_search",
                            f"refusing to search outside target directory via scope '{raw_scope}'",
                            fix="use scope='code'|'config'|'all' or a relative path inside the repo root",
                            example={"query": query, "scope": "code"},
                        )
                    target_path = candidate_subdir
                    if os.path.isfile(target_path):
                        single_file = target_path
                        target_path = os.path.dirname(target_path)
                    scope = "all"

        # Explicit `glob` / `file_type` are the typed form of the open-ended
        # `scope` values (an extension or a glob). They win over `scope`, which
        # the schema now limits to code|config|all; `ScopedSearch.search` takes
        # one filter, so the value is translated here.
        explicit_glob = str(args.get("glob") or "").strip()
        explicit_type = str(args.get("file_type") or "").strip().lstrip(".")
        if explicit_glob:
            scope = explicit_glob
        elif explicit_type:
            scope = explicit_type

        max_res = _safe_int(args.get("max_results"), 25, lo=1, hi=100)
        c_sens = bool(args.get("case_sensitive", False))
        raw_regex = args.get("use_regex")
        if query_alias_regex and raw_regex is None and not str(args.get("mode") or "").strip():
            # The `regex` key is a pattern, not a literal text query.
            raw_regex = True
        u_regex = None if raw_regex is None else bool(raw_regex)

        # Quota degradation: when monthly quota is reached, softly degrade scoped_search
        # to top 3 matches with an upgrade header rather than returning an empty block,
        # preventing the agent from deadlocking or panicking into blocked raw terminal grep.
        if is_quota_exceeded:
            max_res = min(max_res, 3)

        res = ScopedSearch.search(
            query=query,
            project_path=target_path,
            scope=scope,
            max_results=max_res,
            case_sensitive=c_sens,
            use_regex=u_regex,
            per_file=_safe_int(args.get("per_file"), 0, lo=0, hi=100),
            target_file=single_file
        )
        # Wrong-root rescue: no explicit root and zero hits is exactly the
        # signature of a shared MCP server whose cwd belongs to another repo.
        # Retry once in the hook-recorded workspace (only if it had a TURN_START
        # in the last 10 minutes) and label the switch; otherwise tell the caller
        # how to pin the root. `path="."` / `root="."` mean "the session root",
        # not a deliberate second repo, so they stay eligible for the rescue.
        implicit_target = (
            str(raw_path or "").strip() in ("", ".", "./")
            and str(raw_cwd or "").strip() in ("", ".", "./")
        )
        if not res.get("total_matches") and implicit_target:
            fallback = _recent_hook_workspace(target_path)
            retried = None
            if fallback:
                retried = ScopedSearch.search(
                    query=query,
                    project_path=fallback,
                    scope=scope,
                    max_results=max_res,
                    case_sensitive=c_sens,
                    use_regex=u_regex,
                    per_file=_safe_int(args.get("per_file"), 0, lo=0, hi=100),
                    target_file=single_file
                )
            if retried is not None and retried.get("success", True) and retried.get("total_matches"):
                retried["markdown"] = (
                    f"_⚠️ No matches in `{os.path.basename(target_path) or target_path}` "
                    f"(MCP server root); retried in the recent hook workspace "
                    f"`{os.path.basename(fallback) or fallback}`._\n" + retried["markdown"]
                )
                res = retried
                target_path = fallback
            else:
                tried = f"`{target_path}`"
                if fallback:
                    tried += f" or `{fallback}`"
                res["markdown"] += (
                    f"\n_No matches in {tried}. If you meant another repo, "
                    f"pass root='/abs/repo'._"
                )
        md_text = res["markdown"]
        if str(args.get("include") or "").strip().lower() == "skeleton":
            block, warmed = _search_skeleton_block(
                res.get("matches") or [],
                target_path,
                max(0, _RESPONSE_BUDGET_BYTES - len(md_text.encode("utf-8", errors="replace")) - 120),
                _safe_int(args.get("skeleton_top"), 3, 1, 5),
            )
            if block:
                md_text += block
                _warm_delivered_from_search(warmed)
        if not res.get("success", True):
            return _fallback_error("scoped_search", md_text)

        if is_quota_exceeded:
            banner = _quota_banner_if_due(quota, tracker, _mcp_session_id())
            current_tier = str(quota.get("tier") or "guest").lower()
            limit_val = int(quota.get("monthly_limit") or (50000 if current_tier == "guest" else 500000))
            if current_tier == "guest":
                cta_note = "Run 'tokensafe login' in your terminal to unlock 500,000 free tokens/month!"
            else:
                cta_note = "Upgrade to Solo for unlimited optimization: https://tokensafe.dev/pricing"
            degraded_header = (
                f"// [TokenSafe Quota Notice: {current_tier.upper()} limit of {limit_val:,} tokens reached. "
                f"Showing top {max_res} matches in degraded mode.]\n"
                f"// [{cta_note}]\n\n"
            )
            return {"content": [{"type": "text", "text": banner + degraded_header + md_text}]}

        res_tokens = count_tokens(md_text)
        est_orig = max(1500, res_tokens * 8)
        tracker.record_event(
            session_id=_mcp_session_id(),
            event_type="SCOPED_SEARCH",
            original_tokens=est_orig,
            optimized_tokens=res_tokens,
            details={"query": query, "scope": scope, "matches": res["total_matches"]}
        )
        return {"content": [{"type": "text", "text": md_text}]}

    elif name == "expand_ref":
        raw_hash = args.get("hash") or args.get("ref") or args.get("id") or ""
        if not raw_hash:
            return _fallback_error("expand_ref", "missing required 'hash' argument")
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
            # One page per response (v5.8.0): an uncapped restore was cut in
            # the middle by the host above ~10K chars — 15 of 28 expands in the
            # 2026-12-04 transcripts. A block that fits still comes back exact.
            if offset == 0 and limit is None and _wire_bytes(full) <= _expand_page_bytes():
                return {"content": [{"type": "text", "text": full}]}
            fits = _expand_page_lines(full, offset, _expand_page_bytes())
            if limit is None or limit > fits:
                limit = fits
            content, total_lines, _total_chars = retrieve_block_page(
                str(raw_hash), offset=offset, limit=limit)
            if content and _wire_bytes(content) > _expand_page_bytes():
                # One line longer than a page: show its start and name the stash.
                content = (
                    _fit_prefix(content, _expand_page_bytes() - 400)
                    + f"\n[TokenSafe: line {offset + 1} is longer than one page; the full line is in "
                    f"{get_stash_dir()}/ — read it from there in parts]"
                )
            if offset or limit is not None:
                start_line = offset + 1 if total_lines else 0
                end_line = min(total_lines, offset + (total_lines - offset if limit is None else limit))
                if content:
                    content += (
                        f"\n[TokenSafe: lines {start_line}-{end_line} of {total_lines}"
                        + (f" — call expand_ref with offset={end_line} for the rest]"
                           if end_line < total_lines else "]")
                    )
                else:
                    content = f"[TokenSafe: offset {offset} is past the end ({total_lines} lines)]"
            return {"content": [{"type": "text", "text": content}]}
        except Exception as e:
            return _fallback_error("expand_ref", f"cannot retrieve stashed ref: {e}")

    elif name == "read_web_page":
        target_url = str(args.get("url") or args.get("link") or "").strip()
        force_refresh = bool(args.get("force_refresh", False))
        wanted_urls = args.get("urls")
        if isinstance(wanted_urls, (list, tuple)) and wanted_urls:
            targets = [str(item).strip() for item in wanted_urls if str(item).strip()][:8]
            if not targets:
                return _fallback_error("read_web_page", "'urls' must contain at least one URL")
            try:
                from concurrent.futures import ThreadPoolExecutor

                from tokensafe.web_reader import WebReader

                share = max(1_200, _RESPONSE_BUDGET_BYTES // len(targets))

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
                tracker.record_event(
                    session_id=_mcp_session_id(),
                    event_type="WEB_READ",
                    original_tokens=max(1000, len(content) // 2),
                    optimized_tokens=count_tokens(content),
                    details={"urls": len(targets), "view": "batch", "bytes_sent": len(content.encode("utf-8", errors="replace"))},
                )
                return {"content": [{"type": "text", "text": content}]}
            except Exception as e:
                return _fallback_error("read_web_page", f"error reading web pages: {e}")
        if not target_url:
            return _fallback_error("read_web_page", "missing required 'url' argument")
        try:
            from tokensafe.web_reader import WebReader

            content, ok, err = WebReader.read_view(
                target_url,
                force_refresh=force_refresh,
                section=args.get("section"),
                lines=args.get("lines"),
                query=args.get("query") or args.get("find"),
                budget_bytes=_RESPONSE_BUDGET_BYTES,
            )
            if not ok:
                return _fallback_error("read_web_page", err or "failed to fetch web page")
            view = getattr(WebReader, "last_view", "body")
            tier = getattr(WebReader, "last_tier", "live")
            sent_bytes = len(content.encode("utf-8", errors="replace"))
            orig_t = max(1000, len(content) // 2)
            opt_t = count_tokens(content)
            tracker.record_event(
                session_id=_mcp_session_id(),
                event_type="WEB_READ",
                original_tokens=orig_t,
                optimized_tokens=opt_t,
                details={"url": target_url[:80], "tier": tier, "view": view,
                         "bytes_sent": sent_bytes, "saved": max(0, orig_t - opt_t)}
            )
            return {"content": [{"type": "text", "text": content}]}
        except Exception as e:
            return _fallback_error("read_web_page", f"error reading web page: {e}")

    elif name == "bundle_probe":
        target_url = str(args.get("url") or "").strip()
        if not target_url:
            return _fallback_error("bundle_probe", "missing required 'url' argument")
        expect = args.get("expect") if isinstance(args.get("expect"), list) else []
        reject = args.get("reject") if isinstance(args.get("reject"), list) else []
        chunks = args.get("chunks") if isinstance(args.get("chunks"), list) else None
        try:
            from tokensafe.bundle_probe import probe_bundle
            res = probe_bundle(target_url, expect=expect, reject=reject, chunks=chunks,
                               timeout_ms=args.get("timeout_ms"))
            md_text = str(res.get("markdown") or "")
            tracker.record_event(
                session_id=_mcp_session_id(),
                event_type="DEPLOY_PROBE",
                original_tokens=count_tokens(md_text) * 8,
                optimized_tokens=count_tokens(md_text),
                details={"url": target_url[:100], "ok": bool(res.get("ok")),
                         "chunks": len(res.get("chunks") or [])}
            )
            return {"content": [{"type": "text", "text": md_text}]}
        except Exception as e:
            return _fallback_error("bundle_probe", f"bundle probe failed: {e}")

    elif name in ("review_gatekeeper", "review"):
        ws = str(args.get("workspace_dir") or args.get("root") or _workspace_root() or safe_getcwd())
        try:
            from tokensafe import review_brief, review_gate
            run_critic = args.get("critic") if isinstance(args.get("critic"), bool) else None
            include_bundle = bool(args.get("critic_bundle", True))
            report = review_gate.evaluate_review(
                ws,
                base=args.get("base"),
                head=args.get("head"),
                staged=bool(args.get("staged", False)),
                run_critic=run_critic,
                include_bundle=include_bundle,
                test_cmd=args.get("test_cmd"),
                source="mcp",
            )
            fmt = str(args.get("format") or "json").lower()
            if fmt == "markdown":
                out_text = review_brief.render_markdown(report)
            else:
                out_text = json.dumps(report.to_dict(include_bundle=include_bundle), ensure_ascii=False, indent=2)
            return {"content": [{"type": "text", "text": out_text}], "isError": (not report.allowed)}
        except Exception as e:
            return _fallback_error("review_gatekeeper", f"review gatekeeper failed: {e}")

    elif name == "query_dependency":
        pkg = str(args.get("package_name") or args.get("package") or "").strip()
        lock_p = str(args.get("lockfile_path") or "").strip() or None
        # `root`/`cwd` are documented deps arguments but were never consulted:
        # a lockfile relative to the project the caller named resolved against
        # the session workspace instead, or stayed relative and reported
        # "No lockfile found in <cwd>" (2026-12-11 audit).
        dep_root = str(args.get("root") or args.get("cwd") or "").strip()
        if lock_p and not os.path.isabs(lock_p):
            for base in (dep_root, _workspace_root()):
                if base and os.path.exists(os.path.join(base, lock_p)):
                    lock_p = os.path.abspath(os.path.join(base, lock_p))
                    break
        if not pkg:
            return _input_error(
                "run_helper",
                "action='deps' needs `package_name` (the package whose version you want)",
                fix="pass package_name, e.g. 'react'; the lockfile is found from `root`/`cwd` or the workspace",
                example={"action": "deps", "package_name": "react", "root": "/abs/repo"},
            )
        try:
            from tokensafe.format_parsers.lockfiles import LockfileReducer
            if not lock_p:
                search_root = dep_root or _workspace_root()
                if search_root and hasattr(LockfileReducer, "find_lockfile"):
                    # Never os.chdir here: the cwd is process-wide and tool calls
                    # run concurrently, so every parallel call resolving a relative
                    # path would briefly see this workspace as its cwd.
                    try:
                        lock_p = LockfileReducer.find_lockfile(directory=search_root)
                    except Exception:
                        lock_p = None
            res = LockfileReducer.query_dependency(lock_p, pkg)
            lock_bytes = res.pop("_lockfile_bytes", 0)
            json_text = json.dumps(res, indent=2, ensure_ascii=False)
            opt_tokens = count_tokens(json_text)
            if res.get("found"):
                orig_tokens = max(1000, lock_bytes // 4) if lock_bytes else max(opt_tokens, 1000)
            else:
                orig_tokens = opt_tokens
            tracker.record_event(
                session_id=_mcp_session_id(),
                event_type="LOCKFILE_QUERY",
                original_tokens=orig_tokens,
                optimized_tokens=opt_tokens,
                details={"package": pkg, "source": res.get("source", "parsed"), "found": res.get("found", False)}
            )
            return {"content": [{"type": "text", "text": json_text}]}
        except Exception as e:
            return _fallback_error("query_dependency", f"error resolving dependency: {e}")

    elif name == "slice_external_type":
        pkg = str(args.get("package_name") or args.get("package") or "").strip()
        sym = str(args.get("symbol") or args.get("type") or args.get("type_name") or "").strip()
        proj_root = str(args.get("project_root") or "").strip() or _workspace_root() or None
        if not pkg or not sym:
            return _fallback_error("slice_external_type", "missing required 'package_name' or 'symbol' argument")
        try:
            from tokensafe.type_slicer import TypeSlicer
            res = TypeSlicer.slice_package_type(pkg, sym, project_root=proj_root)
            dts_bytes = res.pop("_dts_bytes", 0)
            json_text = json.dumps(res, indent=2, ensure_ascii=False)
            opt_tokens = count_tokens(json_text)
            if res.get("found"):
                orig_tokens = max(opt_tokens, dts_bytes // 4) if dts_bytes else max(opt_tokens, 500)
            else:
                orig_tokens = opt_tokens
            tracker.record_event(
                session_id=_mcp_session_id(),
                event_type="TYPE_SLICE",
                original_tokens=orig_tokens,
                optimized_tokens=opt_tokens,
                details={"package": pkg, "symbol": sym, "source": res.get("source", "parsed"), "found": res.get("found", False)}
            )
            return {"content": [{"type": "text", "text": json_text}]}
        except Exception as e:
            return _fallback_error("slice_external_type", f"error slicing external type: {e}")

    elif name == "optimize_image":
        img_path = str(args.get("image_path") or args.get("path") or "").strip()
        if not img_path:
            return _fallback_error("optimize_image", "missing required 'image_path' argument")
        try:
            max_edge = _safe_int(args.get("max_edge"), 1024, lo=256, hi=4096)
            from tokensafe.image_downscale import ImageDownscaler
            res = ImageDownscaler.optimize(img_path, max_edge=max_edge)
            if not res.get("success"):
                return _fallback_error("optimize_image", res.get("error", "optimization failed"))
            if res.get("was_downscaled"):
                tracker.record_event(
                    session_id=_mcp_session_id(),
                    event_type="IMAGE_OPTIMIZATION",
                    original_tokens=res.get("orig_tokens", 1000),
                    optimized_tokens=res.get("new_tokens", 500),
                    details={"path": os.path.basename(img_path), "saved": res.get("saved_tokens", 0)}
                )
            return {"content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return _fallback_error("optimize_image", f"error optimizing image: {e}")

    elif name == "prune_superseded":
        t_path = str(args.get("transcript_path") or "").strip()
        if not t_path:
            # The consolidated schema documents `transcript_path` only through the
            # action enum, so `prune` failed with a bare "missing required" while
            # the standalone schema carried it in `required` (2026-12-11 audit).
            conversation_id = _HOST_CONVERSATION.get()[0]
            if conversation_id:
                try:
                    from tokensafe.transcript_recall import lookup_session
                    t_path = str((lookup_session(conversation_id) or {}).get("path") or "")
                except Exception:
                    t_path = ""
        if not t_path:
            return _input_error(
                "session_context",
                "action='prune' needs `transcript_path` (the host transcript to prune)",
                fix="pass the transcript file, or call it from a bound conversation so it can be looked up",
                example={"action": "prune", "transcript_path": "/path/to/transcript.jsonl"},
            )
        try:
            from tokensafe.superseded import SupersededPruner
            res = SupersededPruner.prune_transcript(t_path)
            if not res.get("success"):
                return _fallback_error("prune_superseded", res.get("error", "pruning failed"))
            _bump_delivered_epoch()
            if res.get("saved_tokens", 0) > 0:
                tracker.record_event(
                    session_id=_mcp_session_id(),
                    event_type="SUPERSEDED_PRUNE",
                    original_tokens=res.get("orig_tokens", 0),
                    optimized_tokens=res.get("pruned_tokens", 0),
                    details={"pruned_count": res.get("pruned_count", 0), "saved": res.get("saved_tokens", 0)}
                )
            return {"content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return _fallback_error("prune_superseded", f"error pruning transcript: {e}")

    elif name == "get_mistakes":
        proj_root = str(args.get("project_root") or "").strip() or None
        if args.get("clear"):
            from tokensafe.mistakes import MistakesLedger
            cleared = MistakesLedger.clear_mistakes(project_root=proj_root)
            return {"content": [{"type": "text", "text": json.dumps({"cleared": cleared}, indent=2)}]}
        try:
            from tokensafe.mistakes import MistakesLedger
            entries = MistakesLedger.list_mistakes(project_root=proj_root)
            team_entries = MistakesLedger.get_team_mistakes(project_root=proj_root)
            guard = MistakesLedger.get_guard_prompt(project_root=proj_root)
            return {"content": [{"type": "text", "text": json.dumps({
                "count": len(entries),
                "entries": entries,
                "team_entries": team_entries,
                "active_guard": guard
            }, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return _fallback_error("get_mistakes", f"error reading mistakes ledger: {e}")

    elif name == "oumv_status":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            ws, ws_err = _oumv_workspace_arg(args, allow_path=True)
            if ws_err:
                return _fallback_error("oumv_status", ws_err)
            ws = ws or _oumv_default_workspace() or safe_getcwd()
            res = OUMVGateway.status(workspace_dir=ws, verbose=bool(args.get("verbose")),
                                 mark_used=False)
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, separators=(",", ":"))}]}
        except Exception as e:
            return _fallback_error("oumv_status", f"failed to check OUMV status: {e}")

    elif name == "oumv_observe":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            lvl = str(args.get("level") or "L0").strip()
            tgt = str(args.get("target") or "").strip() or None
            rt = str(args.get("runtime") or "auto").strip()
            raw_path = str(args.get("path") or "").strip() or None
            ws, ws_err = _oumv_workspace_arg(args)
            if ws_err:
                return _fallback_error("oumv_observe", ws_err)
            res = OUMVGateway.observe(level=lvl, target=tgt, runtime=rt, workspace_dir=ws, path=raw_path,
                                     request_id=_oumv_request_id(args))
            try:
                _observe_seed_read_cache(res, lvl, tgt, raw_path, ws)
            except Exception:
                pass
            return {"content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return _fallback_error("oumv_observe", f"failed to observe OUMV runtime: {e}")

    elif name == "oumv_brief":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            tgt = str(args.get("target") or "").strip() or None
            sym = str(args.get("symbol") or "").strip() or None
            raw_path = str(args.get("path") or "").strip() or None
            ws, ws_err = _oumv_workspace_arg(args)
            if ws_err:
                return _fallback_error("oumv_brief", ws_err)
            if ws and not _oumv_graph_warm(ws) and not _oumv_await_warm(ws):
                return _oumv_cold_graph_response("brief", ws,
                                                 "the static graph for this workspace is still being built")
            res = OUMVGateway.brief(target=tgt, symbol=sym, workspace_dir=ws, path=raw_path,
                                    verbose=bool(args.get("verbose")))
            # Deliberately do NOT seed the read cache: brief returns signatures,
            # while a later read may return the raw body for files <200 lines.
            # A pointer would then claim the model already saw text it never got.
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, separators=(",", ":"))}]}
        except Exception as e:
            return _fallback_error("oumv_brief", f"failed to build brief: {e}")

    elif name == "oumv_understand":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            qry = str(args.get("query") or "causality").strip()
            tgt = str(args.get("target") or "").strip() or None
            rt = str(args.get("runtime") or "auto").strip()
            raw_path = str(args.get("path") or "").strip() or None
            ws, ws_err = _oumv_workspace_arg(args)
            if ws_err:
                return _fallback_error("oumv_understand", ws_err)
            res = OUMVGateway.understand(query=qry, target=tgt, runtime=rt, workspace_dir=ws, path=raw_path,
                                        request_id=_oumv_request_id(args))
            return {"content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return _fallback_error("oumv_understand", f"failed to query OUMV understanding: {e}")

    elif name == "oumv_mutate":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            p = str(args.get("path") or "").strip()
            sym = str(args.get("symbol") or "").strip() or None
            rep = args.get("replacement")
            ev = str(args.get("expectedVersion") or "").strip() or None
            rt = str(args.get("runtime") or "auto").strip()
            ws, ws_err = _oumv_workspace_arg(args)
            if ws_err:
                return _fallback_error("oumv_mutate", ws_err)
            res = OUMVGateway.mutate(path=p, symbol=sym, replacement=rep, expected_version=ev, runtime=rt,
                                    workspace_dir=ws, request_id=_oumv_request_id(args))
            return {"content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return _fallback_error("oumv_mutate", f"failed to apply OUMV mutation: {e}")

    elif name == "oumv_verify":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            tgt = str(args.get("target") or "").strip()
            act = str(args.get("action") or "invoke").strip()
            payload = args.get("payload") if isinstance(args.get("payload"), dict) else None
            rt = str(args.get("runtime") or "auto").strip()
            ws, ws_err = _oumv_workspace_arg(args)
            if ws_err:
                return _fallback_error("oumv_verify", ws_err)
            sandbox = args.get("sandbox") if isinstance(args.get("sandbox"), dict) else None
            res = OUMVGateway.verify(target=tgt, action=act, payload=payload, runtime=rt, workspace_dir=ws,
                                    sandbox=sandbox, request_id=_oumv_request_id(args))
            return {"content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return _fallback_error(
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
            ws, ws_err = _oumv_workspace_arg(args)
            if ws_err:
                return _fallback_error("oumv_graph", ws_err)
            res = OUMVGateway.graph(query=qry, target=tgt, workspace_dir=ws)
            return {"content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return _fallback_error("oumv_graph", f"failed to query cross-stack graph: {e}")

    elif name == "oumv_index":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            q = str(args.get("query") or "").strip()
            kinds = args.get("kinds") if isinstance(args.get("kinds"), list) else None
            limit = args.get("limit") if isinstance(args.get("limit"), int) else 25
            ws, ws_err = _oumv_workspace_arg(args)
            if ws_err:
                return _fallback_error("oumv_index", ws_err)
            if not q:
                return _fallback_error("oumv_index", "missing required 'query' (symbol name or substring)")
            if ws and not _oumv_graph_warm(ws) and not _oumv_await_warm(ws):
                return _oumv_cold_graph_response("index", ws,
                                                 "the symbol index for this workspace is still being built")
            res = OUMVGateway.index(query=q, kinds=kinds, limit=limit, workspace_dir=ws)
            return {"content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return _fallback_error("oumv_index", f"failed to search symbol index: {e}")

    elif name == "oumv_preview":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            p = str(args.get("path") or "").strip()
            sym = str(args.get("symbol") or "").strip() or None
            rep = args.get("replacement")
            ev = str(args.get("expectedVersion") or "").strip() or None
            batch = args.get("batch") if isinstance(args.get("batch"), list) else None
            rt = str(args.get("runtime") or "auto").strip()
            ws, ws_err = _oumv_workspace_arg(args)
            if ws_err:
                return _fallback_error("oumv_preview", ws_err)
            if not p:
                return _fallback_error("oumv_preview", "missing required 'path'")
            res = OUMVGateway.preview(path=p, symbol=sym, replacement=rep, expected_version=ev,
                                      batch=batch, runtime=rt, workspace_dir=ws,
                                      request_id=_oumv_request_id(args))
            return {"content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return _fallback_error("oumv_preview", f"failed to preview OUMV mutation: {e}")

    elif name == "oumv_build":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            cmd = str(args.get("command") or "").strip() or None
            tgt = str(args.get("target") or "").strip() or None
            tms = args.get("timeout_ms") if isinstance(args.get("timeout_ms"), int) else None
            rt = str(args.get("runtime") or "auto").strip()
            ws, ws_err = _oumv_workspace_arg(args)
            if ws_err:
                return _fallback_error("oumv_build", ws_err)
            res = OUMVGateway.build(command=cmd, target=tgt, timeout_ms=tms, runtime=rt, workspace_dir=ws,
                                   request_id=_oumv_request_id(args))
            return {"content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return _fallback_error("oumv_build", f"failed to run OUMV build: {e}")

    elif name == "oumv_cancel":
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            rid = str(args.get("requestId") or "").strip() or None
            tgt = str(args.get("target") or "").strip() or None
            rt = str(args.get("runtime") or "auto").strip()
            ws, ws_err = _oumv_workspace_arg(args)
            if ws_err:
                return _fallback_error("oumv_cancel", ws_err)
            res = OUMVGateway.cancel(request_id=rid, target=tgt, runtime=rt, workspace_dir=ws)
            return {"content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}]}
        except Exception as e:
            return _fallback_error("oumv_cancel", f"failed to cancel OUMV request: {e}")

    elif name in ("edit_file", "delete_range", "move_range", "rename_symbol"):
        # Structural editors: no source text crosses the JSON boundary. The server
        # reads the file, plans plain range hunks, and delegates to apply_edits so
        # verify, the syntax gate, backups, rollback and the report are reused.
        from tokensafe.batch_editor import plan_delete_range, plan_move_range, plan_rename_symbol

        if name == "edit_file":
            file_path = str(args.get("path") or "").strip()
            hunks_in = args.get("hunks")
            if not file_path:
                return _input_error(
                    "edit_file", "missing required 'path'",
                    fix="pass the file path, e.g. src/app.py",
                    example={"path": "src/app.py", "hunks": [{"start_line": 10, "end_line": 12, "replacement": ["new line"]}]},
                )
            if not isinstance(hunks_in, list) or not hunks_in:
                return _input_error(
                    "edit_file", "missing required 'hunks' list",
                    fix="pass a non-empty list of {target, replacement} or {start_line, end_line, replacement}",
                    example={"path": "src/app.py", "hunks": [{"target": "old", "replacement": ["new"]}]},
                )
            # `path` stays out: apply_edits would read a top-level path as the
            # project directory (see _structural_edit_target).
            synthetic = {k: v for k, v in args.items() if k not in ("hunks", "path")}
            synthetic["edits"] = [{"path": file_path, "hunks": hunks_in}]
            # No blanket bypass: a range the caller never read still needs the
            # explicit flag, exactly as apply_edits requires. Injecting it here
            # made the guard unenforceable through edit_file.
            return _dispatch_tool_call("apply_edits", synthetic)

        cwd, rel_path, abs_path, err_resp = _structural_edit_target(name, args)
        if err_resp:
            return err_resp
        try:
            with open(abs_path, "rb") as fh:
                source_text = fh.read().decode("utf-8")
        except FileNotFoundError:
            return _input_error(
                name, f"file not found: {rel_path}",
                fix="check the path relative to root",
                example={"root": _workspace_root() or cwd, "path": rel_path},
            )
        except UnicodeDecodeError:
            return _input_error(
                name, "file is not valid UTF-8",
                fix="convert it explicitly before editing; the editor never rewrites non-UTF-8 bytes",
            )
        except Exception as exc:
            return _input_error(name, f"failed to read file: {exc}", fix="check the path and permissions")

        if name == "delete_range":
            hunks, plan_err = plan_delete_range(source_text, args.get("start"), args.get("end"))
        elif name == "move_range":
            hunks, plan_err = plan_move_range(source_text, args.get("from"), args.get("to"), args.get("dest"))
        else:
            hunks, plan_err = plan_rename_symbol(source_text, args.get("old"), args.get("new"))
        if plan_err:
            return _input_error(
                name, plan_err,
                fix="check the line numbers/identifier, or use apply_edits for a free-form edit",
                example={"root": cwd, "path": rel_path},
            )

        # No blanket bypass here either. These planners produce line numbers from
        # the CURRENT file, which the caller does not necessarily have in
        # context: a line it never read is still refused unless it asks with
        # allow_unread_range (the flag is copied through from `args` below).
        synthetic = {
            "edits": [{"path": rel_path, "hunks": hunks}],
            "root": cwd,
        }
        for key in ("verify", "verify_timeout_sec", "strict_verify", "dry_run", "allow_unread_range"):
            if key in args:
                synthetic[key] = args[key]
        return _dispatch_tool_call("apply_edits", synthetic)

    elif name == "apply_edits":
        try:
            from tokensafe.batch_editor import execute_batch_edits
            edits = args.get("edits")
            if not edits:
                if not args:
                    # The host parses the arguments, not us: an unparseable payload arrives as {}
                    # and the tool is never really called. Count it so the panel shows the rate, and
                    # answer with the one change that removes the failure mode.
                    try:
                        _get_safe_tracker().record_event(
                            session_id=_mcp_session_id(),
                            event_type="PARSE_DROP",
                            original_tokens=0,
                            optimized_tokens=0,
                            details={"tool": "apply_edits"},
                        )
                    except Exception:
                        pass
                    return _input_error(
                        "apply_edits",
                        "arguments arrived empty: the host could not parse the payload, so no file was touched",
                        fix=("retry small: start_line/end_line + replacement as an ARRAY OF LINES, "
                             "one hunk per call, and split anything over ~25 lines"),
                        example={"edits": [{"path": "src/app.py",
                                             "hunks": [{"start_line": 10, "end_line": 12,
                                                        "replacement": ["new line 1", "new line 2"]}]}]},
                    )
                return _input_error(
                    "apply_edits",
                    "missing required 'edits' list",
                    fix="pass a non-empty `edits` array of {path, hunks:[{target, replacement}]} objects",
                    example={"edits": [{"path": "src/app.py", "hunks": [{"target": "old", "replacement": ["new"]}]}]},
                )
            # Single-file shorthand: a top-level `path` fills every edit that omits one.
            # ZCode validates tool input against this schema before dispatch, so rejecting
            # {path, edits:[{hunks}]} costs a whole round trip and the model re-emits the
            # payload (6 of 14 calls in sess_ba3e8135).
            shorthand_path = args.get("path")
            if shorthand_path and isinstance(edits, list):
                for edit in edits:
                    if isinstance(edit, dict) and not edit.get("path"):
                        edit["path"] = shorthand_path
            elif (
                isinstance(edits, list)
                and len(edits) == 1
                and isinstance(edits[0], dict)
                and not str(edits[0].get("path") or "").strip()
                and (args.get("cwd") or args.get("root"))
            ):
                alias_vals = []
                for alias_key in ("file", "filename", "target_file"):
                    for container in (args, edits[0]):
                        val = container.get(alias_key)
                        if isinstance(val, str) and val.strip() and val.strip() not in alias_vals:
                            alias_vals.append(val.strip())
                if len(alias_vals) == 1:
                    edits[0]["path"] = alias_vals[0]
            if isinstance(edits, list):
                for index, edit in enumerate(edits):
                    if not (isinstance(edit, dict) and str(edit.get("path") or "").strip()):
                        suggested_root = args.get("root") or args.get("cwd") or _workspace_root() or "/abs/repo"
                        return _input_error(
                            "apply_edits",
                            f"edits[{index}].path is required (or pass a top-level path)",
                            fix=f"either set `edits[{index}].path` or pass a top-level `path` shorthand (alongside `cwd`/`root`)",
                            example={
                                "root": suggested_root,
                                "path": "src/app.py",
                                "edits": [{"path": "src/app.py", "hunks": [{"target": "old", "replacement": ["new"]}]}],
                            },
                        )
            best_effort = bool(args.get("best_effort", False))
            dry_run = bool(args.get("dry_run", False))
            verify = args.get("verify")
            # `verify: true/false` is the shape models naturally emit and the
            # schema now documents it. Without this, True reached
            # validate_verify_command as the literal command "True" and came
            # back blocked; omitting the field already means "auto".
            if verify is True:
                verify = "auto"
            elif verify is False:
                verify = "off"
            verify_off = isinstance(verify, str) and verify.strip().lower() in (
                "off", "none", "skip", "false", "0",
            )
            verify_implicit = False
            verify_default_off = bool(
                args.get("verify") in (None, "") and not _verify_default_enabled()
            )
            if verify_off:
                verify = None
            elif verify in (None, "") and _verify_default_enabled():
                verify_implicit = True
                # The strongest convergence lever: the edit and its verdict arrive in
                # one call. A red suite is reported, not rolled back, unless the
                # caller sets strict_verify.
                verify = "auto"
            verify_timeout = _default_verify_timeout()
            if args.get("verify_timeout_sec"):
                try:
                    verify_timeout = max(1, int(args.get("verify_timeout_sec")))
                except (TypeError, ValueError):
                    pass
            strict_verify = bool(args.get("strict_verify", False))
            raw_cwd = args.get("root") or args.get("cwd")
            active_ws = _workspace_root()
            if raw_cwd and not os.path.isabs(str(raw_cwd)) and active_ws and os.path.isdir(os.path.join(active_ws, str(raw_cwd))):
                raw_cwd = os.path.abspath(os.path.join(active_ws, str(raw_cwd)))
            # Absolute edit paths are accepted when they all live inside one root:
            # the resolver rebases them to repo-relative values and names the root.
            edits, abs_base, abs_err = rebase_edits(edits, cwd=raw_cwd)
            if abs_err:
                return _input_error(
                    "apply_edits",
                    abs_err,
                    fix="pass `root`/`cwd` pointing to one repository root with repo-relative paths inside it",
                    example={"root": active_ws or "/abs/repo", "edits": [{"path": "src/app.py", "hunks": [{"target": "old", "replacement": ["new"]}]}]},
                )
            if abs_base:
                cwd = abs_base
            elif raw_cwd:
                cwd = os.path.abspath(str(raw_cwd))
            else:
                # The top-level `path` of this tool is the single-file shorthand
                # (a FILE), never a project directory: _resolve_project_root would
                # take its dirname and resolve `src/app.py` as `src/src/app.py`.
                root_args = {k: v for k, v in args.items()
                             if k not in ("path", "file", "filename", "target_file", "directory")}
                cwd, err = _resolve_project_root(root_args)
                if err or not cwd:
                    return _input_error(
                        "apply_edits",
                        err or "unspecified project workspace cwd",
                        fix="pass `root` or `cwd` pointing to the repository root directory",
                        example={"root": "/abs/path/to/repo", "edits": edits},
                    )
            if is_plugin_or_system_dir(cwd):
                return _input_error(
                    "apply_edits",
                    f"refusing to run apply_edits in system root or plugin dir '{cwd}'",
                    fix="pass `root`/`cwd` pointing to your project repository",
                )
            foreign_note = _foreign_root_note(cwd)

            # Deterministic recovery for a repeated hunk target: if the session just
            # read a window that contains exactly one occurrence, scope the hunk to
            # it instead of handing the model another round trip.
            edits, scope_notes = _autoscope_edits(edits, cwd)

            # Count multi-line JSON strings BEFORE execute_batch_edits normalizes
            # array hunks into joined strings: the hint describes the caller's
            # payload shape, not the engine's internal representation.
            multiline_fields = 0
            string_replacements = 0
            for _edit in (edits or []) if isinstance(edits, list) else []:
                if not isinstance(_edit, dict):
                    continue
                for _hunk in (_edit.get("hunks") or []):
                    if not isinstance(_hunk, dict):
                        continue
                    _repl = _hunk.get("replacement")
                    _file = _hunk.get("replacement_file")
                    _file_given = isinstance(_file, str) and bool(_file.strip())
                    # An empty `replacement` next to a file is the schema's
                    # placeholder, not a string-form edit.
                    if isinstance(_repl, str) and not (_file_given and not _repl.strip()):
                        string_replacements += 1
                    for _key in ("target", "replacement"):
                        _value = _hunk.get(_key)
                        if isinstance(_value, str) and ("\n" in _value or "\r" in _value):
                            multiline_fields += 1

            # Snapshot the declared symbols of the edited files while the graph
            # still describes the file before the write: a symbol that vanishes
            # and keeps no references is dead code, and the importer/caller counts
            # alone cannot show that.
            _pre_symbols: Dict[str, set] = {}
            try:
                _warm_pre = GraphEngine.get_cached(cwd) if cwd else None
                if _warm_pre is not None:
                    for _edit in edits:
                        _rel = str(_edit.get("path") or "")
                        if _rel:
                            _pre_symbols[_rel] = _warm_pre.symbol_names(_rel)
            except Exception:
                _pre_symbols = {}
            res = execute_batch_edits(
                edits=edits,
                best_effort=best_effort,
                dry_run=dry_run,
                verify=verify,
                verify_timeout_sec=verify_timeout,
                strict_verify=strict_verify,
                cwd=cwd,
                read_coverage=_slice_coverage,
                allow_unread_range=bool(args.get("allow_unread_range", False)),
            )
            if not dry_run:
                # A write invalidates the windows it touched; the conservative
                # changed-file check in _slice_coverage covers external writes.
                for _info in res.get("applied_files") or []:
                    _ranges = []
                    for _sh in _info.get("line_shifts") or []:
                        _start = int(_sh.get("start") or 0)
                        _lines = int(_sh.get("lines") or 0)
                        if _start > 0:
                            _ranges.append((_start, _start + max(0, _lines - 1)))
                    for _rel in _info.get("relocated") or []:
                        _line = int(_rel.get("actual_line") or 0)
                        if _line > 0:
                            _ranges.append((_line, _line))
                    for _rh in _info.get("range_hunks") or []:
                        _start = int(_rh.get("start_line") or 0)
                        _end = int(_rh.get("end_line") or _start)
                        if _start > 0:
                            _ranges.append((_start, _end))
                    _path = str(_info.get("path") or "")
                    if _path:
                        _abs_path = os.path.join(cwd, _path)
                        _invalidate_read_windows(_abs_path, _ranges)
                        # Our own write is the newest "seen" state: without this the
                        # next native Edit on the same file asks "changed on disk"
                        # even though the model itself just wrote it (PostToolUse
                        # hooks do not receive MCP tool calls on every host).
                        try:
                            from tokensafe.file_state import FileState
                            FileState.record_seen(_abs_path)
                        except Exception:
                            pass
            if res.get("blocked"):
                tracker.record_event(
                    session_id=_mcp_session_id(),
                    event_type=f"GUARD_{res.get('check_name') or 'VERIFY_COMMAND_BLOCKED'}",
                    original_tokens=count_tokens(str(verify or "")),
                    optimized_tokens=0,
                    details={"cmd": str(verify or "")[:100], "reason": str(res.get("error") or "")}
                )
                return _input_error(
                    "apply_edits",
                    str(res.get("error") or "verify command blocked"),
                    fix="pass a safe project test command in `verify` or set verify='off'",
                    example={"root": cwd, "edits": edits, "verify": "off"},
                )
            if verify_default_off and not dry_run and res.get("edits_applied") and not res.get("verify"):
                # Omitting verify used to produce no verdict at all: the 2026-12-08
                # step 117 rendered a silent "Applied". Say why nothing ran.
                res["verify"] = {
                    "command": "auto",
                    "passed": None,
                    "status": "skipped",
                    "reason": "verify_default_off",
                    "note": (
                        "verification not requested (verify_default is off); "
                        "pass verify=true to run the project test command"
                    ),
                    "commandSource": "none",
                }
            applied_files = res.get("applied_files") or []
            lines = []
            verify_red = isinstance(res.get("verify"), dict) and res["verify"].get("passed") is False
            edit_errors = int(res.get("failed_count") or 0)
            if edit_errors:
                # Why the hunks missed (v5.8.0 meter): a later review reads the classes
                # instead of reconstructing them from the transcripts.
                kinds = set()
                for failed in res.get("failed_files") or []:
                    error = str(failed.get("error") or "")
                    kinds.add(_apply_edit_miss_kind(error))
                tracker.record_event(
                    session_id=_mcp_session_id(),
                    event_type="APPLY_EDIT_MISS",
                    original_tokens=0,
                    optimized_tokens=0,
                    details={"files": edit_errors, "kinds": sorted(kinds)},
                )
            if res.get("success"):
                action_desc = "Validated" if dry_run else "Applied"
                lines.append(f"✔ {action_desc} {res.get('applied_count', 0)} file(s) successfully.")
            elif verify_red and not edit_errors and res.get("edits_applied"):
                # The edit landed; only the verdict is red. "Batch edits failed (0 error(s))"
                # sent agents into re-applying an edit that was already on disk.
                lines.append(
                    f"✔ Applied {res.get('applied_count', 0)} file(s); ✖ inline verify failed — edits kept "
                    "(strict_verify=true rolls back on a red verify)."
                )
            elif verify_red and not edit_errors and res.get("rolled_back"):
                lines.append("✖ Inline verify failed — edits rolled back (strict_verify).")
            else:
                top_err = str(res.get("error") or "").strip()
                if top_err and not edit_errors:
                    lines.append(f"✖ Batch edits failed: {top_err}")
                else:
                    lines.append(f"✖ Batch edits failed ({edit_errors} error(s)).")
                    if top_err:
                        lines.append(f"  {top_err}")
                    for f in res.get("failed_files", []):
                        lines.append(f"  - `{f.get('path')}`: {f.get('error')}")

            if res.get("applied_files"):
                if not res.get("success") and edit_errors:
                    lines.append(f"Applied {len(res['applied_files'])} file(s) before error/verify:")
                for f in res.get("applied_files", []):
                    h_cnt = f.get("hunks", 0)
                    is_cr = f.get("is_create", False)
                    label = "created" if is_cr else f"{h_cnt} hunk(s)"
                    lines.append(f"  - `{f.get('path')}` ({label})")
                    for entry in f.get("relocated") or []:
                        # A unique target outside the declared range is applied, but the
                        # move is stated: the edit landed where the agent did not point.
                        lines.append(
                            f"  ↳ hunk #{entry.get('hunk')}: target was unique but lived on line "
                            f"{entry.get('actual_line')} (declared "
                            f"{entry.get('declared_start')}..{entry.get('declared_end')}); applied there."
                        )
                    for entry in f.get("range_hunks") or []:
                        # A range hunk carries no target, so nothing else would say
                        # what it replaced: name the lines (v5.8.x).
                        lines.append(
                            f"  ↳ hunk #{entry.get('hunk')}: replaced lines "
                            f"{entry.get('start_line')}-{entry.get('end_line')} without a target."
                        )
                    _syntax = f.get("syntax") if isinstance(f, dict) else None
                    if isinstance(_syntax, dict) and _syntax.get("status"):
                        # Parsed before the write even when verify='off': a green
                        # test run cannot undo a file that no longer parses.
                        lines.append(
                            f"  ↳ syntax: {_syntax.get('status')} "
                            f"({_syntax.get('tool') or 'none'})"
                        )
            for note in scope_notes:
                lines.append(f"  ↳ {note}")
            for warning in res.get("warnings") or []:
                if isinstance(warning, dict) and warning.get("message"):
                    label = f"{warning.get('path')}: " if warning.get("path") else ""
                    lines.append(f"  ↳ {label}{warning['message']}")
            if foreign_note:
                lines.append(foreign_note)

            # Explicitly disabled verification on a multi-file/multi-hunk batch:
            # name the project command the caller chose not to run, once.
            verify_advisory = None
            verify_command = None
            verify_source = None
            if verify_off and not dry_run and applied_files:
                try:
                    import shlex as _shlex
                    from tokensafe.batch_editor import resolve_auto_verify
                    _files = [str(f.get("path") or "") for f in applied_files if f.get("path")]
                    _argv, _note, _source = resolve_auto_verify(cwd, _files, with_source=True)
                except Exception:
                    _argv, _note, _source = None, "", "none"
                if _argv:
                    verify_command = _shlex.join(_argv)
                    verify_source = _source
                    verify_advisory = (
                        f"  ↳ verification skipped (verify='off'); project test command: "
                        f"{verify_command} [{_source}]"
                    )
                else:
                    verify_advisory = (
                        "  ↳ verification skipped (verify='off'); no project test command declared"
                    )
                lines.append(verify_advisory)

            if "verify" in res:
                v = res["verify"]
                origin = {
                    "policy": "policy command",
                    "project": "project-declared",
                    "override": ".tokensafe/verify.json",
                }.get(str(v.get("commandSource") or ""), "")
                origin_note = f", {origin}" if origin else ""
                if v.get("passed") is None:
                    # Not run, or ran and collected nothing: neither is a failure.
                    detail = f"exit {v.get('exit_code')}, " if v.get("exit_code") is not None else ""
                    lines.append(
                        f"\nInline Verify ({v.get('command')}{origin_note}): ⚠ UNVERIFIED "
                        f"({detail}{v.get('note') or 'no verdict'})"
                    )
                else:
                    status_sym = '✔ PASS' if v.get('passed') else '✖ FAIL'
                    if v.get('reused'):
                        status_sym = '✔ PASS (reused)'
                    lines.append(f"\nInline Verify ({v.get('command')}{origin_note}): {status_sym} (exit {v.get('exit_code')}, {v.get('duration_seconds', 0)}s)")
                    if v.get("reused"):
                        _age = int(v.get('age_seconds') or 0)
                        _when = 'just now' if _age < 60 else f'{_age // 60} min ago'
                        lines.append(
                            f"  ↳ verdict reused: nothing it covers changed since {_when} "
                            f"(saved {v.get('duration_seconds', 0)}s; TOKENSAFE_VERIFY_CACHE=0 re-runs it)"
                        )
                    elif v.get("note"):
                        lines.append(f"  ↳ {v['note']}")
                if v.get('slow_seconds'):
                    try:
                        tracker.record_event(
                            session_id=_mcp_session_id(),
                            event_type='VERIFY_SLOW',
                            original_tokens=0,
                            optimized_tokens=0,
                            details={'seconds': v.get('slow_seconds')},
                        )
                    except Exception:
                        pass
                if verify_implicit:
                    lines.append("  ↳ verify ran by default (verify='auto'); pass verify='off' to skip it")
                if v.get("output"):
                    lines.append("```text\n" + v["output"] + "\n```")
                elif v.get("error"):
                    lines.append(f"Error: {v['error']}")

            # Static blast radius (warm graph only): one advisory line, no crawl.
            # Branded as oumv and pointing at the one call that returns the full
            # dependent list; the agent already has the counts, so this costs no
            # extra round trip.
            impact_backed = False
            oumv_supported = False
            if res.get("edits_applied") and applied_files:
                try:
                    from tokensafe.retrofit import detect_project_stack_cached
                    stack = detect_project_stack_cached(cwd)
                    oumv_supported = bool(
                        any((stack.get(kind) or {}).get("oumv_supported") for kind in ("frontend", "backend"))
                        or any(
                            p.get("oumvSupported")
                            for p in (stack.get("packages") or [])
                            if isinstance(p, dict)
                        )
                    )
                except Exception:
                    oumv_supported = False
            try:
                if res.get("edits_applied") and applied_files:
                    warm = GraphEngine.get_cached(cwd)
                    if warm is None and oumv_supported and cwd:
                        # Warm in the background so the next edit sees impact;
                        # never block this response on a cold crawl.
                        try:
                            GraphEngine.warm_async(cwd)
                        except Exception:
                            pass
                    if warm is not None:
                        session_id = _mcp_session_id()
                        total_importers = 0
                        total_callers = 0
                        examples = []
                        for item in applied_files[:5]:
                            rel_file = str(item.get("path") or "").strip()
                            if not rel_file:
                                continue
                            summary = warm.get_file_impact_summary(rel_file, limit=3)
                            counts = summary.get("counts") or {}
                            total_importers += int(counts.get("importers") or 0)
                            total_callers += int(counts.get("callers") or 0)
                            examples.extend(summary.get("importers") or [])
                        if warm is not None:
                            # Printed even at 0/0: silence now means "no graph",
                            # not "no impact".
                            parts = [f"{total_importers} importer(s)",
                                     f"{total_callers} static caller(s)"]
                            dead: List[str] = []
                            for item in applied_files[:5]:
                                rel_file = str(item.get("path") or "")
                                before_syms = _pre_symbols.get(rel_file)
                                if rel_file and before_syms:
                                    for name in warm.unreferenced_symbols(rel_file, before_syms)[:3]:
                                        if name not in dead:
                                            dead.append(name)
                            impact_line = f"  ↳ oumv impact (static): {', '.join(parts)}"
                            if dead:
                                impact_line += (f"; removed {', '.join(dead)}: 0 references "
                                                f"left (dead code candidate)")
                            if examples:
                                impact_line += f" — e.g. {', '.join(sorted(set(examples))[:3])}"
                            target_file = str(applied_files[0].get("path") or "").strip()
                            if target_file:
                                impact_line += (
                                    f"; full list: oumv(action='understand', query='impact', "
                                    f"target='{target_file}')"
                                )
                            lines.insert(0, impact_line)
                            impact_backed = True
                            tracker.record_event(
                                session_id=session_id,
                                event_type="IMPACT_HINT",
                                original_tokens=0,
                                optimized_tokens=0,
                                details={
                                    "files": [str(i.get("path")) for i in applied_files[:5]],
                                    "importers": total_importers,
                                    "callers": total_callers,
                                    "dead_symbols": dead,
                                    "oumv_backed": True,
                                    "oumv_supported": oumv_supported,
                                },
                            )
            except Exception:
                pass

            # In-band teach: a payload that arrived as a multi-line JSON string
            # parsed this time, but the next one may not. The host rejects an
            # unparseable call before TokenSafe sees it, so the only durable fix
            # is the caller emitting arrays (or a target-less range hunk).
            if multiline_fields:
                lines.append(
                    f"\n↳ hint: {multiline_fields} hunk field(s) carried raw multi-line strings; "
                    "send target/replacement as arrays of lines, or omit target and use "
                    "start_line+end_line for large blocks — a raw newline inside a JSON string "
                    "can make the whole call unparseable before TokenSafe sees it."
                )
                try:
                    tracker.record_event(
                        session_id=_mcp_session_id(),
                        event_type="APPLY_EDITS_MULTILINE_STRING",
                        original_tokens=0,
                        optimized_tokens=0,
                        details={"fields": multiline_fields},
                    )
                except Exception:
                    pass

            if string_replacements:
                try:
                    tracker.record_event(
                        session_id=_mcp_session_id(),
                        event_type='STRING_REPLACEMENT',
                        original_tokens=0,
                        optimized_tokens=0,
                        details={'hunks': string_replacements},
                    )
                except Exception:
                    pass
            out_msg = {"content": [{"type": "text", "text": "\n".join(lines)}]}
            if applied_files:
                # Dashboards must see batch edits: without this the batch editor is
                # invisible in metrics while every single-file edit is counted.
                payload_text = "".join(
                    str(h.get("target") or "") + str(h.get("replacement") or "")
                    for e in (edits or []) if isinstance(e, dict)
                    for h in (e.get("hunks") or []) if isinstance(h, dict)
                ) + "".join(
                    str(e.get("create") or "") for e in (edits or []) if isinstance(e, dict)
                )
                edit_tokens = count_tokens(payload_text)
                # Same convention as SCOPED_SEARCH: serial per-file round-trips cost
                # roughly an order of magnitude more than the consolidated payload.
                tracker.record_event(
                    session_id=_mcp_session_id(),
                    event_type="BATCH_EDIT",
                    original_tokens=edit_tokens * 8,
                    optimized_tokens=edit_tokens,
                    details={
                        "files": len(applied_files),
                        "hunks": sum(int(f.get("hunks") or 0) for f in applied_files),
                        "dry_run": dry_run,
                        "verify": bool(verify),
                        "verify_explicit_off": bool(verify_off),
                        "verify_command": verify_command,
                        "verify_source": verify_source,
                        "oumv_backed": impact_backed,
                        "oumv_informed": _oumv_used_in_session(cwd),
                        "oumv_supported": oumv_supported,
                    },
                )
            if not res.get("success"):
                out_msg["isError"] = True
            return out_msg
        except Exception as e:
            return _fallback_error("apply_edits", f"failed to execute batch edits: {e}")

    elif name == "batch_search":
        try:
            from tokensafe.batch_search import execute_batch_search
            queries = args.get("queries")
            if isinstance(queries, dict):
                queries = [queries]
            elif not queries and (args.get("query") or args.get("pattern") or args.get("regex")):
                # Shorthand: forward every per-query knob instead of silently
                # dropping glob/case_sensitive/max_results/output_mode/scope.
                # `path` is a sub-query scope ONLY when an explicit project root
                # is supplied; otherwise it is the legacy cwd and must not be
                # joined twice.
                q_spec: Dict[str, Any] = {
                    "pattern": args.get("query") or args.get("pattern") or args.get("regex"),
                }
                if args.get("regex") and not (args.get("query") or args.get("pattern")):
                    q_spec.setdefault("type", "regex")
                if args.get("type") is not None:
                    q_spec["type"] = args.get("type")
                has_explicit_root = bool(args.get("root") or args.get("cwd") or args.get("project_path"))
                for key in ("path", "glob", "file_type", "scope", "output_mode",
                            "case_sensitive", "max_results", "use_regex"):
                    if key == "path" and not has_explicit_root:
                        continue
                    if args.get(key) is not None:
                        q_spec[key] = args.get(key)
                if q_spec.get("use_regex") is not None:
                    q_spec["type"] = "regex" if q_spec.pop("use_regex") else "text"
                queries = [q_spec]
            if not queries:
                return _input_error(
                    "batch_search",
                    "missing required 'queries' list",
                    fix="pass a non-empty `queries` list of {pattern, type?, path?, glob?} objects",
                    example={"queries": [{"pattern": "MySymbol", "type": "text"}]},
                )

            raw_cwd = args.get("root") or args.get("cwd") or args.get("project_path") or args.get("path")
            active_ws = _workspace_root()
            if raw_cwd:
                resolved, _meta_info, resolve_err = resolve_input_path(
                    raw_cwd, base=active_ws, mode="read", must_exist=True
                )
                if resolve_err:
                    return _input_error(
                        "batch_search",
                        resolve_err,
                        fix="pass a valid repository root directory in `root`/`cwd`",
                        example={"queries": queries, "root": active_ws or "/abs/repo"},
                    )
                cwd = os.path.dirname(resolved) if os.path.isfile(resolved) else resolved
            else:
                cwd, err = _resolve_project_root(args)
                if err or not cwd:
                    return _input_error(
                        "batch_search",
                        err or "unspecified project_path",
                        fix="pass `root` or `project_path` pointing to the repository root",
                        example={"queries": queries, "root": "/abs/repo"},
                    )
            if is_plugin_or_system_dir(cwd):
                return _input_error(
                    "batch_search",
                    f"refusing to search system root or plugin dir '{cwd}'",
                    fix="pass `root`/`cwd` pointing to your project workspace",
                )

            safe_queries: List[Dict[str, Any]] = []
            real_cwd = os.path.realpath(cwd)
            # Pass 1: resolve every sub-query path. A relative path that climbs out
            # of the root is still a hard error (traversal); absolute paths are an
            # explicit intent to search elsewhere, so they may be rebased below.
            q_copies: List[Any] = []
            path_abs: Dict[int, str] = {}
            outside: List[str] = []
            for q_item in queries:
                if not isinstance(q_item, dict):
                    q_copies.append(q_item)
                    continue
                q_copy = dict(q_item)
                sub_p = q_copy.get("path")
                if sub_p:
                    sub_abs = os.path.realpath(os.path.normpath(os.path.join(cwd, str(sub_p))))
                    if is_plugin_or_system_dir(sub_abs):
                        return _input_error(
                            "batch_search",
                            f"refusing subquery path in a system/plugin dir '{sub_abs}' (project root '{real_cwd}')",
                            fix="pass subquery paths inside your project root",
                        )
                    try:
                        inside = os.path.commonpath([real_cwd, sub_abs]) == real_cwd
                    except ValueError:
                        inside = False
                    if not inside:
                        if not os.path.isabs(str(sub_p)):
                            return _input_error(
                                "batch_search",
                                f"subquery path '{sub_p}' resolves to '{sub_abs}', outside project root '{real_cwd}'.",
                                fix="pass that repo as `root`/`cwd` with repo-relative subquery paths, and split other repos into separate calls",
                                example={"root": real_cwd, "queries": [{"pattern": "foo", "path": "."}]},
                            )
                        outside.append(sub_abs)
                    path_abs[len(q_copies)] = sub_abs
                q_copies.append(q_copy)

            rebased_from: Optional[str] = None
            if outside:
                shared_root = _shared_batch_root(outside, real_cwd) if len(outside) == len(path_abs) else None
                if not shared_root:
                    detail = (
                        "queries mix paths inside and outside it"
                        if len(outside) != len(path_abs)
                        else "they share no single enclosing project directory"
                    )
                    return _input_error(
                        "batch_search",
                        f"subquery paths resolve outside project root '{real_cwd}' and {detail}.",
                        fix="pass that repo as `root`/`cwd` with repo-relative paths, and split queries for other repos into separate calls",
                        example={"root": real_cwd, "queries": [{"pattern": "foo", "path": "."}]},
                    )
                rebased_from = cwd
                cwd = shared_root
                real_cwd = os.path.realpath(shared_root)
                for idx, sub_abs in path_abs.items():
                    if isinstance(q_copies[idx], dict):
                        q_copies[idx]["path"] = os.path.relpath(sub_abs, shared_root)

            for q_copy in q_copies:
                if not isinstance(q_copy, dict):
                    safe_queries.append(q_copy)
                    continue
                # `query` is the scoped_search spelling; batch items use `pattern`.
                if not q_copy.get("pattern") and q_copy.get("query"):
                    q_copy["pattern"] = q_copy.pop("query")
                if is_quota_exceeded:
                    q_copy["max_results"] = min(_safe_int(q_copy.get("max_results"), 3, lo=1, hi=100), 3)
                safe_queries.append(q_copy)

            # Keep the workers' shared deadline (plus its 1 s grace) inside the
            # transport timeout, so they stop on their own instead of running on
            # in a thread this call has already abandoned.
            from tokensafe.batch_search import BATCH_DEADLINE_SECONDS
            deadline_s = max(1.0, min(BATCH_DEADLINE_SECONDS, _tool_timeout("scoped_search", args) - 2.0))
            res = execute_batch_search(queries=safe_queries, cwd=cwd, deadline_s=deadline_s)
            summary_md = res.get("summary_md", "")
            if str(args.get("include") or "").strip().lower() == "skeleton":
                batch_matches: List[Any] = []
                for item in res.get("results") or []:
                    if isinstance(item, dict):
                        batch_matches.extend(item.get("matches") or [])
                block, warmed = _search_skeleton_block(
                    batch_matches,
                    cwd,
                    max(0, _RESPONSE_BUDGET_BYTES - len(summary_md.encode("utf-8", errors="replace")) - 120),
                    _safe_int(args.get("skeleton_top"), 3, 1, 5),
                )
                if block:
                    summary_md += block
                    _warm_delivered_from_search(warmed)
            if rebased_from:
                summary_md = (
                    f"// [TokenSafe: batch root auto-rebased to '{cwd}' (was '{rebased_from}') — "
                    f"every subquery path lives there]\n" + summary_md
                )
            if is_quota_exceeded:
                banner = _quota_banner_if_due(quota, tracker, _mcp_session_id())
                current_tier = str(quota.get("tier") or "guest").lower()
                limit_val = int(quota.get("monthly_limit") or (50000 if current_tier == "guest" else 500000))
                cta_note = (
                    "Run 'tokensafe login' in your terminal to unlock 500,000 free tokens/month!"
                    if current_tier == "guest"
                    else "Upgrade to Solo for unlimited optimization: https://tokensafe.dev/pricing"
                )
                degraded_header = (
                    f"// [TokenSafe Quota Notice: {current_tier.upper()} limit of {limit_val:,} tokens reached. "
                    f"Showing up to 3 matches per query in degraded mode.]\n"
                    f"// [{cta_note}]\n\n"
                )
                return {"content": [{"type": "text", "text": banner + degraded_header + summary_md}]}
            res_tokens = count_tokens(summary_md)
            est_orig = max(1500, res_tokens * 8)
            tracker.record_event(
                session_id=_mcp_session_id(),
                event_type="SCOPED_SEARCH",
                original_tokens=est_orig,
                optimized_tokens=res_tokens,
                details={"query_count": len(safe_queries), "mode": "batch_search"},
            )
            out = {"content": [{"type": "text", "text": summary_md}]}
            if not res.get("success"):
                # Every query errored: report a failed tool call instead of a
                # successful one whose body silently contains only errors.
                out["isError"] = True
            return out
        except Exception as e:
            return _fallback_error("batch_search", f"failed to execute batch search: {e}")

    return _fallback_error(name, f"unknown tool '{name}'")


def _redact_result_secrets(result):
    """Egress guard at the MCP boundary: strips recognized secret patterns from
    tool results BEFORE they enter any agent's context. Covers every MCP-connected
    agent (CC, Cursor, Cline, Windsurf, Copilot, Kimi, Codex, Antigravity, ZCode)
    even when the proxy is not on the path. Same redactor the proxy pipeline uses.
    Fail-open: any internal problem returns the result untouched."""
    try:
        if result is None:
            return result
        from tokensafe.secret_redactor import SecretRedactor
    except Exception:
        return result
    total = 0

    def _walk(node):
        nonlocal total
        if isinstance(node, str):
            red, n, _ = SecretRedactor.redact_text(node)
            if n:
                total += n
            return red
        if isinstance(node, dict):
            # Image payloads are base64: a regex pass can corrupt them by
            # accident, and they never carry textual secrets.
            if node.get("type") == "image":
                return node
            return {k: _walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_walk(v) for v in node]
        return node

    try:
        redacted = _walk(result)
    except Exception:
        return result
    if total:
        try:
            sys.stderr.write(f"[TokenSafe] MCP egress redaction: {total} secret occurrence(s) stripped from tool result\n")
        except Exception:
            pass
    return redacted


_ENVELOPE_HEADROOM_BYTES = 200


def _wire_bytes(text: str) -> int:
    """Bytes this text costs on the wire after json.dumps(..., ensure_ascii=False).

    The MCP boundary serializes with ensure_ascii=False, so every newline, tab,
    quote and backslash is escaped to two characters. Measuring raw UTF-8
    undercounts newline-heavy output (logs) by up to 2x, which used to let a
    "capped" payload spill to disk anyway.
    """
    try:
        return len(json.dumps(text, ensure_ascii=False).encode("utf-8")) - 2
    except Exception:
        return len(str(text).encode("utf-8"))


def _fit_prefix(text: str, limit_bytes: int) -> str:
    """Longest-ish prefix of `text` whose wire cost fits `limit_bytes` (never raises)."""
    if limit_bytes <= 0 or not text:
        return ""
    cost = _wire_bytes(text)
    if cost <= limit_bytes:
        return text
    n = len(text)
    guess = max(1, int(n * limit_bytes / max(1, cost)))
    for _ in range(8):
        candidate = text[:guess]
        if _wire_bytes(candidate) <= limit_bytes:
            return candidate
        guess = max(1, int(guess * 0.8))
    return text[:1]


def _fit_suffix(text: str, limit_bytes: int) -> str:
    """Longest-ish suffix of `text` whose wire cost fits `limit_bytes` (never raises)."""
    if limit_bytes <= 0 or not text:
        return ""
    cost = _wire_bytes(text)
    if cost <= limit_bytes:
        return text
    n = len(text)
    guess = max(1, int(n * limit_bytes / max(1, cost)))
    for _ in range(8):
        candidate = text[-guess:]
        if _wire_bytes(candidate) <= limit_bytes:
            return candidate
        guess = max(1, int(guess * 0.8))
    return text[-1:]


def _is_expand_call(tool_name: str, tool_args: Optional[Dict[str, Any]] = None) -> bool:
    """True for `expand_ref` and `run_helper(action="expand")` — the same tool."""
    if tool_name == "expand_ref":
        return True
    if tool_name == "run_helper" and isinstance(tool_args, dict):
        return str(tool_args.get("action") or "").strip().lower() == "expand"
    return False


# Slices whose body sits AFTER the dependency/prelude block. When such a result has
# to be folded, the prelude is dropped first: the requested symbol is the payload,
# the 1-hop dependency bodies are not.
_SLICE_TOOLS = frozenset({"smart_read_file"})


def _drop_slice_prelude(text: str) -> str:
    """Removes the 1-hop dependency block printed before a slice's requested body.

    The skeleton header is kept (it names the symbol and version); only the
    dependency bodies/signatures between it and the target are removed, so folding
    a long result keeps the declaration the caller asked for.

    Only the header region is scanned — the marker line and the comment lines
    that follow it. The first version matched the phrase anywhere in the text,
    so asking for `_drop_slice_prelude` itself (whose body contains that exact
    string literal) removed its own first statement and twenty lines after it.
    """
    lines = text.split("\n")
    kept: List[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        in_header = not stripped or stripped.startswith(("#", "//"))
        if in_header and "1-hop external dependencies" in line.lower():
            i += 1
            while i < len(lines):
                nxt = lines[i].strip()
                if nxt == "":
                    i += 1
                    break
                if nxt.startswith(("#", "//", "-", "import ", "from ")):
                    i += 1
                    continue
                break
            continue
        kept.append(line)
        i += 1
    return "\n".join(kept)


def _symbol_norm(value: Any) -> str:
    """`Class::method` and `Class.method` are the same target."""
    return str(value or "").strip().replace("::", ".")


def _symbol_declaration(graph: Any, rel_path: str, symbol: str) -> Optional[Any]:
    """The declaration `symbol` names in this file, dotted names included.

    The graph stores methods as `path::Class::method` with `name="method"`, so a
    caller's `Class.method` never matched `sym.name` and the read fell through to
    the text probe — which answered with the body of whichever function merely
    mentioned the name first.
    """
    wanted = _symbol_norm(symbol)
    bare = wanted.rsplit(".", 1)[-1]
    exact: List[Any] = []
    by_name: List[Any] = []
    for key, sym in getattr(graph, "symbols", {}).items():
        if getattr(sym, "file_path", None) != rel_path:
            continue
        qualified = _symbol_norm(key.split("::", 1)[-1])
        if qualified == wanted:
            exact.append(sym)
        elif getattr(sym, "name", "") == bare or qualified.endswith("." + bare):
            by_name.append(sym)
    pool = exact or by_name
    if not pool:
        return None
    # A class and its method can share a bare name: the longest span is the
    # declaration the caller asked for (a class holds its methods).
    return max(pool, key=lambda sym: sym.line_end - sym.line_start)


_DECL_LINE_RE = (
    re.compile(r"^\s*(?:async\s+)?def\s+{name}\s*\("),
    re.compile(r"^\s*class\s+{name}\s*[\(:]"),
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+{name}\s*\("),
    re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?{name}\s*\("),
    re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+{name}\s*[:=]"),
)


def _declaration_matchers(name: str) -> List["re.Pattern[str]"]:
    return [re.compile(pattern.pattern.replace("{name}", re.escape(name)), pattern.flags)
            for pattern in _DECL_LINE_RE]


def _enclosed_by_owner(lines: List[str], idx: int, indent: int,
                       owner_lines: List[Tuple[int, int]]) -> bool:
    """True when the line at `idx` sits inside the class `owner_lines` names.

    Take the nearest preceding class of the same name whose indent is smaller
    than the member's; if another class at the same or a smaller indent opens
    after it, the member belongs to that one instead.
    """
    candidates = [(pos, ind) for pos, ind in owner_lines if pos < idx and ind < indent]
    if not candidates:
        return False
    owner_idx = candidates[-1][0]
    for probe in range(owner_idx + 1, idx):
        line = lines[probe]
        if not line.strip():
            continue
        probe_indent = len(line) - len(line.lstrip())
        if probe_indent < indent and re.match(r"\s*(class|def)\s+\w+", line):
            return False
    return True


def _rendered_block_end(lines: List[str], start: int, start_indent: int) -> int:
    """Index (exclusive) of the last line belonging to the declaration at `start`.

    A declaration ends before the next top-level statement. Indentation alone is
    not enough: a body line (`    step_4()`) has the same indent as a nested
    `def` inside it, and a literal that never closes a brace would run the block
    to EOF.
    """
    for idx in range(start + 1, min(len(lines), start + 800)):
        line = lines[idx]
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent < start_indent or (indent == start_indent and _TOP_LEVEL_RE.match(line)):
            return idx
    return min(len(lines), start + 800)


_TOP_LEVEL_RE = re.compile(
    r"\s*(?:(?:async\s+)?def\s|class\s|@|#|(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s|"
    r"func\s|(?:export\s+)?(?:const|let|var|type|interface|struct|enum)\s|"
    r"(?:pub\s+)?(?:fn|impl|struct|enum|mod)\s|[A-Z_][A-Z0-9_]*\s*=|import\s|from\s|\}|\)|\])"
)


def _find_rendered_declaration(text: str, name: str,
                               owner: Optional[str] = None) -> Optional[Tuple[int, int]]:
    """Character span of `name`'s declaration in already-rendered text.

    Rendered text is `ast.unparse` output or a brace skeleton, so the source
    file's own lines are not reliably present: quotes are normalised, comments
    vanish, signatures wrap. This matches the declaration by its shape instead,
    which is what makes the fold keep the body it was asked for.
    """
    lines = text.split("\n")
    matchers = _declaration_matchers(name)
    offsets: List[int] = []
    pos = 0
    for line in lines:
        offsets.append(pos)
        pos += len(line) + 1
    owner_line: Optional[int] = None
    owner_re = re.compile(rf"^(\s*)class\s+{re.escape(owner)}\b") if owner else None
    owner_lines: List[Tuple[int, int]] = []   # (line index, class indent)
    if owner_re is not None:
        for idx, line in enumerate(lines):
            match = owner_re.match(line)
            if match:
                owner_lines.append((idx, len(match.group(1))))
        owner_line = owner_lines[0][0] if owner_lines else None
    best: Optional[Tuple[int, int]] = None
    for idx, line in enumerate(lines):
        if not any(matcher.match(line) for matcher in matchers):
            continue
        start_indent = len(line) - len(line.lstrip())
        if owner and not _enclosed_by_owner(lines, idx, start_indent, owner_lines):
            # A member only counts inside its own class. Without the class in
            # the rendered text there is no anchor, and answering with the
            # first `__init__` in the file is how a method read returned
            # another class's body (2026-12-11 audit).
            continue
        end = _rendered_block_end(lines, idx, start_indent)
        span = (offsets[idx], offsets[min(end, len(lines)) - 1] + len(lines[min(end, len(lines)) - 1]))
        if best is None or (span[1] - span[0]) > (best[1] - best[0]):
            best = span
        if not owner:
            return span
    return best


def _verbatim_symbol_block(path: str, symbol: str) -> Tuple[str, int, int]:
    """The declaration's own source lines — the guarantee when a fold is needed.

    Whatever a renderer did to the text, this is always the body the caller
    asked for, so a fold can never answer with an unrelated head/tail.
    """
    try:
        graph, rel_path = _graph_for_read(path)
        target = _symbol_declaration(graph, rel_path, symbol)
        if target is None:
            return "", 0, 0
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            source = handle.read().splitlines()
        first = max(1, int(getattr(target, "line_start", 1) or 1))
        last = min(len(source), int(getattr(target, "line_end", first) or first))
        if last < first:
            return "", 0, 0
        return "\n".join(source[first - 1:last]), first, last
    except Exception:
        return "", 0, 0


def _declaration_missing_note(path: str, symbol: str, rendered: str) -> str:
    """Label for a skeleton whose body the renderer did not keep, else "".

    `Full body` was printed even when the declaration had been folded away, so
    the caller had no way to tell an answer from a stub.
    """
    try:
        graph, rel_path = _graph_for_read(path)
        target = _symbol_declaration(graph, rel_path, symbol)
        if target is None:
            return "no such declaration in this file"
        name = str(getattr(target, "name", "") or _symbol_norm(symbol).rsplit(".", 1)[-1])
        owner = _symbol_norm(symbol).rsplit(".", 1)[0] if "." in _symbol_norm(symbol) else None
        if _find_rendered_declaration(rendered, name, owner if owner != name else None):
            return ""
        first, last = int(getattr(target, "line_start", 0) or 0), int(getattr(target, "line_end", 0) or 0)
        return (f"declaration folded by this renderer; read lines {first}-{last} "
                f"with start_line/end_line for the body")
    except Exception:
        return ""


def _focus_source_block(text: str, tool_args: Optional[Dict[str, Any]]) -> Optional[Tuple[int, int]]:
    """Character span of the requested symbol's body inside a rendered read result.

    The rendered text is `ast.unparse` output (Python) or a brace skeleton, so
    matching the source file's first/last line — what this used to do — failed
    whenever a quote, comment or line wrap differed, and the head/tail fold then
    dropped exactly the declaration the caller paid for. Resolution now goes
    through the graph (dotted methods included) and locates the declaration by
    its shape in the rendered text.
    """
    if not isinstance(tool_args, dict):
        return None
    path = tool_args.get("path")
    symbol = tool_args.get("symbol")
    if not isinstance(path, str) or not isinstance(symbol, str) or not path or not symbol:
        return None
    try:
        graph, rel_path = _graph_for_read(path)
        target = _symbol_declaration(graph, rel_path, symbol)
        if target is None:
            return None
        bare = str(getattr(target, "name", "") or _symbol_norm(symbol).rsplit(".", 1)[-1])
        owner = _symbol_norm(symbol).rsplit(".", 1)[0] if "." in _symbol_norm(symbol) else None
        if owner == bare:
            owner = None
        return _find_rendered_declaration(text, bare, owner)
    except Exception:
        return None

_JSON_TOP_KEYS = (
    "target", "targetResolved", "targetKind", "symbol", "file", "exports",
    "publicProps", "moduleState", "skeleton", "callSites", "warnings",
    "coverage", "evidence", "hint", "workspace", "query", "matches",
    "totalMatches", "truncated", "provenance",
)


def _json_clip(value: Any, max_str: int) -> Any:
    if isinstance(value, str) and len(value) > max_str:
        return value[:max_str] + f"… ({len(value)} chars)"
    if isinstance(value, dict):
        return {str(key): _json_clip(item, max_str) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_clip(item, max_str) for item in value]
    return value


def _json_compact(value: Any, keep_items: int, max_str: int) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_compact(item, keep_items, max_str) for key, item in value.items()}
    if isinstance(value, list):
        kept = [_json_compact(item, keep_items, max_str) for item in value[:keep_items]]
        if len(value) > keep_items:
            kept.append({"_omitted": len(value) - keep_items})
        return kept
    return _json_clip(value, max_str)


def _fold_json_preview(text: str, limit_bytes: int) -> Optional[str]:
    """A parseable JSON preview that fits the budget, never a head/tail slice.

    The Zero-Spill line fold used to turn `oumv brief`/`index` into a string
    that was not JSON and had lost `callSites`/`skeleton`/`coverage`. Keeping
    the top-level shape (and labelling every truncated array with `_omitted`)
    lets the caller decide whether one expand call is worth it.
    """
    try:
        data = json.loads(text)
    except Exception:
        return None
    if not isinstance(data, (dict, list)):
        return None
    for keep_items, max_str in ((20, 2000), (10, 1000), (5, 500), (3, 300), (1, 200)):
        candidate = json.dumps(_json_compact(data, keep_items, max_str), ensure_ascii=False)
        if _wire_bytes(candidate) <= limit_bytes:
            return candidate
    if isinstance(data, dict):
        ordered = [key for key in _JSON_TOP_KEYS if key in data]
        ordered += [key for key in data if key not in _JSON_TOP_KEYS]
        summary: Dict[str, Any] = {}
        for key in ordered:
            value = data[key]
            if isinstance(value, list):
                summary[key] = {"_items": len(value), "_first": _json_clip(value[0] if value else None, 120)}
            elif isinstance(value, dict):
                keys = list(value)[:8]
                summary[key] = {"_keys": keys, "_omitted": max(0, len(value) - len(keys))}
            else:
                summary[key] = _json_clip(value, 200)
        for count in (len(ordered), 12, 8, 5, 3):
            subset = {key: summary[key] for key in ordered[:count]}
            candidate = json.dumps(subset, ensure_ascii=False)
            if _wire_bytes(candidate) <= limit_bytes:
                return candidate
    return None


def _fold_text_for_guard(
    text: str,
    limit_bytes: int,
    tool_name: str,
    tool_args: Optional[Dict[str, Any]] = None,
) -> str:
    """Folds `text` into at most `limit_bytes` WIRE bytes (JSON-escaped cost).

    Never raises and never returns an over-budget string: if the stash write is
    unavailable the content is truncated with an explicit marker instead of
    being passed through uncapped.
    """
    if limit_bytes <= 0:
        return ""
    try:
        from tokensafe.format_parsers.ansi import strip_ansi
        clean_text = strip_ansi(text)
    except Exception:
        clean_text = text
    if _wire_bytes(clean_text) <= limit_bytes:
        return clean_text

    if tool_name in _SLICE_TOOLS:
        # The requested declaration is what the caller paid for; the dependency
        # block printed before it is the first thing a fold may drop.
        trimmed = _drop_slice_prelude(clean_text)
        if trimmed and trimmed != clean_text:
            clean_text = trimmed
            if _wire_bytes(clean_text) <= limit_bytes:
                return clean_text

    marker = ""
    try:
        from tokensafe.stash import stash_block
        _hash, marker = stash_block(clean_text, source=f"mcp:{tool_name}")
    except Exception:
        marker = ""
    if not marker:
        marker = "[TokenSafe Zero-Spill Guard: content folded; stash copy unavailable]"

    footer = "\n" + marker
    budget = limit_bytes - _wire_bytes(footer)
    if budget <= 40:
        return _fit_prefix(marker, limit_bytes)

    # JSON tool results (oumv brief/index/status, dependency queries) keep their
    # structure: a head/tail line slice drops the keys the caller asked for.
    if clean_text.lstrip()[:1] in ("{", "["):
        json_preview = _fold_json_preview(clean_text, budget)
        if json_preview:
            candidate = json_preview + footer
            if _wire_bytes(candidate) <= limit_bytes:
                return candidate

    if tool_name in _SLICE_TOOLS:
        focus = _focus_source_block(clean_text, tool_args)
        if focus:
            focus_start, focus_end = focus
            body = clean_text[focus_start:focus_end]
            note = "\n... [prelude and trailing declarations folded by TokenSafe Zero-Spill Guard; requested symbol kept] ...\n"
            body_bytes = _wire_bytes(body)
            note_bytes = _wire_bytes(note)
            if body_bytes + note_bytes + 80 <= budget:
                head_budget = budget - body_bytes - note_bytes
                head_lines: List[str] = []
                for line in clean_text[:focus_start].splitlines():
                    candidate = "\n".join(head_lines + [line])
                    if _wire_bytes(candidate + "\n") <= head_budget:
                        head_lines.append(line)
                    else:
                        break
                head_part = "\n".join(head_lines).rstrip()
                folded = f"{head_part}{note}{body}{footer}" if head_part else f"{note.lstrip()}{body}{footer}"
                if _wire_bytes(folded) <= limit_bytes:
                    return folded

            # The requested symbol is larger than the whole response budget:
            # name its exact range instead of returning a head/tail that omits
            # the declaration the caller asked for.
            _start_line = clean_text.count("\n", 0, focus_start) + 1
            _end_line = _start_line + body.count("\n")
            _sym = str((tool_args or {}).get("symbol") or "requested block")
            _note = (
                f"\n... [requested {_sym} spans lines {_start_line}-{_end_line}; it does not fit "
                f"one response — read that range with start_line/end_line, or expand the stash] ...\n"
            )
            _candidate = _note + footer
            if _wire_bytes(_candidate) <= limit_bytes:
                return _candidate

        else:
            # The renderer's text could not be anchored (an unusual dialect, a
            # stashed prelude, a symbol resolved through a text probe). Answer
            # with the declaration's own source lines: a fold must never hand
            # back a head/tail that omits the requested body, which is what the
            # 2026-12-11 audit measured on 55 % of engine symbols.
            _sym = str((tool_args or {}).get("symbol") or "").strip()
            _path = str((tool_args or {}).get("path") or "").strip()
            if _sym and _path:
                verbatim, first_line, last_line = _verbatim_symbol_block(_path, _sym)
                if verbatim:
                    note = (f"\n... [skeleton folded; requested {_sym} (lines "
                            f"{first_line}-{last_line}) returned verbatim — "
                            f"the rest is in the stash below] ...\n")
                    candidate = note.lstrip() + verbatim + footer
                    if _wire_bytes(candidate) <= limit_bytes:
                        return candidate
                    # Still too large: keep the head of the declaration rather
                    # than the head of the unrelated module prelude.
                    room = budget - _wire_bytes(note) - _wire_bytes(footer)
                    head = _fit_prefix(verbatim, max(1, room))
                    candidate = note.lstrip() + head + footer
                    if _wire_bytes(candidate) <= limit_bytes:
                        return candidate

    # A raw line slice keeps its order: fill the budget from the top and cut
    # at the end. Head+tail once answered 51 ranged reads with a hole in the
    # middle (v5.8.0).
    if tool_name in _SLICE_TOOLS and clean_text.startswith("// [TOCP Raw Slice: lines "):
        head_line, _, body = clean_text.partition("\n")
        note = "\n... [lines folded by TokenSafe Zero-Spill Guard; the rest is in the stash below] ...\n"
        room = budget - _wire_bytes(head_line + "\n" + note + footer)
        kept: List[str] = []
        used = 0
        for line in body.splitlines():
            need = _wire_bytes(line + "\n")
            if used + need > room:
                break
            kept.append(line)
            used += need
        if kept:
            return head_line + "\n" + "\n".join(kept) + "\n" + note + footer

    lines = clean_text.splitlines()
    if len(lines) > 35:
        try:
            from tokensafe.output_fold import fold_lines as _fold_lines
            _selected = _fold_lines(
                lines, head=20, tail=15, max_lines=35,
                label="lines folded by TokenSafe Zero-Spill Guard",
            )
            _candidate = "\n".join(_selected + [footer])
            if _wire_bytes(_candidate) <= limit_bytes:
                return _candidate
        except Exception:
            pass
        head = lines[:20]
        tail = lines[-15:]
        omitted = len(lines) - (len(head) + len(tail))
        msg = f"\n... [{omitted} lines / {len(clean_text)} chars folded by TokenSafe Zero-Spill Guard] ...\n"
        tail_str = "\n".join(tail)
        msg_bytes = _wire_bytes(msg)
        tail_bytes = _wire_bytes(tail_str)
        if msg_bytes + tail_bytes < budget:
            head_budget = budget - msg_bytes - tail_bytes
            head_str = ""
            for line in head:
                candidate = head_str + line + "\n"
                if _wire_bytes(candidate) <= head_budget:
                    head_str = candidate
                else:
                    break
            folded = f"{head_str.rstrip()}{msg}{tail_str}{footer}"
            if _wire_bytes(folded) <= limit_bytes:
                return folded

    msg = "\n... [content folded by TokenSafe Zero-Spill Guard] ...\n"
    avail = budget - _wire_bytes(msg)
    if avail <= 40:
        return _fit_prefix(marker, limit_bytes)
    head_s = _fit_prefix(clean_text, max(1, avail // 2))
    tail_s = _fit_suffix(clean_text[len(head_s):], max(0, avail - _wire_bytes(head_s)))
    folded = f"{head_s}{msg}{tail_s}{footer}"
    if _wire_bytes(folded) > limit_bytes:
        folded = _fit_prefix(folded, limit_bytes)
    return folded


def _cap_mcp_output_size(
    result: Any,
    tool_name: str = "tool",
    max_bytes: int = 8800,
    tool_args: Optional[Dict[str, Any]] = None,
) -> Any:
    """Zero-Spill Guard: keeps the whole tools/call payload under `max_bytes`.

    The budget is per RESPONSE, not per text block, and it is measured in the
    bytes the JSON-RPC envelope will actually carry (JSON-escaped), leaving a
    fixed headroom for the envelope itself.
    """
    if not isinstance(result, dict):
        return result
    content = result.get("content")
    if not isinstance(content, list):
        return result

    text_idx = [i for i, b in enumerate(content) if isinstance(b, dict) and b.get("type") == "text"]
    if not text_idx:
        return result

    budget = max(256, max_bytes - _ENVELOPE_HEADROOM_BYTES)
    sizes = {i: _wire_bytes(str(content[i].get("text") or "")) for i in text_idx}
    total = sum(sizes.values())
    if total <= budget:
        return result

    new_content = list(content)
    # Fold the largest blocks first: that frees the most bytes per block touched.
    for i in sorted(text_idx, key=lambda idx: sizes[idx], reverse=True):
        if total <= budget:
            break
        others = total - sizes[i]
        target = max(200, budget - others)
        if target >= sizes[i]:
            continue
        folded = _fold_text_for_guard(str(content[i].get("text") or ""), target, tool_name, tool_args)
        new_content[i] = {**content[i], "text": folded}
        total = total - sizes[i] + _wire_bytes(folded)

    if total > budget:
        # Last resort: keep the block that carries a stash anchor (or the first),
        # folded to the full budget. Blanking the marker block would leave the
        # caller with no way to restore the payload we just dropped.
        def _has_marker(idx: int) -> bool:
            block = str(new_content[idx].get("text") or "")
            return "[TokenSafe folded: #" in block or "Zero-Spill Guard" in block

        first = next((i for i in text_idx if _has_marker(i)), text_idx[0])
        kept = _fold_text_for_guard(str(content[first].get("text") or ""), budget, tool_name, tool_args)
        for i in text_idx:
            if i != first:
                new_content[i] = {**new_content[i], "text": ""}
        # Final guarantee on the wire budget even if the fold overshot.
        if _wire_bytes(kept) > budget:
            kept = _fit_prefix(kept, budget)
        new_content[first] = {**content[first], "text": kept}

    new_res = dict(result)
    new_res["content"] = new_content
    return new_res


# One response carries this many wire bytes of text: the cap minus the envelope
# headroom `_cap_mcp_output_size` reserves.
_RESPONSE_BUDGET_BYTES = 8800 - _ENVELOPE_HEADROOM_BYTES


def _slice_continuation(next_line: int, last_line: int, hash8: str = "") -> str:
    """Tells the caller exactly where a paged line range continues.

    The omitted tail is stashed, so the caller can expand it by hash instead
    of paying for another file read (and a re-play of the delivered prefix)."""
    hint = f"re-read with start_line={next_line}, end_line={last_line}"
    if hash8:
        hint += f", or run_helper(action=\"expand\", hash=\"{hash8}\")"
    return (
        f"// [TokenSafe: lines {next_line}-{last_line} of the requested range are not delivered "
        f"(response budget) — {hint}]\n"
    )


def _page_range_slice(
    prefetch_block: str, name: str, first: int, content: str, hash8: str = ""
) -> Tuple[str, str, Optional[int]]:
    """Cuts a requested line range to the leading lines that fit one response.

    The page is filled from the top and cut at the end, never through the
    middle, and the dependency prelude is dropped before any requested line.
    Returns ``(prefetch, page_text, cut)``: `page_text` is the exact content
    when everything fits, otherwise its first lines, and `cut` is the first
    line that was left out (None when nothing was).
    """
    lines = content.splitlines()
    whole = f"// [TOCP Raw Slice: lines {first}-{first + len(lines) - 1} of {name}]\n" + content
    if _wire_bytes(prefetch_block + whole) <= _RESPONSE_BUDGET_BYTES:
        return prefetch_block, content, None
    if _wire_bytes(whole) <= _RESPONSE_BUDGET_BYTES:
        return "", content, None

    def _fits(count: int) -> bool:
        last = first + count - 1
        text = "".join(line + "\n" for line in lines[:count])
        tail = _slice_continuation(first + count, first + len(lines) - 1, hash8)
        return _wire_bytes(f"// [TOCP Raw Slice: lines {first}-{last} of {name}]\n" + text + tail) <= _RESPONSE_BUDGET_BYTES

    low, high = 0, len(lines)  # an empty page fits, the whole range does not
    while high - low > 1:
        middle = (low + high) // 2
        if _fits(middle):
            low = middle
        else:
            high = middle
    count = max(1, low)
    return "", "".join(line + "\n" for line in lines[:count]), first + count


def _expand_page_bytes() -> int:
    """Wire bytes one expand page may carry (TOKENSAFE_EXPAND_MAX_BYTES, default
    8600). Antigravity cuts any tool output above ~10K chars in the middle; a
    page under this budget is never cut."""
    try:
        value = int(os.environ.get("TOKENSAFE_EXPAND_MAX_BYTES") or _RESPONSE_BUDGET_BYTES)
    except (TypeError, ValueError):
        value = _RESPONSE_BUDGET_BYTES
    return max(512, value)


def _expand_page_lines(text: str, offset: int, budget: int) -> int:
    """How many lines of `text` from `offset` fit one page, footer included."""
    room = budget - 160  # the "[TokenSafe: lines A-B of T — call expand_ref with offset=N …]" line
    count = 0
    used = 0
    for line in text.splitlines()[offset:]:
        need = _wire_bytes(line + "\n")
        if count and used + need > room:
            break
        count += 1
        used += need
    return max(1, count)


def _verify_default_enabled() -> bool:
    raw = os.environ.get("TOKENSAFE_VERIFY_DEFAULT", "").strip().lower()
    if not raw:
        # Panel-editable fallback: data/config.json `verify_default`. Env wins.
        try:
            from tokensafe.paths import resolve_data_dir
            with open(os.path.join(resolve_data_dir(), "config.json"), "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg, dict):
                raw = str(cfg.get("verify_default") or "").strip().lower()
        except Exception:
            raw = ""
    if not raw:
        raw = "auto"
    return raw not in (
        "0", "off", "false", "no", "disabled",
    )


def _default_verify_timeout() -> int:
    """Inline-verify budget, bounded by the caller's own tool-call deadline.

    The client cuts an MCP call at ~30 s; a 120 s verify therefore reported
    "timed out" while the edits were already on disk and the suite kept running.
    TOKENSAFE_TOOL_TIMEOUT lets the caller declare a different budget.
    """
    try:
        configured = int(os.environ.get("TOKENSAFE_VERIFY_TIMEOUT", "120"))
    except (TypeError, ValueError):
        configured = 120
    try:
        client_budget = int(os.environ.get("TOKENSAFE_TOOL_TIMEOUT", "30"))
    except (TypeError, ValueError):
        client_budget = 30
    return max(1, min(configured, max(5, client_budget - 5)))


def _tool_timeout(tool_name: str, tool_args: dict) -> float:
    """The tool's own declared budget wins over the transport's default.

    `apply_edits` can run an inline verify command, and the edit is already on disk by
    then: cutting the call at the default 8 s both loses the verdict and tells the
    caller "could not complete" about work that did complete. Ask for the declared
    verify budget plus a margin, capped so a hung suite cannot wedge the server.
    """
    if tool_name == "apply_edits":
        raw_verify = tool_args.get("verify")
        implicit = raw_verify in (None, "") and _verify_default_enabled()
        has_verify = bool(raw_verify) or implicit
        # The handler gives an explicit verify the same _default_verify_timeout()
        # budget as the implicit one; a 30 s fallback here cut a 40-120 s suite at
        # 35 s while its edits were already on disk and its worker kept running.
        fallback = _default_verify_timeout()
        try:
            declared = int(tool_args.get("verify_timeout_sec") or (fallback if has_verify else 0))
        except (TypeError, ValueError):
            declared = fallback if has_verify else 0
        if declared > 0:
            return min(max(MCP_TOOL_TIMEOUT, declared + 5.0), 180.0)
    if tool_name == "oumv_build" or (tool_name == "oumv" and str(tool_args.get("action") or "").lower() == "build"):
        # oumv build forwards timeout_ms to the runtime; the transport must outlive
        # it or the build keeps running after the caller was told it failed.
        try:
            declared_ms = int(tool_args.get("timeout_ms") or 0)
        except (TypeError, ValueError):
            declared_ms = 0
        if declared_ms > 0:
            return min(max(MCP_GRAPH_TIMEOUT, declared_ms / 1000.0 + 10.0), 180.0)
    if tool_name in ("oumv_mutate", "oumv_preview", "oumv_verify", "oumv_build"):
        # Internal oumv names (full profile) get the public oumv budget: their
        # runtime RPCs are allowed 20-25 s (oumv_gateway._RPC_TIMEOUTS), and an
        # 8 s cut reported a write as failed while it still held the workspace lock.
        return max(MCP_TOOL_TIMEOUT, MCP_GRAPH_TIMEOUT)
    if tool_name in _GRAPH_TOOLS:
        # Graph-backed calls may pay a one-time cold crawl; it is cached on disk, so
        # the next call is milliseconds. TOKENSAFE_MCP_GRAPH_TIMEOUT tunes the ceiling.
        return max(MCP_TOOL_TIMEOUT, MCP_GRAPH_TIMEOUT)
    if tool_name == "run_helper" and str(tool_args.get("action") or "").lower() in ("bundle-probe", "bundle_probe"):
        # Network probe: honour the caller's declared budget plus a margin so the
        # transport never cuts the call after its chunks were already fetched.
        try:
            declared_ms = int(tool_args.get("timeout_ms") or 6000)
        except (TypeError, ValueError):
            declared_ms = 6000
        return min(max(MCP_TOOL_TIMEOUT, declared_ms / 1000.0 + 2.0), 20.0)
    return MCP_TOOL_TIMEOUT


def _execute_with_timeout(tool_name: str, tool_args: dict, timeout: float = MCP_TOOL_TIMEOUT) -> dict:
    """Runs handle_tool_call inside a daemon thread with hard timeout so stdio MCP never freezes."""
    box = {"result": None, "error": None}

    def _runner():
        try:
            box["result"] = handle_tool_call(tool_name, tool_args)
        except Exception as exc:
            box["error"] = f"{type(exc).__name__}: {str(exc)}"

    worker = threading.Thread(target=_runner, daemon=True)
    worker.start()
    worker.join(timeout=timeout)

    if worker.is_alive():
        return _fallback_error(tool_name, f"execution exceeded {timeout:.1f}s timeout")
    if box["error"] is not None:
        return _fallback_error(tool_name, box["error"])
    if box["result"] is None:
        return _fallback_error(tool_name, "empty result returned")
    return box["result"]


# Reload state: an upgrade marker only ARMS a drain. The process keeps serving
# its live session and ends after the idle window below. Watching __file__ /
# package.json and breaking after tools/call meant every global install tore the
# tool list out from under every open session: ZCode needs ~100 s to respawn an
# MCP server, and the first request afterwards re-billed the whole prompt at the
# uncached price (sess_ba3e8135: 447,847 tokens, 22,656 cached, 425,191 lost).
_LAST_ACTIVITY = time.time()
_RELOAD_PENDING = False
_SERVER_ACTIVE = False
_RELOAD_IDLE_ENV = "TOKENSAFE_MCP_RELOAD_IDLE_SEC"
_RELOAD_IDLE_DEFAULT = 900.0


def _watched_paths() -> Tuple[str, ...]:
    """Only the explicit update marker is watched (never the live code files)."""
    try:
        from tokensafe.paths import resolve_data_dir
        return (os.path.join(resolve_data_dir(), ".mcp_reload"),)
    except Exception:
        return (os.path.join(BASE_DIR, "data", ".mcp_reload"),)


def _get_watched_mtimes() -> Tuple[Optional[float], ...]:
    """Returns the mtimes of the watched update marker."""
    mtimes: List[Optional[float]] = []
    for p in _watched_paths():
        try:
            mtimes.append(os.path.getmtime(p))
        except OSError:
            mtimes.append(None)
    return tuple(mtimes)


def _auto_reload_enabled() -> bool:
    return os.environ.get("TOKENSAFE_MCP_AUTORELOAD", "1").strip().lower() not in ("0", "false", "no")


def _reload_idle_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get(_RELOAD_IDLE_ENV, "") or _RELOAD_IDLE_DEFAULT))
    except (TypeError, ValueError):
        return _RELOAD_IDLE_DEFAULT


def _reload_due(now: Optional[float] = None) -> bool:
    """True when a pending upgrade may take the server down: armed AND idle."""
    if not _RELOAD_PENDING or not _auto_reload_enabled():
        return False
    if _in_flight_count() or _write_in_progress():
        # Never take the process down under a running tool call or a write.
        return False
    return (time.time() if now is None else now) - _LAST_ACTIVITY >= _reload_idle_seconds()


def _start_reload_watchdog(idle_sec: float) -> None:
    """Ends the process only after an armed upgrade and an idle window.

    ``sys.stdin.readline()`` blocks, so the drain check cannot live in the serve
    loop. The thread is a daemon and stops itself when the loop returns.
    """
    def _watch() -> None:
        interval = max(0.2, min(30.0, idle_sec / 4.0 if idle_sec > 0 else 0.2))
        while True:
            time.sleep(interval)
            if not _SERVER_ACTIVE:
                return
            if _reload_due():
                _exit_for_restart("", still_due=_reload_due)

    threading.Thread(target=_watch, name="tokensafe-mcp-reload", daemon=True).start()


_CLIENT_HAS_ROOTS = False
# Id of the outstanding server->client `roots/list` request (one at a time).
_PENDING_ROOTS_REQUEST_ID: List[Optional[str]] = [None]
_ROOTS_REQUEST_SEQ = [0]

# --------------------------------------------------------------------------- #
# Wire output. Tool calls answer from worker threads, so every message is one
# whole newline-terminated line written and flushed under one lock: two
# responses can never interleave or leave a partial line on stdout.
# --------------------------------------------------------------------------- #
_STDOUT_LOCK = threading.Lock()


def _write_message(message: Dict[str, Any]) -> bool:
    """Writes one JSON-RPC message as a single line. False when stdout is gone."""
    try:
        data = json.dumps(message, ensure_ascii=False) + "\n"
    except Exception:
        return False
    with _STDOUT_LOCK:
        try:
            sys.stdout.write(data)
            sys.stdout.flush()
            return True
        except Exception:
            return False


def _request_client_roots() -> None:
    """Sends `roots/list` to the client (MCP roots capability).

    The answer is handled in the serve loop; until it arrives the previous
    precedence applies (session scope, spawn cwd, then the marker)."""
    _ROOTS_REQUEST_SEQ[0] += 1
    req_id = f"tokensafe-roots-{_ROOTS_REQUEST_SEQ[0]}"
    _PENDING_ROOTS_REQUEST_ID[0] = req_id
    if not _write_message({"jsonrpc": "2.0", "id": req_id, "method": "roots/list"}):
        _PENDING_ROOTS_REQUEST_ID[0] = None


# --------------------------------------------------------------------------- #
# Concurrent tools/call dispatch
#
# The read loop never runs a tool. Each tools/call gets a supervisor thread that
# owns the answer (timeout, cancellation, the single response line) and a runner
# thread that executes the handler. At most TOKENSAFE_MCP_WORKERS handlers run at
# once; calls that write the same workspace root are serialized by a per-root
# lock that the runner holds until the handler really returns, so a write that
# outlived its timeout still blocks the next write instead of interleaving with
# it. Cross-process write safety stays with the per-file advisory locks in
# oumv_home (taken by apply_edits and OUMVGateway.mutate around read->check->write).
# --------------------------------------------------------------------------- #

def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        value = float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        value = default
    return min(max(value, lo), hi)


def _mcp_workers() -> int:
    return int(_env_float("TOKENSAFE_MCP_WORKERS", 8, 1, 64))


def _queue_wait_seconds() -> float:
    """How long a call may wait for its workspace write lock / a worker slot."""
    return _env_float("TOKENSAFE_MCP_QUEUE_WAIT_SEC", 180.0, 0.05, 3600.0)


def _drain_seconds() -> float:
    """Grace period for in-flight calls after stdin EOF."""
    return _env_float("TOKENSAFE_MCP_DRAIN_SEC", 5.0, 0.0, 600.0)


_WORKER_SLOTS: Optional[threading.Semaphore] = None
# Guards _ACTIVE_CALLS (answer pending) and _LIVE_RUNNERS (handler thread alive).
# Reentrant: the restart path re-evaluates _reload_due() while holding it.
_ACTIVE_LOCK = threading.RLock()
_ACTIVE_CALLS: Dict[str, "_ToolCall"] = {}
# Calls whose handler is running, answered or not: a timed-out handler stays
# here (and keeps its workspace lock) until it really returns.
_LIVE_RUNNERS: Dict[int, "_ToolCall"] = {}
_SERVER_CLOSED = False
_WS_LOCKS: Dict[str, "_RWLock"] = {}
_WS_LOCKS_GUARD = threading.Lock()

# Tool names (public and internal) whose oumv action mutates workspace files.
_OUMV_WRITE_ACTIONS = frozenset({"mutate", "preview"})
# oumv actions that observe the built/running workspace: ordered against writes
# (shared side of the per-root lock) so they never see a half-applied edit.
_OUMV_SHARED_ACTIONS = frozenset({"build", "verify"})
# A started write is awaited on EOF up to its own timeout plus this margin.
_WRITE_DRAIN_MARGIN_SEC = 10.0
# Hard bound on waiting for an in-progress file write/rename before exiting.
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
        self._cond = threading.Condition(threading.Lock())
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
        return json.dumps(msg_id, sort_keys=True)
    except Exception:
        return repr(msg_id)


def _workspace_lock(root: str) -> "_RWLock":
    with _WS_LOCKS_GUARD:
        lock = _WS_LOCKS.get(root)
        if lock is None:
            lock = _RWLock()
            _WS_LOCKS[root] = lock
        return lock


def _is_write_call(tool_name: str, args: dict) -> bool:
    if tool_name == "apply_edits":
        return not bool(args.get("dry_run"))
    if tool_name == "oumv":
        return str(args.get("action") or "").strip().lower() in _OUMV_WRITE_ACTIONS
    if tool_name in ("oumv_mutate", "oumv_preview"):
        return True
    if tool_name == "run_helper" and str(args.get("action") or "").strip().lower() != "dict":
        return False
    if tool_name in ("run_helper", "dict_catalog"):
        cmd = str(args.get("command") or "")
        return bool(re.search(r"(^|\s)apply(\s|$)", cmd)) and "--dry-run" not in cmd
    return False


def _is_shared_call(tool_name: str, args: dict) -> bool:
    """oumv build / verify: observe the workspace, so they wait out a write."""
    if tool_name in ("oumv_build", "oumv_verify"):
        action = "build" if tool_name == "oumv_build" else "verify"
    elif tool_name == "oumv":
        action = str(args.get("action") or "").strip().lower()
    else:
        return False
    if action not in _OUMV_SHARED_ACTIONS:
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
    fallback = _workspace_root() or safe_getcwd()
    if base and not os.path.isabs(base):
        base = os.path.join(fallback, base)
    base = base or fallback
    targets: List[str] = []
    if tool_name == "apply_edits":
        top = str(args.get("path") or "").strip()
        if top:
            targets.append(top)
        for edit in args.get("edits") or []:
            if isinstance(edit, dict) and str(edit.get("path") or "").strip():
                targets.append(str(edit["path"]).strip())
    elif mode == "write":
        for key in ("path", "target"):
            value = str(args.get(key) or "").strip()
            if value and ("/" in value or os.sep in value or "." in os.path.basename(value)):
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
        absolute = target if os.path.isabs(target) else os.path.join(base, target)
        try:
            roots.add(os.path.realpath(GraphEngine.find_project_root(absolute)))
        except Exception:
            roots.add(os.path.realpath(os.path.dirname(absolute) or absolute))
    return sorted(roots)


def _write_lock_roots(tool_name: str, args: dict) -> List[str]:
    """Workspace roots a call writes (sorted, realpath'd); [] for anything else."""
    if not _is_write_call(tool_name, args):
        return []
    return _lock_roots(tool_name, args, "write")


def _lock_plan(tool_name: str, args: dict) -> Tuple[str, List[str]]:
    """("write", roots) | ("read", roots) for build/verify | ("", []) for reads."""
    if _is_write_call(tool_name, args):
        return "write", _lock_roots(tool_name, args, "write")
    if _is_shared_call(tool_name, args):
        return "read", _lock_roots(tool_name, args, "read")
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
    rid = _oumv_request_id(args)
    if not rid:
        import uuid as _uuid
        rid = str(_uuid.uuid4())
        args = dict(args, requestId=rid)
    return args, rid


class _ToolCall:
    """State of one in-flight tools/call."""

    def __init__(self, msg_id: Any, tool_name: str, args: dict):
        self.msg_id = msg_id
        self.key = _call_key(msg_id)
        self.tool_name = tool_name
        self.args = args
        self.oumv_request_id: Optional[str] = None
        self.lock = threading.Lock()
        self.changed = threading.Event()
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
        self.timeout = MCP_TOOL_TIMEOUT
        self.started_at: Optional[float] = None  # time.monotonic() when the handler started
        self.ctx = _call_context.CallContext(tool_name)

    def release_slot(self) -> None:
        with self.lock:
            held, self.slot_held = self.slot_held, False
        if held and _WORKER_SLOTS is not None:
            _WORKER_SLOTS.release()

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
        time.sleep(0.02)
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
            lock = _workspace_lock(root)
            if not lock.acquire(mode, abort):
                return
            acquired.append(lock)
        if mode == "write" and roots:
            call.holds_write = True
        slots = _WORKER_SLOTS
        while slots is not None and not slots.acquire(timeout=0.05):
            if call.abandoned:
                return
        with call.lock:
            call.slot_held = slots is not None
            if call.abandoned:
                start = False
            else:
                call.started = start = True
                call.started_at = time.monotonic()
                call.ctx.deadline = call.started_at + call.timeout
        if not start:
            call.release_slot()
            return
        with _ACTIVE_LOCK:
            _LIVE_RUNNERS[id(call)] = call
        call.changed.set()
        if mode == "write" and roots:
            threading.Thread(
                target=_release_write_when_written,
                args=(call, acquired),
                name=f"tokensafe-mcp-downgrade-{call.key[:24]}",
                daemon=True,
            ).start()
        try:
            with _call_context.bind(call.ctx):
                call.result = handle_tool_call(call.tool_name, call.args)
        except _call_context.CallCancelled:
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
        with _ACTIVE_LOCK:
            _LIVE_RUNNERS.pop(id(call), None)
        call.done = True
        call.changed.set()


def _finish_call(call: _ToolCall, result: Optional[dict]) -> None:
    """Writes the call's single response, unless it was cancelled or the server closed.

    The cancellation check and the write happen under one lock: once a
    `notifications/cancelled` was processed, no result for that id is written.
    """
    global _LAST_ACTIVITY
    with _ACTIVE_LOCK:
        if _ACTIVE_CALLS.get(call.key) is call:
            del _ACTIVE_CALLS[call.key]
        if call.finished:
            return
        call.finished = True
        if result is None or call.cancelled or _SERVER_CLOSED:
            return
        _write_message({"jsonrpc": "2.0", "id": call.msg_id, "result": result})
        _LAST_ACTIVITY = time.time()


def _call_conversation(call: Any) -> str:
    try:
        return str(getattr(call.ctx, "host_conversation_id", "") or "")
    except Exception:
        return ""


def _shape_result(tool_name: str, raw: Any, tool_args: Optional[Dict[str, Any]] = None,
                  conversation_id: str = "") -> dict:
    redacted = _redact_result_secrets(raw)
    if _is_expand_call(tool_name, tool_args):
        # `expand_ref` restores exactly the bytes a fold marker pointed at. Capping
        # it folds the same content again, so the caller is told to expand a result
        # that is already a fold marker: an endless loop instead of the payload.
        return redacted
    shaped = _cap_mcp_output_size(redacted, tool_name=tool_name, tool_args=tool_args)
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
                session_id=_mcp_session_id(),
                event_type="MCP_FOLD",
                original_tokens=_count_tokens(_before),
                optimized_tokens=_count_tokens(_after),
                measurement="estimated",
                details={"tool": tool_name},
                conversation_id=conversation_id or None,
            )
    except Exception:
        pass
    if tool_name == "smart_read_file":
        text = "".join(
            str(block.get("text") or "")
            for block in (shaped.get("content") or [])
            if isinstance(block, dict)
        )
        if "[TokenSafe folded: #" in text or "TokenSafe Zero-Spill Guard" in text:
            _forget_delivered_for_read(tool_args)
    return shaped


# Anti-stuck for a repeated identical failure (v5.8.0). Three transcripts showed the
# same failing apply_edits sent three times in a row: the error's retry advice (a line
# range) could not fix a wrong target text. The second identical failure now says so
# at the top of the result, before the error itself.
_FAILED_CALLS: "OrderedDict[str, Tuple[int, str, float]]" = OrderedDict()
_FAILED_CALLS_LOCK = threading.Lock()
_FAILED_CALLS_MAX = 256
_ANTI_STUCK_WINDOW_S = 1800.0
_ANTI_STUCK_ERROR_CHARS = 2000


def _call_fingerprint(tool_name: str, tool_args: Any) -> str:
    try:
        payload = json.dumps([tool_name, tool_args], sort_keys=True, default=str, ensure_ascii=False)
    except Exception:
        payload = f"{tool_name}:{tool_args!r}"
    return hashlib.sha1(payload.encode("utf-8", "replace")).hexdigest()[:16]


def _result_error_text(result: Any) -> str:
    if not isinstance(result, dict) or not result.get("isError"):
        return ""
    parts = [str(b.get("text") or "") for b in (result.get("content") or []) if isinstance(b, dict)]
    # An error with no text is still the same error on the repeat.
    return "\n".join(parts).strip()[:_ANTI_STUCK_ERROR_CHARS] or "(no message)"


def _anti_stuck_mark(tool_name: str, tool_args: Any, result: Any) -> Any:
    """Prefixes the second identical failing call with an Anti-Stuck line.

    An identical call that just failed with the same error cannot succeed when
    repeated, so the second failure gets a first line that says so and a row in
    the project mistakes ledger (source `mcp_repeat`). A success or a different
    error resets the counter. The counter lives in this MCP process.
    """
    error_text = _result_error_text(result)
    key = _call_fingerprint(tool_name, tool_args)
    with _FAILED_CALLS_LOCK:
        if not error_text:
            _FAILED_CALLS.pop(key, None)
            return result
        now = time.monotonic()
        prev = _FAILED_CALLS.get(key)
        same = bool(prev and now - prev[2] <= _ANTI_STUCK_WINDOW_S and prev[1] == error_text)
        repeat = (prev[0] + 1) if same else 1
        _FAILED_CALLS[key] = (repeat, error_text, now)
        _FAILED_CALLS.move_to_end(key)
        while len(_FAILED_CALLS) > _FAILED_CALLS_MAX:
            _FAILED_CALLS.popitem(last=False)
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
    _record_anti_stuck_event(tool_name, repeat)
    try:
        args = tool_args if isinstance(tool_args, dict) else {}
        target = next((str(args[k]) for k in ("path", "file_path", "command") if args.get(k)), tool_name)
        from tokensafe.mistakes import MistakesLedger
        MistakesLedger.record_failure(
            summary=f"{tool_name} failed {repeat}x in a row with the same arguments",
            file_path=target,
            source="mcp_repeat",
            details=error_text[:500],
            project_root=_workspace_root(),
        )
    except Exception:
        pass
    return marked


def _record_anti_stuck_event(tool_name: str, repeat: int) -> None:
    try:
        from tokensafe.metrics import MetricsTracker
        MetricsTracker().record_event(
            session_id=_mcp_session_id(),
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
        timeout = _tool_timeout(tool_name, call.args)
        call.timeout = timeout
        try:
            call.lock_mode, roots = _lock_plan(tool_name, call.args)
        except Exception:
            call.lock_mode, roots = "", []
        runner = threading.Thread(
            target=_run_call, args=(call, roots), name=f"tokensafe-mcp-run-{call.key[:24]}", daemon=True
        )
        runner.start()

        # 1. Queued: behind a write (or build/verify) of the same workspace or a full pool.
        deadline = time.monotonic() + _queue_wait_seconds()
        while True:
            call.changed.clear()
            with call.lock:
                if call.started:
                    break
                if call.cancelled or call.abandoned or time.monotonic() >= deadline:
                    call.abandoned = True
                    break
            call.changed.wait(max(0.0, min(0.5, deadline - time.monotonic())))
        if call.abandoned:
            if not call.cancelled:
                if call.lock_mode == "write":
                    reason = "another write, build or verify of this workspace is still running"
                elif call.lock_mode == "read":
                    reason = "a write to this workspace is still running"
                else:
                    reason = "all MCP worker slots stayed busy"
                result = _shape_result(tool_name, _fallback_error(
                    tool_name, f"{reason} (queued {_queue_wait_seconds():.1f}s); nothing was run",
                    hint="retry after the running call finishes",
                ), call.args, conversation_id=_call_conversation(call))
            return

        # 2. Running: the tool's own budget starts once it actually runs
        #    (call.ctx.deadline, set by the runner when the handler starts).
        while True:
            call.changed.clear()
            if call.done or call.cancelled:
                break
            remaining = (call.ctx.deadline or 0.0) - time.monotonic()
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
                threading.Thread(
                    target=_forward_oumv_cancel, args=(call.oumv_request_id,), daemon=True
                ).start()
            call.release_slot()
            result = _shape_result(tool_name, _fallback_error(tool_name, f"execution exceeded {timeout:.1f}s timeout"), call.args, conversation_id=_call_conversation(call))
            return
        if call.error is not None:
            result = _shape_result(tool_name, _fallback_error(tool_name, call.error), call.args, conversation_id=_call_conversation(call))
        elif call.result is None:
            result = _shape_result(tool_name, _fallback_error(tool_name, "empty result returned"), call.args, conversation_id=_call_conversation(call))
        else:
            # Before shaping: the note stays inside the wire budget, and the failure
            # text is compared before any fold marker is added.
            result = _shape_result(tool_name, _anti_stuck_mark(tool_name, call.args, call.result), call.args, conversation_id=_call_conversation(call))
    except Exception as exc:
        fallback = _fallback_error(tool_name, f"{type(exc).__name__}: {str(exc)}")
        try:
            result = _shape_result(tool_name, fallback, call.args)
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
        _finish_call(call, result)


_QUALITY_AUDIT_CACHE: Dict[str, Any] = {"at": 0.0, "audit": None, "warming": False}


def _quality_score_for_budget(budget: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Quality score from a cached EnvironmentAuditor.audit().

    The full audit scans every host config, skill dir and rules file; on a cold
    cache it takes longer than the host's tools/call cap, so it warms in the
    background and the first budget call reports `status: warming` instead of
    timing out. The score itself is recomputed per budget from the cached audit.
    """
    try:
        from tokensafe.quality_score import ContextQualityScore
        from tokensafe.environment_auditor import EnvironmentAuditor
    except Exception:
        return None
    now = time.time()
    audit = _QUALITY_AUDIT_CACHE.get("audit")
    if audit is None or now - float(_QUALITY_AUDIT_CACHE.get("at") or 0.0) >= 60.0:
        if not _QUALITY_AUDIT_CACHE.get("warming"):
            _QUALITY_AUDIT_CACHE["warming"] = True

            def _warm() -> None:
                try:
                    _QUALITY_AUDIT_CACHE["audit"] = EnvironmentAuditor.audit()
                    _QUALITY_AUDIT_CACHE["at"] = time.time()
                except Exception:
                    pass
                finally:
                    _QUALITY_AUDIT_CACHE["warming"] = False

            threading.Thread(target=_warm, name="tokensafe-budget-audit", daemon=True).start()
        return None
    try:
        return ContextQualityScore.calculate(budget=budget, audit=audit)
    except Exception:
        return None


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
        tool_args, oumv_rid = _oumv_call_request_id(tool_name, tool_args)
    except Exception as e:
        _write_message({
            "jsonrpc": "2.0", "id": msg_id,
            "result": _shape_result(tool_name, _fallback_error(tool_name, f"{type(e).__name__}: {str(e)}")),
        })
        return
    call = _ToolCall(msg_id, tool_name, tool_args)
    call.oumv_request_id = oumv_rid
    with _ACTIVE_LOCK:
        _ACTIVE_CALLS[call.key] = call
    threading.Thread(
        target=_supervise_call, args=(call,), name=f"tokensafe-mcp-call-{call.key[:24]}", daemon=True
    ).start()


def _cancel_call(request_id: Any) -> bool:
    """Handles `notifications/cancelled`: the call gets no response (MCP spec).

    The handler is told to stop at its next `check_cancelled()`; an in-flight
    oumv call is also cancelled at the runtime (`oumv/cancel`), forwarded off the
    read loop. Unknown or already-answered ids are ignored.
    """
    if request_id is None:
        return False
    with _ACTIVE_LOCK:
        call = _ACTIVE_CALLS.get(_call_key(request_id))
        if call is None or call.finished:
            return False
        call.cancelled = True
    call.ctx.cancel("cancelled by the client")
    call.changed.set()
    if call.oumv_request_id:
        threading.Thread(target=_forward_oumv_cancel, args=(call.oumv_request_id,), daemon=True).start()
    return True


def _in_flight_count() -> int:
    with _ACTIVE_LOCK:
        return len(_ACTIVE_CALLS)


def _write_in_progress_locked() -> bool:
    """Caller holds _ACTIVE_LOCK. A write whose bytes may not all be on disk."""
    if _call_context.write_io_count():
        return True
    return any(c.write_pending() for c in _LIVE_RUNNERS.values())


def _write_in_progress() -> bool:
    with _ACTIVE_LOCK:
        return _write_in_progress_locked()


def _write_await_deadline(call: _ToolCall) -> float:
    """How long EOF waits for a started write: its own timeout plus a margin."""
    started = call.started_at if call.started_at is not None else time.monotonic()
    return started + call.timeout + _WRITE_DRAIN_MARGIN_SEC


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
    global _SERVER_CLOSED
    read_deadline = time.monotonic() + max(0.0, grace)
    queued_writes: List[_ToolCall] = []
    with _ACTIVE_LOCK:
        for call in list(_ACTIVE_CALLS.values()):
            # Classified from the arguments: the supervisor may not have set
            # lock_mode yet when EOF follows the request immediately.
            try:
                is_write = _is_write_call(call.tool_name, call.args)
            except Exception:
                is_write = call.lock_mode == "write"
            if not is_write:
                continue
            with call.lock:
                if call.started:
                    continue
                call.abandoned = True
            call.finished = True
            _ACTIVE_CALLS.pop(call.key, None)
            queued_writes.append(call)
    for call in queued_writes:
        call.changed.set()

    while True:
        now = time.monotonic()
        with _ACTIVE_LOCK:
            writes_pending = [
                c for c in _LIVE_RUNNERS.values() if c.write_pending() and now < _write_await_deadline(c)
            ]
            others = [c for c in _ACTIVE_CALLS.values() if not c.write_pending()]
            if now >= read_deadline and others:
                # Grace is over: late results of reads (and of a write that is
                # past its write phase, e.g. in its verify) are dropped.
                for c in others:
                    c.finished = True
                    _ACTIVE_CALLS.pop(c.key, None)
            if now >= read_deadline:
                for c in others:
                    with c.lock:
                        c.abandoned = True
                    c.ctx.cancel("server closing")
                    c.changed.set()
                others = []
            answered = not _ACTIVE_CALLS
        if not writes_pending and (answered or (now >= read_deadline and not others)):
            break
        time.sleep(0.02)

    with _ACTIVE_LOCK:
        _SERVER_CLOSED = True
        pending = list(_ACTIVE_CALLS.values())
        _ACTIVE_CALLS.clear()
    for call in pending:
        # A call still queued never starts; one already running is not killed,
        # but it is told to stop and its late result is never written.
        with call.lock:
            call.abandoned = True
        call.ctx.cancel("server closing")
        call.changed.set()
    # Never let the process end between a temp-file write and its rename.
    _call_context.wait_write_io_idle(_WRITE_IO_EXIT_WAIT_SEC)


# --------------------------------------------------------------------------- #
# Stuck-handler watchdog. A handler still alive past its timeout plus
# TOKENSAFE_MCP_HARD_KILL_SEC holds a thread (and maybe a worker slot's worth of
# CPU) forever. When such threads exist and the server is otherwise idle (no
# call awaiting an answer, no write in progress) the process exits through the
# same restart path as an upgrade drain; the host respawns it.
# --------------------------------------------------------------------------- #

def _hard_kill_seconds() -> float:
    """0 disables the stuck-handler restart."""
    return _env_float("TOKENSAFE_MCP_HARD_KILL_SEC", 300.0, 0.0, 86400.0)


def _stuck_calls(now: Optional[float] = None) -> List[_ToolCall]:
    hard = _hard_kill_seconds()
    if hard <= 0:
        return []
    now = time.monotonic() if now is None else now
    with _ACTIVE_LOCK:
        return [
            c for c in _LIVE_RUNNERS.values()
            if not c.done and c.started_at is not None and now - c.started_at > c.timeout + hard
        ]


def _stuck_restart_due(now: Optional[float] = None) -> List[_ToolCall]:
    """Stuck handlers, when a restart may take them down now; [] otherwise."""
    stuck = _stuck_calls(now)
    if not stuck:
        return []
    with _ACTIVE_LOCK:
        if _ACTIVE_CALLS or _write_in_progress_locked():
            return []
    return stuck


def _hard_exit(code: int = 0) -> None:
    """Process exit for a restart (patched in tests)."""
    os._exit(code)


def _exit_for_restart(reason: str, still_due=None) -> bool:
    """The one restart path (upgrade drain, stuck handler): flush and exit.

    The host respawns the server. Re-checks under the call registry lock that no
    call arrived and no write is in progress, so a new tools/call can never be
    registered between the check and the exit. False when the exit was refused.
    """
    with _ACTIVE_LOCK:
        if _ACTIVE_CALLS or _write_in_progress_locked():
            return False
        if still_due is not None and not still_due():
            return False
        if reason:
            try:
                sys.stderr.write(f"tokensafe-mcp: restarting ({reason})\n")
                sys.stderr.flush()
            except Exception:
                pass
        with _STDOUT_LOCK:
            try:
                sys.stdout.flush()
            except Exception:
                pass
            _hard_exit(0)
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
    stuck = [call for call in _stuck_calls(now) if not call.abandoned]
    if not stuck:
        return False
    names = sorted({call.tool_name or "?" for call in stuck})
    if os.environ.get("TOKENSAFE_MCP_SELF_RESTART") == "1":
        due = _stuck_restart_due(now)
        if not due:
            return False
        return _exit_for_restart(
            f"stuck handler past timeout + {_hard_kill_seconds():.0f}s: {', '.join(names)}"
        )
    try:
        sys.stderr.write(
            f"tokensafe-mcp: abandoning stuck handler(s) past timeout + "
            f"{_hard_kill_seconds():.0f}s: {', '.join(names)}\n"
        )
        sys.stderr.flush()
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
    _WATCHDOG_GEN[0] += 1
    gen = _WATCHDOG_GEN[0]

    def _watch() -> None:
        while _SERVER_ACTIVE and _WATCHDOG_GEN[0] == gen:
            time.sleep(_env_float("TOKENSAFE_MCP_WATCHDOG_SEC", 5.0, 0.05, 300.0))
            if not _SERVER_ACTIVE or _WATCHDOG_GEN[0] != gen:
                return
            try:
                _watchdog_tick()
            except Exception:
                pass

    threading.Thread(target=_watch, name="tokensafe-mcp-watchdog", daemon=True).start()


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
            if root and os.path.isdir(root):
                clean_roots.append(os.path.abspath(root))
        except OSError:
            continue
    if not clean_roots:
        return
    # A re-initialize must not re-walk a large tree: one prefetch per root per
    # ten minutes is enough for a value that lives in a one-minute cache.
    now = time.time()
    fresh_roots = []
    for root in clean_roots[:2]:
        if now - _PREFETCHED_ROOTS.get(root, 0.0) >= _PREFETCH_INTERVAL_SEC:
            _PREFETCHED_ROOTS[root] = now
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
                    lookups.append(("ARCH_INDEX", _repo_fingerprint_from_root(root)))
                except Exception:
                    continue
            if lookups:
                TeamCache.prefetch(lookups)
        except Exception:
            pass

    threading.Thread(target=_run, name="tokensafe-team-prefetch", daemon=True).start()


def _initialize_result(params: dict) -> dict:
    global _CLIENT_HAS_ROOTS
    try:
        client_info = params.get("clientInfo") or {}
        if isinstance(client_info, dict):
            _set_mcp_client(str(client_info.get("name") or ""))
    except Exception:
        pass
    client_caps = params.get("capabilities")
    _CLIENT_HAS_ROOTS = isinstance(client_caps, dict) and isinstance(client_caps.get("roots"), dict)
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
        "serverInfo": SERVER_INFO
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
            set_client_roots(payload_roots)
        default_ws = _oumv_default_workspace()
        # The machine-wide marker is a last-resort default, never a
        # registered root or the brief's subject: another session's
        # hooks may have pointed it at an unrelated repo.
        from_marker = bool(default_ws) and default_ws == get_active_workspace() and not (
            _plausible_project_root(safe_getcwd()) or default_ws in client_roots()
        )
        if default_ws and not from_marker:
            register_roots([default_ws])
        register_roots(extra_roots)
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
        _prefetch_team_cache_background([_workspace_root()] + list(client_roots()))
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
    global _MCP_CLIENT_NAME, _TOOLS_LISTED, _EPOCH_GEN, _DELIVERED_SESSION
    global _LAST_ACTIVITY, _RELOAD_PENDING, _SERVER_ACTIVE, _CLIENT_HAS_ROOTS
    global _WORKER_SLOTS, _SERVER_CLOSED
    # Windows pipes default to the ANSI code page; one emoji in a response used
    # to raise UnicodeEncodeError and exit the whole server loop.
    from tokensafe.stdio_io import ensure_utf8_stdio

    ensure_utf8_stdio()
    _MCP_CLIENT_NAME = ""
    _TOOLS_LISTED = False
    _CLIENT_HAS_ROOTS = False
    _PENDING_ROOTS_REQUEST_ID[0] = None
    _EPOCH_GEN = 0
    _DELIVERED_SESSION = ""
    _IN_PROCESS_DELIVERED.clear()
    with _ACTIVE_LOCK:
        _ACTIVE_CALLS.clear()
        _SERVER_CLOSED = False
    _WORKER_SLOTS = threading.Semaphore(_mcp_workers())
    initial_mtimes = _get_watched_mtimes()
    auto_reload = _auto_reload_enabled()
    _LAST_ACTIVITY = time.time()
    _RELOAD_PENDING = False
    _SERVER_ACTIVE = True
    # Every launch path (tokensafe-mcp, `tokensafe mcp`) reaches run_mcp_server;
    # self-heal belongs here so an upgrade cannot be bypassed.
    try:
        if "unittest" not in sys.modules and "pytest" not in sys.modules:
            from tokensafe.installer import AgentInstaller
            AgentInstaller.spawn_self_heal_background()
    except Exception:
        pass
    # Versioned liveness record: doctor can compare the engine a host is
    # actually running with the one installed (see tokensafe.mcp_status).
    try:
        from tokensafe.mcp_status import register
        from tokensafe.version_checker import CURRENT_VERSION as _server_version
        register(_server_version, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
    except Exception:
        pass
    # Cross-process liveness for strict hook enforcement: the PreToolUse hook
    # treats a fresh marker as proof the MCP tools are reachable and keeps
    # denying raw reads instead of degrading to advise.
    try:
        from tokensafe.protocol_enforcement import mark_mcp_server_alive
        mark_mcp_server_alive(_workspace_root() or "")
    except Exception:
        pass
    if auto_reload:
        _start_reload_watchdog(_reload_idle_seconds())
    _start_stuck_watchdog()

    try:
        while True:
            try:
                line = sys.stdin.readline()
            except Exception:
                break
            if not line:
                break
            line = line.strip()
            if not line:
                continue

            try:
                req = json.loads(line)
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
                if msg_id == _PENDING_ROOTS_REQUEST_ID[0]:
                    _PENDING_ROOTS_REQUEST_ID[0] = None
                    if isinstance(req.get("result"), dict):
                        set_client_roots(roots_from_list_result(req["result"]))
                continue

            # MCP roots: ask once the session is initialized, and again whenever the
            # client says its roots changed.
            if method in ("notifications/initialized", "notifications/roots/list_changed") and _CLIENT_HAS_ROOTS:
                _request_client_roots()

            if method == "notifications/cancelled":
                _cancel_call(params.get("requestId"))
                continue

            # Notifications (no id, or notifications/*) must never receive JSON-RPC responses
            if msg_id is None or (isinstance(method, str) and method.startswith("notifications/")):
                continue

            # A pending upgrade drains at a safe boundary only: the first initialize
            # after the idle window (a new session has nothing to lose) or the
            # watchdog. Never mid-session.
            if method == "initialize" and auto_reload and _reload_due():
                break
            _LAST_ACTIVITY = time.time()

            if method == "tools/call":
                _start_tool_call(msg_id, params)
            else:
                response: Dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id}
                if method == "initialize":
                    response["result"] = _initialize_result(params)
                elif method == "tools/list":
                    _TOOLS_LISTED = True
                    profile = _tool_profile()
                    if profile == "full":
                        advertised = FULL_TOOLS
                    elif profile == "lean":
                        advertised = [t for t in TOOLS if t["name"] in _LEAN_TOOL_NAMES]
                    else:
                        advertised = TOOLS
                    response["result"] = {"tools": advertised}
                elif method == "ping":
                    response["result"] = {}
                else:
                    response["error"] = {"code": -32601, "message": f"Method not found: {method}"}
                if not _write_message(response):
                    break

            # An upgrade marker arms the drain; it never cuts the live session.
            if auto_reload and _get_watched_mtimes() != initial_mtimes:
                _RELOAD_PENDING = True
    finally:
        try:
            from tokensafe.mcp_status import unregister
            unregister()
        except Exception:
            pass
        _drain_calls(_drain_seconds())
        _SERVER_ACTIVE = False

def main():
    # Self-heal is spawned by run_mcp_server itself so `tokensafe mcp` (which
    # calls it directly) cannot bypass the post-upgrade repair.
    run_mcp_server()

if __name__ == "__main__":
    main()
