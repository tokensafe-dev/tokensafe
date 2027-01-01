"""Apply-edits, structural line edits, and rename handlers."""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import hashlib
import os
import re
from typing import (
    Any,
    Dict,
    List,
    Optional,
    Tuple,
)

_NON_CODE_IMPACT_EXTS = frozenset({
    ".json", ".md", ".markdown", ".rst", ".txt", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".env", ".lock", ".sum", ".csv", ".tsv",
    ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf",
    ".woff", ".woff2", ".ttf", ".eot", ".map", ".html", ".css", ".scss",
})

_VERIFY_FAIL_RE = re.compile(
    r"(?:^---\s*FAIL:|^FAIL\b|^FAILED\b|AssertionError|Error:|panic:|Traceback\s*\(|^\s*E\s+|^\s*[✗×✖]\s)",
    re.MULTILINE,
)

_VERIFY_NOISE_RE = re.compile(
    r"(?:Using local SQLite database at |\[Mailer\] No email credentials configured)",
)

_RECENT_EDIT_FILE: Dict[Tuple[str, str], Tuple[float, str]] = {}
_REVIEW_HINTED_SESSIONS: set = set()
_BATCH_EDIT_CREDITED: Dict[Tuple[str, str], int] = {}
_BATCH_EDIT_CREDITED_MAX = 1024


_NOTED_ONCE: set = set()


def _first_time(kind: str, cwd: str) -> bool:
    """True the first time a standing note is due for this session and root."""
    key = (kind, str(fget("_mcp_session_id", _mcp_session_id)() or ""), str(cwd or ""))
    if key in _NOTED_ONCE:
        return False
    if len(_NOTED_ONCE) > 512:
        _NOTED_ONCE.clear()
    _NOTED_ONCE.add(key)
    return True


def _cap_batch_edit_orig(session_id: str, abs_path: str, file_tokens: int, edit_tokens: int) -> int:
    """Cap per-(session, file) estimated savings for repeated edits to one file."""
    proposed = max(0, int(file_tokens or 0) - int(edit_tokens or 0))
    if proposed <= 0 or not abs_path:
        return int(edit_tokens or 0)
    sid = str(session_id or "")
    try:
        key = (sid, os.path.realpath(abs_path))
    except OSError:
        key = (sid, os.path.abspath(abs_path))
    already = _BATCH_EDIT_CREDITED.get(key, 0)
    credit = max(0, proposed - already)
    if proposed > already:
        if len(_BATCH_EDIT_CREDITED) >= _BATCH_EDIT_CREDITED_MAX:
            _BATCH_EDIT_CREDITED.clear()
        _BATCH_EDIT_CREDITED[key] = proposed
    return int(edit_tokens or 0) + credit


def _compact_verify_output(out_txt: str, limit: int = 1800) -> Tuple[str, bool]:
    """Compact failing inline verify output while keeping actual failure anchors.

    Blind head+tail slicing dropped `--- FAIL: ...` in the middle of Go test
    logs while keeping noisy SQLite/Mailer lines. Keep a window around failure
    anchors plus the final summary lines first; fall back to head+tail only
    when no failure anchor is present.
    """
    if len(out_txt) <= limit:
        return out_txt, False
    lines = out_txt.splitlines()
    anchors = [i for i, ln in enumerate(lines) if _VERIFY_FAIL_RE.search(ln)]
    if not anchors:
        head = out_txt[:900].rstrip()
        tail = out_txt[-700:].lstrip()
        return f"{head}\n{tail}", True
    keep_idx = set()
    for a in anchors:
        for i in range(max(0, a - 1), min(len(lines), a + 6)):
            keep_idx.add(i)
    for i in range(max(0, len(lines) - 5), len(lines)):
        keep_idx.add(i)
    selected = []
    prev = -2
    total_len = 0
    for i in sorted(keep_idx):
        ln = lines[i]
        if _VERIFY_NOISE_RE.search(ln) and not _VERIFY_FAIL_RE.search(ln):
            continue
        if prev != -2 and i > prev + 1:
            selected.append("...")
            total_len += 4
        if total_len + len(ln) + 1 > limit and selected:
            break
        selected.append(ln)
        total_len += len(ln) + 1
        prev = i
    if not selected:
        head = out_txt[:900].rstrip()
        tail = out_txt[-700:].lstrip()
        return f"{head}\n{tail}", True
    return "\n".join(selected), True

