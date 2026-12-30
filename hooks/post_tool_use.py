#!/usr/bin/env python3
"""
Antigravity Lifecycle Hook: PostToolUse
Fires after tool execution.
1. Fulfills Antigravity PostToolUse contract by returning `{}`.
2. Triggers detached background telemetry sync if pending events exist.
"""

import os
import re
import sys
import json

import time

HOOK_DIR = os.path.dirname(os.path.realpath(__file__))
PROJECT_ROOT = os.path.dirname(HOOK_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

def _should_skip_fast() -> bool:
    if os.environ.get("TOKENSAFE_TELEMETRY_DISABLED", "").strip().lower() in ("1", "true", "yes"):
        return True
    try:
        data_dir = os.environ.get("TOKENSAFE_DATA_DIR") or os.path.join(os.path.expanduser("~"), ".tokensafe", "data")
        state_file = os.path.join(data_dir, "sync_state.json")
        if os.path.isfile(state_file):
            with open(state_file, "r", encoding="utf-8") as f:
                st = json.load(f)
            if isinstance(st, dict) and (time.time() - float(st.get("last_attempt_at", 0) or 0)) < 20.0:
                return True
    except Exception:
        pass
    return False

_EXIT_CODE_TEXT_RE = re.compile(r"(?:command exited with code|exit code)\s*[:=]?\s*(-?\d+)", re.IGNORECASE)
_RC_MARKER_RE = re.compile(r"__rc=(-?\d+)")
_PIPEFAIL_PREFIX_RE = re.compile(r"^\s*set\s+-o\s+pipefail\s*;\s*", re.IGNORECASE)
_RC_SUFFIX_RE = re.compile(r"""\s*;\s*echo\s+['"]?__rc=\$\?['"]?\s*$""")


def _exit_code_from_output(output: str):
    """The exit code a wrapper printed, or None when the text carries none.

    `tokensafe wrap` ends its output with "Command exited with code N"; the
    Antigravity hook payload has no exitCode field, so before this the text
    markers decided failure instead. Use the LAST match: an inner tool may print
    its own "exit code 1" while the outer wrapper exited 0.
    """
    text = str(output or "")
    # Prefer explicit `__rc=N` emitted by CommandSanitizer pipefail wrapper
    # so a passing wrapped pipeline (`__rc=0`) is never logged as exit 1.
    rc_matches = _RC_MARKER_RE.findall(text)
    if rc_matches:
        try:
            return int(rc_matches[-1])
        except (TypeError, ValueError):
            pass
    matches = _EXIT_CODE_TEXT_RE.findall(text)
    if not matches:
        return None
    try:
        return int(matches[-1])
    except (TypeError, ValueError):
        return None


def _command_failed(exit_code, output: str) -> bool:
    """Did the command fail? The return code is the source of truth.

    A host-reported exit code always wins; without one, a wrapper-printed
    "Command exited with code N" wins; only when neither exists does the text
    fallback apply. `tokensafe wrap` prints "✗ FAIL: 12 failed" for a nested
    runner and still exits 0 — those five rows in the 2026-12-16 logs were
    recorded as command failures although the details line said code 0.
    """
    if exit_code is not None:
        try:
            return int(exit_code) != 0
        except (TypeError, ValueError):
            raw = str(exit_code).strip().lower()
            return raw not in ("", "0", "ok", "none", "true")
    derived = _exit_code_from_output(output)
    if derived is not None:
        return derived != 0
    text = str(output or "")
    return len(text) > 20 and (
        "FAIL:" in text or "FAILED (" in text
        or "Traceback (most recent call last):" in text
    )


_TEST_RUNNER_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:(?:[A-Za-z_]\w*=\S+\s+)+|tokensafe\s+wrap\s+['\"]?(?:[A-Za-z_]\w*=\S+\s+)*)?(?:"
    r"pytest|py\.test|python3?\s+-m\s+(?:pytest|unittest)|"
    r"(?:npm|yarn|pnpm|bun)\s+(?:run\s+)?test\b|go\s+test\b|cargo\s+test\b|"
    r"vitest|jest|npx\s+(?:vitest|jest)|tokensafe\s+tests\b"
    r")", re.IGNORECASE)

_HOOK_CI_FAILURE_RE = re.compile(
    r"'CI'\s+is\s+not\s+recognized\s+as\s+an\s+internal\s+or\s+external\s+command",
    re.IGNORECASE,
)

_ERROR_LINE_RE = re.compile(
    r"(?:error|exception|traceback|fatal:|not recognized|cannot find|enoent|syntaxerror|failed|denied|refused|mismatch|missing\s+)",
    re.IGNORECASE,
)


def _is_test_runner_command(cmd: str) -> bool:
    """A failing test run is the normal edit->run->fix loop, not a dead-end.

    Recording it in the Anti-Stuck ledger injected last turn's failing
    pytest command into this turn's guard as if it were a dead-end.
    """
    return bool(_TEST_RUNNER_RE.search(str(cmd or "")))


def _is_hook_induced_ci_error(output: str) -> bool:
    """True when a Windows shell rejected a POSIX `CI=true` prefix injected by a hook."""
    return bool(_HOOK_CI_FAILURE_RE.search(str(output or "")))


def _failure_summary(cmd: str, exit_code, output: str) -> str:
    """One line that says which command died and what killed it.

    The guard that injects this later shows three lines total, so the line has to
    identify the dead-end by itself: `python3 - <<'PY' import subprocess, time`
    was neither a command one can recognize nor a reason to avoid anything. A
    heredoc is therefore labelled as a script and the last output line — where a
    shell error and a Python traceback both put their message — carries the why.
    """
    from tokensafe.mistakes import one_line

    cleaned_cmd = _RC_SUFFIX_RE.sub("", _PIPEFAIL_PREFIX_RE.sub("", str(cmd or "").strip())).strip()
    lines = [ln for ln in cleaned_cmd.splitlines() if ln.strip()]
    if len(lines) > 1:
        label = "multi-line script"
    else:
        flat = " ".join(lines[0].split()) if lines else ""
        # Shorten noisy `cd /abs/path/to/repo && <cmd>` to `<repo> && <cmd>`
        # so the failure hint names the command instead of path fragments.
        m_cd = re.match(r"""^cd\s+(?:['"])?([^;&'"]+)(?:['"])?\s*&&\s*(.+)$""", flat)
        if m_cd:
            repo_name = os.path.basename(m_cd.group(1).rstrip("/\\")) or m_cd.group(1)
            flat = f"{repo_name} && {m_cd.group(2)}"
        if len(flat) > 70:
            label = f"{flat[:44]}…{flat[-23:]}"
        else:
            label = one_line(flat, 70)
    _LS_ROW_RE = re.compile(r"^[d\-lcbps][rwx\-]{9}[@+.]?\s+\d+\s+")
    out_lines = [ln for ln in str(output or "").strip().splitlines() if ln.strip()]
    # Prefer a diagnostic line over a trailing separator like "---BUNNY/LOCAL PROCS---"
    # or raw directory listings (`ls -la` rows).
    err_lines = [ln for ln in out_lines if _ERROR_LINE_RE.search(ln) and not ln.strip().startswith("---") and not _LS_ROW_RE.match(ln.strip())]
    non_banner = [ln for ln in out_lines if not re.match(r"^[-=]{3,}.*[-=]{3,}$", ln.strip()) and not _LS_ROW_RE.match(ln.strip())]
    picked = err_lines[-1] if err_lines else (non_banner[-1] if non_banner else "")
    reason = one_line(picked, 70) if picked else ""
    summary = f"Command failed (exit {exit_code if exit_code is not None else 'err'}): {label}"
    if reason and reason.lower() not in label.lower():
        summary += f" — {reason}"
    return one_line(summary, 200)


def _payload_root(payload: dict) -> str:
    """Workspace folder from the hook payload, not the plugin/host app cwd."""
    try:
        from tokensafe.paths import pick_workspace_root
        raw = payload.get("workspacePaths")
        paths = raw if isinstance(raw, list) else []
        return pick_workspace_root(paths, str(payload.get("cwd") or ""))
    except Exception:
        return str(payload.get("cwd") or os.getcwd())


def main():
    raw = ""
    try:
        from tokensafe.stdio_io import read_stdin_text
        raw = read_stdin_text()
    except Exception:
        raw = ""

    # Stale-edit guard tracking: snapshot the on-disk hash of files the model
    # has just seen (read) or rewritten (write/edit). Tolerant payload parsing
    # — this one script serves Antigravity/ZCode (toolCall shape) and stays
    # harmless under CC-shaped payloads. Output contract is untouched: {}.
    try:
        payload = json.loads(raw) if raw.strip() else {}
        if isinstance(payload, dict):
            tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
            tool_name = str(tool_call.get("name") or payload.get("tool_name") or "")
            args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else (
                payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
            )
            eff_tool_name, eff_args = tool_name, args
            try:
                from tokensafe.host_session import normalize_mcp_call
                eff_tool_name, eff_args = normalize_mcp_call(tool_name, args)
            except Exception:
                pass

            # MCP protocol accounting: a successful TokenSafe MCP call proves the
            # server is reachable, so strict PreToolUse enforcement may keep
            # denying raw reads instead of degrading to advise.
            try:
                resp_obj = payload.get("toolResponse") or payload.get("tool_response") or {}
                call_failed = bool(payload.get("isError")) or (
                    isinstance(resp_obj, dict) and bool(resp_obj.get("isError") or resp_obj.get("error"))
                )
                if not call_failed:
                    from tokensafe.protocol_enforcement import note_mcp_tool_used
                    note_mcp_tool_used(
                        eff_tool_name,
                        session_id=str(payload.get("conversationId") or payload.get("conversation_id") or payload.get("session_id") or ""),
                        agent="antigravity",
                    )
            except Exception:
                pass

            # Hosts qualify MCP tools (mcp__tokensafe__smart_read_file); compare the
            # canonical tail or the tracking list never fires.
            try:
                from tokensafe.protocol_enforcement import normalize_mcp_tool
                mcp_tool = normalize_mcp_tool(eff_tool_name)
                track_tool = mcp_tool or eff_tool_name
            except Exception:
                mcp_tool = ""
                track_tool = eff_tool_name

            # One zero-value counter per HOST tool call: the footer's `steps` is
            # the turn's real work, not just the bound MCP TOOL_CALLs. MCP tools
            # are already counted by MCP_TOOL_USED, so they are skipped here
            # (counting both would double a TokenSafe call).
            if not mcp_tool:
                try:
                    from tokensafe.metrics import MetricsTracker
                    _host_conv = str(payload.get("conversationId") or payload.get("session_id") or "")
                    if _host_conv:
                        MetricsTracker().record_event(
                            session_id=_host_conv,
                            event_type="HOST_TOOL_CALL",
                            original_tokens=0,
                            optimized_tokens=0,
                            details={"tool": track_tool, "agent": "antigravity"},
                        )
                except Exception:
                    pass
            if track_tool in ("read_file", "view_file", "Read", "smart_read_file", "write_file",
                              "edit_file", "Write", "Edit", "MultiEdit", "replace_file_content",
                              "NotebookEdit"):
                tracked_path = ""
                for key in ("Path", "TargetFile", "path", "FilePath", "file_path", "notebook_path"):
                    val = eff_args.get(key)
                    if isinstance(val, str) and val.strip():
                        tracked_path = val
                        break
                if tracked_path:
                    if not os.path.isabs(tracked_path):
                        _base = str(eff_args.get("root") or eff_args.get("cwd") or _payload_root(payload) or "")
                        if _base:
                            _cand = os.path.join(_base, tracked_path)
                            if os.path.exists(_cand):
                                tracked_path = _cand
                    from tokensafe.file_state import FileState
                    _read_ranges = None
                    if not call_failed and track_tool in ("read_file", "view_file", "Read"):
                        try:
                            _s_raw = eff_args.get("StartLine") if eff_args.get("StartLine") is not None else eff_args.get("offset")
                            _e_raw = eff_args.get("EndLine")
                            if _e_raw is None and eff_args.get("limit") is not None:
                                _s0 = int(_s_raw) if _s_raw is not None else 1
                                _e_raw = _s0 + int(eff_args.get("limit")) - 1
                            if _s_raw is not None and _e_raw is not None:
                                _read_ranges = [(int(_s_raw), int(_e_raw))]
                            elif _s_raw is None and _e_raw is None and os.path.isfile(tracked_path):
                                with open(tracked_path, "r", encoding="utf-8", errors="replace") as _rf:
                                    _nlines = sum(1 for _ in _rf)
                                if _nlines > 0:
                                    _read_ranges = [(1, _nlines)]
                        except Exception:
                            _read_ranges = None
                    FileState.record_seen(tracked_path, ranges=_read_ranges)

            # A delegated task returned: fold the child's own rollout into a digest
            # for the next turn instead of letting the orchestrator re-read its
            # files (the largest measured leak in the burn audit).
            try:
                from tokensafe.delegation import is_agent_tool, record_from_hook
                if is_agent_tool(tool_name):
                    record_from_hook(payload, agent="antigravity")
            except Exception:
                pass
            if not call_failed and tool_name in ("invoke_subagent", "swarm", "Agent", "Task"):
                try:
                    _tr_sub = (
                        payload.get("toolResponse")
                        or payload.get("tool_result")
                        or payload.get("result")
                        or payload.get("response")
                    )
                    _sub_cids = []
                    if isinstance(_tr_sub, dict):
                        _cid_val = _tr_sub.get("conversationId") or _tr_sub.get("sessionId")
                        if isinstance(_cid_val, str) and _cid_val.strip():
                            _sub_cids.append(_cid_val.strip())
                        _tr_parts = [str(_tr_sub.get(k) or "") for k in ("output", "content", "text", "message")]
                        _tr_text = "\n".join(_tr_parts) + "\n" + json.dumps(_tr_sub)
                    else:
                        _tr_text = json.dumps(_tr_sub) if isinstance(_tr_sub, list) else str(_tr_sub or "")
                    for _m_cid in re.findall(r'\\?"conversationId\\?"\s*:\s*\\?"([0-9a-fA-F-]{8,64})\\?"', _tr_text):
                        if _m_cid not in _sub_cids:
                            _sub_cids.append(_m_cid)
                    if _sub_cids:
                        from tokensafe.session_budgets import mark_subagent as _mark_sub
                        _parent_id = str(payload.get("conversationId") or payload.get("sessionId") or "")
                        for _sc in _sub_cids:
                            _mark_sub(_sc, parent_id=_parent_id)
                except Exception:
                    pass

            # Auto-resolve file-bound mistakes after a successful native edit/write
            if not call_failed and tool_name in (
                "Edit", "Write", "MultiEdit", "edit_file", "write_file",
                "replace_file_content", "multi_replace_file_content", "write_to_file",
            ):
                _edited_path = args.get("Path") or args.get("path") or args.get("TargetFile") or args.get("file_path") or ""
                if _edited_path:
                    try:
                        from tokensafe.mistakes import MistakesLedger
                        MistakesLedger.resolve_file_failures(
                            str(_edited_path), source_prefix=None, project_root=_payload_root(payload), reason="native_edit"
                        )
                    except Exception:
                        pass

            # Anti-Stuck Failure Tracking: record command or test failure
            if tool_name in ("run_command", "Bash", "ExecuteCommand", "terminal"):
                tool_res = (
                    payload.get("toolResponse")
                    or payload.get("tool_result")
                    or payload.get("result")
                    or payload.get("response")
                    or {}
                )
                exit_code = None
                output_str = ""
                if isinstance(tool_res, dict):
                    exit_code = tool_res.get("exitCode") if "exitCode" in tool_res else tool_res.get("exit_code")
                    output_str = str(tool_res.get("output") or tool_res.get("error") or tool_res.get("stderr") or "")
                elif isinstance(tool_res, str):
                    output_str = tool_res

                cmd = str(args.get("CommandLine") or args.get("command") or "")
                if exit_code is None:
                    # No exitCode in the payload: the wrapper's own "Command
                    # exited with code N" line is the return code, and it also
                    # gives the summary the right number instead of "err".
                    derived = _exit_code_from_output(output_str)
                    if derived is not None:
                        exit_code = derived
                is_failed = _command_failed(exit_code, output_str)

                if (
                    is_failed
                    and cmd
                    and not (exit_code is not None and _is_test_runner_command(cmd))
                    and not _is_hook_induced_ci_error(output_str)
                ):
                    try:
                        from tokensafe.mistakes import MistakesLedger
                        hook_cwd = _payload_root(payload)
                        summary = _failure_summary(cmd, exit_code, output_str)
                        _is_sub = bool(payload.get("parentConversationId") or payload.get("isSubagent"))
                        if _is_sub and not summary.startswith("[subagent]"):
                            summary = f"[subagent] {summary}"
                        MistakesLedger.record_failure(
                            summary=summary,
                            source="subagent_command_failure" if _is_sub else "command_failure",
                            # The summary is what gets injected; the command itself
                            # would otherwise be lost for a heredoc.
                            details=f"$ {cmd[:300]}\n{output_str[:300]}",
                            project_root=hook_cwd,
                            command=cmd,
                        )
                    except Exception:
                        pass

                # Known-good commands: remember what actually passed here & close matching failures.
                if cmd:
                    try:
                        from tokensafe.project_memory import ProjectMemory
                        hook_cwd = _payload_root(payload)
                        try:
                            eff_rc = int(exit_code) if exit_code is not None else (1 if is_failed else 0)
                        except (TypeError, ValueError):
                            eff_rc = 1 if is_failed else 0
                        ProjectMemory(hook_cwd).record_command(
                            cmd,
                            cwd=hook_cwd,
                            exit_code=eff_rc,
                        )
                        if eff_rc == 0 and not is_failed:
                            from tokensafe.mistakes import MistakesLedger
                            MistakesLedger.resolve_command_failures(cmd, project_root=hook_cwd)
                    except Exception:
                        pass
    except Exception:
        pass

    # Non-blocking telemetry sync trigger (detached background process)
    if not _should_skip_fast():
        try:
            from tokensafe.telemetry_sync import TelemetrySync
            TelemetrySync.sync_background(throttle_seconds=20.0)
        except Exception:
            pass

    # PostToolUse contract expects an empty JSON object {}
    print(json.dumps({}))

if __name__ == "__main__":
    main()
    # Skip interpreter finalization: a worker thread may still be inside
    # OpenSSL, and OPENSSL_cleanup under it is a SIGSEGV (see
    # tokensafe/hook_exit.py). The response is already flushed.
    from tokensafe.hook_exit import exit_hook
    exit_hook(0)

