#!/usr/bin/env python3
"""
Antigravity Lifecycle Hook: Stop
Fires when the execution loop terminates (hooks.md: payload carries
terminationReason and fullyIdle). Minimal, loop-safe epilogue:

1. fullyIdle → final cloud telemetry flush + metrics retention prune,
   once per session instead of on every PostToolUse.
2. terminationReason == MAX_TOKEN_BUDGET_EXCEEDED → a single 'continue'
   nudge suggesting compaction, guarded by a one-shot metrics event so the
   hook can never ping-pong the loop (mirrors the BUDGET_WARNING dedup).

Any other reason returns {} (allow stop). PostInvocation/force_continue is
deliberately not used — continuation loops need a real use case first.
"""

import sys
import os
import json

HOOK_DIR = os.path.dirname(os.path.realpath(__file__))
PROJECT_ROOT = os.path.dirname(HOOK_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

BUDGET_NUDGE_EVENT = "STOP_BUDGET_NUDGE"

BUDGET_NUDGE_REASON = (
    "[TokenSafe] Context budget exceeded for this session. Before continuing, "
    "reclaim context: summarize the state so far, avoid re-reading files "
    "(use 'tokensafe:smart_read_file' with a symbol), and keep the next step small."
)


def main():
    try:
        from tokensafe.stdio_io import read_stdin_text
        raw_input = read_stdin_text()
        if not raw_input.strip():
            print(json.dumps({}))
            return
        payload = json.loads(raw_input)
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        print(json.dumps({}))
        return

    conversation_id = str(payload.get("conversationId") or "default_session")
    termination_reason = str(payload.get("terminationReason") or "")
    fully_idle = bool(payload.get("fullyIdle", False))

    response = {}

    try:
        from tokensafe.metrics import MetricsTracker
        tracker = MetricsTracker()

        # 1. Turn-end / idle epilogue: cloud sync + idle retention prune.
        try:
            from tokensafe.telemetry_sync import TelemetrySync
            TelemetrySync.sync_background(throttle_seconds=0.0 if fully_idle else 15.0)
        except Exception:
            pass
        if fully_idle:
            try:
                tracker.prune()
            except Exception:
                pass

        # 1b. MCP protocol audit: code was read/edited raw and no TokenSafe MCP
        # tool was ever called. Metrics event + a one-shot note consumed by the
        # next SessionStart (never a "continue" — that would loop the session).
        raw_ws = payload.get("workspacePaths")
        workspace = (
            str(raw_ws[0]) if isinstance(raw_ws, list) and raw_ws
            else str(payload.get("cwd") or "")
        )
        try:
            from tokensafe.protocol_enforcement import audit_session, write_audit_note
            summary = audit_session(tracker, conversation_id, workspace)
            if summary:
                write_audit_note(workspace, summary)
        except Exception:
            pass

        # 1c. Cross-session handoff extraction on idle/turn end.
        stop_tp = str(payload.get("transcriptPath") or payload.get("transcript_path") or "")
        try:
            if stop_tp and (fully_idle or termination_reason):
                from tokensafe.session_handoff import extract_and_save
                extract_and_save(
                    session_id=conversation_id,
                    transcript_path=stop_tp,
                    agent="antigravity",
                    cwd=workspace,
                )
        except Exception:
            pass

        # 1d. Incremental usage ledger: reads only the bytes appended since the
        # last Stop. Its prompt-shrink detector arms the one-shot compaction
        # recovery marker, and this hook is Antigravity's only Stop signal —
        # without this call the context-drop fallback could never fire there.
        try:
            if stop_tp:
                from tokensafe.usage_ledger import update_from_transcript
                update_from_transcript(stop_tp, "antigravity", conversation_id, tracker=tracker)
        except Exception:
            pass

        # 2. One-shot continuation nudge on token-budget exhaustion.
        if termination_reason == "MAX_TOKEN_BUDGET_EXCEEDED":
            already = tracker.get_last_event(conversation_id, BUDGET_NUDGE_EVENT)
            if not already:
                tracker.record_event(
                    session_id=conversation_id,
                    event_type=BUDGET_NUDGE_EVENT,
                    original_tokens=0,
                    optimized_tokens=0,
                    details={"terminationReason": termination_reason},
                )
                response = {"decision": "continue", "reason": BUDGET_NUDGE_REASON}

        if response.get("decision") != "continue":
            # Close the turn only on a final stop. Antigravity also stops while
            # it waits for a background task and on the budget nudge; a
            # TURN_END there split one user turn into several footer windows
            # (the footer then said "no TokenSafe calls this turn").
            final_stop = fully_idle or bool(
                termination_reason
                and termination_reason not in ("NO_TOOL_CALL", "MAX_TOKEN_BUDGET_EXCEEDED")
            )
            if final_stop:
                turn_events = tracker.get_last_events(conversation_id, ("TURN_START", "TURN_END"))
                last_start = turn_events.get("TURN_START")
                last_end = turn_events.get("TURN_END")
                if last_start and not (
                    last_end and int(last_end.get("id", 0) or 0) > int(last_start.get("id", 0) or 0)
                ):
                    # Footer audit: the final answer is authoritative. A served
                    # footer that was never printed is still missing, and the
                    # audit runs once per turn id instead of once per LLM step.
                    final_text = str(
                        payload.get("lastAssistantMessage")
                        or payload.get("lastModelResponse")
                        or payload.get("finalMessage")
                        or ""
                    )
                    if not final_text:
                        try:
                            from tokensafe.protocol_enforcement import last_assistant_text
                            final_text = last_assistant_text(
                                conversation_id,
                                str(payload.get("transcriptPath")
                                    or payload.get("transcript_path") or ""),
                            )
                        except Exception:
                            final_text = ""
                    try:
                        from tokensafe.protocol_enforcement import audit_footer
                        audit_footer(tracker, conversation_id, final_text=final_text or None)
                    except Exception:
                        pass
                    try:
                        from tokensafe.adapter_core import record_turn_end
                        record_turn_end(
                            tracker,
                            conversation_id,
                            agent="antigravity",
                            terminationReason=termination_reason or None,
                            fullyIdle=fully_idle,
                        )
                    except Exception:
                        pass
                    try:
                        from tokensafe.host_session import clear_conversation
                        clear_conversation(conversation_id)
                    except Exception:
                        pass
                    try:
                        _tp = str(payload.get("transcriptPath") or payload.get("transcript_path") or "")
                        _ws_cap = str(workspace or payload.get("cwd") or "")
                        if _tp and os.path.isfile(_tp):
                            from tokensafe.session_handoff import compile_resume_capsule
                            compile_resume_capsule(_tp, _ws_cap, session_id=conversation_id, agent="antigravity")
                    except Exception:
                        pass
                    try:
                        tracker.run_maintenance(tracker.db_path)
                    except Exception:
                        pass
    except Exception:
        response = {}

    print(json.dumps(response))


if __name__ == "__main__":
    main()
    # Skip interpreter finalization: a worker thread may still be inside
    # OpenSSL, and OPENSSL_cleanup under it is a SIGSEGV (see
    # tokensafe/hook_exit.py). The response is already flushed.
    from tokensafe.hook_exit import exit_hook
    exit_hook(0)

