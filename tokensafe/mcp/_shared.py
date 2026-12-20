"""Shared state, delivered tracking, response sizing, and workspace helpers for ``tokensafe.mcp``."""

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

import sys as _sys


def fget(name: str, fallback: Any) -> Any:
    """Resolve ``name`` through ``tokensafe.mcp_server`` facade so test patches apply."""
    mod = _sys.modules.get("tokensafe.mcp_server")
    if mod is not None and name in mod.__dict__:
        return mod.__dict__[name]
    return fallback


def fset(name: str, value: Any) -> None:
    """Propagate mutable state updates onto ``tokensafe.mcp_server`` facade."""
    mod = _sys.modules.get("tokensafe.mcp_server")
    if mod is not None:
        mod.__dict__[name] = value


def gset(name: str, value: Any) -> Any:
    """Synchronize mutable state across ``_shared`` and the facade."""
    globals()[name] = value
    fset(name, value)
    return value


BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)


def _package_version() -> str:
    """The package version announced in the MCP initialize handshake.

    Derived from ``tokensafe.__version__`` (version_checker.CURRENT_VERSION,
    which the release bumper owns) rather than a literal here: after the
    monolith split this literal stayed at 5.16.10 while the facade moved on
    and hosts were told the wrong version."""
    try:
        import tokensafe
        return str(getattr(tokensafe, "__version__", "") or "0.0.0")
    except Exception:
        return "0.0.0"


SERVER_INFO = {
    "name": "tokensafe-mcp",
    "version": _package_version(),
}


_MCP_CLIENT_NAME = ""


_HOST_CONVERSATION: "contextvars.ContextVar[Tuple[str, bool]]" = contextvars.ContextVar(
    "tokensafe_host_conversation", default=("", False)
)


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


_DELIVERED_SESSION = ""


_DELIVERED_MAX_ENTRIES = 400


_DELIVERED_SESSION_CACHE: "OrderedDict[str, Tuple[int, OrderedDict]]" = OrderedDict()


_DELIVERED_SESSION_CACHE_MAX = 16


_DELIVERED_FLUSH_DELAY = 1.0


_DELIVERED_LOCK = threading.RLock()


_delivered_dirty = False


_delivered_last_write = 0.0


_delivered_timer: Optional[threading.Timer] = None


def _delivered_snapshot_path(session_id: str) -> str:
    from tokensafe.paths import resolve_data_dir
    digest = fget("hashlib", hashlib).sha256(str(session_id or "").encode("utf-8")).hexdigest()[:16]
    return fget("os", os).path.join(resolve_data_dir(), "delivered", f"{digest}.json")


def _delivered_key(path: str, symbol: str, dep_mode: str) -> str:
    return "\x00".join((str(path or ""), str(symbol or ""), str(dep_mode or "")))


def _ensure_delivered_loaded() -> None:
    """Loads this session's delivered snapshot once per process."""
    # Tool calls run concurrently: two reads must not clear and reload the map
    # (and the epoch) under each other. The lock is reentrant.
    with fget("_DELIVERED_LOCK", _DELIVERED_LOCK):
        fget("_ensure_delivered_loaded_locked", _ensure_delivered_loaded_locked)()


def _ensure_delivered_loaded_locked() -> None:
    # global synced via gset
    session_id = str(fget("_delivered_session_id", _delivered_session_id)() or "")
    if fget("_DELIVERED_SESSION", _DELIVERED_SESSION) == session_id:
        return
    if fget("_DELIVERED_SESSION", _DELIVERED_SESSION):
        # Park previous session's delivered map in memory LRU to avoid disk thrashing
        # when concurrent subagents / conversations alternate within one MCP process.
        fget("_DELIVERED_SESSION_CACHE", _DELIVERED_SESSION_CACHE)[fget("_DELIVERED_SESSION", _DELIVERED_SESSION)] = (fget("_EPOCH_GEN", _EPOCH_GEN), OrderedDict(fget("_IN_PROCESS_DELIVERED", _IN_PROCESS_DELIVERED)))
        fget("_DELIVERED_SESSION_CACHE", _DELIVERED_SESSION_CACHE).move_to_end(fget("_DELIVERED_SESSION", _DELIVERED_SESSION))
        while len(fget("_DELIVERED_SESSION_CACHE", _DELIVERED_SESSION_CACHE)) > fget("_DELIVERED_SESSION_CACHE_MAX", _DELIVERED_SESSION_CACHE_MAX):
            fget("_DELIVERED_SESSION_CACHE", _DELIVERED_SESSION_CACHE).popitem(last=False)
    if fget("_delivered_dirty", _delivered_dirty):
        fget("_save_delivered_snapshot", _save_delivered_snapshot)()
    gset("_DELIVERED_SESSION", session_id)
    fget("_IN_PROCESS_DELIVERED", _IN_PROCESS_DELIVERED).clear()
    cached = fget("_DELIVERED_SESSION_CACHE", _DELIVERED_SESSION_CACHE).get(session_id)
    if cached is not None:
        fget("_DELIVERED_SESSION_CACHE", _DELIVERED_SESSION_CACHE).move_to_end(session_id)
        gset("_EPOCH_GEN", cached[0])
        fget("_IN_PROCESS_DELIVERED", _IN_PROCESS_DELIVERED).update(cached[1])
        return
    gset("_EPOCH_GEN", 0)
    try:
        with open(fget("_delivered_snapshot_path", _delivered_snapshot_path)(session_id), "r", encoding="utf-8") as fh:
            data = fget("json", json).load(fh)
    except Exception:
        return
    if not isinstance(data, dict):
        return
    try:
        gset("_EPOCH_GEN", int(data.get("epoch") or 0))
    except (TypeError, ValueError):
        gset("_EPOCH_GEN", 0)
    for raw_key, content_hash in (data.get("entries") or {}).items():
        parts = str(raw_key).split("\x00")
        if len(parts) != 3 or not content_hash:
            continue
        fget("_IN_PROCESS_DELIVERED", _IN_PROCESS_DELIVERED)[(parts[0], parts[1], parts[2])] = (str(content_hash), fget("_EPOCH_GEN", _EPOCH_GEN))


def _save_delivered_snapshot() -> None:
    """Writes the snapshot now."""
    # global synced via gset
    with fget("_DELIVERED_LOCK", _DELIVERED_LOCK):
        gset("_delivered_dirty", False)
        gset("_delivered_last_write", fget("time", time).monotonic())
        session_id = fget("_DELIVERED_SESSION", _DELIVERED_SESSION)
        if not session_id:
            return
        try:
            entries = {}
            for (path, symbol, dep_mode), delivered in list(fget("_IN_PROCESS_DELIVERED", _IN_PROCESS_DELIVERED).items())[-fget("_DELIVERED_MAX_ENTRIES", _DELIVERED_MAX_ENTRIES):]:
                if isinstance(delivered, tuple) and delivered and delivered[-1] == fget("_EPOCH_GEN", _EPOCH_GEN):
                    entries[fget("_delivered_key", _delivered_key)(path, symbol, dep_mode)] = delivered[0]
            payload = fget("json", json).dumps({"epoch": fget("_EPOCH_GEN", _EPOCH_GEN), "entries": entries}, ensure_ascii=False)
            from tokensafe.atomic_io import write_text_atomic
            write_text_atomic(fget("_delivered_snapshot_path", _delivered_snapshot_path)(session_id), payload)
        except Exception:
            pass


def _flush_delivered_snapshot() -> None:
    """Writes pending deliveries, if any (timer, exit, tests)."""
    # global synced via gset
    with fget("_DELIVERED_LOCK", _DELIVERED_LOCK):
        timer = fget("_delivered_timer", _delivered_timer)
        gset("_delivered_timer", None)
        if fget("_delivered_dirty", _delivered_dirty):
            fget("_save_delivered_snapshot", _save_delivered_snapshot)()
    if timer is not None:
        # A manual/exit flush supersedes the scheduled one. Left running, that
        # stale timer fires early and writes in the middle of the next batch,
        # which both defeats the debounce window and made the coalescing test
        # order-dependent under load.
        timer.cancel()


def _schedule_delivered_save() -> None:
    # global synced via gset
    with fget("_DELIVERED_LOCK", _DELIVERED_LOCK):
        gset("_delivered_dirty", True)
        elapsed = fget("time", time).monotonic() - fget("_delivered_last_write", _delivered_last_write)
        if elapsed >= fget("_DELIVERED_FLUSH_DELAY", _DELIVERED_FLUSH_DELAY):
            fget("_save_delivered_snapshot", _save_delivered_snapshot)()
            return
        if fget("_delivered_timer", _delivered_timer) is None:
            timer = fget("threading", threading).Timer(fget("_DELIVERED_FLUSH_DELAY", _DELIVERED_FLUSH_DELAY) - elapsed, fget("_flush_delivered_snapshot", _flush_delivered_snapshot))
            timer.daemon = True
            gset("_delivered_timer", timer)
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
    return fget("os", os).path.abspath(raw) if raw else ""


def _resolve_read_cache_path(path: str, root: Any = None) -> str:
    """Resolves a smart_read_file `path` exactly as the read itself did.

    The read resolves against the call's `root` (else the session root), so
    the post-read cache bookkeeping must too; returns "" when it cannot tell
    which file was read, so nothing is recorded under a guessed key.
    """
    raw = str(path or "").strip()
    if not raw:
        return ""
    if fget("os", os).path.isabs(raw):
        return fget("_read_cache_key", _read_cache_key)(raw)
    try:
        resolved, _meta_info, err = fget("resolve_input_path", resolve_input_path)(
            raw,
            base=[root, fget("_workspace_root", _workspace_root)()],
            mode="read",
            must_exist=True,
        )
    except Exception:
        return ""
    if err or not resolved:
        return ""
    return fget("_read_cache_key", _read_cache_key)(resolved)


