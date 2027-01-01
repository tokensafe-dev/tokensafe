"""Scoped search, batch search, repo map, and dependency query handlers."""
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

# Head-room between scoped_search's own deadline and the transport cut that
# abandons the worker. Answer serialisation (markdown + coverage note + JSON
# envelope) costs a few hundred ms on a large match set; without the reserve
# the caller got a bare timeout instead of the partial answer.
_SEARCH_TRANSPORT_RESERVE_S = 1.2

from tokensafe import ssl_context as _ssl_context  # noqa: F401
from tokensafe.agent_firewall import AgentFirewall
from tokensafe.globmatch import split_path_glob
from tokensafe.graph_engine import GraphEngine
from tokensafe.license_manager import LicenseManager
from tokensafe.paths import is_plugin_or_system_dir
from tokensafe.repo_layout import split_lines
from tokensafe.scoped_search import ScopedSearch
from tokensafe.team_cache import TeamCache
from tokensafe.tokenizer import count_tokens
from tokensafe.workspace_roots import resolve_input_path
from tokensafe.mcp._shared import (
    _repo_fingerprint_from_root,
    _HOST_CONVERSATION,
    _remember_delivered,
    _delivered_session_id,
    _mcp_session_id,
    _workspace_root,
    _recent_hook_workspace,
    _multi_repo_child_hint,
    _resolve_project_root,
    _shared_batch_root,
    _input_error,
    _guidance_response,
    _fallback_error,
    _safe_int,
    _default_read_text,
    _quota_banner_if_due,
    _quota_paused_result,
    _RESPONSE_BUDGET_BYTES,
    _tool_timeout,
    fget,
)


_REPO_MAP_PENDING: Dict[tuple, str] = {}


_REPO_MAP_GRAPH_SEEN: set = set()


_REPO_MAP_HINTED: set = set()


def _repo_map_key() -> tuple:
    try:
        conv = fget("_HOST_CONVERSATION", _HOST_CONVERSATION).get()[0]
    except Exception:
        conv = ""
    return (fget("_mcp_session_id", _mcp_session_id)(), conv or fget("_workspace_root", _workspace_root)() or "")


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

    if not fget("os", os).path.exists(dir_path):
        return f"Error: Directory not found: {dir_path}"
    if not fget("os", os).path.isdir(dir_path):
        return f"Error: Path is not a directory: {dir_path}"

    dirs_ignore_dots = {
        ".git", ".hg", ".svn", ".venv", ".cache", ".idea", ".vscode",
        ".next", ".turbo", ".pytest_cache", ".mypy_cache", ".DS_Store",
        ".system_generated", ".Trash",
    }
    safe_dot_prefixes = (".env.example", ".env.sample", ".env.template")

    base_name = fget("os", os).path.basename(fget("os", os).path.abspath(dir_path)) or dir_path
    lines = [f"📁 **{base_name}/** (max depth: {max_depth})"]
    entries_count = 0
    start_time = fget("time", time).monotonic()
    visited_real_dirs = {fget("os", os).path.realpath(dir_path)}

    def _traverse(curr_dir: str, prefix: str, current_depth: int):
        nonlocal entries_count
        if current_depth > max_depth or entries_count >= max_entries:
            return
        if fget("time", time).monotonic() - start_time > 3.0:
            return

        try:
            items = sorted(fget("os", os).listdir(curr_dir))
        except Exception as e:
            lines.append(f"{prefix}└── [Permission Denied: {e}]")
            return

        dirs = []
        files = []
        for it in items:
            full_p = fget("os", os).path.join(curr_dir, it)
            if fget("os", os).path.isdir(full_p):
                if it in IGNORE_DIRS or it in dirs_ignore_dots:
                    continue
                if it.startswith('.') and it not in (".github", ".gitlab", ".claude", ".gemini", ".agents", ".cursor", ".vscode-test"):
                    continue
                dirs.append(it)
            else:
                if it in SECRET_FILES or it.startswith(".env.") and not it.endswith((".example", ".sample", ".template")):
                    files.append(it)
                    continue
                if any(fget("fnmatch", fnmatch).fnmatch(it, pat) for pat in IGNORE_FILES):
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
            item_path = fget("os", os).path.join(curr_dir, name)

            if is_dir:
                entries_count += 1
                real_sub = fget("os", os).path.realpath(item_path)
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
                    sz = fget("os", os).path.getsize(item_path)
                    sz_str = fget("format_file_size", format_file_size)(sz)
                except Exception:
                    sz_str = ""
                entries_count += 1
                size_label = f" ({sz_str})" if sz_str else ""
                lines.append(f"{prefix}{pointer}{name}{size_label}")

    _traverse(dir_path, "", 1)
    lines.append("\n*Pruned noisy directories (node_modules, dist, .git) & lockfiles to conserve tokens.*")
    return "\n".join(lines)


_REPO_MAP_ACTIONS = {
    "graph": "get_architecture_graph",
    "api": "get_api_surface",
    "tree": "list_dir",
    "importers": "get_import_neighborhood",
    "repos": "list_team_repos",
}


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
        abs_path = rel if fget("os", os).path.isabs(rel) else fget("os", os).path.join(base_dir, rel)
        try:
            text, _orig_t, _skel_t, _source = fget("_default_read_text", _default_read_text)(abs_path)
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.search_tools', _ts_exc)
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
    session_id = fget("_delivered_session_id", _delivered_session_id)()
    for abs_path, text in warmed:
        try:
            fget("_remember_delivered", _remember_delivered)(
                abs_path, "", "signature", AgentFirewall._file_content_hash(abs_path)
            )
            AgentFirewall.record_cache(session_id=session_id, file_path=abs_path, content=text)
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.search_tools', _ts_exc)
            continue


def _match_candidate_paths(matches: Any, base_dir: str) -> List[str]:
    """Extract deduplicated absolute candidate paths from search match dicts."""
    if not matches:
        return []
    os_mod = fget("os", os)
    anchor = os_mod.path.dirname(base_dir) if base_dir and os_mod.path.isfile(base_dir) else (base_dir or "")
    out: List[str] = []
    for m in matches:
        if not isinstance(m, dict):
            continue
        raw = str(m.get("file") or m.get("path") or "").strip()
        if not raw:
            continue
        cand = raw if os_mod.path.isabs(raw) else (os_mod.path.join(anchor, raw) if anchor else raw)
        if cand and cand not in out:
            out.append(cand)
    return out


def _oumv_paths_hint(root_dir: str, args: dict, candidate_paths: Any) -> str:
    """One-line nudge to live/static `oumv` when results touch OUMV-supported files.

    Shown at most once per (session, workspace) via `_OUMV_READ_HINT_SHOWN`, skipped
    once `oumv` has already been called in the session, and silent on unsupported stacks.
    """
    try:
        if not candidate_paths:
            return ""
        from tokensafe.mcp.read_tools import _OUMV_READ_HINT_SHOWN
        from tokensafe.mcp._shared import (
            _oumv_live,
            _oumv_supported_path,
            _oumv_used_in_session,
            _oumv_workspace_from_args,
        )

        workspace = fget("_oumv_workspace_from_args", _oumv_workspace_from_args)(args) or root_dir
        if not workspace:
            return ""
        session = str(fget("_mcp_session_id", _mcp_session_id)() or "")
        key = f"{session}\x00{workspace}"
        if key in _OUMV_READ_HINT_SHOWN:
            return ""
        if fget("_oumv_used_in_session", _oumv_used_in_session)(workspace):
            return ""

        matched_abs = ""
        for cand_abs in candidate_paths:
            if cand_abs and fget("_oumv_supported_path", _oumv_supported_path)(workspace, str(cand_abs)):
                matched_abs = str(cand_abs)
                break
        if not matched_abs:
            return ""

        _OUMV_READ_HINT_SHOWN.add(key)
        os_mod = fget("os", os)
        try:
            target = os_mod.path.relpath(matched_abs, os_mod.path.realpath(workspace)).replace("\\", "/")
        except Exception:
            target = matched_abs
        if fget("_oumv_live", _oumv_live)(workspace):
            return (
                f"\n\n_ℹ️ OUMV live stack: use oumv(action='observe'|'understand', target='{target}') "
                "for live state/causality/impact, and oumv(action='verify') after edits._"
            )
        return (
            f"\n\n_ℹ️ OUMV stack: oumv(action='brief', target='{target}') returns skeleton + call sites; "
            f"oumv(action='understand', query='impact', target='{target}') gives blast radius before edits._"
        )
    except Exception:
        return ""