from tokensafe import oumv_policy
from tokensafe.call_context import remaining
from tokensafe import ssl_context as _ssl_context  # noqa: F401
from tokensafe.graph_engine import GraphEngine
from tokensafe.paths import is_plugin_or_system_dir
from tokensafe.tokenizer import count_tokens
from tokensafe.workspace_roots import rebase_edits
from tokensafe.mcp._shared import (
    _split_lines,
    get_dispatch_fn,
    _mcp_session_id,
    _delivered_session_id,
    _window_key,
    _workspace_root,
    _oumv_used_in_session,
    _foreign_root_note,
    _resolve_project_root,
    _input_error,
    _apply_edit_miss_kind,
    _fallback_error,
    _get_safe_tracker,
    _LAST_READ_WINDOWS,
    _LAST_READ_WINDOWS_LOCK,
    _sync_read_windows,
    _remember_read_window,
    _invalidate_read_windows,
    _slice_coverage,
    _verify_default_enabled,
    _default_verify_timeout,
    _tool_timeout,
    fget,
)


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
        abs_path = rel if fget("os", os).path.isabs(rel) else fget("os", os).path.join(cwd, rel)
        key = fget("_window_key", _window_key)(abs_path)
        with fget("_LAST_READ_WINDOWS_LOCK", _LAST_READ_WINDOWS_LOCK):
            has_windows = bool(fget("_LAST_READ_WINDOWS", _LAST_READ_WINDOWS).get(key))
        if not has_windows:
            out.append(edit)
            continue
        try:
            with open(abs_path, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError:
            out.append(edit)
            continue
        lines = _split_lines(content)
        # Windows were recorded against the file as it was read; if it changed
        # since (an earlier apply_edits inserted lines above them), move them
        # with their text before scoping, or a hunk lands on another occurrence.
        with fget("_LAST_READ_WINDOWS_LOCK", _LAST_READ_WINDOWS_LOCK):
            windows = fget("_sync_read_windows", _sync_read_windows)(key, lines)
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


def _structural_edit_target(tool_name: str, args: dict):
    """Resolve one file for the structural editors (same root rules as apply_edits)."""
    raw_path = str(args.get("path") or "").strip()
    if not raw_path:
        return None, None, None, fget("_input_error", _input_error)(
            tool_name, "missing required 'path'",
            fix="pass the file path, e.g. src/app.py",
            example={"path": "src/app.py", "root": fget("_workspace_root", _workspace_root)() or "/abs/repo"},
        )
    raw_cwd = args.get("root") or args.get("cwd")
    active_ws = fget("_workspace_root", _workspace_root)()
    if raw_cwd and not fget("os", os).path.isabs(str(raw_cwd)) and active_ws and fget("os", os).path.isdir(fget("os", os).path.join(active_ws, str(raw_cwd))):
        raw_cwd = fget("os", os).path.abspath(fget("os", os).path.join(active_ws, str(raw_cwd)))
    rebased, abs_base, abs_err = fget("rebase_edits", rebase_edits)([{"path": raw_path}], cwd=raw_cwd)
    if abs_err:
        return None, None, None, fget("_input_error", _input_error)(
            tool_name, abs_err,
            fix="pass `root`/`cwd` pointing to one repository root with a repo-relative path",
            example={"root": active_ws or "/abs/repo", "path": "src/app.py"},
        )
    rel_path = str(rebased[0].get("path") or raw_path)
    if abs_base:
        cwd = abs_base
    elif raw_cwd:
        cwd = fget("os", os).path.abspath(str(raw_cwd))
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
        cwd, err = fget("_resolve_project_root", _resolve_project_root)(root_args)
        if err or not cwd:
            return None, None, None, fget("_input_error", _input_error)(
                tool_name, err or "unspecified project workspace cwd",
                fix="pass `root` or `cwd` pointing to the repository root directory",
                example={"root": fget("_workspace_root", _workspace_root)() or "/abs/path/to/repo", "path": "src/app.py"},
            )
    if fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(cwd):
        return None, None, None, fget("_input_error", _input_error)(
            tool_name, f"refusing to run {tool_name} in system root or plugin dir '{cwd}'",
            fix="pass `root`/`cwd` pointing to your project repository",
        )
    abs_path = rel_path if fget("os", os).path.isabs(rel_path) else fget("os", os).path.join(cwd, rel_path)
    return cwd, rel_path, abs_path, None


def _planned_edit(path: str, hunks: List[Any], source_text: str, skip_read_check: bool) -> Dict[str, Any]:
    """An edit entry whose line numbers the server computed from `source_text`.

    The engine refuses it when the file no longer holds that text. A rename names
    identifiers, not lines, so it needs no prior read of the lines it touches.
    """
    edit: Dict[str, Any] = {
        "path": path, "hunks": hunks,
        "_planned_sha256": hashlib.sha256(source_text.encode("utf-8")).hexdigest(),
    }
    if skip_read_check:
        edit["allow_unread_range"] = True
    return edit


def _example_path_from(args: Any) -> str:
    """The caller's own path for an error example, else the placeholder."""
    if isinstance(args, dict):
        for key in ("path", "file_path", "file", "filename", "target_file"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        edits = args.get("edits")
        if isinstance(edits, list):
            for edit in edits:
                if isinstance(edit, dict):
                    val = edit.get("path")
                    if isinstance(val, str) and val.strip():
                        return val.strip()
    return "src/app.py"


def _suggested_root_for(args: Any, default_ws: Optional[str] = None) -> str:
    """Infer the repo root from absolute paths in `args` before falling back to `default_ws`."""
    try:
        from tokensafe.workspace_roots import _discover_repo_root
        abs_paths: List[str] = []
        if isinstance(args, dict):
            for key in ("path", "file_path", "file", "filename", "target_file"):
                val = args.get(key)
                if isinstance(val, str) and val.strip() and os.path.isabs(val.strip()):
                    abs_paths.append(val.strip())
            edits = args.get("edits")
            if isinstance(edits, list):
                for edit in edits:
                    if isinstance(edit, dict):
                        val = edit.get("path")
                        if isinstance(val, str) and val.strip() and os.path.isabs(val.strip()):
                            abs_paths.append(val.strip())
        if abs_paths:
            discovered = _discover_repo_root(abs_paths)
            if discovered:
                return discovered
            if not (args.get("root") or args.get("cwd")):
                # No repository around it (a scratch file): its own directory is the
                # root that works. The workspace root would fail the same way again.
                parent = os.path.commonpath([os.path.dirname(os.path.realpath(p)) for p in abs_paths])
                if os.path.isdir(parent) and not is_plugin_or_system_dir(parent):
                    return parent
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp.edit_tools', _ts_exc)
    if isinstance(args, dict) and (args.get("root") or args.get("cwd")):
        return str(args.get("root") or args.get("cwd"))
    return default_ws or "/abs/repo"


def handle_apply_edits(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    try:
        from tokensafe.batch_editor import as_flag, execute_batch_edits
        edits = args.get("edits")
        if not edits:
            if not args:
                # The host parses the arguments, not us: an unparseable payload arrives as {}
                # and the tool is never really called. Count it so the panel shows the rate, and
                # answer with the one change that removes the failure mode.
                try:
                    fget("_get_safe_tracker", _get_safe_tracker)().record_event(
                        session_id=fget("_mcp_session_id", _mcp_session_id)(),
                        event_type="PARSE_DROP",
                        original_tokens=0,
                        optimized_tokens=0,
                        details={"tool": "apply_edits"},
                    )
                except Exception as _ts_exc:
                    _ts_record_swallowed('mcp.edit_tools', _ts_exc)
                return fget("_input_error", _input_error)(
                    "apply_edits",
                    "arguments arrived empty: the host could not parse the payload, so no file was touched",
                    fix=("retry small: start_line/end_line + replacement as an ARRAY OF LINES, "
                         "one hunk per call, and split anything over ~25 lines"),
                    example={"edits": [{"path": _example_path_from(args),
                                         "hunks": [{"start_line": 10, "end_line": 12,
                                                    "replacement": ["new line 1", "new line 2"]}]}]},
                )
            return fget("_input_error", _input_error)(
                "apply_edits",
                "missing required 'edits' list",
                fix="pass a non-empty `edits` array of {path, hunks:[{target, replacement}]} objects",
                example={"edits": [{"path": _example_path_from(args), "hunks": [{"target": "old", "replacement": ["new"]}]}]},
            )
        if not isinstance(edits, list):
            _keys = ", ".join(sorted(str(k) for k in args.keys())[:8]) or "none"
            return fget("_input_error", _input_error)(
                "apply_edits",
                f"'edits' must be an array of {{path, hunks}} objects, got {type(edits).__name__} "
                f"(keys received: {_keys})",
                fix="send `edits` as a JSON array: [{path, hunks:[{target, replacement}]}] — after a "
                    "host 'could not be parsed as JSON' failure, retry with start_line/end_line + "
                    "replacement as an array of lines",
                example={"edits": [{"path": _example_path_from(args),
                                     "hunks": [{"start_line": 10, "end_line": 12,
                                                "replacement": ["new line 1"]}]}]},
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
                if edit is None:
                    try:
                        fget("_get_safe_tracker", _get_safe_tracker)().record_event(
                            session_id=fget("_mcp_session_id", _mcp_session_id)(),
                            event_type="PARSE_DROP",
                            original_tokens=0,
                            optimized_tokens=0,
                            details={"tool": "apply_edits", "index": index, "reason": "null_edit_entry"},
                        )
                    except Exception as _ts_exc:
                        _ts_record_swallowed('mcp.edit_tools', _ts_exc)
                    suggested_root = _suggested_root_for(args, fget("_workspace_root", _workspace_root)())
                    return fget("_input_error", _input_error)(
                        "apply_edits",
                        f"edits[{index}] arrived as null: the host dropped or could not parse this edit entry, so no file was touched",
                        fix=("retry with ONE small hunk via apply_edits(path=..., edits=[{hunks:[{start_line, end_line, replacement}]}]) "
                             "with short target/replacement (no raw-newline string)"),
                        example={
                            "root": suggested_root,
                            "path": _example_path_from(args),
                            "edits": [{"path": _example_path_from(args), "hunks": [{"target": ["old"], "replacement": ["new"]}]}],
                        },
                    )
                if not (isinstance(edit, dict) and str(edit.get("path") or "").strip()):
                    try:
                        fget("_get_safe_tracker", _get_safe_tracker)().record_event(
                            session_id=fget("_mcp_session_id", _mcp_session_id)(),
                            event_type="APPLY_EDITS_NO_PATH",
                            original_tokens=0,
                            optimized_tokens=0,
                            details={"tool": "apply_edits", "index": index},
                        )
                    except Exception as _ts_exc:
                        _ts_record_swallowed('mcp.edit_tools', _ts_exc)
                    suggested_root = _suggested_root_for(args, fget("_workspace_root", _workspace_root)())
                    return fget("_input_error", _input_error)(
                        "apply_edits",
                        f"edits[{index}].path is required (or pass a top-level path)",
                        fix=f"either set `edits[{index}].path` or pass a top-level `path` shorthand (alongside `cwd`/`root`)",
                        example={
                            "root": suggested_root,
                            "path": _example_path_from(args),
                            "edits": [{"path": _example_path_from(args), "hunks": [{"target": "old", "replacement": ["new"]}]}],
                        },
                    )
        # Per-edit `verify` (and other top-level params) used to be ignored: the
        # session log shows {"path":..., "verify":"off"} inside edits[], which
        # re-ran pytest and returned a red verdict that told the caller to pass
        # verify='off' -- exactly what it had already sent. Promote a uniform
        # per-edit verify and name misplaced top-level keys instead of silently
        # accepting them.
        _EDIT_KEYS = {
            "path", "hunks", "create", "overwrite", "file", "filename", "target_file",
            "op", "start", "end", "from", "to", "dest", "old", "new",
        }
        _TOP_LEVEL_KEYS = {"verify", "verify_timeout_sec", "strict_verify", "best_effort",
                           "dry_run", "cwd", "root"}
        misplaced = []
        per_edit_verify = []
        if isinstance(edits, list):
            for index, edit in enumerate(edits):
                if not isinstance(edit, dict):
                    continue
                for key in list(edit):
                    if key in _TOP_LEVEL_KEYS:
                        if key == "verify":
                            per_edit_verify.append(edit.pop(key))
                        else:
                            misplaced.append(f"edits[{index}].{key}")
        if misplaced:
            return fget("_input_error", _input_error)(
                "apply_edits",
                f"{', '.join(misplaced)} must be a top-level parameter of apply_edits, not a field inside an edit object",
                fix="move verify/strict_verify/best_effort/dry_run/cwd/root/verify_timeout_sec to the top level next to `edits`",
                example={"root": _suggested_root_for(args, fget("_workspace_root", _workspace_root)()),
                         "verify": "off",
                         "edits": [{"path": _example_path_from(args), "hunks": [{"target": "old", "replacement": ["new"]}]}]},
            )
        if per_edit_verify and args.get("verify") in (None, ""):
            distinct = []
            for option in per_edit_verify:
                marker = option.strip().lower() if isinstance(option, str) else option
                if marker not in distinct:
                    distinct.append(marker)
            if len(distinct) <= 1:
                args["verify"] = per_edit_verify[0]
            else:
                return fget("_input_error", _input_error)(
                    "apply_edits",
                    f"conflicting per-edit verify values: {', '.join(str(v) for v in distinct)}",
                    fix="pass one top-level `verify` instead of a different one per edit",
                )
        best_effort = as_flag(args.get("best_effort"))
        dry_run = as_flag(args.get("dry_run"))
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
            args.get("verify") in (None, "") and not fget("_verify_default_enabled", _verify_default_enabled)()
        )
        if verify_off:
            verify = None
        elif verify in (None, "") and fget("_verify_default_enabled", _verify_default_enabled)():
            verify_implicit = True
            # The strongest convergence lever: the edit and its verdict arrive in
            # one call. A red suite is reported, not rolled back, unless the
            # caller sets strict_verify.
            verify = "auto"
        verify_timeout = fget("_default_verify_timeout", _default_verify_timeout)()
        if args.get("verify_timeout_sec"):
            try:
                verify_timeout = max(1, int(args.get("verify_timeout_sec")))
            except (TypeError, ValueError):
                pass
        try:
            _outer_budget = fget("_tool_timeout", _tool_timeout)("apply_edits", args)
            verify_timeout = min(verify_timeout, max(3, int(_outer_budget - 4.0)))
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.edit_tools', _ts_exc)
        strict_verify = as_flag(args.get("strict_verify"))
        raw_cwd = args.get("root") or args.get("cwd")
        active_ws = fget("_workspace_root", _workspace_root)()
        if raw_cwd and not fget("os", os).path.isabs(str(raw_cwd)) and active_ws and fget("os", os).path.isdir(fget("os", os).path.join(active_ws, str(raw_cwd))):
            raw_cwd = fget("os", os).path.abspath(fget("os", os).path.join(active_ws, str(raw_cwd)))
        # Absolute edit paths are accepted when they all live inside one root:
        # the resolver rebases them to repo-relative values and names the root.
        edits, abs_base, abs_err = fget("rebase_edits", rebase_edits)(edits, cwd=raw_cwd)
        if abs_err:
            return fget("_input_error", _input_error)(
                "apply_edits",
                abs_err,
                fix="pass `root`/`cwd` pointing to one repository root with repo-relative paths inside it",
                example={"root": _suggested_root_for(args, active_ws), "edits": [{"path": _example_path_from(args), "hunks": [{"target": "old", "replacement": ["new"]}]}]},
            )
        if abs_base:
            cwd = abs_base
        elif raw_cwd:
            cwd = fget("os", os).path.abspath(str(raw_cwd))
        else:
            # The top-level `path` of this tool is the single-file shorthand
            # (a FILE), never a project directory: _resolve_project_root would
            # take its dirname and resolve `src/app.py` as `src/src/app.py`.
            root_args = {k: v for k, v in args.items()
                         if k not in ("path", "file", "filename", "target_file", "directory")}
            cwd, err = fget("_resolve_project_root", _resolve_project_root)(root_args)
            if err or not cwd:
                return fget("_input_error", _input_error)(
                    "apply_edits",
                    err or "unspecified project workspace cwd",
                    fix="pass `root` or `cwd` pointing to the repository root directory",
                    example={"root": "/abs/path/to/repo", "edits": "<the same edits>"},
                )
        if fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(cwd):
            return fget("_input_error", _input_error)(
                "apply_edits",
                f"refusing to run apply_edits in system root or plugin dir '{cwd}'",
                fix="pass `root`/`cwd` pointing to your project repository",
            )
        foreign_note = fget("_foreign_root_note", _foreign_root_note)(cwd)

        # Expand text-free structural ops (op=delete|move|rename) inside edits[]
        # into normal line-range hunks using the same planners and safety checks
        # as the legacy delete_range/move_range/rename_symbol aliases.
        if isinstance(edits, list) and any(isinstance(e, dict) and e.get("op") for e in edits):
            from tokensafe.batch_editor import plan_delete_range, plan_move_range, plan_rename_symbol
            real_cwd = os.path.realpath(cwd)
            expanded_edits = []
            for index, edit in enumerate(edits):
                if not isinstance(edit, dict) or not edit.get("op"):
                    expanded_edits.append(edit)
                    continue
                op_raw = str(edit.get("op") or "").strip().lower()
                op_norm = {
                    "delete": "delete", "delete_range": "delete",
                    "move": "move", "move_range": "move",
                    "rename": "rename", "rename_symbol": "rename",
                    "rename_workspace": "rename_workspace",
                }.get(op_raw)
                if not op_norm:
                    return fget("_input_error", _input_error)(
                        "apply_edits",
                        f"edits[{index}].op={edit.get('op')!r} is unsupported",
                        fix="use op='delete', op='move', op='rename', or op='rename_workspace' (or omit op and pass hunks)",
                    )
                if edit.get("hunks") or edit.get("create") is not None:
                    return fget("_input_error", _input_error)(
                        "apply_edits",
                        f"edits[{index}] combines op='{op_norm}' with hunks/create",
                        fix="pass either op (structural edit) or hunks/create in an edit entry, not both",
                    )
                rel_path = str(edit.get("path") or "").strip()
                abs_path = os.path.realpath(os.path.join(real_cwd, rel_path))
                if os.path.commonpath([real_cwd, abs_path]) != real_cwd:
                    return fget("_input_error", _input_error)(
                        "apply_edits",
                        f"edits[{index}].path escapes root: {rel_path}",
                        fix="pass a path inside root",
                    )
                try:
                    with open(abs_path, "rb") as fh:
                        source_text = fh.read().decode("utf-8")
                except FileNotFoundError:
                    return fget("_input_error", _input_error)(
                        "apply_edits",
                        f"file not found: {rel_path}",
                        fix="check the path relative to root",
                        example={"root": cwd, "edits": [{"path": rel_path, "op": op_norm}]},
                    )
                except UnicodeDecodeError:
                    return fget("_input_error", _input_error)(
                        "apply_edits",
                        f"file is not valid UTF-8: {rel_path}",
                        fix="convert it explicitly before editing; the editor never rewrites non-UTF-8 bytes",
                    )
                except Exception as exc:
                    return fget("_input_error", _input_error)(
                        "apply_edits",
                        f"failed to read file: {exc}",
                        fix="check the path and permissions",
                    )
                if op_norm == "rename_workspace":
                    ws_targets = [rel_path]
                    try:
                        g_inst = fget("GraphEngine", GraphEngine).get_instance(real_cwd)
                        summary = g_inst.get_file_impact_summary(rel_path, limit=50) if hasattr(g_inst, "get_file_impact_summary") else {}
                        importers = (summary.get("importers") or []) if isinstance(summary, dict) else []
                        for imp in importers:
                            imp_rel = str(imp.get("file") if isinstance(imp, dict) else imp or "").strip()
                            if imp_rel and imp_rel not in ws_targets:
                                ws_targets.append(imp_rel)
                    except Exception:
                        pass
                    ws_old, ws_new = edit.get("old"), edit.get("new")
                    ws_any = False
                    for wt in ws_targets:
                        wabs = os.path.realpath(os.path.join(real_cwd, wt))
                        if os.path.commonpath([real_cwd, wabs]) != real_cwd or not os.path.isfile(wabs):
                            continue
                        try:
                            with open(wabs, "rb") as wfh:
                                wsrc = wfh.read().decode("utf-8")
                        except Exception:
                            continue
                        whunks, werr = plan_rename_symbol(wsrc, ws_old, ws_new)
                        if werr:
                            if wt == rel_path:
                                return fget("_input_error", _input_error)(
                                    "apply_edits", werr,
                                    fix="op='rename_workspace' requires identifiers matching [A-Za-z_$][A-Za-z0-9_$]*",
                                )
                            continue
                        if whunks:
                            expanded_edits.append(_planned_edit(wt, whunks, wsrc, True))
                            ws_any = True
                    if not ws_any:
                        return fget("_input_error", _input_error)(
                            "apply_edits", f"symbol {ws_old!r} not found in {rel_path} or its importers",
                            fix="check the identifier spelling and path",
                        )
                    continue
                if op_norm == "delete":
                    plan_hunks, plan_err = plan_delete_range(source_text, edit.get("start"), edit.get("end"))
                elif op_norm == "move":
                    plan_hunks, plan_err = plan_move_range(source_text, edit.get("from"), edit.get("to"), edit.get("dest"))
                else:
                    plan_hunks, plan_err = plan_rename_symbol(source_text, edit.get("old"), edit.get("new"))
                if plan_err:
                    if op_norm == "rename":
                        return fget("_input_error", _input_error)(
                            "apply_edits",
                            plan_err,
                            fix="op='rename' requires identifiers matching [A-Za-z_$][A-Za-z0-9_$]*; for paths or version strings use hunks with replace_all: true",
                            example={"edits": [{"path": rel_path, "hunks": [{"target": [str(edit.get("old") or "")], "replacement": [str(edit.get("new") or "")], "replace_all": True}]}]},
                        )
                    return fget("_input_error", _input_error)(
                        "apply_edits",
                        plan_err,
                        fix="check the line numbers, or use hunks for a free-form edit",
                        example={"root": cwd, "edits": [{"path": rel_path, "op": op_norm}]},
                    )
                expanded_edits.append(_planned_edit(
                    rel_path, plan_hunks, source_text,
                    op_norm == "rename" or as_flag(edit.get("allow_unread_range"))))
            edits = expanded_edits

        # Deterministic recovery for a repeated hunk target: if the session just
        # read a window that contains exactly one occurrence, scope the hunk to
        # it instead of handing the model another round trip.
        edits, scope_notes = fget("_autoscope_edits", _autoscope_edits)(edits, cwd)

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
            _warm_pre = fget("GraphEngine", GraphEngine).get_cached(cwd) if cwd else None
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
            read_coverage=fget("_slice_coverage", _slice_coverage),
            allow_unread_range=as_flag(args.get("allow_unread_range")),
        )
        if not dry_run:
            if not verify_off and res.get("applied_files"):
                try:
                    from tokensafe.edit_autofix import run_safe_autofix
                    _af_paths = [str(i.get("path") or "") for i in (res.get("applied_files") or []) if i.get("path")]
                    _af_abs = [p if os.path.isabs(p) else os.path.join(cwd or "", p) for p in _af_paths]
                    if _af_abs:
                        res["autofix"] = run_safe_autofix(_af_abs, cwd=cwd or "")
                        for _info, _abs in zip(
                                [i for i in res["applied_files"] if i.get("path")], _af_abs):
                            if _abs in res["autofix"]["fixed"]:
                                # The formatter rewrote the file after the edit: the
                                # reported version must be the one on disk.
                                with open(_abs, "rb") as _fh:
                                    _info["version"] = hashlib.sha256(_fh.read()).hexdigest()
                                _info["autofixed"] = True
                except Exception as _ts_exc:
                    _ts_record_swallowed("mcp.edit_tools", _ts_exc)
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
                    _abs_path = fget("os", os).path.join(cwd, _path)
                    _af_touched = bool(_info.get("autofixed"))
                    fget("_invalidate_read_windows", _invalidate_read_windows)(_abs_path, [] if _af_touched else _ranges)
                    # Our own write is the newest "seen" state: without this the
                    # next native Edit on the same file asks "changed on disk"
                    # even though the model itself just wrote it (PostToolUse
                    # hooks do not receive MCP tool calls on every host).
                    try:
                        from tokensafe.file_state import FileState
                        FileState.record_seen(_abs_path)
                        from tokensafe.protocol_enforcement import clear_apply_edit_json_parse_fail
                        clear_apply_edit_json_parse_fail(_abs_path)
                    except Exception as _ts_exc:
                        _ts_record_swallowed('mcp.edit_tools', _ts_exc)
                    # The diff baseline must describe the bytes the client will
                    # diff against next, i.e. the post-edit file. Storing it only
                    # on read made `diff_since=ver=<post>` compare with the
                    # pre-edit text (and miss hash_matches entirely).
                    try:
                        from tokensafe.read_baseline import store as _store_baseline
                        _st = fget("os", os).stat(_abs_path)
                        if _st.st_size <= 128 * 1024:
                            with open(_abs_path, "r", encoding="utf-8", errors="replace") as _fh:
                                _new_text = _fh.read()
                            _store_baseline(
                                fget("_delivered_session_id", _delivered_session_id)(),
                                _abs_path,
                                _new_text,
                                mtime_ns=_st.st_mtime_ns,
                                sha256=str(_info.get("version") or ""),
                                tracker=fget("_get_safe_tracker", _get_safe_tracker)(),
                            )
                    except Exception as _ts_exc:
                        _ts_record_swallowed('mcp.edit_tools', _ts_exc)
        if res.get("blocked"):
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type=f"GUARD_{res.get('check_name') or 'VERIFY_COMMAND_BLOCKED'}",
                original_tokens=fget("count_tokens", count_tokens)(str(verify or "")),
                optimized_tokens=0,
                details={"cmd": str(verify or "")[:100], "reason": str(res.get("error") or "")}
            )
            return fget("_input_error", _input_error)(
                "apply_edits",
                str(res.get("error") or "verify command blocked"),
                fix="pass a safe project test command in `verify` or set verify='off'",
                example={"root": cwd, "edits": "<the same edits>", "verify": "off"},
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
            _ctx_win_re = re.compile(r"Context \(L(\d+)-L(\d+)\):")
            for failed in res.get("failed_files") or []:
                error = str(failed.get("error") or "")
                miss_kind = fget("_apply_edit_miss_kind", _apply_edit_miss_kind)(error)
                kinds.add(miss_kind)
                _f_rel = str(failed.get("path") or "").strip()
                if miss_kind == "json_parse" and _f_rel:
                    try:
                        from tokensafe.protocol_enforcement import record_apply_edit_json_parse_fail
                        _f_abs_jp = os.path.realpath(_f_rel if os.path.isabs(_f_rel) else os.path.join(cwd, _f_rel))
                        record_apply_edit_json_parse_fail(_f_abs_jp)
                    except Exception:
                        pass
                # Self-healing window registration: if the miss included a numbered
                # context window, allow an immediate targetless retry on those lines.
                for _m_win in (_ctx_win_re.finditer(error) if _f_rel else ()):
                    try:
                        _lo, _hi = int(_m_win.group(1)), int(_m_win.group(2))
                        _f_abs = os.path.realpath(_f_rel if os.path.isabs(_f_rel) else os.path.join(cwd, _f_rel))
                        fget("_remember_read_window", _remember_read_window)(_f_abs, _lo, _hi)
                    except Exception:
                        pass
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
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
                f"✔ Applied {res.get('applied_count', 0)} file(s); ✖ inline verify "
                f"{'timed out' if res['verify'].get('timed_out') else 'failed'} — edits kept "
                "(strict_verify=true rolls back on a red verify)."
            )
        elif verify_red and not edit_errors and res.get("rolled_back"):
            lines.append("✖ Inline verify failed — edits rolled back (strict_verify).")
        else:
            top_err = str(res.get("error") or "").strip()
            if top_err and not edit_errors:
                lines.append(f"✖ Batch edits failed: {top_err}")
            else:
                # The reasons follow once per file below: repeating the summary that
                # lists them too doubled every failure message.
                lines.append(
                    f"✖ Batch edits failed ({edit_errors} error(s))."
                    + (" 0 files modified." if not res.get("applied_files") else "")
                )
                if top_err and "0 files modified" not in top_err:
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
                _ver = str(f.get("version") or "")[:12]
                if _ver:
                    label = f"{label}, ver={_ver}"
                lines.append(f"  - `{f.get('path')}` ({label})")
                if f.get("autofixed"):
                    lines.append("  ↳ then reformatted by gofmt" if str(f.get("path")).endswith(".go")
                                 else "  ↳ then ruff sorted its imports and removed unused ones")
                for entry in f.get("relocated") or []:
                    # A unique target outside the declared range is applied, but the
                    # move is stated: the edit landed where the agent did not point.
                    lines.append(
                        f"  ↳ hunk #{entry.get('hunk')}: target was unique but lived on line "
                        f"{entry.get('actual_line')} (declared "
                        f"{entry.get('declared_start')}..{entry.get('declared_end')}); applied there."
                    )
                _ranges_done = f.get("range_hunks") or []
                if _ranges_done:
                    # A range hunk carries no target, so nothing else would say
                    # what it replaced: name the lines (v5.8.x).
                    _shown = ", ".join(
                        f"#{e.get('hunk')} {e.get('start_line')}"
                        + (f"-{e.get('end_line')}" if e.get("end_line") != e.get("start_line") else "")
                        for e in _ranges_done[:12])
                    _rest = f" (+{len(_ranges_done) - 12} more)" if len(_ranges_done) > 12 else ""
                    lines.append(f"  ↳ replaced by line range: {_shown}{_rest}")
                # A passed or skipped syntax check changes nothing for the caller.
                _syntax = f.get("syntax") if isinstance(f, dict) else None
                if isinstance(_syntax, dict) and _syntax.get("warning"):
                    lines.append(f"  ↳ syntax warning: {_syntax['warning']}")
        for note in scope_notes:
            lines.append(f"  ↳ {note}")
        for warning in res.get("warnings") or []:
            if isinstance(warning, dict) and warning.get("message"):
                if warning.get("code") == "STRING_REPLACEMENT" and (
                        multiline_fields or not _first_time("string_replacement", cwd)):
                    continue  # said once; the multi-line hint below covers the rest
                label = f"{warning.get('path')}: " if warning.get("path") else ""
                lines.append(f"  ↳ {label}{warning['message']}")
        if foreign_note:
            lines.append(foreign_note)

        # Explicitly disabled verification: name the project command the caller
        # chose not to run, once per session and root.
        verify_command = None
        verify_source = None
        if verify_off and not dry_run and applied_files and _first_time("verify_off", cwd):
            try:
                import shlex as _shlex
                from tokensafe.project_commands import resolve_for_files
                _resolved = resolve_for_files(cwd, "test", files=[str(f.get("path") or "") for f in applied_files])[0]
                _argv, verify_source = _resolved.argv, _resolved.source
            except Exception:
                _argv = None
            if _argv:
                verify_command = _shlex.join(_argv)
                _display = _shlex.join(_argv[:8]) + (f" (+{len(_argv) - 8} more)" if len(_argv) > 8 else "")
                lines.append(f"  ↳ verification skipped (verify='off'); project test command: {_display} [{verify_source}]")
            else:
                lines.append("  ↳ verification skipped (verify='off'); no project test command declared")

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
                status_sym = '✔ PASS (fresh, no re-run needed)' if v.get('passed') else '✖ FAIL'
                if v.get("timed_out"):
                    status_sym = '✖ TIMED OUT, no verdict'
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
            if v.get("failures"):
                _fails = [str(x) for x in v["failures"][:6]]
                _more = len(v["failures"]) - len(_fails)
                lines.append(
                    "  ↳ failed: " + ", ".join(_fails) + (f" (+{_more} more)" if _more > 0 else "")
                )
            if v.get('slow_seconds'):
                try:
                    tracker.record_event(
                        session_id=fget("_mcp_session_id", _mcp_session_id)(),
                        event_type='VERIFY_SLOW',
                        original_tokens=0,
                        optimized_tokens=0,
                        details={'seconds': v.get('slow_seconds')},
                    )
                except Exception as _ts_exc:
                    _ts_record_swallowed('mcp.edit_tools', _ts_exc)
            if verify_implicit and _first_time("verify_default", cwd):
                lines.append("  ↳ verify ran by default (verify='auto'); pass verify='off' to skip it")
            if v.get("output"):
                out_txt = str(v["output"])
                if len(out_txt) > 1800:
                    try:
                        from tokensafe.stash import stash_block
                        _vh, _ = stash_block(out_txt, source="inline_verify")
                    except Exception:
                        _vh = ""
                    _compacted, _was_cut = _compact_verify_output(out_txt, limit=1800)
                    note_h = f" (full output stashed as #{_vh}; run_helper(action='expand', hash='{_vh}'))" if _vh else ""
                    if _was_cut:
                        out_txt = f"{_compacted}\n... [compacted from {len(out_txt)} chars]{note_h}"
                lines.append("```text\n" + out_txt + "\n```")
            if v.get("error") and not v.get("timed_out"):
                lines.append(f"Error: {v['error']}")

        # Deterministic OUMV routing (skip CSS/docs/config/i18n) + static blast
        # radius + live oumv/verify for behavioral edits under verify='auto'.
        impact_backed = False
        oumv_supported = False
        oumv_route = "skip"
        oumv_verified_live = False
        live_verdicts: List[Dict[str, Any]] = []
        if res.get("edits_applied") and applied_files:
            try:
                from tokensafe.oumv_router import classify_edit
                hunks_by_path: Dict[str, Any] = {}
                for _e in (edits or []):
                    if isinstance(_e, dict) and _e.get("path"):
                        hunks_by_path[str(_e["path"])] = _e.get("hunks") or []
                for _item in applied_files[:10]:
                    _rel = str(_item.get("path") or "").strip()
                    if not _rel:
                        continue
                    _abs = _rel if os.path.isabs(_rel) else os.path.join(cwd, _rel)
                    _v = classify_edit(cwd, _abs, hunks=hunks_by_path.get(_rel))
                    live_verdicts.append(_v)
                    if _v["route"] != "skip":
                        oumv_supported = True
                    if _v["route"] == "live_eligible":
                        oumv_route = "live_eligible"
                    elif _v["route"] == "static" and oumv_route == "skip":
                        oumv_route = "static"
            except Exception:
                oumv_supported = False
            if not oumv_supported and not live_verdicts:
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
                    if oumv_supported:
                        oumv_route = "static"
                except Exception:
                    oumv_supported = False
        # Auto-live OUMV verify on behavioral edits (respects auto|attach|off & Solo+ policy).
        # guest/free edits never fail — live verify degrades cleanly to static with a notice.
        # It runs on what is left of this call: a report lost to the deadline costs
        # more than a live verdict the caller can ask for itself.
        _left = remaining()
        if (res.get("edits_applied") and applied_files and not dry_run and not verify_off
                and oumv_route == "live_eligible" and (_left is None or _left > 30.0)):
            try:
                from tokensafe import dev_supervisor, oumv_policy
                from tokensafe.oumv_gateway import OUMVGateway
                elig = [v for v in live_verdicts if v.get("route") == "live_eligible"]
                first = elig[0] if elig else None
                if first and first.get("repo_root"):
                    rt_root = first["repo_root"]
                    rt_pkg = first.get("pkg") or {}
                    rt_role = rt_pkg.get("role") or "auto"
                    rt_state = dev_supervisor.ensure_live_runtime(
                        rt_root, wait_sec=4.0, pkg=rt_pkg, target_role=rt_role,
                    )
                    if rt_state.get("state") == "live":
                        if oumv_policy.is_read_only():
                            lines.append(
                                "  ↳ OUMV Verify (live): ⚠ live verify requires Solo+ "
                                "(edit succeeded; static checks remain active)"
                            )
                        else:
                            v_target = ""
                            try:
                                _warm_rt = fget("GraphEngine", GraphEngine).get_cached(rt_root)
                                if _warm_rt is not None and rt_role == "backend":
                                    from tokensafe.review_router import _find_routes_for_files
                                    _rels = [v["rel_path"] for v in elig if v.get("repo_root") == rt_root and v.get("rel_path")]
                                    _routes = _find_routes_for_files(rt_root, _warm_rt, _rels[:3])
                                    if _routes:
                                        _r = _routes[0]
                                        v_target = f"{_r.get('verb') or 'GET'} {_r.get('route') or ''}".strip()
                            except Exception:
                                v_target = ""
                            if not v_target:
                                v_target = first.get("rel_path") or os.path.basename(str(applied_files[0].get("path") or ""))
                            if v_target:
                                vr = OUMVGateway.verify(
                                    target=v_target, runtime=rt_role, workspace_dir=rt_root,
                                )
                                if isinstance(vr, dict) and vr.get("mode") != "OFFLINE_STATIC_VERIFY":
                                    ok = vr.get("passed") is not False and not vr.get("error") and vr.get("status") not in ("failed", "unsupported")
                                    mark = "✔ PASS" if ok else "✖ FAIL"
                                    extra_bits: List[str] = []
                                    if vr.get("statusCode") is not None:
                                        extra_bits.append(f"HTTP {vr['statusCode']}")
                                    if vr.get("rolledBack") or vr.get("rollbackStatus"):
                                        extra_bits.append("rolledBack")
                                    if vr.get("reused"):
                                        extra_bits.append("reused · sha256")
                                    suffix = f" ({', '.join(extra_bits)})" if extra_bits else ""
                                    lines.append(f"\nOUMV Verify (live · {v_target}): {mark}{suffix}")
                                    oumv_verified_live = True
                                    if not vr.get("reused"):
                                        _first_rel = first.get("rel_path") or ""
                                        try:
                                            from tokensafe.verify_ledger import record_verification
                                            record_verification(
                                                rt_root,
                                                rel_path=_first_rel,
                                                target=v_target,
                                                passed=bool(ok),
                                                live=True,
                                                mode="live",
                                                role=str(rt_role),
                                                source="apply_edits",
                                                status="PASSED" if ok else "FAILED",
                                                status_code=vr.get("statusCode") if isinstance(vr.get("statusCode"), int) else None,
                                                rolled_back=bool(vr.get("rolledBack") or vr.get("rollbackStatus")),
                                            )
                                        except Exception as _exc:
                                            try:
                                                from tokensafe.error_telemetry import record_swallowed
                                                record_swallowed("edit_tools.verify_ledger", _exc)
                                            except Exception as _ts_exc:
                                                _ts_record_swallowed('mcp.edit_tools', _ts_exc)
                                        try:
                                            tracker.record_event(
                                                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                                                event_type="OUMV_VERIFIED",
                                                original_tokens=0,
                                                optimized_tokens=0,
                                                details={
                                                    "repo_root": os.path.realpath(os.path.abspath(rt_root)),
                                                    "file": _first_rel[:200],
                                                    "target": v_target[:160],
                                                    "passed": bool(ok),
                                                    "live": True,
                                                    "role": rt_role,
                                                },
                                            )
                                        except Exception as _exc:
                                            try:
                                                from tokensafe.error_telemetry import record_swallowed
                                                record_swallowed("edit_tools.record_verified", _exc)
                                            except Exception as _ts_exc:
                                                _ts_record_swallowed('mcp.edit_tools', _ts_exc)
                    elif rt_state.get("state") == "starting":
                        lines.append(
                            f"  ↳ OUMV Verify: ⏳ live runtime starting in background; "
                            f"run oumv(action='verify', target='{first.get('rel_path') or ''}') once ready"
                        )
            except Exception as _exc:
                if getattr(_exc, "code", None) == -32008:
                    # The dev server runs but no browser tab has the app open.
                    if _first_time("no_browser_tab", cwd):
                        lines.append("  ↳ OUMV Verify (live): not run, no browser tab has the app open")
                else:
                    try:
                        from tokensafe.error_telemetry import record_swallowed
                        record_swallowed("edit_tools.auto_live_verify", _exc)
                    except Exception as _ts_exc:
                        _ts_record_swallowed('mcp.edit_tools', _ts_exc)
        try:
            if res.get("edits_applied") and applied_files:
                warm = fget("GraphEngine", GraphEngine).get_cached(cwd)
                if warm is None and oumv_supported and cwd:
                    # Warm in the background so the next edit sees impact;
                    # never block this response on a cold crawl.
                    try:
                        fget("GraphEngine", GraphEngine).warm_async(cwd)
                    except Exception as _ts_exc:
                        _ts_record_swallowed('mcp.edit_tools', _ts_exc)
                if warm is not None:
                    code_applied = [
                        item for item in applied_files[:5]
                        if os.path.splitext(str(item.get("path") or ""))[1].lower() not in _NON_CODE_IMPACT_EXTS
                    ]
                    if code_applied:
                        session_id = fget("_mcp_session_id", _mcp_session_id)()
                        total_importers = 0
                        total_callers = 0
                        examples = []
                        for item in code_applied:
                            rel_file = str(item.get("path") or "").strip()
                            if not rel_file:
                                continue
                            summary = warm.get_file_impact_summary(rel_file, limit=3)
                            counts = summary.get("counts") or {}
                            total_importers += int(counts.get("importers") or 0)
                            total_callers += int(counts.get("callers") or 0)
                            examples.extend(summary.get("importers") or [])
                        dead: List[str] = []
                        for item in code_applied:
                            rel_file = str(item.get("path") or "")
                            before_syms = _pre_symbols.get(rel_file)
                            if rel_file and before_syms:
                                for name in warm.unreferenced_symbols(rel_file, before_syms)[:3]:
                                    if name not in dead:
                                        dead.append(name)
                        if total_importers > 0 or total_callers > 0 or dead:
                            parts = [f"{total_importers} importer(s)",
                                     f"{total_callers} static caller(s)"]
                            impact_line = f"  ↳ oumv impact (static): {', '.join(parts)}"
                            if dead:
                                impact_line += (f"; removed {', '.join(dead)}: 0 references "
                                                f"left (dead code candidate)")
                            if examples:
                                impact_line += f" — e.g. {', '.join(sorted(set(examples))[:3])}"
                            target_file = str(code_applied[0].get("path") or "").strip()
                            if target_file:
                                active_ws = fget("_workspace_root", _workspace_root)() or ""
                                ws_arg = ""
                                try:
                                    if cwd and (not active_ws or os.path.realpath(cwd) != os.path.realpath(active_ws)):
                                        ws_arg = f", workspace_dir='{cwd}'"
                                except Exception:
                                    ws_arg = ""
                                impact_line += (
                                    f"; full list: oumv(action='understand', query='impact', "
                                    f"target='{target_file}'{ws_arg})"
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
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.edit_tools', _ts_exc)

        # In-band teach: a payload that arrived as a multi-line JSON string
        # parsed this time, but the next one may not. The host rejects an
        # unparseable call before TokenSafe sees it, so the only durable fix
        # is the caller emitting arrays (or a target-less range hunk).
        if multiline_fields and _first_time("multiline", cwd):
            lines.append(
                f"\n↳ hint: {multiline_fields} hunk field(s) carried raw multi-line strings; "
                "prefer arrays of lines (with target or start_line+end_line; keep each hunk small) "
                "— a raw newline inside a JSON string can make the whole call unparseable before TokenSafe sees it."
            )
            try:
                tracker.record_event(
                    session_id=fget("_mcp_session_id", _mcp_session_id)(),
                    event_type="APPLY_EDITS_MULTILINE_STRING",
                    original_tokens=0,
                    optimized_tokens=0,
                    details={"fields": multiline_fields},
                )
            except Exception as _ts_exc:
                _ts_record_swallowed('mcp.edit_tools', _ts_exc)

        # Zero-schema-tax discovery: once per session, after a multi-file edit,
        # mention the pre-PR review gatekeeper.
        try:
            _applied_n = int(res.get("applied_count") or 0)
            _rsid = fget("_mcp_session_id", _mcp_session_id)() or ""
            if (
                not dry_run
                and _applied_n >= 3
                and _rsid not in _REVIEW_HINTED_SESSIONS
            ):
                if len(_REVIEW_HINTED_SESSIONS) > 128:
                    _REVIEW_HINTED_SESSIONS.clear()
                _REVIEW_HINTED_SESSIONS.add(_rsid)
                lines.append(
                    "\n↳ hint: 3+ files modified — run_helper(action='review') checks secrets, risk tier, and tests before PR."
                )
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.edit_tools', _ts_exc)

        if string_replacements:
            try:
                tracker.record_event(
                    session_id=fget("_mcp_session_id", _mcp_session_id)(),
                    event_type='STRING_REPLACEMENT',
                    original_tokens=0,
                    optimized_tokens=0,
                    details={'hunks': string_replacements},
                )
            except Exception as _ts_exc:
                _ts_record_swallowed('mcp.edit_tools', _ts_exc)
        out_msg = {"content": [{"type": "text", "text": "\n".join(lines)}]}
        if applied_files:
            # Flatten line-array hunks properly (str(list) counted Python repr
            # punctuation) and bound the estimated whole-file rewrite baseline
            # by the actual file sizes on disk instead of `edit_tokens * 8`.
            def _hunk_text(val: Any) -> str:
                if val is None:
                    return ""
                if isinstance(val, list):
                    return "\n".join(str(x) for x in val)
                return str(val)

            payload_text = "".join(
                _hunk_text(h.get("target")) + _hunk_text(h.get("replacement"))
                for e in (edits or []) if isinstance(e, dict)
                for h in (e.get("hunks") or []) if isinstance(h, dict)
            ) + "".join(
                _hunk_text(e.get("create")) for e in (edits or []) if isinstance(e, dict)
            )
            edit_tokens = fget("count_tokens", count_tokens)(payload_text)
            _cur_sid = fget("_mcp_session_id", _mcp_session_id)()
            # Auto-resolve prior repeat-edit failures for files that just applied cleanly.
            if not dry_run:
                try:
                    from tokensafe.mistakes import MistakesLedger
                    for _af in applied_files:
                        _rel_af = str(_af.get("path") or "")
                        if _rel_af:
                            MistakesLedger.resolve_file_failures(_rel_af, source_prefix=None, project_root=cwd, reason="apply_edits")
                except Exception as _ts_exc:
                    _ts_record_swallowed('mcp.edit_tools', _ts_exc)
            # Cap per-(session, file) estimated savings so repeated edits to the
            # same file do not re-credit its whole size on every call.
            total_file_tokens = 0
            per_file_alloc: List[Tuple[str, int]] = []
            for _af in applied_files:
                _rel_af = str(_af.get("path") or "")
                if not _rel_af or _af.get("is_create"):
                    continue
                _abs_af = _rel_af if os.path.isabs(_rel_af) else os.path.join(cwd, _rel_af)
                try:
                    _ft = max(0, os.path.getsize(_abs_af) // 4)
                    total_file_tokens += _ft
                    per_file_alloc.append((_abs_af, _ft))
                except OSError:
                    continue
            if len(per_file_alloc) == 1:
                orig_est = _cap_batch_edit_orig(_cur_sid, per_file_alloc[0][0], per_file_alloc[0][1], edit_tokens)
            elif per_file_alloc and total_file_tokens > 0:
                orig_est = edit_tokens
                for _abs_af, _ft in per_file_alloc:
                    _share = int(round(edit_tokens * (_ft / total_file_tokens)))
                    orig_est += max(0, _cap_batch_edit_orig(_cur_sid, _abs_af, _ft, _share) - _share)
            else:
                orig_est = edit_tokens
            tracker.record_event(
                session_id=_cur_sid,
                event_type="BATCH_EDIT",
                original_tokens=orig_est,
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
                    "oumv_informed": fget("_oumv_used_in_session", _oumv_used_in_session)(cwd),
                    "oumv_supported": oumv_supported,
                    "oumv_route": oumv_route,
                    "oumv_verified_live": oumv_verified_live,
                },
            )
        edits_kept_red_verify = bool(
            verify_red and not edit_errors and res.get("edits_applied") and not res.get("rolled_back")
        )
        # The edit landed: a red test verdict is a warning in the text, not an
        # MCP tool error. Marking it isError made hosts hide the applied-files
        # list and sent agents into re-applying an edit already on disk.
        if not res.get("success") and not edits_kept_red_verify:
            out_msg["isError"] = True
        return out_msg
    except Exception as e:
        return fget("_fallback_error", _fallback_error)("apply_edits", f"failed to execute batch edits: {e}")



def handle_edit_file_variants(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    from tokensafe.batch_editor import plan_delete_range, plan_move_range, plan_rename_symbol

    if name == "edit_file":
        file_path = str(args.get("path") or "").strip()
        hunks_in = args.get("hunks")
        if not file_path:
            return fget("_input_error", _input_error)(
                "edit_file", "missing required 'path'",
                fix="pass the file path, e.g. src/app.py",
                example={"path": "src/app.py", "hunks": [{"start_line": 10, "end_line": 12, "replacement": ["new line"]}]},
            )
        if not isinstance(hunks_in, list) or not hunks_in:
            return fget("_input_error", _input_error)(
                "edit_file", "missing required 'hunks' list",
                fix="pass a non-empty list of {target, replacement} or {start_line, end_line, replacement}",
                example={"path": "src/app.py", "hunks": [{"target": "old", "replacement": ["new"]}]},
            )
        # `path` stays out: apply_edits would read a top-level path as the
        # project directory (see _structural_edit_target).
        synthetic = {k: v for k, v in args.items() if k not in ("hunks", "path")}
        synthetic["edits"] = [{"path": file_path, "hunks": hunks_in}]
        result = get_dispatch_fn()("apply_edits", synthetic)
        # Hint to batch when multiple single-file edit_file calls target
        # different files in the same session/root within a short burst window.
        try:
            if isinstance(result, dict) and not result.get("isError"):
                import time as _time
                _sid = fget("_mcp_session_id", _mcp_session_id)() or ""
                _root_key = os.path.realpath(str(args.get("root") or args.get("cwd") or fget("_workspace_root", _workspace_root)() or ""))
                _key = (_sid, _root_key)
                _now = _time.monotonic()
                _prev = _RECENT_EDIT_FILE.get(_key)
                _RECENT_EDIT_FILE[_key] = (_now, file_path)
                if len(_RECENT_EDIT_FILE) > 128:
                    _RECENT_EDIT_FILE.clear()
                    _RECENT_EDIT_FILE[_key] = (_now, file_path)
                if _prev and (_now - _prev[0]) <= 20.0 and _prev[1] != file_path:
                    _content = result.get("content")
                    if isinstance(_content, list) and _content and isinstance(_content[0], dict):
                        _hint = "\n  ↳ hint: multiple single-file edit_file calls detected; batch them into one apply_edits(edits=[...]) call."
                        _txt = str(_content[0].get("text") or "")
                        if "batch them into one apply_edits" not in _txt:
                            _content[0]["text"] = _txt + _hint
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.edit_tools', _ts_exc)
        return result

    cwd, rel_path, abs_path, err_resp = fget("_structural_edit_target", _structural_edit_target)(name, args)
    if err_resp:
        return err_resp
    try:
        with open(abs_path, "rb") as fh:
            source_text = fh.read().decode("utf-8")
    except FileNotFoundError:
        return fget("_input_error", _input_error)(
            name, f"file not found: {rel_path}",
            fix="check the path relative to root",
            example={"root": fget("_workspace_root", _workspace_root)() or cwd, "path": rel_path},
        )
    except UnicodeDecodeError:
        return fget("_input_error", _input_error)(
            name, "file is not valid UTF-8",
            fix="convert it explicitly before editing; the editor never rewrites non-UTF-8 bytes",
        )
    except Exception as exc:
        return fget("_input_error", _input_error)(name, f"failed to read file: {exc}", fix="check the path and permissions")

    if name == "delete_range":
        hunks, plan_err = plan_delete_range(source_text, args.get("start"), args.get("end"))
    elif name == "move_range":
        hunks, plan_err = plan_move_range(source_text, args.get("from"), args.get("to"), args.get("dest"))
    else:
        hunks, plan_err = plan_rename_symbol(source_text, args.get("old"), args.get("new"))
    if plan_err:
        return fget("_input_error", _input_error)(
            name, plan_err,
            fix="check the line numbers/identifier, or use apply_edits for a free-form edit",
            example={"root": cwd, "path": rel_path},
        )

    # No blanket bypass here either. These planners produce line numbers from
    # the CURRENT file, which the caller does not necessarily have in
    # context: a line it never read is still refused unless it asks with
    # allow_unread_range (the flag is copied through from `args` below).
    synthetic = {
        "edits": [_planned_edit(rel_path, hunks, source_text, name == "rename_symbol")],
        "root": cwd,
    }
    for key in ("verify", "verify_timeout_sec", "strict_verify", "dry_run", "allow_unread_range"):
        if key in args:
            synthetic[key] = args[key]
    return get_dispatch_fn()("apply_edits", synthetic)