def _remember_delivered(abs_path: str, symbol: str, dep_mode: str, content_hash: str) -> None:
    """Records that this session received these exact bytes (and persists it)."""
    if not content_hash:
        return
    with fget("_DELIVERED_LOCK", _DELIVERED_LOCK):
        fget("_ensure_delivered_loaded", _ensure_delivered_loaded)()
        key = (abs_path, symbol, dep_mode)
        fget("_IN_PROCESS_DELIVERED", _IN_PROCESS_DELIVERED).pop(key, None)
        fget("_IN_PROCESS_DELIVERED", _IN_PROCESS_DELIVERED)[key] = (content_hash, fget("_EPOCH_GEN", _EPOCH_GEN))
        # Only the newest entries are ever persisted; keep memory bounded too.
        while len(fget("_IN_PROCESS_DELIVERED", _IN_PROCESS_DELIVERED)) > fget("_DELIVERED_MAX_ENTRIES", _DELIVERED_MAX_ENTRIES):
            fget("_IN_PROCESS_DELIVERED", _IN_PROCESS_DELIVERED).popitem(last=False)
        fget("_schedule_delivered_save", _schedule_delivered_save)()


def _forget_delivered_for_read(tool_args: Optional[Dict[str, Any]]) -> None:
    """Drop the pointer for a read whose response the guard just folded.

    Delivery is recorded before `_shape_result` applies the Zero-Spill cap. If
    the cap then removes the body, a later read must not answer "reuse the
    content returned earlier" — the model never saw that middle. Dropping the
    one key (not the whole epoch) keeps every other pointer intact.
    """
    args = dict(tool_args or {})
    targets: List[Dict[str, Any]] = []
    raw_targets = args.get("targets")
    if isinstance(raw_targets, list):
        for item in raw_targets:
            if isinstance(item, dict):
                targets.append(item)
    if args.get("path") or args.get("file_path") or args.get("file"):
        targets.append(args)
    if not targets:
        return
    for target in targets:
        path = target.get("path") or target.get("file_path") or target.get("file") or ""
        if not path:
            continue
        symbol = str(target.get("symbol") or target.get("sym") or target.get("target") or "").strip()
        root = target.get("root") or target.get("cwd") or args.get("root") or args.get("cwd")
        try:
            _inc_deps, dep_mode = fget("_resolve_dep_mode", _resolve_dep_mode)(target)
            abs_path = fget("_resolve_read_cache_path", _resolve_read_cache_path)(path, root)
        except Exception:
            continue
        if not abs_path:
            continue
        with fget("_DELIVERED_LOCK", _DELIVERED_LOCK):
            fget("_ensure_delivered_loaded", _ensure_delivered_loaded)()
            if fget("_IN_PROCESS_DELIVERED", _IN_PROCESS_DELIVERED).pop((abs_path, symbol, dep_mode), None) is not None:
                fget("_schedule_delivered_save", _schedule_delivered_save)()
        # The Zero-Spill fold removed part (or all) of a range/symbol/endpoint
        # body. Invalidating every delivered window for this file is deliberately
        # conservative: a later read may re-deliver some bytes, but it can never
        # answer "already delivered" for lines the model did not receive.
        try:
            key = fget("_window_key", _window_key)(abs_path)
            with fget("_LAST_READ_WINDOWS_LOCK", _LAST_READ_WINDOWS_LOCK):
                fget("_LAST_READ_WINDOWS", _LAST_READ_WINDOWS).pop(key, None)
                fget("_READ_SNAPSHOTS", _READ_SNAPSHOTS).pop(key, None)
        except Exception:
            pass


def _bump_delivered_epoch() -> None:
    """A fold rewrote the history: earlier deliveries are no longer in context."""
    # global synced via gset
    with fget("_DELIVERED_LOCK", _DELIVERED_LOCK):
        gset("_EPOCH_GEN", fget("_EPOCH_GEN", _EPOCH_GEN) + (1))
        fget("_IN_PROCESS_DELIVERED", _IN_PROCESS_DELIVERED).clear()
        fget("_save_delivered_snapshot", _save_delivered_snapshot)()


def _set_mcp_client(name: str):
    # global synced via gset
    clean = fget("re", re).sub(r"[^a-z0-9_-]", "", str(name or "").lower())[:30]
    gset("_MCP_CLIENT_NAME", clean)


def _host_agent_hint() -> str:
    """Best-effort host name from the MCP clientInfo name.

    Only used to decide whether the budget may scan the ZCode rollout folder;
    a wrong guess can only make the measurement unknown, never foreign.
    """
    name = (fget("_MCP_CLIENT_NAME", _MCP_CLIENT_NAME) or "").lower()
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
    scoped = fget("current_session_id", current_session_id)()
    if scoped:
        return scoped
    return f"mcp:{fget('_MCP_CLIENT_NAME', _MCP_CLIENT_NAME)}" if fget("_MCP_CLIENT_NAME", _MCP_CLIENT_NAME) else "mcp_session"


def _delivered_session_id() -> str:
    """Session key for the "already delivered" snapshot.

    `mcp:<client>` is shared by every window of that client, so a new
    conversation in the same data directory was answered with a Pointer Hit for
    a file it had never read (2026-12-11 audit). The host conversation id is
    used whenever the per-call marker bound this call; the client-wide key
    remains the fallback for hosts that send no binding at all.
    """
    conversation, _bound = fget("_HOST_CONVERSATION", _HOST_CONVERSATION).get()
    if conversation:
        return f"conv:{conversation}"
    return fget("_mcp_session_id", _mcp_session_id)()


def _window_key(path: str) -> str:
    """Bucket key for remembered read windows, one per conversation.

    Keyed by realpath alone the windows were shared by every window of the
    same client inside one MCP process, so a second conversation was answered
    "lines N-M were already delivered this session" for lines only the other
    conversation had read. The realpath stays after the NUL separator.
    """
    try:
        real = fget("os", os).path.realpath(path)
    except OSError:
        real = fget("os", os).path.abspath(path)
    try:
        session = str(fget("_delivered_session_id", _delivered_session_id)() or "")
    except Exception:
        session = ""
    return f"{session}\x00{real}" if session else real


def _window_realpath(key: str) -> str:
    """The filesystem path behind a `_window_key` bucket key."""
    return key.split("\x00", 1)[1] if "\x00" in key else key


_LAST_GOOD_WORKSPACE: Optional[str] = None


def _remember_workspace_root(path: Optional[str]) -> Optional[str]:
    # global synced via gset
    if path:
        try:
            gset("_LAST_GOOD_WORKSPACE", fget("os", os).path.realpath(path))
        except Exception:
            gset("_LAST_GOOD_WORKSPACE", path)
    return path


def _cwd_is_workspace(path: Optional[str]) -> bool:
    """A spawn cwd that can be used as the project root.

    Scratch space is allowed here on purpose: the host may legitimately launch
    the server in a temp benchmark workspace. Installed package/venv dirs are
    not: the npm launcher lives in `node_modules/tokensafe`, and treating that
    as the root made every real repo look foreign."""
    return bool(path) and fget("os", os).path.isdir(path) and not fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(str(path)) \
        and not fget("is_installed_package_dir", is_installed_package_dir)(str(path))


def _workspace_root() -> Optional[str]:
    """Project root for relative-path resolution.

    Precedence: session scope, a usable spawn cwd, the roots the client
    declared for this connection, the newest hook TURN_START, then the
    machine-wide marker. The marker is rewritten by the hooks of *every*
    concurrent session, so it stays last. A cwd is skipped when it is a
    system/plugin dir or the installed package itself; when the package is
    replaced under a live server, `safe_getcwd()` returns "" instead of
    raising and the client root takes over."""
    scoped = fget("current_root", current_root)()
    if scoped and fget("os", os).path.isdir(scoped):
        return fget("_remember_workspace_root", _remember_workspace_root)(scoped)
    cwd = fget("safe_getcwd", safe_getcwd)()
    if fget("_cwd_is_workspace", _cwd_is_workspace)(cwd):
        return fget("_remember_workspace_root", _remember_workspace_root)(cwd)
    # A GUI host spawns the server with cwd `/` or inside the plugin package:
    # the roots the client declared outrank a cwd we already rejected.
    client_root = fget("primary_client_root", primary_client_root)()
    if client_root:
        return fget("_remember_workspace_root", _remember_workspace_root)(client_root)
    recent = fget("_recent_hook_workspace", _recent_hook_workspace)()
    if recent:
        return fget("_remember_workspace_root", _remember_workspace_root)(recent)
    marker = fget("get_active_workspace", get_active_workspace)()
    if marker:
        return fget("_remember_workspace_root", _remember_workspace_root)(marker)
    # Nothing live named a root (deleted cwd, no client roots, no marker): the
    # last root this process resolved is a better answer than a rejected cwd.
    return fget("_LAST_GOOD_WORKSPACE", _LAST_GOOD_WORKSPACE)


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
        if ws and fget("os", os).path.isdir(ws) and not fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(ws):
            return ws
    except Exception:
        pass
    return ""


_FOREIGN_ROOT_NOTIFIED: set = set()


_OUMV_USED_SESSIONS: set = set()


def _oumv_session_key(workspace: str = "") -> tuple:
    try:
        return (fget("_mcp_session_id", _mcp_session_id)(), fget("os", os).path.realpath(str(workspace or "")))
    except Exception:
        return (fget("_mcp_session_id", _mcp_session_id)(), str(workspace or ""))


def _note_oumv_used(workspace: str = "") -> None:
    try:
        if len(fget("_OUMV_USED_SESSIONS", _OUMV_USED_SESSIONS)) > 256:
            fget("_OUMV_USED_SESSIONS", _OUMV_USED_SESSIONS).clear()
        fget("_OUMV_USED_SESSIONS", _OUMV_USED_SESSIONS).add(fget("_oumv_session_key", _oumv_session_key)(workspace))
    except Exception:
        pass


def _oumv_used_in_session(workspace: str = "") -> bool:
    try:
        return fget("_oumv_session_key", _oumv_session_key)(workspace) in fget("_OUMV_USED_SESSIONS", _OUMV_USED_SESSIONS)
    except Exception:
        return False