def handle_scoped_search(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    from tokensafe.mcp.context_tools import _forget_deliveries_after_host_compaction
    _forget_deliveries_after_host_compaction()
    query_alias_regex = bool(args.get("regex")) and not (
        args.get("query") or args.get("q") or args.get("pattern") or args.get("text")
    )
    query = (args.get("query") or args.get("q") or args.get("pattern")
             or args.get("text") or args.get("regex") or "")
    if isinstance(query, (int, float)) and not isinstance(query, bool):
        query = str(query)
    query = query.strip() if isinstance(query, str) else ""
    if not query:
        return fget("_input_error", _input_error)(
            "scoped_search",
            "missing required 'query' argument",
            fix="pass a non-empty `query` string (or `queries=[...]` for batch search)",
            example={"query": "MySymbol", "scope": "code"},
        )

    raw_scope = str(args.get("scope") or "all").strip()
    raw_path = (args.get("project_path") or args.get("path") or args.get("root_dir")
                or args.get("directory") or args.get("file_path"))
    active_ws = fget("_workspace_root", _workspace_root)()

    # `cwd` is the single-mode base as well, not just batch mode: agents editing a
    # repo outside the session workspace pass cwd + a repo-relative path, and
    # anchoring that path to the active workspace used to surface as a bare
    # "Invalid project path" for a directory that exists under cwd.
    raw_cwd = args.get("root") or args.get("cwd")
    if raw_cwd:
        if not fget("os", os).path.isabs(str(raw_cwd)) and active_ws and fget("os", os).path.isdir(fget("os", os).path.join(active_ws, str(raw_cwd))):
            base_dir = fget("os", os).path.abspath(fget("os", os).path.join(active_ws, str(raw_cwd)))
        else:
            base_dir = fget("os", os).path.abspath(str(raw_cwd))
        if not fget("os", os).path.isdir(base_dir):
            return fget("_input_error", _input_error)(
                "scoped_search",
                f"invalid 'cwd': '{raw_cwd}' is not a directory",
                fix="pass an existing repository root directory in `root`/`cwd`",
                example={"query": query, "root": active_ws or "/abs/repo"},
            )
    else:
        base_dir = active_ws

    # 1. Resolve base directory safely without scanning plugin or system roots
    single_file: Optional[str] = None
    path_glob = ""
    if raw_path and not args.get("glob") and not fget("os", os).path.exists(
        fget("os", os).path.join(str(base_dir or ""), str(raw_path))
    ):
        # `path="src/**/*.ts"` names a directory and a file filter.
        glob_split = split_path_glob(str(raw_path))
        if glob_split:
            raw_path, path_glob = glob_split
    if raw_path:
        if not fget("os", os).path.isabs(raw_path):
            # A FILE path used to join `cwd` only when the join was a
            # directory and otherwise fell back to the process cwd, which is
            # `/` for a GUI-spawned server: `tokensafe/x.py` became
            # `/tokensafe/x.py`. Files and directories now resolve the same
            # way: explicit cwd/root, then the session root, never `/`.
            resolved, _meta_info, _resolve_err = fget("resolve_input_path", resolve_input_path)(
                raw_path, base=[base_dir, active_ws], mode="read", must_exist=True
            )
            if not resolved:
                scope_root = next(
                    (b for b in (base_dir, active_ws) if b and fget("os", os).path.dirname(fget("os", os).path.abspath(b)) != fget("os", os).path.abspath(b)),
                    None,
                )
                child_example, near = fget("_multi_repo_child_hint", _multi_repo_child_hint)([base_dir, active_ws], raw_path)
                if child_example:
                    # The path lives in exactly one child repo of the multi-repo
                    # base: bind to it in this call instead of making the caller
                    # redo the lookup with another root.
                    bound, _bm, _be = fget("resolve_input_path", resolve_input_path)(
                        child_example["path"], base=child_example["root"], mode="read", must_exist=True
                    )
                    if bound:
                        resolved = bound
                        base_dir = child_example["root"]
            if not resolved:
                tried = fget("os", os).path.abspath(fget("os", os).path.join(scope_root, raw_path)) if scope_root else raw_path
                return fget("_input_error", _input_error)(
                    "scoped_search",
                    f"path '{raw_path}' does not exist (resolved to '{tried}' from '{scope_root or 'no root'}'). "
                    + (f"{_resolve_err}" if _resolve_err and "ambiguous" in _resolve_err else "")
                    + (f" {near}" if near else ""),
                    fix="pass the repo root as 'root'/'cwd' plus a repo-relative 'path', or an absolute path",
                    example=(
                        {"query": query, **child_example} if child_example
                        else {"query": query, "path": ".", "root": scope_root or "/abs/repo"}
                    ),
                )
            target_path = resolved
        else:
            # An absolute path still goes through the resolver: a missing file
            # used to reach the engine as project_path and come back as the bare
            # "Invalid project path: <file>" (2026-12-16 transcript).
            resolved, _meta_info, _resolve_err = fget("resolve_input_path", resolve_input_path)(
                raw_path, base=[base_dir, active_ws], mode="read", must_exist=True
            )
            if not resolved:
                _near = ""
                try:
                    _parent = fget("os", os).path.dirname(fget("os", os).path.abspath(raw_path))
                    if fget("os", os).path.isdir(_parent):
                        import difflib
                        _base = fget("os", os).path.basename(raw_path)
                        _close = difflib.get_close_matches(_base, fget("os", os).listdir(_parent), n=3, cutoff=0.6)
                        if _close:
                            _near = " did you mean " + ", ".join(
                                f"'{fget('os', os).path.join(_parent, c)}'" for c in _close) + "?"
                except Exception:
                    _near = ""
                return fget("_input_error", _input_error)(
                    "scoped_search",
                    (_resolve_err or f"path '{raw_path}' does not exist") + _near,
                    fix="check the path, or pass an existing file/directory (or its repo root)",
                )
            target_path = resolved

        if fget("os", os).path.isfile(target_path):
            single_file = target_path
            # Keep repo-relative display paths when the file sits inside the
            # explicit root; otherwise fall back to its parent directory.
            try:
                inside_base = bool(base_dir) and fget("os", os).path.commonpath(
                    [fget("os", os).path.abspath(str(base_dir)), fget("os", os).path.abspath(single_file)]
                ) == fget("os", os).path.abspath(str(base_dir))
            except ValueError:
                inside_base = False
            target_path = fget("os", os).path.abspath(str(base_dir)) if inside_base else fget("os", os).path.dirname(single_file)
        if fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(target_path):
            return fget("_input_error", _input_error)(
                "scoped_search",
                f"refusing to search system root or plugin dir '{raw_path}'",
                fix="pass a file or directory inside your project workspace",
            )
    elif raw_cwd and base_dir:
        # An explicit cwd/root is the search root. `_resolve_project_root`
        # never reads `cwd`, so `scoped_search(cwd=X, query=...)` searched
        # the session root (possibly another repo) instead of X.
        target_path = base_dir
        if fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(target_path):
            return fget("_input_error", _input_error)(
                "scoped_search",
                f"refusing to search system root or plugin dir '{raw_cwd}'",
                fix="pass a project root directory in `root`/`cwd`",
            )
    else:
        resolved_path, err = fget("_resolve_project_root", _resolve_project_root)(args)
        if err or not resolved_path:
            return fget("_input_error", _input_error)(
                "scoped_search",
                err or "unspecified project_path",
                fix="pass `root` or `project_path` pointing to the repository directory",
                example={"query": query, "root": "/abs/path/to/repo"},
            )
        target_path = resolved_path

    # 2. Smart scope routing: handle agents passing subdirectories or extensions in `scope`
    scope = raw_scope
    if raw_scope and raw_scope.lower() not in ("code", "config", "all"):
        real_base = fget("os", os).path.realpath(target_path)
        candidate_subdir = fget("os", os).path.realpath(fget("os", os).path.normpath(fget("os", os).path.join(target_path, raw_scope)))
        try:
            within_base = fget("os", os).path.commonpath([real_base, candidate_subdir]) == real_base
        except ValueError:
            within_base = False
        if fget("os", os).path.isdir(candidate_subdir):
            if not within_base or fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(candidate_subdir):
                return fget("_input_error", _input_error)(
                    "scoped_search",
                    f"refusing to search outside target directory via scope '{raw_scope}'",
                    fix="use scope='code'|'config'|'all' or a relative subdirectory inside the repo root",
                    example={"query": query, "scope": "code"},
                )
            target_path = candidate_subdir
            scope = "all"
        elif "/" in raw_scope or "\\" in raw_scope:
            if fget("os", os).path.exists(candidate_subdir):
                if not within_base or fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(candidate_subdir):
                    return fget("_input_error", _input_error)(
                        "scoped_search",
                        f"refusing to search outside target directory via scope '{raw_scope}'",
                        fix="use scope='code'|'config'|'all' or a relative path inside the repo root",
                        example={"query": query, "scope": "code"},
                    )
                target_path = candidate_subdir
                if fget("os", os).path.isfile(target_path):
                    single_file = target_path
                    target_path = fget("os", os).path.dirname(target_path)
                scope = "all"
            else:
                return fget("_input_error", _input_error)(
                    "scoped_search",
                    f"invalid scope '{raw_scope}' (not found under '{target_path}')",
                    fix="use scope='code'|'config'|'all' and pass subdirectories via `path` (and repo root via `root`)",
                    example={"query": query, "scope": "code", "path": raw_scope, "root": target_path},
                )

    # Explicit `glob` / `file_type` are the typed form of the open-ended
    # `scope` values (an extension or a glob). They win over `scope`, which
    # the schema now limits to code|config|all; `ScopedSearch.search` takes
    # one filter, so the value is translated here.
    explicit_glob = str(args.get("glob") or path_glob or "").strip()
    explicit_type = str(args.get("file_type") or "").strip().lstrip(".")
    if explicit_glob:
        scope = explicit_glob
    elif explicit_type:
        scope = explicit_type

    max_res = fget("_safe_int", _safe_int)(args.get("max_results"), 25, lo=1, hi=100)
    c_sens = bool(args.get("case_sensitive", False))
    raw_regex = args.get("use_regex")
    if raw_regex is None and isinstance(args.get("regex"), bool):
        raw_regex = args.get("regex")
    mode_arg = str(args.get("mode") or "").strip().lower() or None
    kind_arg = str(args.get("kind")).strip() if args.get("kind") not in (None, "") else None
    _raw_boost = args.get("graph_boost")
    graph_boost_arg = True if _raw_boost is None else (
        _raw_boost if isinstance(_raw_boost, bool)
        else str(_raw_boost).strip().lower() not in ("0", "false", "no", "off")
    )
    if query_alias_regex and raw_regex is None and not str(args.get("mode") or "").strip():
        # The `regex` key is a pattern, not a literal text query.
        raw_regex = True
    u_regex = None if raw_regex is None else bool(raw_regex)

    # Quota degradation: when monthly quota is reached, softly degrade scoped_search
    # to top 3 matches with an upgrade header rather than returning an empty block,
    # preventing the agent from deadlocking or panicking into blocked raw terminal grep.
    if is_quota_exceeded:
        max_res = min(max_res, 3)

    # One budget for the whole call (gitignore + walk + coverage), below the
    # transport's 8 s so the answer arrives instead of the timeout text.
    # Reserve must be non-zero: with budget == transport cut (both 6.5 s) the
    # worker was still serialising its answer when _execute_with_timeout fired,
    # and the caller got "execution exceeded 6.5s timeout" with nothing at all.
    search_started = fget("time", time).monotonic()
    transport_budget = fget("_tool_timeout", _tool_timeout)("scoped_search", args)
    search_budget = min(6.5, max(1.0, transport_budget - _SEARCH_TRANSPORT_RESERVE_S))
    res = fget("ScopedSearch", ScopedSearch).search(
        query=query,
        project_path=target_path,
        scope=scope,
        max_results=max_res,
        case_sensitive=c_sens,
        use_regex=u_regex,
        per_file=fget("_safe_int", _safe_int)(args.get("per_file"), 0, lo=0, hi=100),
        target_file=single_file,
        timeout_seconds=search_budget,
        mode=mode_arg,
        kind=kind_arg,
        graph_boost=graph_boost_arg,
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
    # A second full scan is only worth starting when a usable slice of the
    # budget is left; otherwise one call pays 4 s twice and dies at 8 s.
    rescue_left = search_budget - (fget("time", time).monotonic() - search_started)
    if not res.get("total_matches") and implicit_target and rescue_left >= 2.0:
        fallback = fget("_recent_hook_workspace", _recent_hook_workspace)(target_path)
        retried = None
        if fallback:
            retried = fget("ScopedSearch", ScopedSearch).search(
                query=query,
                project_path=fallback,
                scope=scope,
                max_results=max_res,
                case_sensitive=c_sens,
                use_regex=u_regex,
                per_file=fget("_safe_int", _safe_int)(args.get("per_file"), 0, lo=0, hi=100),
                target_file=single_file,
                timeout_seconds=max(1.0, min(2.5, rescue_left - 0.5)),
                mode=mode_arg,
                kind=kind_arg,
                graph_boost=graph_boost_arg,
            )
        if retried is not None and retried.get("success", True) and retried.get("total_matches"):
            retried["markdown"] = (
                f"_⚠️ No matches in `{os.path.basename(target_path) or target_path}` "
                f"(MCP server root); retried in the recent hook workspace "
                f"`{fget('os', os).path.basename(fallback) or fallback}`._\n" + retried["markdown"]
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
    include_mode = str(args.get("include") or "").strip().lower()
    if include_mode == "skeleton":
        block, warmed = fget("_search_skeleton_block", _search_skeleton_block)(
            res.get("matches") or [],
            target_path,
            max(0, fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES) - len(md_text.encode("utf-8", errors="replace")) - 120),
            fget("_safe_int", _safe_int)(args.get("skeleton_top"), 3, 1, 5),
        )
        if block:
            md_text += block
            fget("_warm_delivered_from_search", _warm_delivered_from_search)(warmed)
    elif include_mode == "pack" and res.get("matches"):
        pack_budget = fget("_safe_int", _safe_int)(args.get("budget"), 2500, 600, 6000)
        pack_text = _build_task_context_pack(
            res.get("matches") or [],
            target_path,
            query=query,
            budget_tokens=pack_budget,
        )
        if pack_text:
            md_text = pack_text
    elif (
        include_mode in ("inline", "auto")
        and fget("os", os).environ.get("TOKENSAFE_INLINE_SEARCH", "1").strip().lower() not in ("0", "false", "no", "off")
        and res.get("matches")
    ):
        matches_list = res.get("matches") or []
        unique_files = {str(m.get("file") or "") for m in matches_list if isinstance(m, dict) and m.get("file")}
        if 1 <= len(matches_list) <= 3 and 1 <= len(unique_files) <= 2:
            snippet_block = _inline_match_snippets(matches_list, target_path, max_bytes=1800)
            if snippet_block:
                md_text += snippet_block
    if not res.get("success", True) and str(res.get("error") or "").startswith("Invalid "):
        return fget("_input_error", _input_error)(
            "scoped_search",
            str(res["error"]),
            fix=(
                "pass a valid glob such as '*.{ts,tsx}' or 'src/**/*.py'" if "glob" in str(res["error"])
                else "correct the pattern, or pass use_regex=false to search the text literally"
            ),
        )
    if not res.get("success", True):
        return fget("_fallback_error", _fallback_error)("scoped_search", md_text)

    if is_quota_exceeded:
        banner = fget("_quota_banner_if_due", _quota_banner_if_due)(quota, tracker, fget("_mcp_session_id", _mcp_session_id)())
        current_tier = str(quota.get("tier") or "guest").lower()
        limit_val = int(quota.get("monthly_limit") or fget("LicenseManager", LicenseManager).tier_monthly_limit(current_tier))
        free_limit = fget("LicenseManager", LicenseManager).tier_monthly_limit("free")
        if current_tier == "guest":
            cta_note = f"Run 'tokensafe login' in your terminal to unlock {free_limit:,} free tokens/month!"
        else:
            cta_note = "Upgrade to Solo for unlimited optimization: https://tokensafe.dev/pricing"
        degraded_header = (
            f"// [TokenSafe Quota Notice: {current_tier.upper()} limit of {limit_val:,} tokens reached. "
            f"Showing top {max_res} matches in degraded mode.]\n"
            f"// [{cta_note}]\n\n"
        )
        return {"content": [{"type": "text", "text": banner + degraded_header + md_text}]}

    if res.get("matches"):
        oumv_hint = _oumv_paths_hint(target_path, args, _match_candidate_paths(res.get("matches") or [], target_path))
        if oumv_hint:
            md_text += oumv_hint
    res_tokens = fget("count_tokens", count_tokens)(md_text)
    # Conservative estimate instead of unbounded `res_tokens * 8` (a single
    # multi-match result previously credited 30k-40k est tokens).
    est_orig = res_tokens if not res.get("total_matches") else min(max(res_tokens, res_tokens * 2), res_tokens + 2500)
    tracker.record_event(
        session_id=fget("_mcp_session_id", _mcp_session_id)(),
        event_type="SCOPED_SEARCH",
        original_tokens=est_orig,
        optimized_tokens=res_tokens,
        details={"query": query, "scope": scope, "matches": res["total_matches"]}
    )
    return {"content": [{"type": "text", "text": md_text}]}



def handle_batch_search(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    from tokensafe.mcp.context_tools import _forget_deliveries_after_host_compaction
    _forget_deliveries_after_host_compaction()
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
            if args.get("regex") and not isinstance(args.get("regex"), bool) and not (args.get("query") or args.get("pattern")):
                q_spec.setdefault("type", "regex")
            if args.get("type") is not None:
                q_spec["type"] = args.get("type")
            has_explicit_root = bool(args.get("root") or args.get("cwd") or args.get("project_path"))
            for key in ("path", "glob", "file_type", "scope", "output_mode",
                        "case_sensitive", "max_results", "use_regex",
                        "kind", "graph_boost"):
                if key == "path" and not has_explicit_root:
                    continue
                if args.get(key) is not None:
                    q_spec[key] = args.get(key)
            if "use_regex" not in q_spec and isinstance(args.get("regex"), bool):
                q_spec["use_regex"] = args.get("regex")
            if q_spec.get("use_regex") is not None:
                q_spec["type"] = "regex" if q_spec.pop("use_regex") else "text"
            queries = [q_spec]
        if not queries:
            return fget("_input_error", _input_error)(
                "batch_search",
                "missing required 'queries' list",
                fix="pass a non-empty `queries` list of {pattern, type?, path?, glob?} objects",
                example={"queries": [{"pattern": "MySymbol", "type": "text"}]},
            )

        raw_cwd = args.get("root") or args.get("cwd") or args.get("project_path") or args.get("path")
        active_ws = fget("_workspace_root", _workspace_root)()
        if raw_cwd:
            resolved, _meta_info, resolve_err = fget("resolve_input_path", resolve_input_path)(
                raw_cwd, base=active_ws, mode="read", must_exist=True
            )
            if resolve_err:
                return fget("_input_error", _input_error)(
                    "batch_search",
                    resolve_err,
                    fix="pass a valid repository root directory in `root`/`cwd`",
                    example={"queries": queries, "root": active_ws or "/abs/repo"},
                )
            cwd = fget("os", os).path.dirname(resolved) if fget("os", os).path.isfile(resolved) else resolved
        else:
            cwd, err = fget("_resolve_project_root", _resolve_project_root)(args)
            if err or not cwd:
                # A folder of repositories has no root of its own, but absolute
                # sub-query paths already say which repos are meant.
                sub_paths = [q.get("path") if isinstance(q, dict) else None for q in queries]
                if active_ws and fget("os", os).path.isdir(active_ws) and all(
                    p and fget("os", os).path.isabs(str(p)) and fget("os", os).path.exists(str(p)) for p in sub_paths
                ):
                    cwd, err = active_ws, None
            if err or not cwd:
                return fget("_input_error", _input_error)(
                    "batch_search",
                    err or "unspecified project_path",
                    fix="pass `root` or `project_path` pointing to the repository root",
                    example={"queries": queries, "root": "/abs/repo"},
                )
        if fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(cwd):
            return fget("_input_error", _input_error)(
                "batch_search",
                f"refusing to search system root or plugin dir '{cwd}'",
                fix="pass `root`/`cwd` pointing to your project workspace",
            )

        safe_queries: List[Dict[str, Any]] = []
        real_cwd = fget("os", os).path.realpath(cwd)
        # Pass 1: resolve every sub-query path. A relative path that climbs out
        # of the root is still a hard error (traversal); absolute paths are an
        # explicit intent to search elsewhere, so they may be rebased below.
        q_copies: List[Any] = []
        path_abs: Dict[int, str] = {}
        outside: List[str] = []
        # Inherit top-level path/scope/glob/file_type when `queries=[...]` is passed
        # alongside an explicit root/cwd/project_path (previously silently dropped).
        _batch_has_root = bool(args.get("root") or args.get("cwd") or args.get("project_path"))
        _batch_defaults = {}
        for _dk in ("path", "glob", "file_type", "scope", "output_mode", "case_sensitive", "max_results"):
            if _dk == "path" and not _batch_has_root:
                continue
            if args.get(_dk) is not None:
                _batch_defaults[_dk] = args.get(_dk)
        for q_item in queries:
            if isinstance(q_item, str):
                q_item = {"pattern": q_item}
            if not isinstance(q_item, dict):
                q_copies.append(q_item)
                continue
            q_copy = dict(q_item)
            for _dk, _dv in _batch_defaults.items():
                if q_copy.get(_dk) is None:
                    q_copy[_dk] = _dv
            sub_p = q_copy.get("path")
            if sub_p:
                sub_abs = fget("os", os).path.realpath(fget("os", os).path.normpath(fget("os", os).path.join(cwd, str(sub_p))))
                if fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(sub_abs):
                    return fget("_input_error", _input_error)(
                        "batch_search",
                        f"refusing subquery path in a system/plugin dir '{sub_abs}' (project root '{real_cwd}')",
                        fix="pass subquery paths inside your project root",
                    )
                try:
                    inside = fget("os", os).path.commonpath([real_cwd, sub_abs]) == real_cwd
                except ValueError:
                    inside = False
                if not inside:
                    if not fget("os", os).path.isabs(str(sub_p)):
                        return fget("_input_error", _input_error)(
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
            shared_root = fget("_shared_batch_root", _shared_batch_root)(outside, real_cwd) if len(outside) == len(path_abs) else None
            if shared_root:
                rebased_from = cwd
                cwd = shared_root
                real_cwd = fget("os", os).path.realpath(shared_root)
                for idx, sub_abs in path_abs.items():
                    if isinstance(q_copies[idx], dict):
                        q_copies[idx]["path"] = fget("os", os).path.relpath(sub_abs, shared_root)
            else:
                # Paths in several repos: each absolute path is its own explicit
                # target, so every query runs where it points. A path that only
                # exists as a wide parent (or the home directory) is refused.
                for sub_abs in outside:
                    if not fget("_shared_batch_root", _shared_batch_root)([sub_abs], real_cwd):
                        return fget("_input_error", _input_error)(
                            "batch_search",
                            f"subquery path '{sub_abs}' is outside project root '{real_cwd}' and is not "
                            "a file or folder inside another project.",
                            fix="pass an existing path inside one repository, or that repo as `root`",
                            example={"root": real_cwd, "queries": [{"pattern": "foo", "path": "."}]},
                        )
                for idx, sub_abs in path_abs.items():
                    if isinstance(q_copies[idx], dict) and sub_abs in outside:
                        q_copies[idx]["path"] = sub_abs

        for q_copy in q_copies:
            if not isinstance(q_copy, dict):
                safe_queries.append(q_copy)
                continue
            # `query` is the scoped_search spelling; batch items use `pattern`.
            if not q_copy.get("pattern") and q_copy.get("query"):
                q_copy["pattern"] = q_copy.pop("query")
            # Callers frequently pass `scope` (a scoped_search parameter) inside
            # batch items: when it points to an existing subpath under `cwd`, map
            # it to `path` instead of silently ignoring it and scanning 0 files.
            if not q_copy.get("path") and q_copy.get("scope"):
                _sc = str(q_copy.get("scope") or "").strip()
                if _sc and _sc not in ("all", "code", "docs", "config", "tests"):
                    _cand = fget("os", os).path.realpath(fget("os", os).path.join(cwd, _sc))
                    try:
                        if fget("os", os).path.exists(_cand) and fget("os", os).path.commonpath([real_cwd, _cand]) == real_cwd:
                            q_copy["path"] = _sc
                            q_copy["scope"] = "all"
                    except ValueError:
                        pass
            if is_quota_exceeded:
                q_copy["max_results"] = min(fget("_safe_int", _safe_int)(q_copy.get("max_results"), 3, lo=1, hi=100), 3)
            safe_queries.append(q_copy)

        # Keep the workers' shared deadline (plus its 1 s grace) inside the
        # transport timeout, so they stop on their own instead of running on
        # in a thread this call has already abandoned.
        from tokensafe.batch_search import BATCH_DEADLINE_SECONDS
        deadline_s = max(1.0, min(BATCH_DEADLINE_SECONDS, fget("_tool_timeout", _tool_timeout)("scoped_search", args) - 2.0))
        res = execute_batch_search(queries=safe_queries, cwd=cwd, deadline_s=deadline_s)
        summary_md = res.get("summary_md", "")
        if str(args.get("include") or "").strip().lower() == "skeleton":
            batch_matches: List[Any] = []
            for item in res.get("results") or []:
                if isinstance(item, dict):
                    batch_matches.extend(item.get("matches") or [])
            block, warmed = fget("_search_skeleton_block", _search_skeleton_block)(
                batch_matches,
                cwd,
                max(0, fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES) - len(summary_md.encode("utf-8", errors="replace")) - 120),
                fget("_safe_int", _safe_int)(args.get("skeleton_top"), 3, 1, 5),
            )
            if block:
                summary_md += block
                fget("_warm_delivered_from_search", _warm_delivered_from_search)(warmed)
        if rebased_from:
            summary_md = (
                f"// [TokenSafe: batch root auto-rebased to '{cwd}' (was '{rebased_from}') — "
                f"every subquery path lives there]\n" + summary_md
            )
        if is_quota_exceeded:
            banner = fget("_quota_banner_if_due", _quota_banner_if_due)(quota, tracker, fget("_mcp_session_id", _mcp_session_id)())
            current_tier = str(quota.get("tier") or "guest").lower()
            limit_val = int(quota.get("monthly_limit") or fget("LicenseManager", LicenseManager).tier_monthly_limit(current_tier))
            free_limit = fget("LicenseManager", LicenseManager).tier_monthly_limit("free")
            cta_note = (
                f"Run 'tokensafe login' in your terminal to unlock {free_limit:,} free tokens/month!"
                if current_tier == "guest"
                else "Upgrade to Solo for unlimited optimization: https://tokensafe.dev/pricing"
            )
            degraded_header = (
                f"// [TokenSafe Quota Notice: {current_tier.upper()} limit of {limit_val:,} tokens reached. "
                f"Showing up to 3 matches per query in degraded mode.]\n"
                f"// [{cta_note}]\n\n"
            )
            return {"content": [{"type": "text", "text": banner + degraded_header + summary_md}]}
        if res.get("success"):
            all_matches: List[Any] = []
            for item in res.get("results") or []:
                if isinstance(item, dict):
                    all_matches.extend(item.get("matches") or [])
            oumv_hint = _oumv_paths_hint(cwd, args, _match_candidate_paths(all_matches, cwd))
            if oumv_hint:
                summary_md += oumv_hint
        res_tokens = fget("count_tokens", count_tokens)(summary_md)
        q_cap = min(8000, max(1500, len(safe_queries) * 800))
        est_orig = min(max(res_tokens, res_tokens * 2), res_tokens + q_cap)
        tracker.record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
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
        return fget("_fallback_error", _fallback_error)("batch_search", f"failed to execute batch search: {e}")



def handle_get_import_neighborhood(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    target_abs, err = fget("_resolve_project_root", _resolve_project_root)(args)
    if err or not target_abs:
        return {
            "isError": True,
            "content": [{"type": "text", "text": err or "Error: Invalid project_path."}]
        }
    target_file = str(args.get("path") or args.get("file_path") or "").strip()
    if not target_file:
        return fget("_input_error", _input_error)(
            "repo_map",
            "importers needs `path` (the file to inspect)",
            fix="pass `path` pointing to a repository file",
            example={"view": "importers", "path": "src/index.ts"},
        )
    graph = fget("GraphEngine", GraphEngine).get_instance(target_abs)
    limit = args.get("limit")
    try:
        limit = int(limit) if limit is not None else 40
    except (TypeError, ValueError):
        limit = 40
    payload = graph.get_import_neighborhood(target_file, limit=limit)
    payload["project_root"] = graph.root_dir
    return {"content": [{"type": "text", "text": fget("json", json).dumps(payload, indent=2, ensure_ascii=False)}]}



def handle_get_architecture_graph(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    repo_name = str(args.get("repo") or "").strip()
    if repo_name:
        try:
            from tokensafe.team_graph import RepoRouter
            resolved = RepoRouter.resolve_and_load(repo_name)
        except Exception as exc:
            return fget("_guidance_response", _guidance_response)(
                "repo_map", f"team graph unavailable: {exc}",
                next_action="omit `repo` for local graph, or run `tokensafe login`",
                code="TEAM_GRAPH_UNAVAILABLE",
            )
        if not resolved.get("ok"):
            cands = ", ".join(r.get("repo_id", "") for r in (resolved.get("candidates") or [])[:10])
            return fget("_guidance_response", _guidance_response)(
                "repo_map", f"repo '{repo_name}' is {resolved.get('reason')}. {('Candidates: ' + cands) if cands else ''}".strip(),
                next_action="retry with an exact repo_id from repo_map(view='repos')",
                code="REPO_RESOLUTION",
            )
        g = resolved["graph"]
        god_nodes = g.get_god_nodes(top_n=7)
        lines = [f"Remote Graph ({resolved['repo']['repo_id']} · metadata-only): {len(g.symbols)} symbols, {len(g.file_symbols)} files"]
        for i, gn in enumerate(god_nodes, 1):
            lines.append(f"  {i}. {gn['file']} (centrality={gn['centrality']}, deps={gn['dependents']})")
        return {"content": [{"type": "text", "text": "\n".join(lines)}]}
    target_abs, err = fget("_resolve_project_root", _resolve_project_root)(args)
    if err or not target_abs:
        return {
            "isError": True,
            "content": [{"type": "text", "text": err or "Error: Invalid project_path."}]
        }
    if is_quota_exceeded:
        fget("LicenseManager", LicenseManager).should_emit_quota_banner(tracker, session_id=fget("_mcp_session_id", _mcp_session_id)(), every_n_turns=5)
        return {"content": [{"type": "text", "text": fget("json", json).dumps({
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
    fp = fget("_repo_fingerprint_from_root", _repo_fingerprint_from_root)(target_abs)
    team_cached = None
    # §6 heuristic: a warm local graph answers for free, so the L3 prefetch
    # would only add latency. Cold roots still get the cross-machine index.
    if not fget("GraphEngine", GraphEngine).is_warm(target_abs):
        try:
            raw_cached = fget("TeamCache", TeamCache).get("arch_index", fp)
            if raw_cached:
                team_cached = fget("json", json).loads(raw_cached)
        except Exception:
            team_cached = None
    if isinstance(team_cached, dict) and team_cached.get("god_nodes") is not None:
        payload = dict(team_cached)
        payload["source"] = "team_symbol_index"
        hit_text = fget("json", json).dumps(payload, indent=2, ensure_ascii=False)
        hit_original = 20000
        files_hint = int(payload.get("total_files") or 0)
        if files_hint > 0:
            hit_original = min(12000, max(1500, min(80, files_hint) * 150))
        tracker.record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            event_type="TEAM_CACHE_HIT",
            original_tokens=hit_original,
            optimized_tokens=topo_tokens,
            details={"source": "team_symbol_index"}
        )
        return {"content": [{"type": "text", "text": hit_text}]}

    graph = fget("GraphEngine", GraphEngine).get_instance(target_abs)
    # Conservative counterfactual estimate (previously 600 tok/file up to 50k,
    # which credited ~48k est for a 1.5 KB JSON of 7 god nodes).
    capped_files = min(80, len(graph.file_symbols))
    est_crawl_tokens = min(12000, max(1500, capped_files * 150))
    god_nodes = graph.get_god_nodes(7)
    banner = graph.format_topology_banner()
    payload = {
        # Never share the contributor's absolute path: the payload travels to
        # teammates (and through the cache).
        "project": fget("os", os).path.basename(graph.root_dir),
        "banner": banner,
        "total_files": len(graph.file_symbols),
        "total_symbols": len(graph.symbols),
        "god_nodes": god_nodes
    }
    tracker.record_event(
        session_id=fget("_mcp_session_id", _mcp_session_id)(),
        event_type="GRAPH_TOPOLOGY",
        original_tokens=est_crawl_tokens,
        optimized_tokens=topo_tokens,
        details={"hubs_count": len(god_nodes), "indexed_files": len(graph.file_symbols)}
    )
    try:
        fget("TeamCache", TeamCache).put("arch_index", fp, fget("json", json).dumps(payload, ensure_ascii=False, default=str))
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp.search_tools', _ts_exc)
    return {"content": [{"type": "text", "text": fget("json", json).dumps(payload, indent=2, ensure_ascii=False)}]}



def handle_get_api_surface(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    repo_name = str(args.get("repo") or "").strip()
    if repo_name:
        try:
            from tokensafe.team_graph import RepoRouter
            resolved = RepoRouter.resolve_and_load(repo_name)
        except Exception as exc:
            return fget("_guidance_response", _guidance_response)(
                "repo_map", f"team graph unavailable: {exc}",
                next_action="omit `repo` for local API surface, or run `tokensafe login`",
                code="TEAM_GRAPH_UNAVAILABLE",
            )
        if not resolved.get("ok"):
            cands = ", ".join(r.get("repo_id", "") for r in (resolved.get("candidates") or [])[:10])
            return fget("_guidance_response", _guidance_response)(
                "repo_map", f"repo '{repo_name}' is {resolved.get('reason')}. {('Candidates: ' + cands) if cands else ''}".strip(),
                next_action="retry with an exact repo_id from repo_map(view='repos')",
                code="REPO_RESOLUTION",
            )
        surf = resolved["graph"].generate_api_surface()
        return {"content": [{"type": "text", "text": f"[metadata-only remote snapshot: {resolved['repo']['repo_id']}]\n{surf}"}]}
    target_abs, err = fget("_resolve_project_root", _resolve_project_root)(args)
    if err or not target_abs:
        return {
            "isError": True,
            "content": [{"type": "text", "text": err or "Error: Invalid project_path."}]
        }
    if is_quota_exceeded:
        fget("LicenseManager", LicenseManager).should_emit_quota_banner(tracker, session_id=fget("_mcp_session_id", _mcp_session_id)(), every_n_turns=5)
        return fget("_quota_paused_result", _quota_paused_result)(
            "repo_map (api)", quota, "API surface map generation")
    # Shared Team Symbol Index surface variant (separate key from the graph
    # payload): consult it *before* building the graph. Indexing first made a
    # cold cache hit pay the full crawl it was supposed to avoid.
    fp = fget("_repo_fingerprint_from_root", _repo_fingerprint_from_root)(target_abs) + ":surface"
    team_cached_md = None
    if not fget("GraphEngine", GraphEngine).is_warm(target_abs):
        try:
            team_cached_md = fget("TeamCache", TeamCache).get("arch_index", fp)
        except Exception:
            team_cached_md = None
    if team_cached_md:
        tracker.record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            event_type="TEAM_CACHE_HIT",
            original_tokens=fget("count_tokens", count_tokens)(team_cached_md),
            optimized_tokens=fget("count_tokens", count_tokens)(team_cached_md),
            details={"source": "team_symbol_index", "type": "API_SURFACE"}
        )
        return {"content": [{"type": "text", "text": team_cached_md}]}

    api_query = str(args.get("query") or "").strip() or None
    api_path = str(args.get("path") or "").strip() or None
    api_verbose = bool(args.get("verbose"))

    graph = fget("GraphEngine", GraphEngine).get_instance(target_abs)
    # Conservative counterfactual estimate for API surface map
    capped_files = min(100, len(graph.file_symbols))
    est_orig_tokens = min(15000, max(2000, capped_files * 150))

    surface_md = graph.generate_api_surface(query=api_query, path_prefix=api_path)
    surface_tokens = fget("count_tokens", count_tokens)(surface_md)
    # Level-0 summary fallback when unfiltered API surface exceeds 6K tokens
    if not api_query and not api_path and not api_verbose and surface_tokens > 6000:
        summary_md = graph.generate_api_surface(summary_only=True)
        summary_tokens = fget("count_tokens", count_tokens)(summary_md)
        if summary_tokens < surface_tokens:
            surface_md = summary_md
            surface_tokens = summary_tokens
    tracker.record_event(
        session_id=fget("_mcp_session_id", _mcp_session_id)(),
        event_type="GRAPH_TOPOLOGY",
        original_tokens=est_orig_tokens,
        optimized_tokens=surface_tokens,
        details={"type": "API_SURFACE", "symbols_count": len(graph.symbols), "filtered": bool(api_query or api_path)}
    )
    if not api_query and not api_path and not api_verbose:
        try:
            fget("TeamCache", TeamCache).put("arch_index", fp, surface_md[:200000])
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.search_tools', _ts_exc)
    return {"content": [{"type": "text", "text": surface_md}]}



def handle_list_dir(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    path = args.get("path") or args.get("directory") or ""
    # `root` is the same repo-scope argument every other file tool accepts;
    # omitting it here made repo_map(view='tree', root=..., path=...) join a
    # relative path to the server cwd instead of the requested repo.
    explicit_root = (
        args.get("root") or args.get("project_path") or args.get("root_dir")
    )
    if not path and not explicit_root:
        return fget("_input_error", _input_error)(
            "list_dir",
            "missing required 'path' argument",
            fix="pass `path` (or `project_path`/`root`) pointing to a directory",
            example={"path": "."},
        )

    # An explicit project_path is the base for a relative path. Before this,
    # `path` shadowed it and joined to the session workspace, so repo_map
    # view='tree' on a second repo reported "directory not found".
    active_ws = fget("_workspace_root", _workspace_root)()

    def _abs_candidate(value: str) -> str:
        if fget("os", os).path.isabs(value):
            return fget("os", os).path.abspath(value)
        if active_ws and fget("os", os).path.isdir(fget("os", os).path.join(active_ws, value)):
            return fget("os", os).path.abspath(fget("os", os).path.join(active_ws, value))
        resolved, _meta, _resolve_err = fget("resolve_input_path", resolve_input_path)(
            value, base=active_ws, mode="read", must_exist=False
        )
        return resolved or fget("os", os).path.abspath(value)

    base_dir = _abs_candidate(str(explicit_root)) if explicit_root else None
    if base_dir and not fget("os", os).path.isdir(base_dir):
        return fget("_input_error", _input_error)(
            "list_dir",
            f"project_path not found or not a directory: '{explicit_root}'",
            fix="pass an existing directory path in `project_path` or `root`",
            example={"path": ".", "project_path": "/abs/path/to/repo"},
        )

    if not path:
        abs_path = base_dir
    elif fget("os", os).path.isabs(path):
        abs_path = fget("os", os).path.abspath(path)
    elif base_dir:
        abs_path = fget("os", os).path.abspath(fget("os", os).path.join(base_dir, path))
    else:
        abs_path = _abs_candidate(path)

    if not fget("os", os).path.isdir(abs_path):
        where = f" (resolved from '{path}' under '{base_dir}')" if base_dir and not fget("os", os).path.isabs(path) else ""
        return fget("_input_error", _input_error)(
            "list_dir",
            f"directory not found: {abs_path}{where}",
            fix="pass an existing directory in `path` (with `root` if relative to another repo)",
            example={"path": ".", "root": str(base_dir or active_ws or "/abs/repo")},
        )
    if fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(abs_path):
        return fget("_input_error", _input_error)(
            "list_dir",
            f"refusing to inspect system root or plugin dir '{path}'",
            fix="pass a directory inside your project workspace",
        )
    system_roots = {"/", "/Users", "/home", "/root", fget("os", os).path.expanduser("~")}
    raw_depth = args.get("depth")
    if raw_depth is not None and not isinstance(raw_depth, bool):
        try:
            if int(raw_depth) < 1:
                # depth=0/-1 used to be clamped to 1 in silence, so the answer
                # looked like the request was honoured.
                return fget("_input_error", _input_error)(
                    "repo_map",
                    f"depth must be >= 1 (got {raw_depth})",
                    fix="pass depth=1 for one level, depth=2 to include files",
                    example={"view": "tree", "depth": 2},
                )
        except (TypeError, ValueError):
            return fget("_input_error", _input_error)(
                "repo_map",
                f"depth must be an integer (got {raw_depth!r})",
                fix="pass depth=1 for one level, depth=2 to include files",
                example={"view": "tree", "depth": 2},
            )
    depth = fget("_safe_int", _safe_int)(raw_depth, 2, lo=1, hi=4)
    if abs_path in system_roots:
        # Do not walk entire home dir or filesystem root deeply
        depth = 1
    max_entries = fget("_safe_int", _safe_int)(args.get("max_entries"), 80, lo=10, hi=150)

    tree_output = fget("build_dir_tree", build_dir_tree)(abs_path, max_depth=depth, max_entries=max_entries)
    try:
        _rm_key = fget("_repo_map_key", _repo_map_key)()
        if (fget("_REPO_MAP_PENDING", _REPO_MAP_PENDING).pop(_rm_key, "") == "tree"
                and _rm_key not in fget("_REPO_MAP_GRAPH_SEEN", _REPO_MAP_GRAPH_SEEN)
                and _rm_key not in fget("_REPO_MAP_HINTED", _REPO_MAP_HINTED)):
            fget("_REPO_MAP_HINTED", _REPO_MAP_HINTED).add(_rm_key)
            tree_output += ("\n↳ God Nodes: call repo_map(view='graph', project_path=...) "
                            "for the highest-centrality symbols.\n")
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="REPO_MAP_HINT",
                original_tokens=0,
                optimized_tokens=0,
                details={"view": "tree"},
            )
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp.search_tools', _ts_exc)
    tree_tokens = fget("count_tokens", count_tokens)(tree_output)
    # Estimate equivalent tokens from multiple verbose ls -la calls (at least ~800 tokens)
    est_orig_tokens = tree_tokens * 6  # counterfactual multiplier, labelled estimated; no constant floor
    tracker.record_event(
        session_id=fget("_mcp_session_id", _mcp_session_id)(),
        event_type="DIR_LIST",
        original_tokens=est_orig_tokens,
        optimized_tokens=tree_tokens,
        details={"path": fget("os", os).path.basename(abs_path) or abs_path, "depth": depth, "tokens_saved": est_orig_tokens - tree_tokens}
    )
    return {"content": [{"type": "text", "text": tree_output}]}



def _oumv_explore_hint(root_dir: str, args: dict, res: dict) -> str:
    """One-line nudge to live/static `oumv` when explore returns OUMV-supported files."""
    if not res.get("found"):
        return ""
    candidates: List[str] = []
    for abs_p, _lo, _hi in res.get("delivered_windows") or []:
        if abs_p and str(abs_p) not in candidates:
            candidates.append(str(abs_p))
    for rel in res.get("files") or []:
        if rel and root_dir:
            cand_abs = fget("os", os).path.join(root_dir, str(rel))
            if cand_abs not in candidates:
                candidates.append(cand_abs)
    return _oumv_paths_hint(root_dir, args, candidates)


def handle_explore(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    """Hybrid explorer: AST symbols + FTS5 constant/config windows + direct path reading."""
    task_text = str(args.get("task") or "").strip()
    if task_text or str(args.get("mode") or "").strip().lower() == "task":
        raw_root_t = str(args.get("root") or args.get("project_path") or args.get("cwd") or "").strip()
        root_t = raw_root_t or fget("_workspace_root", _workspace_root)()
        if root_t and fget("os", os).path.isdir(root_t):
            try:
                from tokensafe.task_packet import compile_task_packet
                pkt = compile_task_packet(root_t, task_text or str(args.get("query") or ""), max_files=fget("_safe_int", _safe_int)(args.get("max_files"), 4, 1, 8))
                if pkt.get("found"):
                    from tokensafe.mcp._shared import _remember_read_window
                    for abs_p, lo, hi in pkt.get("delivered_windows") or []:
                        try:
                            _remember_read_window(abs_p, lo, hi)
                        except Exception:
                            pass
                    return {"content": [{"type": "text", "text": pkt["text"]}]}
            except Exception as _ts_exc:
                _ts_record_swallowed("mcp.search_tools", _ts_exc)
    query = str(args.get("query") or "").strip()
    raw_path = str(args.get("path") or args.get("file_path") or "").strip()
    if not query and not raw_path:
        return fget("_guidance_response", _guidance_response)(
            "explore",
            "missing required 'query' or 'path'",
            next_action="retry with query='<symbols/constants>' or path='<file>'",
            retry_example={"query": "assess_risk guard"},
            code="INVALID_QUERY",
        )
    start_line = args.get("start_line")
    end_line = args.get("end_line")
    repo_name = str(args.get("repo") or "").strip() or None
    max_files = fget("_safe_int", _safe_int)(args.get("max_files"), 3, 1, 12)
    raw_root = str(args.get("root") or args.get("project_path") or args.get("cwd") or "").strip()
    try:
        from tokensafe.graph.explore import explore_codebase
        if repo_name:
            try:
                from tokensafe.team_graph import RepoRouter
                res_info = RepoRouter.resolve_and_load(repo_name)
            except Exception as exc:
                return fget("_guidance_response", _guidance_response)(
                    "explore",
                    f"remote team graph lookup for repo '{repo_name}' unavailable: {exc}",
                    next_action="omit `repo` and pass a local `root` path, or configure Team Graph with `tokensafe login`",
                    code="TEAM_GRAPH_UNAVAILABLE",
                )
            if not res_info.get("ok"):
                cands = [r.get("repo_id", "") for r in (res_info.get("candidates") or [])][:10]
                cand_note = f" Candidates: {', '.join(cands)}" if cands else ""
                return fget("_guidance_response", _guidance_response)(
                    "explore",
                    f"repo '{repo_name}' is {res_info.get('reason', 'unknown')}.{cand_note}",
                    next_action="retry with an exact repo_id from repo_map(view='repos')",
                    code="REPO_RESOLUTION",
                )
            res = explore_codebase(
                "",
                query,
                graph=res_info["graph"],
                max_files=max_files,
                metadata_only=True,
                repo_label=res_info["repo"]["repo_id"],
            )
        else:
            root_dir = raw_root or fget("_workspace_root", _workspace_root)()
            if not root_dir or not fget("os", os).path.isdir(root_dir):
                return fget("_guidance_response", _guidance_response)(
                    "explore",
                    f"project root not found: {raw_root or '<empty>'}",
                    next_action="pass root='/abs/path/to/repo'",
                    code="NOT_FOUND",
                )
            if raw_path:
                from tokensafe.mcp.read_tools import _blocked_sensitive_read_path
                from tokensafe.workspace_roots import known_roots
                cand_abs = raw_path if fget("os", os).path.isabs(raw_path) else fget("os", os).path.join(root_dir, raw_path)
                blocked = _blocked_sensitive_read_path(cand_abs, allowed_roots=[root_dir, *known_roots()])
                if blocked:
                    return {"isError": True, "content": [{"type": "text", "text": f"✖ explore: blocked sensitive file ({blocked})"}]}
            res = explore_codebase(
                root_dir,
                query,
                path=raw_path or None,
                start_line=start_line,
                end_line=end_line,
                max_files=max_files,
            )
        if not res.get("found"):
            label = f"path='{raw_path}'" if raw_path else f"'{query}'"
            return fget("_guidance_response", _guidance_response)(
                "explore",
                f"no matching symbols or text found for {label}",
                next_action="try shorter identifier terms or an explicit path with start_line/end_line",
                retry_example={"query": query.split()[0] if query.split() else query},
                code="NO_MATCHING_SYMBOL",
            )
        from tokensafe.mcp._shared import _remember_read_window
        for abs_p, lo, hi in res.get("delivered_windows") or []:
            try:
                _remember_read_window(abs_p, lo, hi)
            except Exception:
                pass
        text_out = res.get("text") or ""
        if str(args.get("mode") or "").strip().lower() == "investigate" and not repo_name:
            try:
                from tokensafe.proxy_pkg.micro_offload import call_local_slm_chat, discover_local_slm
                _slm = discover_local_slm() if fget("os", os).environ.get("TOKENSAFE_TESTS") != "1" else None
                _evidence = text_out[:6000]
                if _slm:
                    _synth = call_local_slm_chat(
                        _slm,
                        [
                            {"role": "system", "content": "Summarize the code evidence concisely (<250 words). Cite exact file paths, line ranges, and symbols. No fluff."},
                            {"role": "user", "content": f"Question: {query}\n\nEvidence:\n{_evidence}"},
                        ],
                        max_tokens=320,
                    )
                    if _synth:
                        text_out = f"// [TokenSafe Local SLM Scout ({_slm['model']}) — 0% frontier quota]\n{_synth}"
                else:
                    # Deterministic AST/graph synthesis fallback (<300 tok).
                    _files = res.get("files") or []
                    _syms = res.get("symbols") or []
                    _lines = [f"// [TokenSafe Investigate Summary: '{query}']"]
                    if _files:
                        _lines.append("Files: " + ", ".join(str(f) for f in _files[:8]))
                    if _syms:
                        _lines.append("Symbols: " + ", ".join(str(s) for s in _syms[:12]))
                    _lines.append(_evidence[:1000])
                    text_out = "\n".join(_lines)
            except Exception as _ts_exc:
                _ts_record_swallowed('mcp.search_tools', _ts_exc)
        if not repo_name:
            hint = _oumv_explore_hint(root_dir, args, res)
            if hint:
                text_out += hint
        opt_tokens = fget("count_tokens", count_tokens)(text_out)
        try:
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="EXPLORE",
                original_tokens=max(opt_tokens, opt_tokens * 2),
                optimized_tokens=opt_tokens,
                details={"files": len(res.get("files") or []), "symbols": len(res.get("symbols") or []), "provenance": res.get("provenance", "local")},
            )
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.search_tools', _ts_exc)
        return {"content": [{"type": "text", "text": text_out}]}
    except Exception as e:
        return fget("_fallback_error", _fallback_error)("explore", f"failed to explore codebase: {e}")


def _inline_match_snippets(matches: List[Dict[str, Any]], root_dir: str, max_bytes: int = 1800) -> str:
    """Attach compact ±6 line code windows + ver=<sha12> for 1-3 focused search hits."""
    parts: List[str] = []
    used = 0
    seen_spans = set()
    for m in matches[:3]:
        if not isinstance(m, dict):
            continue
        rel = str(m.get("file") or "").strip()
        try:
            ln = int(m.get("line") or 0)
        except (TypeError, ValueError):
            ln = 0
        if not rel or ln <= 0:
            continue
        abs_p = rel if fget("os", os).path.isabs(rel) else fget("os", os).path.join(root_dir, rel)
        if not fget("os", os).path.isfile(abs_p):
            continue
        lo = max(1, ln - 6)
        hi = ln + 6
        span_key = (abs_p, lo // 6)
        if span_key in seen_spans:
            continue
        seen_spans.add(span_key)
        try:
            with open(abs_p, "rb") as fh:
                blob = fh.read(256_000)
            sha12 = hashlib.sha256(blob).hexdigest()[:12]
            lines = split_lines(blob.decode("utf-8", errors="replace"))
        except OSError:
            continue
        hi = min(len(lines), hi)
        if lo > len(lines):
            continue
        numbered = "\n".join(f"{i}: {lines[i - 1]}" for i in range(lo, hi + 1))
        chunk = f"\n\n// [Inline context: {rel} L{lo}-L{hi}, ver={sha12}]\n```\n{numbered}\n```"
        cb = len(chunk.encode("utf-8", errors="replace"))
        if used + cb > max_bytes:
            break
        used += cb
        parts.append(chunk)
    return "".join(parts)


def _build_task_context_pack(
    matches: List[Dict[str, Any]],
    root_dir: str,
    query: str,
    budget_tokens: int = 2500,
) -> str:
    """1-call Task Context Pack: top focused slices + 1-hop deps + importer hints + test hint."""
    from tokensafe.skeletonizer import Skeletonizer
    tok_fn = fget("count_tokens", count_tokens)
    seen_files: List[str] = []
    match_lines: Dict[str, List[int]] = {}
    for m in matches:
        if not isinstance(m, dict):
            continue
        rel = str(m.get("file") or "").strip()
        if not rel:
            continue
        if rel not in seen_files:
            seen_files.append(rel)
        try:
            ln = int(m.get("line") or 0)
            if ln > 0:
                match_lines.setdefault(rel, []).append(ln)
        except (TypeError, ValueError):
            pass

    header = f"### TokenSafe Context Pack: '{query}' (budget={budget_tokens} tok, files={len(seen_files)})"
    parts: List[str] = [header]
    used = tok_fn(header)

    for rel in seen_files[:3]:
        abs_p = rel if fget("os", os).path.isabs(rel) else fget("os", os).path.join(root_dir, rel)
        if not fget("os", os).path.isfile(abs_p):
            continue
        try:
            with open(abs_p, "rb") as fh:
                blob = fh.read(200_000)
            sha12 = hashlib.sha256(blob).hexdigest()[:12]
            text = blob.decode("utf-8", errors="replace")
        except OSError:
            continue
        ext = fget("os", os).path.splitext(abs_p)[1].lower()
        # Extract focused slice using hit lines if available, else skeleton
        lines = split_lines(text)
        hit_lns = sorted(set(match_lines.get(rel) or []))
        if len(lines) <= 80:
            body = text
            label = f"full ({len(lines)} lines)"
        elif hit_lns:
            lo = max(1, hit_lns[0] - 12)
            hi = min(len(lines), hit_lns[0] + 28)
            body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(lo, hi + 1))
            label = f"L{lo}-L{hi} of {len(lines)}"
        else:
            body = Skeletonizer.skeletonize_code(text, ext)
            label = f"skeleton ({len(lines)} lines)"
        sec = f"\n#### `{rel}` ({label}, ver={sha12})\n{body}"
        sec_t = tok_fn(sec)
        if used + sec_t > budget_tokens:
            rem = max(80, budget_tokens - used - 20)
            approx_chars = rem * 3
            sec = sec[:approx_chars] + "\n... [truncated to pack budget]"
            parts.append(sec)
            used = budget_tokens
            break
        parts.append(sec)
        used += sec_t

    # Append 1-hop graph importers / test hints when room remains
    if used + 120 < budget_tokens and seen_files:
        try:
            graph = fget("GraphEngine", GraphEngine).get_cached(root_dir)
            if graph is not None:
                hints: List[str] = []
                for rel in seen_files[:2]:
                    imps = sorted(graph.get_importers(rel) if hasattr(graph, "get_importers") else [])[:5]
                    if imps:
                        hints.append(f"- `{rel}` imported by: {', '.join(imps)}")
                    base = os.path.splitext(os.path.basename(rel))[0]
                    tests = [fp for fp in graph.file_symbols if "test" in fp.lower() and base.lower() in fp.lower()][:2]
                    if tests:
                        hints.append(f"- Related tests for `{rel}`: {', '.join(tests)}")
                if hints:
                    hint_blk = "\n#### Graph & Test Context\n" + "\n".join(hints)
                    if used + tok_fn(hint_blk) <= budget_tokens:
                        parts.append(hint_blk)
        except Exception:
            pass

    return "\n".join(parts)


def handle_list_team_repos(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    """List repos published in the Team Graph Registry (or local container children)."""
    try:
        from tokensafe.team_graph import TeamGraphClient
        repos = TeamGraphClient.list_repos()
    except Exception as exc:
        repos = None
        err = str(exc)
    else:
        err = ""
    if repos is None:
        return fget("_guidance_response", _guidance_response)(
            "repo_map",
            f"team graph registry unavailable ({err or 'not configured'})",
            next_action="run `tokensafe login` and `tokensafe graph publish` on a Team plan, or pass root='/abs/repo' for local queries",
            code="TEAM_GRAPH_UNAVAILABLE",
        )
    if not repos:
        return fget("_guidance_response", _guidance_response)(
            "repo_map",
            "no repositories published to your team graph registry yet",
            next_action="run `tokensafe graph publish` from a repository root",
            code="EMPTY_REGISTRY",
        )
    lines = [f"Team Graph repositories ({len(repos)}):"]
    for r in repos[:40]:
        sha = str(r.get("head_sha") or "")[:8]
        langs = ", ".join(r.get("languages") or [])
        scip = " · scip" if r.get("scip_enabled") else ""
        lines.append(f"  - {r.get('repo_id')} · {sha or 'no-sha'}{(' · ' + langs) if langs else ''}{scip}")
    return {"content": [{"type": "text", "text": "\n".join(lines)}]}


def handle_query_dependency(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    pkg = str(args.get("package_name") or args.get("package") or "").strip()
    lock_p = str(args.get("lockfile_path") or "").strip() or None
    # `root`/`cwd` are documented deps arguments but were never consulted:
    # a lockfile relative to the project the caller named resolved against
    # the session workspace instead, or stayed relative and reported
    # "No lockfile found in <cwd>" (2026-12-11 audit).
    dep_root = str(args.get("root") or args.get("cwd") or "").strip()
    if lock_p and not fget("os", os).path.isabs(lock_p):
        for base in (dep_root, fget("_workspace_root", _workspace_root)()):
            if base and fget("os", os).path.exists(fget("os", os).path.join(base, lock_p)):
                lock_p = fget("os", os).path.abspath(fget("os", os).path.join(base, lock_p))
                break
    if not pkg:
        return fget("_input_error", _input_error)(
            "run_helper",
            "action='deps' needs `package_name` (the package whose version you want)",
            fix="pass package_name, e.g. 'react'; the lockfile is found from `root`/`cwd` or the workspace",
            example={"action": "deps", "package_name": "react", "root": "/abs/repo"},
        )
    try:
        from tokensafe.format_parsers.lockfiles import LockfileReducer
        if not lock_p:
            search_root = dep_root or fget("_workspace_root", _workspace_root)()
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
        json_text = fget("json", json).dumps(res, indent=2, ensure_ascii=False)
        opt_tokens = fget("count_tokens", count_tokens)(json_text)
        if res.get("found"):
            orig_tokens = max(1000, lock_bytes // 4) if lock_bytes else max(opt_tokens, 1000)
        else:
            orig_tokens = opt_tokens
        tracker.record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            event_type="LOCKFILE_QUERY",
            original_tokens=orig_tokens,
            optimized_tokens=opt_tokens,
            details={"package": pkg, "source": res.get("source", "parsed"), "found": res.get("found", False)}
        )
        return {"content": [{"type": "text", "text": json_text}]}
    except Exception as e:
        return fget("_fallback_error", _fallback_error)("query_dependency", f"error resolving dependency: {e}")


