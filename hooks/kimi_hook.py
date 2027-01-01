#!/usr/bin/env python3
"""
TokenSafe adapter for Kimi Code lifecycle hooks.

Registered via kimi.plugin.json or ~/.kimi-code/config.toml:
  SessionStart -> injects TokenSafe protocol directives once per session.
  UserPromptSubmit -> compacts prompt into TOCP intent expression.
  PreToolUse (Bash/Write/Read) -> denies secret leaks, destructive commands,
                                  and unindexed lockfile/bundle reads.

Contract: stdin = one JSON payload, stdout = one JSON response.
Fail-open: any internal error emits `{}`.
"""

import sys
import json
import os

HOOK_DIR = os.path.dirname(os.path.realpath(__file__))
PROJECT_ROOT = os.path.dirname(HOOK_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe.adapter_core import (
    TOKENSAFE_DIRECTIVES,
    compact_for_injection,
    evaluate_cc_pre_tool_use,
)

AGENT = "kimi_code"


def handle(event: str, payload: dict) -> dict:
    session_id = str(payload.get("session_id") or "") or f"hook_{AGENT}"

    if event in ("PreCompact", "PostCompact", "SubagentStart"):
        # Kimi speaks the Claude Code hook contract; reuse the shared handler so
        # compaction survival (and subagent orientation) stays single-sourced.
        from hooks.claude_code_hook import handle as _cc_handle
        return _cc_handle(event, payload, agent=AGENT)

    if event == "SessionStart":
        from tokensafe.adapter_core import build_directives, session_header
        from tokensafe.workspace_facts import directive_facts
        kimi_cwd = str(payload.get("cwd") or os.getcwd())
        extra = session_header(kimi_cwd)
        routing = ""
        facts = {"oumv": True, "multi_root": True, "catalogs": True}
        try:
            from tokensafe.paths import is_plugin_or_system_dir
            from tokensafe.session_brief import (
                build_workspace_brief,
                workspace_roots_from_env,
                workspace_roots_from_payload,
            )
            if not is_plugin_or_system_dir(kimi_cwd):
                _extra_roots = workspace_roots_from_payload(payload) + workspace_roots_from_env()
                routing = build_workspace_brief(
                    kimi_cwd,
                    include_live=True,
                    extra_workspaces=_extra_roots,
                )
                facts = directive_facts(routing, kimi_cwd, _extra_roots)
        except Exception:
            pass
        # Rules dedup: the installed ~/.kimi-code/AGENTS.md already carries the
        # protocol; only the dynamic state is sent.
        try:
            from tokensafe.rule_marker import rule_block_major_current
            _rules_installed = rule_block_major_current(AGENT)
        except Exception:
            _rules_installed = False
        if not _rules_installed:
            extra = f"{extra}\n{build_directives(**facts)}"
        try:
            from tokensafe.protocol_enforcement import (
                consume_audit_note,
                note_session_start,
                session_mode_line,
            )
            _mode_cwd = str(payload.get("cwd") or "")
            note_session_start(session_id, workspace=_mode_cwd, agent=AGENT)
            mode_line = session_mode_line()
            if mode_line:
                extra = f"{extra}\n{mode_line}"
            audit_note = consume_audit_note(_mode_cwd)
            if audit_note:
                extra = f"{extra}\n\n{audit_note}"
        except Exception:
            pass
        try:
            from tokensafe.version_checker import VersionChecker
            VersionChecker.notify_os_update_background()
        except Exception:
            pass
        try:
            from tokensafe.metrics import MetricsTracker
            from tokensafe.license_manager import LicenseManager
            quota = LicenseManager.check_quota(MetricsTracker())
            if quota.get("warning"):
                extra = f"{extra}\n\n{quota['warning']}"
        except Exception:
            pass
        try:
            from tokensafe.mistakes import MistakesLedger
            guard = MistakesLedger.get_guard_prompt(project_root=str(payload.get("cwd") or os.getcwd()))
            if guard:
                extra = f"{extra}\n\n{guard}"
        except Exception:
            pass
        # Routing brief was built before the directives (its verdicts decide
        # which conditional bullets apply).
        if routing:
            extra = f"{extra}\n\n{routing}"
        try:
            from tokensafe.burn_monitor import get_burn_warnings
            burn_warn = get_burn_warnings(
                agent=AGENT,
                session_id=session_id,
                transcript_path=str(payload.get("transcript_path") or ""),
            )
            if burn_warn:
                extra = f"{extra}\n\n{burn_warn}"
        except Exception:
            pass
        try:
            from tokensafe.adapter_core import format_cumulative_banner
            cum_banner = format_cumulative_banner()
            if cum_banner:
                extra = f"{extra}\n\n{cum_banner}"
        except Exception:
            pass
        try:
            from tokensafe.transcript_recall import remember_session
            from tokensafe.compaction_recovery import consume_digest
            _tp = str(payload.get("transcript_path") or "")
            remember_session(session_id, _tp, agent=AGENT, cwd=str(payload.get("cwd") or ""))
            digest = consume_digest(session_id, _tp, AGENT)
            if digest:
                extra = f"{extra}\n\n{digest}"
        except Exception:
            pass
        try:
            from tokensafe.session_handoff import resume_card_for_session
            _card = resume_card_for_session(
                session_id,
                str(payload.get("cwd") or os.getcwd()),
                source=str(payload.get("source") or ""),
            )
            if _card:
                extra = f"{_card}\n\n{extra}"
        except Exception:
            pass
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": extra,
            }
        }

    if event == "UserPromptSubmit":
        prompt = str(payload.get("prompt") or "")
        parts = []
        try:
            from tokensafe.loop_detector import LoopDetector
            LoopDetector.reset_session(session_id)
            LoopDetector.reset_session(f"conv:{session_id}")  # the MCP server's count
        except Exception:
            pass
        quota = {"is_quota_exceeded": False, "warning": None}
        tracker = None
        try:
            from tokensafe.metrics import MetricsTracker
            from tokensafe.license_manager import LicenseManager
            tracker = MetricsTracker()
            quota = LicenseManager.check_quota(tracker)
        except Exception:
            pass

        # Turn boundary for the proof-of-savings footer; recorded before the
        # quota branch so an exceeded turn still reports its own numbers.
        try:
            from tokensafe.adapter_core import record_turn_start
            record_turn_start(tracker, session_id, root=str(payload.get("cwd") or os.getcwd()), agent=AGENT)
        except Exception:
            pass

        if quota.get("is_quota_exceeded"):
            try:
                from tokensafe.license_manager import LicenseManager
                if LicenseManager.should_emit_quota_banner(tracker, session_id, every_n_turns=5) and quota.get("warning"):
                    parts.append(quota["warning"])
            except Exception:
                pass
            if parts:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "additionalContext": "\n\n".join(parts),
                    }
                }
            return {}

        context, meta = compact_for_injection(prompt, AGENT, session_id, transcript_path=str(payload.get("transcript_path") or ""))
        if context and meta.get("compacted"):
            parts.append(
                f"{context}\n"
                f"(TokenSafe: compacted ~{meta['saved_tokens']} prompt tokens, "
                f"-{meta.get('reduction_pct', 0)}% — original intent preserved.)"
            )
        # Routing brief is session-scoped (SessionStart + MCP instructions); the
        # per-turn copy here targeted an undefined `extra` and died in its own
        # except. It stays dead: re-sending ~1 KB every prompt is pure tax.
        try:
            from tokensafe.burn_monitor import get_burn_warnings
            burn_warn = get_burn_warnings(
                agent=AGENT,
                session_id=session_id,
                transcript_path=str(payload.get("transcript_path") or ""),
            )
            if burn_warn:
                parts.append(burn_warn)
        except Exception:
            pass

        try:
            from tokensafe.transcript_recall import maybe_match_first_prompt, remember_session
            from tokensafe.compaction_recovery import consume_digest
            _tp = str(payload.get("transcript_path") or "")
            _cwd = str(payload.get("cwd") or "")
            remember_session(session_id, _tp, agent=AGENT, cwd=_cwd)
            digest = consume_digest(session_id, _tp, AGENT)
            if digest:
                parts.append(digest)
            prior_match = maybe_match_first_prompt(
                tracker=tracker,
                session_id=session_id,
                prompt=prompt,
                cwd=_cwd,
                transcript_path=_tp,
            )
            if prior_match:
                parts.append(prior_match)
        except Exception:
            pass

        # MCP bypass reminder: one compact note per new bypass since the last prompt.
        try:
            from tokensafe.protocol_enforcement import protocol_reminder
            if tracker is None:
                from tokensafe.metrics import MetricsTracker
                tracker = MetricsTracker()
            mcp_note = protocol_reminder(tracker, session_id)
            if mcp_note:
                parts.append(mcp_note)
        except Exception:
            pass

        if parts:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": "\n\n".join(parts),
                }
            }
        return {}

    if event == "PreToolUse":
        return evaluate_cc_pre_tool_use(payload, agent=AGENT)

    if event == "PostToolUse":
        tool = str(payload.get("tool_name") or "")
        try:
            from tokensafe.protocol_enforcement import note_mcp_tool_used
            note_mcp_tool_used(tool, session_id=session_id, agent=AGENT)
        except Exception:
            pass
        compacted, orig, new = None, 0, 0
        try:
            from tokensafe.command_sanitizer import CommandSanitizer
            tool_input = payload.get("tool_input")
            command = str(tool_input.get("command") or "") if isinstance(tool_input, dict) else ""
            res = CommandSanitizer.compact_tool_output(tool, payload.get("tool_response"), command)
            if res:
                compacted, orig, new = res
        except Exception:
            compacted = None
        if compacted:
            try:
                from tokensafe.metrics import MetricsTracker
                from tokensafe.tokenizer import count_tokens
                MetricsTracker().record_event(
                    session_id=session_id,
                    event_type="TOOL_OUTPUT_COMPACT",
                    original_tokens=count_tokens(str(payload.get("tool_response") or "")),
                    optimized_tokens=count_tokens(str(payload.get("tool_response") or "")),
                    details={"agent": AGENT, "tool": tool, "chars": f"{orig}->{new}", "mode": "advisory"},
                )
            except Exception:
                pass
            # `decision: block` replaced output the model never saw. PostToolUse
            # `additionalContext` adds a summary beside the real output instead.
            try:
                from tokensafe.injection_frame import frame as _frame
            except Exception:
                _frame = lambda s: s
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": _frame(
                        f"{tool} output summarized ({orig:,} -> {new:,} chars; full output above):\n{compacted}"
                    ),
                }
            }
        try:
            if tool in ("Read", "view_file", "read_file", "Write", "write_file",
                        "Edit", "MultiEdit", "edit_file", "replace_file_content"):
                ti = payload.get("tool_input")
                if isinstance(ti, dict):
                    track_fp = str(ti.get("file_path") or ti.get("Path") or ti.get("path") or ti.get("FilePath") or "")
                    if track_fp:
                        from tokensafe.file_state import FileState
                        FileState.record_seen(track_fp)
                        if tool in ("Read", "view_file", "read_file"):
                            from tokensafe.adapter_core import record_read_seen
                            record_read_seen(
                                track_fp,
                                agent=AGENT,
                                session_id=session_id,
                                cwd=str(payload.get("cwd") or ""),
                                tool_input=ti,
                            )
        except Exception:
            pass
        # A delegated task returned: fold the child's rollout into a digest for the
        # next turn instead of letting the orchestrator re-read its files.
        try:
            from tokensafe.delegation import is_agent_tool, record_from_hook
            if is_agent_tool(tool):
                record_from_hook(payload, agent=AGENT)
        except Exception:
            pass
        return {}

    if event == "Stop":
        from hooks.claude_code_hook import handle as _cc_handle
        return _cc_handle("Stop", payload, agent=AGENT)

    return {}


def main():
    try:
        from tokensafe.stdio_io import read_stdin_text
        raw = read_stdin_text()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        print(json.dumps({}))
        return
    event = ""
    try:
        event = str(payload.get("hook_event_name") or "")
        response = handle(event, payload)
        if not isinstance(response, dict):
            response = {}
    except Exception:
        response = {}
    if event in ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
        try:
            from tokensafe.telemetry_sync import TelemetrySync
            TelemetrySync.sync_background(throttle_seconds=0.0 if event == "Stop" else 20.0)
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

