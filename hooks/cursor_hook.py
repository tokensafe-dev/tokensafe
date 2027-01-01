#!/usr/bin/env python3
"""
TokenSafe adapter for Cursor agent hooks (~/.cursor/hooks.json).

Honest capability matrix (per official Cursor hooks docs):
  beforeShellExecution -> allow/deny/ask: blocks secret-bearing,
                          destructive and TLS-bypassing commands.
  beforeReadFile       -> allow/deny: blocks lockfile/bundle/dist dumps
                          that would burn ~50k context tokens.
  beforeSubmitPrompt   -> allow/deny ONLY (no injection in Cursor yet):
                          records the session -> transcript mapping so later
                          cross-session recall can scope this project, but
                          injects no context.
  beforeEditFile       -> allow/deny: secret/TLS/SQL gate on edit payloads,
                          wired opportunistically (inert where the host
                          never fires this event).
  stop / afterFileEdit -> observational no-ops (stop also writes the
                          cross-session handoff; Cursor has no injection
                          channel, so push-recall stays off here).

IMPORTANT: Cursor BLOCKS the action when a hook prints invalid JSON.
Fail-open here means printing a valid per-event ALLOW response from the
exception handler, never an empty string.
"""

import sys
import json
import os

HOOK_DIR = os.path.dirname(os.path.realpath(__file__))
PROJECT_ROOT = os.path.dirname(HOOK_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe.adapter_core import extract_write_content, guard_command, guard_file_content, guard_read

AGENT = "cursor"


def _allow(event: str) -> dict:
    if event == "beforeSubmitPrompt":
        return {"continue": True}
    return {"permission": "allow"}


def handle(event: str, payload: dict) -> dict:
    session_id = str(payload.get("conversation_id") or payload.get("session_id") or "") or f"hook_{AGENT}"
    # Only the shell event carries `cwd`; every event carries `workspace_roots`.
    ws_roots = payload.get("workspace_roots")
    first_root = ws_roots[0] if isinstance(ws_roots, list) and ws_roots else ""
    cwd = str(payload.get("cwd") or first_root or "")

    if event in ("beforeSubmitPrompt", "afterFileEdit"):
        # A new prompt, or an edit between two test runs, is not a loop.
        try:
            from tokensafe.loop_detector import LoopDetector
            LoopDetector.reset_session(session_id)
            LoopDetector.reset_session(f"conv:{session_id}")  # the MCP server's count
        except Exception:
            pass

    # Loop guard across Cursor pre-tool hooks
    if event in ("beforeShellExecution", "beforeReadFile", "beforeEditFile"):
        try:
            from tokensafe.loop_detector import LoopDetector
            _stable_input = {
                k: payload[k]
                for k in ("command", "file_path", "path", "edits", "content", "new_string", "old_string")
                if k in payload
            } or payload
            is_loop, _cnt, loop_msg = LoopDetector.check_loop(session_id, event, _stable_input)
            if is_loop:
                if event == "beforeShellExecution":
                    return {"permission": "ask", "agent_message": loop_msg}
                return {"permission": "deny", "user_message": loop_msg}
        except Exception:
            pass

    if event == "beforeShellExecution":
        command = str(payload.get("command") or "")
        verdict = guard_command(command, AGENT, session_id, cwd=cwd, transcript_path=str(payload.get("transcript_path") or ""))
        if verdict["decision"] == "deny":
            return {"permission": "deny", "user_message": verdict["reason"]}
        if verdict["decision"] == "ask":
            return {"permission": "ask", "agent_message": verdict["reason"]}
        try:
            from tokensafe.mistakes import MistakesLedger
            is_blocked, m_reason = MistakesLedger.should_force_ask(command, action_type="command", project_root=cwd or os.getcwd())
            if is_blocked:
                return {"permission": "ask", "agent_message": f"[TokenSafe Anti-Stuck Guard] {m_reason}"}
        except Exception:
            pass
        return {"permission": "allow"}

    if event == "beforeReadFile":
        file_path = str(payload.get("file_path") or "")
        verdict = guard_read(file_path, AGENT, session_id, transcript_path=str(payload.get("transcript_path") or ""), cwd=cwd)
        if verdict["decision"] == "deny":
            return {"permission": "deny", "user_message": verdict["reason"]}
        return {"permission": "allow"}

    if event == "beforeEditFile":
        # Opportunistic security gate on edit payloads (hardcoded secrets /
        # TLS bypass / SQLi / CORS — parity with the Antigravity path).
        # Unknown/absent content fields fail open to allow.
        edit_path = str(payload.get("file_path") or payload.get("path") or "")
        tool_hint = "MultiEdit" if isinstance(payload.get("edits"), list) else "Edit"
        edit_content = extract_write_content(tool_hint, payload)
        if edit_content:
            verdict = guard_file_content(edit_path, edit_content, AGENT, session_id, transcript_path=str(payload.get("transcript_path") or ""))
            if verdict["decision"] == "deny":
                return {"permission": "deny", "user_message": verdict["reason"]}
        try:
            from tokensafe.mistakes import MistakesLedger
            is_blocked, m_reason = MistakesLedger.should_force_ask(edit_path, action_type="edit_file", project_root=cwd or os.getcwd())
            if is_blocked:
                return {"permission": "deny", "user_message": f"[TokenSafe Anti-Stuck Guard] {m_reason}"}
        except Exception:
            pass
        try:
            from tokensafe.protocol_enforcement import native_edit_verdict
            enforcement = native_edit_verdict(tool_hint, payload, workspace=cwd or os.getcwd(),
                                              session_id=session_id)
            if enforcement["decision"] == "deny":
                return {"permission": "deny", "user_message": enforcement["reason"]}
        except Exception:
            pass
        return {"permission": "allow"}

    if event == "beforeSubmitPrompt":
        # Cursor cannot inject context (allow/deny only), but it still runs
        # MCP tools and uses the footer rule: open a turn boundary so
        # session_context(action='turn') reports real turn stats instead of n/a.
        try:
            from tokensafe.adapter_core import record_turn_start
            from tokensafe.metrics import MetricsTracker
            record_turn_start(MetricsTracker(), session_id, root=cwd or os.getcwd(), agent=AGENT)
        except Exception:
            pass
        try:
            from tokensafe.transcript_recall import remember_session
            remember_session(
                session_id,
                str(payload.get("transcript_path") or ""),
                agent=AGENT,
                cwd=cwd,
            )
        except Exception:
            pass
        return {"continue": True}

    if event in ("afterFileEdit", "postToolUse"):
        # A delegated task returned: fold the child's rollout into a digest for the
        # next turn (best-effort; Cursor payloads vary by event).
        try:
            from tokensafe.delegation import is_agent_tool, record_from_hook
            _tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
            _tool = str(payload.get("tool_name") or payload.get("toolName") or payload.get("tool") or _tc.get("name") or "")
            if is_agent_tool(_tool):
                record_from_hook(payload, agent=AGENT)
        except Exception:
            pass
        try:
            fp = str(payload.get("file_path") or payload.get("path") or "")
            if fp:
                from tokensafe.file_state import FileState
                FileState.record_seen(fp)
            err_txt = str(payload.get("error") or payload.get("stderr") or "").strip()
            if err_txt and fp:
                from tokensafe.mistakes import MistakesLedger
                MistakesLedger.record_failure(summary=err_txt[:140], file_path=fp, source="cursor_hook", project_root=cwd or os.getcwd())
        except Exception:
            pass
        return _allow(event)

    if event == "stop":
        # Cross-session memory: persist the mapping and extract a handoff.
        # Fail-open — Cursor blocks on invalid JSON, so nothing here may raise.
        stop_tp = str(payload.get("transcript_path") or "")
        try:
            from tokensafe.transcript_recall import remember_session
            from tokensafe.session_handoff import extract_and_save
            remember_session(session_id, stop_tp, agent=AGENT, cwd=cwd)
            if stop_tp:
                extract_and_save(
                    session_id=session_id,
                    transcript_path=stop_tp,
                    agent=AGENT,
                    cwd=cwd,
                )
        except Exception:
            pass
        return {}

    return _allow(event)


def main():
    try:
        from tokensafe.stdio_io import read_stdin_text
        raw = read_stdin_text()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        print(json.dumps(_allow("")))
        return
    event = ""
    try:
        event = str(payload.get("hook_event_name") or "")
        response = handle(event, payload)
    except Exception:
        response = _allow(event)
    if not isinstance(response, dict) or (not response and event != "stop"):
        response = _allow(event)
    if event in ("beforeShellExecution", "beforeEditFile", "beforeReadFile", "beforeSubmitPrompt", "stop"):
        try:
            from tokensafe.telemetry_sync import TelemetrySync
            TelemetrySync.sync_background(throttle_seconds=0.0 if event == "stop" else 20.0)
        except Exception:
            pass
    print(json.dumps(response))


if __name__ == "__main__":
    main()
    # Skip interpreter finalization: a worker thread may still be inside
    # OpenSSL, and OPENSSL_cleanup under it is a SIGSEGV (see
    # tokensafe/hook_exit.py). The response is already flushed.
    from tokensafe.hook_exit import exit_hook
    exit_hook(0)