def _foreign_root_note(cwd: str) -> str:
    """One-shot OUMV nudge when an edit targets a repo outside the session root.

    The routing brief already says this, but sess_ba3e8135 edited five repos in
    3,394 calls and still made zero `oumv` calls: the text is ignored at the
    moment of the edit. The note rides the tool result instead, once per root,
    and only when that root actually has an OUMV-supported stack.
    """
    try:
        primary = fget("os", os).path.realpath(fget("_workspace_root", _workspace_root)() or "")
        target = fget("os", os).path.realpath(str(cwd or ""))
    except Exception:
        return ""
    # A package/venv primary is not a project root; without this guard every
    # repo edited by a host-spawned server was called "foreign".
    if not fget("_cwd_is_workspace", _cwd_is_workspace)(primary) or not target:
        return ""
    if target == primary or fget("is_within", is_within)(primary, target):
        return ""
    key = (fget("_mcp_session_id", _mcp_session_id)(), primary, target)
    if key in fget("_FOREIGN_ROOT_NOTIFIED", _FOREIGN_ROOT_NOTIFIED):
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
    if len(fget("_FOREIGN_ROOT_NOTIFIED", _FOREIGN_ROOT_NOTIFIED)) > 64:
        fget("_FOREIGN_ROOT_NOTIFIED", _FOREIGN_ROOT_NOTIFIED).clear()
    fget("_FOREIGN_ROOT_NOTIFIED", _FOREIGN_ROOT_NOTIFIED).add(key)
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
    if not path or not fget("os", os).path.isdir(path):
        return False
    if fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(path) or fget("is_installed_package_dir", is_installed_package_dir)(path):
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
    scoped = fget("current_root", current_root)()
    # Session scope is bound explicitly by our own in-process agent / ACP server
    # (benchmark and smoke workspaces legitimately live in temp dirs), so only
    # existence and system-dir checks apply here.
    if scoped and fget("os", os).path.isdir(scoped) and not fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(scoped):
        return fget("_remember_workspace_root", _remember_workspace_root)(scoped)
    cwd = fget("safe_getcwd", safe_getcwd)()
    if fget("_plausible_project_root", _plausible_project_root)(cwd):
        return fget("_remember_workspace_root", _remember_workspace_root)(cwd)
    client_root = fget("primary_client_root", primary_client_root)()
    if client_root:
        return fget("_remember_workspace_root", _remember_workspace_root)(client_root)
    marker = fget("get_active_workspace", get_active_workspace)()
    if marker:
        return fget("_remember_workspace_root", _remember_workspace_root)(marker)
    return fget("_LAST_GOOD_WORKSPACE", _LAST_GOOD_WORKSPACE) or (cwd or None)


def _client_supports_pointers() -> bool:
    """Out-of-the-box capability detection (zero env vars): returns True once the
    MCP client has fetched tools/list (seeing force_full) or identified as an
    interactive AI coding host."""
    if fget("_TOOLS_LISTED", _TOOLS_LISTED):
        return True
    return bool(fget("_MCP_CLIENT_NAME", _MCP_CLIENT_NAME) and any(k in fget("_MCP_CLIENT_NAME", _MCP_CLIENT_NAME) for k in fget("_KNOWN_POINTER_CLIENTS", _KNOWN_POINTER_CLIENTS)))


_REPO_MARKER_NAMES = ("package.json", "pyproject.toml", "go.mod", "Cargo.toml", "pom.xml",
                      "build.gradle", "composer.json", "Gemfile", "mix.exs", "CMakeLists.txt")


def _multi_repo_children(path: str, limit: int = 40) -> List[str]:
    """Child directories that are repositories themselves, when `path` is not.

    `path` counts as a project when it carries a marker or a `.git` of its own;
    a folder of repositories carries neither and is reported instead of being
    crawled as one giant graph.
    """
    try:
        entries = sorted(fget("os", os).listdir(path))
    except OSError:
        return []
    if any(name in entries for name in fget("_REPO_MARKER_NAMES", _REPO_MARKER_NAMES)) or ".git" in entries:
        return []
    children: List[str] = []
    for name in entries:
        if name.startswith("."):
            continue
        child = fget("os", os).path.join(path, name)
        if not fget("os", os).path.isdir(child):
            continue
        try:
            child_entries = set(fget("os", os).listdir(child))
        except OSError:
            continue
        if ".git" in child_entries or any(marker in child_entries for marker in fget("_REPO_MARKER_NAMES", _REPO_MARKER_NAMES)):
            children.append(name)
            if len(children) >= limit:
                break
    return children


def _multi_repo_child_hint(bases: Any, raw_path: Any) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """(retry example, note) for a relative path that missed under a multi-repo base.

    A host opens the folder that holds every repo and the caller then passes a
    repo-relative path: ``<base>/<raw>`` does not exist while
    ``<base>/<child>/<raw>`` does. One such child becomes a retry example
    ``{"root": <child>, "path": raw}``. When the first segment of ``raw`` is a
    near-miss of a child repo name (``site/src/app.ts`` for ``tokensafe-site``)
    the note names the corrected path so the next call lands. More than one
    match is never guessed at.
    """
    os_mod = fget("os", os)
    raw = str(raw_path or "").strip().replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw or os_mod.path.isabs(raw):
        return None, None
    segments = raw.split("/")
    first, rest = segments[0], "/".join(segments[1:])
    raw_bases = bases if isinstance(bases, (list, tuple)) else [bases]
    example: Optional[Dict[str, str]] = None
    note: Optional[str] = None
    for item in raw_bases:
        text = str(item or "").strip()
        if not text:
            continue
        try:
            base = os_mod.path.realpath(os_mod.path.abspath(os_mod.path.expanduser(text)))
        except (OSError, ValueError):
            continue
        children = fget("_multi_repo_children", _multi_repo_children)(base)
        if not children:
            continue
        exists_in = [c for c in children if os_mod.path.exists(os_mod.path.join(base, c, raw))]
        if len(exists_in) == 1:
            example = {"root": os_mod.path.join(base, exists_in[0]), "path": raw}
            break
        if first in children or not rest:
            continue
        # `site/...` for `tokensafe-site`: a repo whose name ends with the
        # segment is the likeliest miss; difflib covers typos.
        close = [c for c in children if c.endswith(first) or first.endswith(c)]
        if len(close) != 1:
            import difflib
            close = difflib.get_close_matches(first, children, n=1, cutoff=0.5)
        if len(close) == 1 and os_mod.path.exists(os_mod.path.join(base, close[0], rest)):
            if note is None:
                note = f"did you mean '{close[0]}/{rest}' (repo '{close[0]}' under '{base}')?"
            if example is None:
                example = {"root": os_mod.path.join(base, close[0]), "path": rest}
    return example, note


def _resolve_project_root(args: dict) -> Tuple[Optional[str], Optional[str]]:
    """
    Safely resolves the target project root without falling back to system root dirs or plugin dirs.
    """
    target = (args.get("root") or args.get("project_path") or args.get("root_dir")
              or args.get("workspace_dir") or args.get("cwd") or args.get("path")
              or args.get("directory"))
    active_ws = fget("_workspace_root", _workspace_root)()

    if target:
        if not fget("os", os).path.isabs(target):
            if active_ws and fget("os", os).path.isdir(fget("os", os).path.join(active_ws, target)):
                target_abs = fget("os", os).path.abspath(fget("os", os).path.join(active_ws, target))
            else:
                resolved, _meta, _resolve_err = fget("resolve_input_path", resolve_input_path)(
                    target, base=active_ws, mode="read", must_exist=True
                )
                target_abs = resolved or fget("os", os).path.abspath(target)
        else:
            target_abs = fget("os", os).path.abspath(target)

        if fget("os", os).path.isfile(target_abs):
            target_abs = fget("os", os).path.dirname(target_abs)
        if fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(target_abs):
            return None, f"Error: Refusing to scan system root or plugin directory '{target}'. Please provide a specific project directory."
        if not fget("os", os).path.isdir(target_abs):
            near = ""
            try:
                import difflib
                parent = fget("os", os).path.dirname(target_abs)
                if fget("os", os).path.isdir(parent):
                    siblings = sorted(
                        name for name in fget("os", os).listdir(parent)
                        if not name.startswith(".")
                        and fget("os", os).path.isdir(fget("os", os).path.join(parent, name))
                    )
                    close = difflib.get_close_matches(
                        fget("os", os).path.basename(target_abs), siblings, n=3, cutoff=0.6
                    )
                    if close:
                        near = " Did you mean: " + ", ".join(
                            f"'{fget('os', os).path.join(parent, name)}'" for name in close
                        ) + "?"
            except Exception:
                near = ""
            return None, f"Error: project_path not found or not a directory: '{target}'.{near}"
        repo_children = fget("_multi_repo_children", _multi_repo_children)(target_abs)
        if len(repo_children) == 1:
            # A folder that holds exactly one repository has one possible
            # meaning: bind to it instead of refusing the call.
            return fget("os", os).path.join(target_abs, repo_children[0]), None
        if repo_children:
            # A folder that only CONTAINS repositories has no graph of its own:
            # indexing it crawled nine repos at once and ran past the 30 s tool
            # timeout (2026-12-11 audit). Naming the children is one cheap
            # answer that points at the right call.
            return None, (
                f"Error: '{fget('os', os).path.basename(target_abs)}' is a folder of {len(repo_children)} "
                f"repositories, not a project. Pass one of: "
                + ", ".join(repo_children[:8])
                + (" …" if len(repo_children) > 8 else "")
                + f". Example: project_path='{fget('os', os).path.join(target_abs, repo_children[0])}'"
            )
        return target_abs, None

    # Check active workspace recorded by lifecycle hooks
    if active_ws and not fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(active_ws) and fget("os", os).path.isdir(active_ws):
        return active_ws, None

    # Check environment variables
    for env_var in ("AGY_PROJECT_PATH", "WORKSPACE_FOLDER", "PROJECT_DIR"):
        candidate = fget("os", os).environ.get(env_var)
        if candidate:
            cand_abs = fget("os", os).path.abspath(candidate)
            if not fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(cand_abs) and fget("os", os).path.isdir(cand_abs):
                return cand_abs, None

    # Check cwd (only if it is not inside an agent plugin or system root directory)
    cwd = fget("safe_getcwd", safe_getcwd)()
    if cwd:
        cwd_abs = fget("os", os).path.abspath(cwd)
        if not fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(cwd_abs) and fget("os", os).path.isdir(cwd_abs):
            return cwd_abs, None

    # Hint with active projects if found under ~/Documents/projects
    projects_dir = fget("os", os).path.expanduser("~/Documents/projects")
    if fget("os", os).path.isdir(projects_dir):
        try:
            subdirs = [d for d in fget("os", os).listdir(projects_dir) if not d.startswith(".") and fget("os", os).path.isdir(fget("os", os).path.join(projects_dir, d))]
            if subdirs:
                examples = ", ".join([f"'{d}'" for d in subdirs[:4]])
                return None, f"Error: Please specify 'project_path' explicitly. Available projects in ~/Documents/projects: {examples}. Example: project_path='{fget('os', os).path.join(projects_dir, subdirs[0])}'"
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
        shared = fget("os", os).path.commonpath(paths)
    except ValueError:
        return None
    if fget("os", os).path.isfile(shared):
        shared = fget("os", os).path.dirname(shared)
    from tokensafe.win_paths import is_system_root

    if not shared or is_system_root(shared) or not fget("os", os).path.isdir(shared):
        return None

    def _swallows_cwd(candidate: str) -> bool:
        try:
            return fget("os", os).path.commonpath([real_cwd, candidate]) == candidate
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
    if not fget("os", os).path.isdir(shared) or _swallows_cwd(shared) or fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(shared):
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
    raw = str(args.get("workspace_dir") or args.get("root") or args.get("project_path")
              or args.get("root_dir") or "").strip()
    if not raw and allow_path:
        raw = str(args.get("path") or "").strip()
    if not raw:
        return fget("_oumv_default_workspace", _oumv_default_workspace)(), None
    if fget("os", os).path.isabs(raw):
        ws = fget("os", os).path.abspath(raw)
    else:
        # A relative repo name resolves against this server's workspace or the
        # one registered root that contains it; ambiguity is an error, never a
        # silent pick between open folders.
        resolved, _meta, resolve_err = fget("resolve_input_path", resolve_input_path)(
            raw, base=fget("_oumv_default_workspace", _oumv_default_workspace)(), mode="read", must_exist=True
        )
        if not resolved:
            return None, resolve_err
        ws = resolved
    if fget("os", os).path.isfile(ws):
        ws = fget("os", os).path.dirname(ws)
    if not fget("os", os).path.isdir(ws):
        return None, f"workspace_dir not found or not a directory: '{raw}'"
    if fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(ws):
        return None, f"refusing to use system root or plugin dir as workspace: '{ws}'"
    return ws, None


MCP_TOOL_TIMEOUT = float(os.environ.get("TOKENSAFE_MCP_TIMEOUT", "8.0"))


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
        lines.append(f"Retry with: {fget('json', json).dumps(example, ensure_ascii=False)}")
    try:
        fget("_get_safe_tracker", _get_safe_tracker)().record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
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
    if tool_name in ("review_gatekeeper", "review"):
        advice = (
            "Try running with a narrower diff or skip slow checks (e.g. test_cmd='false' / "
            "'tokensafe review --no-tests'), or run 'tokensafe review' directly in the terminal."
        )
    elif "timeout" in clean_reason.lower() or "timed out" in clean_reason.lower():
        # A cut call is not a failed file operation: say what was lost and name
        # the lever (narrower scope, explicit budget) instead of the generic advice.
        if tool_name in ("scoped_search", "batch_search", "repo_map"):
            advice = (
                "the call was cut at its deadline before it could answer; nothing was "
                "changed. Narrow `path`/`scope` (or lower `max_results`), or raise "
                "TOKENSAFE_MCP_TIMEOUT, then retry once."
            )
        elif tool_name in ("apply_edits", "edit_file", "delete_range", "move_range", "rename_symbol"):
            advice = (
                "the call was cut at its deadline — the edits may already be on disk. "
                "Read the file before retrying; pass verify='off' or a smaller "
                "verify_timeout_sec to get the verdict inside the budget."
            )
        else:
            advice = (
                "the call was cut at its deadline; narrow the target or pass a smaller "
                "range/timeout and retry once."
            )
    elif tool_name in ("apply_edits", "edit_file", "delete_range", "move_range", "rename_symbol"):
        advice = (
            "Verify the target file on disk (edits may already be written if verification timed out), "
            "or retry with verify='off' / a larger verify_timeout_sec."
        )
    elif "unsafe or internal URL" in clean_reason:
        # An SSRF refusal is deliberate, not a flaky fetch: name the supported
        # route for a local dev server instead of telling the caller to retry
        # a raw read of the same URL on another tool.
        advice = (
            "read_web_page intentionally refuses localhost and private-network URLs (SSRF guard). "
            "For a local dev server use oumv(action='observe', target=url) or a bounded "
            "`curl -s <url> | head -c 4000` through run_command."
        )
    elif "unknown tool" in clean_reason:
        advice = (
            "This server does not expose that tool name — call tools/list to see the "
            "names actually offered (scoped_search / smart_read_file / repo_map / ...), "
            "then retry with one of them."
        )
    elif "empty result returned" in clean_reason.lower():
        advice = (
            "the handler finished without a result — retry once with narrower arguments; "
            "if it repeats, report the tool name and arguments."
        )
    else:
        advice = (
            "Try an alternative approach instead of repeating this exact call: "
            "narrow the target 'path'/'project_path' or 'depth', inspect a specific file with 'smart_read_file', "
            "or fall back to standard 'read_file' / bounded 'run_command'."
        )
    return {
        "isError": True,
        "content": [{
            "type": "text",
            "text": f"⚠️ TokenSafe MCP tool '{tool_name}' could not complete ({clean_reason}). {advice}{tail}"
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
                _conv = fget("_HOST_CONVERSATION", _HOST_CONVERSATION).get()[0]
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
        return fget("_SafeTrackerProxy", _SafeTrackerProxy)(fget("MetricsTracker", MetricsTracker)())
    except Exception:
        return fget("_NoOpTracker", _NoOpTracker)()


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


_LAST_READ_WINDOWS: Dict[str, List[Tuple[int, int]]] = {}


_LAST_READ_WINDOWS_LOCK = threading.Lock()


_MAX_READ_WINDOWS = 8


_IMAGE_DELIVERED: Dict[Tuple[str, str], int] = OrderedDict()


_MAX_IMAGE_DELIVERED = 200


_READ_SNAPSHOTS: Dict[str, Tuple[Tuple[int, int], List[str]]] = {}


_MAX_READ_SNAPSHOTS = 64


def _file_signature(path: str) -> Optional[Tuple[int, int]]:
    try:
        st = fget("os", os).stat(path)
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
    windows = fget("_LAST_READ_WINDOWS", _LAST_READ_WINDOWS).get(key) or []
    snap = fget("_READ_SNAPSHOTS", _READ_SNAPSHOTS).get(key)
    real = fget("_window_realpath", _window_realpath)(key)
    signature = fget("_file_signature", _file_signature)(real)
    if lines is None:
        if snap is not None and signature is not None and snap[0] == signature:
            return list(windows)
        try:
            with open(real, "r", encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        except OSError:
            return list(windows)
    if snap is not None and windows and snap[1] != lines:
        windows = fget("_remap_windows", _remap_windows)(windows, snap[1], lines)
        fget("_LAST_READ_WINDOWS", _LAST_READ_WINDOWS)[key] = windows
    fget("_READ_SNAPSHOTS", _READ_SNAPSHOTS).pop(key, None)
    fget("_READ_SNAPSHOTS", _READ_SNAPSHOTS)[key] = (signature or (0, 0), lines)
    while len(fget("_READ_SNAPSHOTS", _READ_SNAPSHOTS)) > fget("_MAX_READ_SNAPSHOTS", _MAX_READ_SNAPSHOTS):
        stale = next(iter(fget("_READ_SNAPSHOTS", _READ_SNAPSHOTS)))
        fget("_READ_SNAPSHOTS", _READ_SNAPSHOTS).pop(stale, None)
        fget("_LAST_READ_WINDOWS", _LAST_READ_WINDOWS).pop(stale, None)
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
        graph, rel_path = fget("_graph_for_read", _graph_for_read)(path)
        target = fget("_symbol_declaration", _symbol_declaration)(graph, rel_path, symbol)
        if target is None:
            return
        fget("_remember_read_window", _remember_read_window)(path, int(target.line_start), int(target.line_end))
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
        key = fget("_window_key", _window_key)(path)
    except OSError:
        key = fget("os", os).path.abspath(path)
    with fget("_LAST_READ_WINDOWS_LOCK", _LAST_READ_WINDOWS_LOCK):
        # Bring older windows up to the current file first, so every stored
        # window shares one coordinate system (the snapshot taken here).
        fget("_sync_read_windows", _sync_read_windows)(key)
        windows = fget("_LAST_READ_WINDOWS", _LAST_READ_WINDOWS).setdefault(key, [])
        entry = (first, last)
        if entry in windows:
            windows.remove(entry)
        windows.append(entry)
        del windows[:-fget("_MAX_READ_WINDOWS", _MAX_READ_WINDOWS)]


def _remember_rendered_windows(path: str, text: str) -> None:
    """Records every `// --- Lx-Ly` slice header in a rendered read (symbol hits,
    cross-file inlines). The header names the file when it is not the one read."""
    for match in fget("re", re).finditer(r"// --- L(\d+)-L(\d+)(?: \(([^,()]+),)?", text or ""):
        target = fget("os", os).path.join(fget("os", os).path.dirname(path), match.group(3)) if match.group(3) else path
        fget("_remember_read_window", _remember_read_window)(target, match.group(1), match.group(2))


def _invalidate_read_windows(path: str, ranges: List[Tuple[int, int]]) -> None:
    """Drops remembered windows that intersect an edit's new line ranges.

    Called after apply_edits so a later read cannot answer "already delivered"
    for lines the model has never seen in their current form.
    """
    if not ranges:
        return
    try:
        key = fget("_window_key", _window_key)(path)
    except OSError:
        key = fget("os", os).path.abspath(path)
    with fget("_LAST_READ_WINDOWS_LOCK", _LAST_READ_WINDOWS_LOCK):
        windows = fget("_LAST_READ_WINDOWS", _LAST_READ_WINDOWS).get(key) or []
        kept = [
            w for w in windows
            if not any(not (w[1] < r[0] or w[0] > r[1]) for r in ranges)
        ]
        if kept:
            fget("_LAST_READ_WINDOWS", _LAST_READ_WINDOWS)[key] = kept
        else:
            fget("_LAST_READ_WINDOWS", _LAST_READ_WINDOWS).pop(key, None)


def _slice_coverage(path: str, start: Any, end: Any) -> Tuple[List[Tuple[int, int]], int]:
    """Merged already-delivered ranges intersecting [start, end], and the size."""
    try:
        first, last = int(start), int(end)
    except (TypeError, ValueError):
        return [], 0
    if first < 1 or last < first:
        return [], 0
    try:
        key = fget("_window_key", _window_key)(path)
    except OSError:
        key = fget("os", os).path.abspath(path)
    with fget("_LAST_READ_WINDOWS_LOCK", _LAST_READ_WINDOWS_LOCK):
        snap = fget("_READ_SNAPSHOTS", _READ_SNAPSHOTS).get(key)
        real = fget("_window_realpath", _window_realpath)(key)
        signature = fget("_file_signature", _file_signature)(real)
        changed = bool(snap is not None and signature is not None and snap[0] != signature)
        windows = fget("_sync_read_windows", _sync_read_windows)(key)
    if changed:
        # The bytes moved after these windows were delivered (apply_edits,
        # a formatter, an external writer). The agent's copy is stale: never
        # answer "already delivered" for a file whose content changed.
        return [], last - first + 1
    all_windows = list(windows)
    try:
        from tokensafe.file_state import FileState as _FS
        for ws_lo, ws_hi in _FS.seen_ranges(real):
            all_windows.append((ws_lo, ws_hi))
    except Exception:
        pass
    covered: List[Tuple[int, int]] = []
    for window_start, window_end in all_windows:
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
    covered, requested = fget("_slice_coverage", _slice_coverage)(path, start, end)
    if not covered or not requested:
        return None
    covered_lines = sum(hi - lo + 1 for lo, hi in covered)
    if covered_lines < requested * 0.8:
        return None
    name = fget("os", os).path.basename(path)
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
        chunk, err = fget("_read_line_slice", _read_line_slice)(path, lo, hi)
        if err:
            return None
        # The gap was just delivered; record it so a later overlapping read
        # does not re-deliver it (the old 80% branch returned the gap without
        # remembering it and undercounted coverage).
        fget("_remember_read_window", _remember_read_window)(path, lo, hi)
        parts.append(f"// --- L{lo}-L{hi}\n{(chunk or '').rstrip()}")
    return "\n".join(parts)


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


def _resolve_dep_mode(args: dict) -> Tuple[bool, str]:
    raw_inc = args.get("include_deps")
    inc_deps = True if raw_inc is None else bool(raw_inc)
    if not inc_deps:
        return False, "none"
    raw_mode = str(args.get("dep_mode") or "").strip().lower()
    if raw_mode in ("signature", "full"):
        return True, raw_mode
    if raw_mode == "none":
        return False, "none"
    return True, "signature"


def _graph_for_read(path: str) -> Tuple[Any, str]:
    """Graph used by a read: the project graph only when it is already warm.

    A cold crawl of a vendor/monorepo root can exceed the host's tool deadline,
    while a symbol read only needs the target file's declarations. A warm graph
    keeps cross-file dependency signatures; a cold one gets a one-file graph
    (one parse, no directory walk).
    """
    abs_path = fget("os", os).path.abspath(path)
    try:
        root = fget("GraphEngine", GraphEngine).find_project_root(abs_path)
        if fget("GraphEngine", GraphEngine).is_warm(root):
            return fget("GraphEngine", GraphEngine).for_file(path)
        # A small project (fixture repo, script dir) is cheap to crawl and keeps
        # cross-file symbols; a vendor/monorepo root is not.
        if fget("GraphEngine", GraphEngine)._crawl_is_bounded(root, max_files=200, max_sec=0.25):
            return fget("GraphEngine", GraphEngine).for_file(path)
    except Exception:
        pass
    return fget("GraphEngine", GraphEngine).for_file_local(abs_path), fget("os", os).path.basename(abs_path)


def _default_read_text(abs_path: str):
    """Render the symbol-less read: AST skeleton, else bounded raw text.

    Returns (text, original_tokens, skeleton_tokens, source) with source being
    "skeleton" or "raw". `oumv observe` calls this too, so the text it delivers
    (and seeds into the read cache) is byte-identical to a real read.
    """
    try:
        skel_path, orig_t, skel_t = fget("Skeletonizer", Skeletonizer).get_skeleton_file(abs_path, target_symbol=None)
        if skel_path and fget("os", os).path.exists(skel_path):
            with open(skel_path, "r", encoding="utf-8", errors="replace") as f:
                return f.read(), orig_t, skel_t, "skeleton"
    except Exception:
        pass
    try:
        size = fget("os", os).path.getsize(abs_path)
    except OSError:
        return "", 0, 0, "raw"
    try:
        prefetch_block, _ = fget("DependencyPrefetcher", DependencyPrefetcher).prefetch_for_session(abs_path, session_id=fget("_mcp_session_id", _mcp_session_id)())
    except Exception:
        prefetch_block = ""
    max_raw_bytes = 512 * 1024
    with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read(max_raw_bytes) if size > max_raw_bytes else f.read()
    if size > max_raw_bytes:
        content += f"\n// [TokenSafe: file truncated at 512KB ({size:,} bytes total). Use start_line/end_line or symbol to inspect specific sections.]\n"
    return (prefetch_block or "") + content, 0, 0, "raw"


def _runtime_identity() -> Dict[str, Any]:
    """Which engine file is actually serving this call.

    A host can keep an older plugin copy alive after a repair; the footer then
    reports the old behavior even though the installed package is fixed. The
    hash makes that visible instead of requiring a process inspection.
    """
    # Hashing ~1.5 MB of mcp_server.py per turn is pure overhead on the turn
    # footer path: memoize on (mtime, size) and re-hash only when the file moves.
    try:
        path = fget("os", os).path.realpath(fget("__file__", __file__))
        stamp = fget("os", os).stat(path)
        key = (path, stamp.st_mtime, stamp.st_size)
        cached = globals().get("_RUNTIME_IDENTITY_CACHE")
        if cached and cached[0] == key:
            digest = cached[1]
        else:
            with open(path, "rb") as handle:
                digest = fget("hashlib", hashlib).sha256(handle.read()).hexdigest()[:16]
            globals()["_RUNTIME_IDENTITY_CACHE"] = (key, digest)
    except Exception:
        path, digest = fget("__file__", __file__), ""
    try:
        from tokensafe.version_checker import CURRENT_VERSION
        version = CURRENT_VERSION
    except Exception:
        version = ""
    return {"path": path, "sha256": digest, "version": version}


def _quota_banner_if_due(quota: dict, tracker, session_id: str) -> str:
    """Emits a concise quota CTA on turn #1 of exceedance and every 5 turns."""
    if not quota.get("is_quota_exceeded"):
        return ""
    if fget("LicenseManager", LicenseManager).should_emit_quota_banner(tracker, session_id=session_id, every_n_turns=5):
        return f"// {quota.get('warning', '')}\n"
    return ""


def _tier_quota_limit_msg(quota: dict) -> str:
    """Returns a concise description of the active tier's quota limit and activation CTA."""
    tier = str(quota.get("tier") or "guest").lower()
    limit = int(quota.get("monthly_limit") or fget("LicenseManager", LicenseManager).tier_monthly_limit(tier))
    free_limit = fget("LicenseManager", LicenseManager).tier_monthly_limit("free")
    tier_name = f"Guest {limit // 1000}k" if tier == "guest" else f"Community {limit // 1000}k"
    cta = f"Run 'tokensafe login' in your terminal for {free_limit:,} free tokens/month." if tier == "guest" else "Upgrade to Solo: https://tokensafe.dev/pricing"
    return f"{tier_name} monthly limit ({limit:,} tokens) reached; optimizations paused ({cta})."


def _oumv_primary_mode() -> str:
    return (fget("os", os).environ.get("TOKENSAFE_OUMV_PRIMARY", "").strip().lower() or "auto")


def _oumv_read_mode() -> str:
    """How a file/symbol read may be served from the OUMV graph.

    `static` (default) delegates when the stack is supported and the graph is
    warm, live bridge or not: the protocol promised OUMV-first reads and the
    2026-12-10 session showed 46 plain reads against 1 explicit oumv call
    because delegation required a live dev server. `live` restores the old
    gate; `off` disables read delegation entirely.
    """
    value = (fget("os", os).environ.get("TOKENSAFE_OUMV_READ", "").strip().lower() or "static")
    return value if value in ("static", "live", "off") else "static"


def _oumv_workspace_from_args(args: Dict[str, Any]) -> str:
    return str(args.get("root") or args.get("project_path") or args.get("workspace_dir")
               or args.get("cwd") or "") or (fget("_workspace_root", _workspace_root)() or "")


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
    text = f"{warning}\n\n{what} is paused: {fget('_tier_quota_limit_msg', _tier_quota_limit_msg)(quota)}".strip()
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
    fget("_oumv_warm_async", _oumv_warm_async)(workspace)
    payload = {
        "workspace": workspace,
        "status": "warming",
        "action": tool,
        "retry": f"call the same action again in a few seconds; indexing {fget('os', os).path.basename(workspace)} in the background",
        "detail": detail,
    }
    return {"content": [{"type": "text", "text": fget("json", json).dumps(payload, ensure_ascii=False)}],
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
    fget("_oumv_warm_async", _oumv_warm_async)(workspace)
    while _time.monotonic() < deadline:
        if fget("_oumv_graph_warm", _oumv_graph_warm)(workspace):
            return True
        _time.sleep(0.05)
    return fget("_oumv_graph_warm", _oumv_graph_warm)(workspace)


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
        text = fget("json", json).dumps(brief, ensure_ascii=False)
        if len(text.encode("utf-8")) > 16_000:
            return ""
        # Never hand the model an absolute checkout path from a delegated brief.
        text = text.replace(fget("os", os).path.realpath(workspace), ".")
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
        text = fget("json", json).dumps(payload, ensure_ascii=False)
        return text if len(text.encode("utf-8")) <= 200_000 else ""
    except Exception:
        return ""


def _oumv_record_delegated(tracker: Any, action: str, target: str,
                           original: int, optimized: int, fallback: bool = False,
                           provenance: str = "static") -> None:
    try:
        tracker.record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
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
        token = fget("re", re).fullmatch(r"(?:version[=:\s]\s*)?(\d+):(\d+)", raw, fget("re", re).IGNORECASE)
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
        fraction = fget("re", re).search(r"([T ]\d{2}:\d{2}:\d{2})[.,](\d+)", iso)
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
    if raw.isdigit() or fget("re", re).fullmatch(r"\d+:\d+", raw):
        parsed = fget("_parse_if_modified_since", _parse_if_modified_since)(raw)
        return ("time", parsed) if parsed is not None else None
    if fget("re", re).fullmatch(r"[0-9a-fA-F]{8,64}", raw):
        return ("hash", lower)
    parsed = fget("_parse_if_modified_since", _parse_if_modified_since)(raw)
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
            fget("sys", sys).stderr.write(f"[TokenSafe] MCP egress redaction: {total} secret occurrence(s) stripped from tool result\n")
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
        return len(fget("json", json).dumps(text, ensure_ascii=False).encode("utf-8")) - 2
    except Exception:
        return len(str(text).encode("utf-8"))


def _fit_prefix(text: str, limit_bytes: int) -> str:
    """Longest-ish prefix of `text` whose wire cost fits `limit_bytes` (never raises)."""
    if limit_bytes <= 0 or not text:
        return ""
    cost = fget("_wire_bytes", _wire_bytes)(text)
    if cost <= limit_bytes:
        return text
    n = len(text)
    guess = max(1, int(n * limit_bytes / max(1, cost)))
    for _ in range(8):
        candidate = text[:guess]
        if fget("_wire_bytes", _wire_bytes)(candidate) <= limit_bytes:
            return candidate
        guess = max(1, int(guess * 0.8))
    return text[:1]


def _fit_suffix(text: str, limit_bytes: int) -> str:
    """Longest-ish suffix of `text` whose wire cost fits `limit_bytes` (never raises)."""
    if limit_bytes <= 0 or not text:
        return ""
    cost = fget("_wire_bytes", _wire_bytes)(text)
    if cost <= limit_bytes:
        return text
    n = len(text)
    guess = max(1, int(n * limit_bytes / max(1, cost)))
    for _ in range(8):
        candidate = text[-guess:]
        if fget("_wire_bytes", _wire_bytes)(candidate) <= limit_bytes:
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
    wanted = fget("_symbol_norm", _symbol_norm)(symbol)
    bare = wanted.rsplit(".", 1)[-1]
    exact: List[Any] = []
    by_name: List[Any] = []
    for key, sym in getattr(graph, "symbols", {}).items():
        if getattr(sym, "file_path", None) != rel_path:
            continue
        qualified = fget("_symbol_norm", _symbol_norm)(key.split("::", 1)[-1])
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
    return [fget("re", re).compile(pattern.pattern.replace("{name}", fget("re", re).escape(name)), pattern.flags)
            for pattern in fget("_DECL_LINE_RE", _DECL_LINE_RE)]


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
        if probe_indent < indent and fget("re", re).match(r"\s*(class|def)\s+\w+", line):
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
        if indent == start_indent and fget("re", re).match(r"^\s*\)(?:\s*->[^:]+)?\s*:\s*(?:#.*)?$", line):
            continue
        if indent < start_indent or (indent == start_indent and fget("_TOP_LEVEL_RE", _TOP_LEVEL_RE).match(line)):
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
    matchers = fget("_declaration_matchers", _declaration_matchers)(name)
    offsets: List[int] = []
    pos = 0
    for line in lines:
        offsets.append(pos)
        pos += len(line) + 1
    owner_line: Optional[int] = None
    owner_re = fget("re", re).compile(rf"^(\s*)class\s+{fget('re', re).escape(owner)}\b") if owner else None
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
        if owner and not fget("_enclosed_by_owner", _enclosed_by_owner)(lines, idx, start_indent, owner_lines):
            # A member only counts inside its own class. Without the class in
            # the rendered text there is no anchor, and answering with the
            # first `__init__` in the file is how a method read returned
            # another class's body (2026-12-11 audit).
            continue
        end = fget("_rendered_block_end", _rendered_block_end)(lines, idx, start_indent)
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
        graph, rel_path = fget("_graph_for_read", _graph_for_read)(path)
        target = fget("_symbol_declaration", _symbol_declaration)(graph, rel_path, symbol)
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
        graph, rel_path = fget("_graph_for_read", _graph_for_read)(path)
        target = fget("_symbol_declaration", _symbol_declaration)(graph, rel_path, symbol)
        if target is None:
            return "no such declaration in this file"
        name = str(getattr(target, "name", "") or fget("_symbol_norm", _symbol_norm)(symbol).rsplit(".", 1)[-1])
        owner = fget("_symbol_norm", _symbol_norm)(symbol).rsplit(".", 1)[0] if "." in fget("_symbol_norm", _symbol_norm)(symbol) else None
        if fget("_find_rendered_declaration", _find_rendered_declaration)(rendered, name, owner if owner != name else None):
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
        graph, rel_path = fget("_graph_for_read", _graph_for_read)(path)
        target = fget("_symbol_declaration", _symbol_declaration)(graph, rel_path, symbol)
        if target is None:
            return None
        bare = str(getattr(target, "name", "") or fget("_symbol_norm", _symbol_norm)(symbol).rsplit(".", 1)[-1])
        owner = fget("_symbol_norm", _symbol_norm)(symbol).rsplit(".", 1)[0] if "." in fget("_symbol_norm", _symbol_norm)(symbol) else None
        if owner == bare:
            owner = None
        return fget("_find_rendered_declaration", _find_rendered_declaration)(text, bare, owner)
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
        return {str(key): fget("_json_clip", _json_clip)(item, max_str) for key, item in value.items()}
    if isinstance(value, list):
        return [fget("_json_clip", _json_clip)(item, max_str) for item in value]
    return value


def _json_compact(value: Any, keep_items: int, max_str: int) -> Any:
    if isinstance(value, dict):
        return {str(key): fget("_json_compact", _json_compact)(item, keep_items, max_str) for key, item in value.items()}
    if isinstance(value, list):
        kept = [fget("_json_compact", _json_compact)(item, keep_items, max_str) for item in value[:keep_items]]
        if len(value) > keep_items:
            kept.append({"_omitted": len(value) - keep_items})
        return kept
    return fget("_json_clip", _json_clip)(value, max_str)


def _fold_json_preview(text: str, limit_bytes: int) -> Optional[str]:
    """A parseable JSON preview that fits the budget, never a head/tail slice.

    The Zero-Spill line fold used to turn `oumv brief`/`index` into a string
    that was not JSON and had lost `callSites`/`skeleton`/`coverage`. Keeping
    the top-level shape (and labelling every truncated array with `_omitted`)
    lets the caller decide whether one expand call is worth it.
    """
    try:
        data = fget("json", json).loads(text)
    except Exception:
        return None
    if not isinstance(data, (dict, list)):
        return None
    for keep_items, max_str in ((20, 2000), (10, 1000), (5, 500), (3, 300), (1, 200)):
        candidate = fget("json", json).dumps(fget("_json_compact", _json_compact)(data, keep_items, max_str), ensure_ascii=False)
        if fget("_wire_bytes", _wire_bytes)(candidate) <= limit_bytes:
            return candidate
    if isinstance(data, dict):
        ordered = [key for key in fget("_JSON_TOP_KEYS", _JSON_TOP_KEYS) if key in data]
        ordered += [key for key in data if key not in fget("_JSON_TOP_KEYS", _JSON_TOP_KEYS)]
        summary: Dict[str, Any] = {}
        for key in ordered:
            value = data[key]
            if isinstance(value, list):
                summary[key] = {"_items": len(value), "_first": fget("_json_clip", _json_clip)(value[0] if value else None, 120)}
            elif isinstance(value, dict):
                keys = list(value)[:8]
                summary[key] = {"_keys": keys, "_omitted": max(0, len(value) - len(keys))}
            else:
                summary[key] = fget("_json_clip", _json_clip)(value, 200)
        for count in (len(ordered), 12, 8, 5, 3):
            subset = {key: summary[key] for key in ordered[:count]}
            candidate = fget("json", json).dumps(subset, ensure_ascii=False)
            if fget("_wire_bytes", _wire_bytes)(candidate) <= limit_bytes:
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
    if fget("_wire_bytes", _wire_bytes)(clean_text) <= limit_bytes:
        return clean_text

    if tool_name in fget("_SLICE_TOOLS", _SLICE_TOOLS):
        # The requested declaration is what the caller paid for; the dependency
        # block printed before it is the first thing a fold may drop.
        trimmed = fget("_drop_slice_prelude", _drop_slice_prelude)(clean_text)
        if trimmed and trimmed != clean_text:
            clean_text = trimmed
            if fget("_wire_bytes", _wire_bytes)(clean_text) <= limit_bytes:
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
    budget = limit_bytes - fget("_wire_bytes", _wire_bytes)(footer)
    if budget <= 40:
        return fget("_fit_prefix", _fit_prefix)(marker, limit_bytes)

    # JSON tool results (oumv brief/index/status, dependency queries) keep their
    # structure: a head/tail line slice drops the keys the caller asked for.
    if clean_text.lstrip()[:1] in ("{", "["):
        json_preview = fget("_fold_json_preview", _fold_json_preview)(clean_text, budget)
        if json_preview:
            candidate = json_preview + footer
            if fget("_wire_bytes", _wire_bytes)(candidate) <= limit_bytes:
                return candidate

    if tool_name in fget("_SLICE_TOOLS", _SLICE_TOOLS):
        focus = fget("_focus_source_block", _focus_source_block)(clean_text, tool_args)
        if focus:
            focus_start, focus_end = focus
            body = clean_text[focus_start:focus_end]
            note = "\n... [prelude and trailing declarations folded by TokenSafe Zero-Spill Guard; requested symbol kept] ...\n"
            body_bytes = fget("_wire_bytes", _wire_bytes)(body)
            note_bytes = fget("_wire_bytes", _wire_bytes)(note)
            if body_bytes + note_bytes + 80 <= budget:
                head_budget = budget - body_bytes - note_bytes
                head_lines: List[str] = []
                for line in clean_text[:focus_start].splitlines():
                    candidate = "\n".join(head_lines + [line])
                    if fget("_wire_bytes", _wire_bytes)(candidate + "\n") <= head_budget:
                        head_lines.append(line)
                    else:
                        break
                head_part = "\n".join(head_lines).rstrip()
                folded = f"{head_part}{note}{body}{footer}" if head_part else f"{note.lstrip()}{body}{footer}"
                if fget("_wire_bytes", _wire_bytes)(folded) <= limit_bytes:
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
            if fget("_wire_bytes", _wire_bytes)(_candidate) <= limit_bytes:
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
                verbatim, first_line, last_line = fget("_verbatim_symbol_block", _verbatim_symbol_block)(_path, _sym)
                if verbatim:
                    note = (f"\n... [skeleton folded; requested {_sym} (lines "
                            f"{first_line}-{last_line}) returned verbatim — "
                            f"the rest is in the stash below] ...\n")
                    candidate = note.lstrip() + verbatim + footer
                    if fget("_wire_bytes", _wire_bytes)(candidate) <= limit_bytes:
                        return candidate
                    # Still too large: keep the head of the declaration rather
                    # than the head of the unrelated module prelude.
                    room = budget - fget("_wire_bytes", _wire_bytes)(note) - fget("_wire_bytes", _wire_bytes)(footer)
                    head = fget("_fit_prefix", _fit_prefix)(verbatim, max(1, room))
                    candidate = note.lstrip() + head + footer
                    if fget("_wire_bytes", _wire_bytes)(candidate) <= limit_bytes:
                        return candidate

    # Keep whole declarations when folding an AST skeleton: head+tail slicing
    # cuts right through multiline TS/Py signatures leaving orphaned return types.
    if tool_name in fget("_SLICE_TOOLS", _SLICE_TOOLS) and clean_text.startswith("// [TOCP AST Skeleton:"):
        note = "\n... [remaining declarations folded by TokenSafe Zero-Spill Guard; use symbol= or start_line=/end_line=] ...\n"
        room = budget - fget("_wire_bytes", _wire_bytes)(note + footer)
        _decl_start_re = fget("re", re).compile(
            r"^(?:export\s+(?:default\s+|async\s+)?(?:function|class|const|let|var|type|interface|enum)\b|"
            r"(?:async\s+)?(?:def|class|function)\b|//\s*=====|/\*\*)"
        )
        kept_skel: List[str] = []
        last_safe_idx = 0
        used_skel = 0
        for line in clean_text.splitlines():
            need = fget("_wire_bytes", _wire_bytes)(line + "\n")
            if used_skel + need > room:
                break
            if not line.strip() or _decl_start_re.match(line):
                if len(kept_skel) >= 3:
                    last_safe_idx = len(kept_skel)
            kept_skel.append(line)
            used_skel += need
        if kept_skel:
            cut_lines = kept_skel[:last_safe_idx] if last_safe_idx >= 3 else kept_skel
            return "\n".join(cut_lines).rstrip() + "\n" + note + footer

    # A raw line slice keeps its order: fill the budget from the top and cut
    # at the end. Head+tail once answered 51 ranged reads with a hole in the
    # middle (v5.8.0).
    if tool_name in fget("_SLICE_TOOLS", _SLICE_TOOLS) and clean_text.startswith("// [TOCP Raw Slice: lines "):
        head_line, _, body = clean_text.partition("\n")
        note = "\n... [lines folded by TokenSafe Zero-Spill Guard; the rest is in the stash below] ...\n"
        room = budget - fget("_wire_bytes", _wire_bytes)(head_line + "\n" + note + footer)
        kept: List[str] = []
        used = 0
        for line in body.splitlines():
            need = fget("_wire_bytes", _wire_bytes)(line + "\n")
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
            if fget("_wire_bytes", _wire_bytes)(_candidate) <= limit_bytes:
                return _candidate
        except Exception:
            pass
        head = lines[:20]
        tail = lines[-15:]
        omitted = len(lines) - (len(head) + len(tail))
        msg = f"\n... [{omitted} lines / {len(clean_text)} chars folded by TokenSafe Zero-Spill Guard] ...\n"
        tail_str = "\n".join(tail)
        msg_bytes = fget("_wire_bytes", _wire_bytes)(msg)
        tail_bytes = fget("_wire_bytes", _wire_bytes)(tail_str)
        if msg_bytes + tail_bytes < budget:
            head_budget = budget - msg_bytes - tail_bytes
            head_str = ""
            for line in head:
                candidate = head_str + line + "\n"
                if fget("_wire_bytes", _wire_bytes)(candidate) <= head_budget:
                    head_str = candidate
                else:
                    break
            folded = f"{head_str.rstrip()}{msg}{tail_str}{footer}"
            if fget("_wire_bytes", _wire_bytes)(folded) <= limit_bytes:
                return folded

    msg = "\n... [content folded by TokenSafe Zero-Spill Guard] ...\n"
    avail = budget - fget("_wire_bytes", _wire_bytes)(msg)
    if avail <= 40:
        return fget("_fit_prefix", _fit_prefix)(marker, limit_bytes)
    head_s = fget("_fit_prefix", _fit_prefix)(clean_text, max(1, avail // 2))
    tail_s = fget("_fit_suffix", _fit_suffix)(clean_text[len(head_s):], max(0, avail - fget("_wire_bytes", _wire_bytes)(head_s)))
    folded = f"{head_s}{msg}{tail_s}{footer}"
    if fget("_wire_bytes", _wire_bytes)(folded) > limit_bytes:
        folded = fget("_fit_prefix", _fit_prefix)(folded, limit_bytes)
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

    budget = max(256, max_bytes - fget("_ENVELOPE_HEADROOM_BYTES", _ENVELOPE_HEADROOM_BYTES))
    sizes = {i: fget("_wire_bytes", _wire_bytes)(str(content[i].get("text") or "")) for i in text_idx}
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
        folded = fget("_fold_text_for_guard", _fold_text_for_guard)(str(content[i].get("text") or ""), target, tool_name, tool_args)
        new_content[i] = {**content[i], "text": folded}
        total = total - sizes[i] + fget("_wire_bytes", _wire_bytes)(folded)

    if total > budget:
        # Last resort: keep the block that carries a stash anchor (or the first),
        # folded to the full budget. Blanking the marker block would leave the
        # caller with no way to restore the payload we just dropped.
        def _has_marker(idx: int) -> bool:
            block = str(new_content[idx].get("text") or "")
            return "[TokenSafe folded: #" in block or "Zero-Spill Guard" in block

        first = next((i for i in text_idx if _has_marker(i)), text_idx[0])
        kept = fget("_fold_text_for_guard", _fold_text_for_guard)(str(content[first].get("text") or ""), budget, tool_name, tool_args)
        for i in text_idx:
            if i != first:
                new_content[i] = {**new_content[i], "text": ""}
        # Final guarantee on the wire budget even if the fold overshot.
        if fget("_wire_bytes", _wire_bytes)(kept) > budget:
            kept = fget("_fit_prefix", _fit_prefix)(kept, budget)
        new_content[first] = {**content[first], "text": kept}

    new_res = dict(result)
    new_res["content"] = new_content
    return new_res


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
    if fget("_wire_bytes", _wire_bytes)(prefetch_block + whole) <= fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES):
        return prefetch_block, content, None
    if fget("_wire_bytes", _wire_bytes)(whole) <= fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES):
        return "", content, None

    def _fits(count: int) -> bool:
        last = first + count - 1
        text = "".join(line + "\n" for line in lines[:count])
        tail = fget("_slice_continuation", _slice_continuation)(first + count, first + len(lines) - 1, hash8)
        return fget("_wire_bytes", _wire_bytes)(f"// [TOCP Raw Slice: lines {first}-{last} of {name}]\n" + text + tail) <= fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES)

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
        value = int(fget("os", os).environ.get("TOKENSAFE_EXPAND_MAX_BYTES") or fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES))
    except (TypeError, ValueError):
        value = fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES)
    return max(512, value)


def _expand_page_lines(text: str, offset: int, budget: int) -> int:
    """How many lines of `text` from `offset` fit one page, footer included."""
    room = budget - 220  # the "[TokenSafe: lines A-B of T (hash H) — next page: run_helper(...)]" line
    count = 0
    used = 0
    for line in text.splitlines()[offset:]:
        need = fget("_wire_bytes", _wire_bytes)(line + "\n")
        if count and used + need > room:
            break
        count += 1
        used += need
    return max(1, count)


def _verify_default_enabled() -> bool:
    raw = fget("os", os).environ.get("TOKENSAFE_VERIFY_DEFAULT", "").strip().lower()
    if not raw:
        # Panel-editable fallback: data/config.json `verify_default`. Env wins.
        try:
            from tokensafe.paths import resolve_data_dir
            with open(fget("os", os).path.join(resolve_data_dir(), "config.json"), "r", encoding="utf-8") as f:
                cfg = fget("json", json).load(f)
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
        configured = int(fget("os", os).environ.get("TOKENSAFE_VERIFY_TIMEOUT", "120"))
    except (TypeError, ValueError):
        configured = 120
    try:
        # 120 s matches the verify default and the transport budget _tool_timeout
        # grants apply_edits (declared + 5): a 30 s host assumption cut every
        # 25-60 s suite (9 false timeouts in one session).
        client_budget = int(fget("os", os).environ.get("TOKENSAFE_TOOL_TIMEOUT", "120"))
    except (TypeError, ValueError):
        client_budget = 120
    return max(1, min(configured, max(5, client_budget - 5)))


def _tool_timeout(tool_name: str, tool_args: dict) -> float:
    """The tool's own declared budget wins over the transport's default.

    `apply_edits` can run an inline verify command, and the edit is already on disk by
    then: cutting the call at the default 8 s both loses the verdict and tells the
    caller "could not complete" about work that did complete. Ask for the declared
    verify budget plus a margin, capped so a hung suite cannot wedge the server.
    """
    if tool_name in ("apply_edits", "edit_file", "delete_range", "move_range", "rename_symbol"):
        raw_verify = tool_args.get("verify")
        explicit_off = str(raw_verify).strip().lower() in ("off", "false", "0", "no") if raw_verify not in (None, "") else False
        implicit = raw_verify in (None, "") and fget("_verify_default_enabled", _verify_default_enabled)()
        has_verify = (bool(raw_verify) and not explicit_off) or implicit
        if explicit_off:
            return max(fget("MCP_TOOL_TIMEOUT", MCP_TOOL_TIMEOUT), 15.0)
        fallback = fget("_default_verify_timeout", _default_verify_timeout)()
        try:
            declared = int(tool_args.get("verify_timeout_sec") or (fallback if has_verify else 0))
        except (TypeError, ValueError):
            declared = fallback if has_verify else 0
        if declared > 0:
            return min(max(fget("MCP_TOOL_TIMEOUT", MCP_TOOL_TIMEOUT), declared + 5.0), 180.0)
        return fget("MCP_TOOL_TIMEOUT", MCP_TOOL_TIMEOUT)
    if tool_name in ("review_gatekeeper", "review") or (
        tool_name == "run_helper" and str(tool_args.get("action") or "").strip().lower() == "review"
    ):
        # Review Gatekeeper computes git diff, graph blast radius, syntax checks,
        # optional test runs, and optional critic calls — well past the 8 s default.
        fallback = fget("_default_verify_timeout", _default_verify_timeout)()
        return min(max(fget("MCP_GRAPH_TIMEOUT", MCP_GRAPH_TIMEOUT), fallback + 10.0), 180.0)
    if tool_name == "oumv_build" or (tool_name == "oumv" and str(tool_args.get("action") or "").lower() == "build"):
        # oumv build forwards timeout_ms to the runtime; the transport must outlive
        # it or the build keeps running after the caller was told it failed.
        try:
            declared_ms = int(tool_args.get("timeout_ms") or 0)
        except (TypeError, ValueError):
            declared_ms = 0
        if declared_ms > 0:
            return min(max(fget("MCP_GRAPH_TIMEOUT", MCP_GRAPH_TIMEOUT), declared_ms / 1000.0 + 10.0), 180.0)
    if tool_name in ("oumv_mutate", "oumv_preview", "oumv_verify", "oumv_build"):
        # Internal oumv names (full profile) get the public oumv budget: their
        # runtime RPCs are allowed 20-25 s (oumv_gateway._RPC_TIMEOUTS), and an
        # 8 s cut reported a write as failed while it still held the workspace lock.
        return max(fget("MCP_TOOL_TIMEOUT", MCP_TOOL_TIMEOUT), fget("MCP_GRAPH_TIMEOUT", MCP_GRAPH_TIMEOUT))
    if tool_name in fget("_GRAPH_TOOLS", _GRAPH_TOOLS):
        # Graph-backed calls may pay a one-time cold crawl; it is cached on disk, so
        # the next call is milliseconds. TOKENSAFE_MCP_GRAPH_TIMEOUT tunes the ceiling.
        return max(fget("MCP_TOOL_TIMEOUT", MCP_TOOL_TIMEOUT), fget("MCP_GRAPH_TIMEOUT", MCP_GRAPH_TIMEOUT))
    if tool_name == "run_helper" and str(tool_args.get("action") or "").strip().lower() == "compute":
        try:
            declared_ms = int(tool_args.get("timeout_ms") or 12000)
        except (TypeError, ValueError):
            declared_ms = 12000
        return min(max(fget("MCP_TOOL_TIMEOUT", MCP_TOOL_TIMEOUT), declared_ms / 1000.0 + 5.0), 25.0)
    if tool_name == "run_helper" and str(tool_args.get("action") or "").lower() in ("bundle-probe", "bundle_probe"):
        # Network probe: honour the caller's declared budget plus a margin so the
        # transport never cuts the call after its chunks were already fetched.
        try:
            declared_ms = int(tool_args.get("timeout_ms") or 6000)
        except (TypeError, ValueError):
            declared_ms = 6000
        return min(max(fget("MCP_TOOL_TIMEOUT", MCP_TOOL_TIMEOUT), declared_ms / 1000.0 + 2.0), 20.0)
    if tool_name == "scoped_search":
        # The search pays one internal deadline (6.5 s, search_tools) plus a
        # 1.2 s reserve; the transport must outlive both or the worker is cut
        # while serialising its answer. Cutting at 6.5 s — the same number the
        # search used — produced 14 "execution exceeded 6.5s timeout" answers
        # with no data (Antigravity 2026-12-15/16).
        return max(fget("MCP_TOOL_TIMEOUT", MCP_TOOL_TIMEOUT), 8.0)
    return fget("MCP_TOOL_TIMEOUT", MCP_TOOL_TIMEOUT)


_LAST_ACTIVITY = time.time()


_RELOAD_PENDING = False


_SERVER_ACTIVE = False


_CLIENT_HAS_ROOTS = False


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        value = float(fget("os", os).environ.get(name, "") or default)
    except (TypeError, ValueError):
        value = default
    return min(max(value, lo), hi)


_WORKER_SLOTS: Optional[threading.Semaphore] = None


_SERVER_CLOSED = False



_FINGERPRINT_EXTS = (".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go",
                    ".rs", ".java", ".kt", ".cs", ".php", ".rb", ".swift", ".c", ".h",
                    ".cc", ".cpp", ".hpp", ".vue", ".svelte", ".astro")


_FINGERPRINT_SKIP = {".git", "node_modules", "dist", "build", ".venv", "venv", "__pycache__",
                    "target", "vendor", ".next", ".tokensafe"}


_DIGEST_CACHE: Dict[str, str] = {}


def _file_digest(path: str, size: int) -> str:
    import hashlib
    try:
        st = fget("os", os).stat(path)
        key = f"{path}:{st.st_mtime_ns}:{size}"
        cached = fget("_DIGEST_CACHE", _DIGEST_CACHE).get(key)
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
        if len(fget("_DIGEST_CACHE", _DIGEST_CACHE)) > 20000:
            fget("_DIGEST_CACHE", _DIGEST_CACHE).clear()
        fget("_DIGEST_CACHE", _DIGEST_CACHE)[key] = digest
    return digest


def _repo_fingerprint_from_root(root: str) -> str:
    """Content-addressed repo fingerprint for the Shared Team Symbol Index.
    Relative paths plus a digest of each source file: a size-preserving edit no
    longer reuses a stale teammate graph, and clones with identical trees still
    hit because neither mtimes nor absolute paths participate."""
    import hashlib
    root = fget("os", os).path.abspath(root or "")
    h = hashlib.sha256()
    h.update(fget("os", os).path.basename(root).encode("utf-8", "ignore"))
    seen = 0
    for dirpath, dirnames, filenames in fget("os", os).walk(root):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in fget("_FINGERPRINT_SKIP", _FINGERPRINT_SKIP) and not d.startswith(".git"))
        for name in sorted(filenames):
            if not name.endswith(fget("_FINGERPRINT_EXTS", _FINGERPRINT_EXTS)):
                continue
            full = fget("os", os).path.join(dirpath, name)
            try:
                st = fget("os", os).stat(full)
            except OSError:
                continue
            rel = fget("os", os).path.relpath(full, root)
            h.update(f"{rel}:{st.st_size}:{fget('_file_digest', _file_digest)(full, st.st_size)};".encode("utf-8", "ignore"))
            seen += 1
            if seen >= 20000:
                break
        if seen >= 20000:
            break
    return h.hexdigest()[:40]


def _repo_fingerprint(graph) -> str:
    """Fingerprint an already-indexed graph by re-reading the tree digest."""
    return fget("_repo_fingerprint_from_root", _repo_fingerprint_from_root)(getattr(graph, "root_dir", "") or "")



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
    now = fget("time", time).time()
    audit = fget("_QUALITY_AUDIT_CACHE", _QUALITY_AUDIT_CACHE).get("audit")
    if audit is None or now - float(fget("_QUALITY_AUDIT_CACHE", _QUALITY_AUDIT_CACHE).get("at") or 0.0) >= 60.0:
        if not fget("_QUALITY_AUDIT_CACHE", _QUALITY_AUDIT_CACHE).get("warming"):
            fget("_QUALITY_AUDIT_CACHE", _QUALITY_AUDIT_CACHE)["warming"] = True

            def _warm() -> None:
                try:
                    fget("_QUALITY_AUDIT_CACHE", _QUALITY_AUDIT_CACHE)["audit"] = EnvironmentAuditor.audit()
                    fget("_QUALITY_AUDIT_CACHE", _QUALITY_AUDIT_CACHE)["at"] = fget("time", time).time()
                except Exception:
                    pass
                finally:
                    fget("_QUALITY_AUDIT_CACHE", _QUALITY_AUDIT_CACHE)["warming"] = False

            fget("threading", threading).Thread(target=_warm, name="tokensafe-budget-audit", daemon=True).start()
        return None
    try:
        return ContextQualityScore.calculate(budget=budget, audit=audit)
    except Exception:
        return None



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
    ws = workspace_dir or fget("_oumv_default_workspace", _oumv_default_workspace)() or fget("safe_getcwd", safe_getcwd)()
    candidates = []
    for raw in (target, path_arg):
        raw = str(raw or "").strip()
        if raw:
            candidates.append(raw if fget("os", os).path.isabs(raw) else fget("os", os).path.join(ws, raw))
    file_info = res.get("file") or {}
    rel = str(file_info.get("path") or "").strip()
    if rel:
        candidates.append(rel if fget("os", os).path.isabs(rel) else fget("os", os).path.join(ws, rel))
    abs_path = next((fget("_read_cache_key", _read_cache_key)(c) for c in candidates if c and fget("os", os).path.isfile(c)), None)
    if not abs_path:
        return
    content, _orig_t, _skel_t, source = fget("_default_read_text", _default_read_text)(abs_path)
    if not content or len(content) > fget("AgentFirewall", AgentFirewall)._MAX_CONTENT_CHARS:
        return
    file_info = res.setdefault("file", {})
    file_info["skeleton"] = content
    file_info["skeletonSource"] = source
    cur_hash = fget("AgentFirewall", AgentFirewall)._file_content_hash(abs_path)
    fget("_remember_delivered", _remember_delivered)(abs_path, "", "signature", cur_hash)
    try:
        fget("AgentFirewall", AgentFirewall).record_cache(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            file_path=abs_path,
            content=content,
            symbol="",
            tracker=fget("_get_safe_tracker", _get_safe_tracker)(),
        )
    except Exception:
        pass




def get_dispatch_fn():
    """Return ``_dispatch_tool_call`` via facade or protocol module without circular import."""
    fn = fget("_dispatch_tool_call", None)
    if fn is not None:
        return fn
    from tokensafe.mcp.protocol import _dispatch_tool_call

    return _dispatch_tool_call

