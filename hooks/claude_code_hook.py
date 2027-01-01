#!/usr/bin/env python3
"""
TokenSafe adapter for Claude Code lifecycle hooks.

Registered via ~/.claude/settings.json:
  UserPromptSubmit -> compacts the prompt and INJECTS the TOCP form as
                     additionalContext (verified inject point in the
                     official Claude Code hooks schema).
  PreToolUse (Bash) -> denies secret-bearing / destructive commands,
                     asks on TLS-verification bypasses.

Contract: stdin = one JSON payload, stdout = one JSON response.
Fail-open: any internal error emits `{}` (Claude treats empty stdout as allow).
"""

import sys
import json
import os

HOOK_DIR = os.path.dirname(os.path.realpath(__file__))
PROJECT_ROOT = os.path.dirname(HOOK_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

AGENT = "claude_code"

# Heavy subsystems are imported per event, not at module load: a SessionStart or
# compaction hook must not pay for the guard/metrics/loop-detector stack (§6).


def _context_window(payload: dict, session_id: str, transcript_path: str) -> tuple:
    """(key, transcript) of the context window an event belongs to.

    A subagent's events carry the parent's session_id and transcript_path. Without
    its own key, a compacting subagent handed its restore card to the parent's
    next prompt, and read the parent's goal instead of its own task.
    """
    if not payload.get("agent_id"):
        return session_id, transcript_path
    from tokensafe.adapter_core import context_window_id
    window_id = context_window_id(payload, session_id)
    if window_id == session_id:
        return session_id, transcript_path
    agent_id = str(payload["agent_id"])
    own = os.path.join(os.path.splitext(transcript_path)[0], "subagents", f"agent-{os.path.basename(agent_id)}.jsonl")
    return window_id, own if os.path.isfile(own) else transcript_path


def _restore_card(window_id: str, transcript_path: str, agent: str):
    """The one-shot restore card, when this window was compacted."""
    from tokensafe.compaction_recovery import consume_digest, read_pending
    if agent == AGENT:
        # Claude Code announces every compaction. Guessing from the transcript or
        # from a smaller prompt sent the card twice, or with no compaction at all.
        marker = read_pending(window_id)
        if not marker or marker.get("reason") == "context_drop":
            return None
    return consume_digest(window_id, transcript_path, agent)


def handle(event: str, payload: dict, agent: str = AGENT) -> dict:
    session_id = str(payload.get("session_id") or "") or f"hook_{agent}"
    transcript_path = str(payload.get("transcript_path") or "")
    window_id, window_transcript = _context_window(payload, session_id, transcript_path)

    if event == "PreCompact":
        # Arm the one-shot digest while the pre-compaction turns still exist.
        try:
            from tokensafe.transcript_recall import remember_session
            from tokensafe.compaction_recovery import mark_pending
            from tokensafe.session_handoff import extract_and_save
            cwd_val = str(payload.get("cwd") or "")
            remember_session(window_id, window_transcript, agent=agent, cwd=cwd_val)
            mark_pending(window_id, window_transcript, agent=agent, reason=str(payload.get("trigger") or "pre_compact"))
            extract_and_save(session_id, transcript_path, agent=agent, cwd=cwd_val)
        except Exception:
            pass
        return {}

    if event == "PostCompact":
        # The host already rewrote the prompt; hand the model the pointers it
        # would otherwise reconstruct by re-reading files.
        try:
            from tokensafe.transcript_recall import remember_session
            remember_session(window_id, window_transcript, agent=agent, cwd=str(payload.get("cwd") or ""))
            digest = _restore_card(window_id, window_transcript, agent)
            if digest:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PostCompact",
                        "additionalContext": digest,
                    }
                }
        except Exception:
            pass
        return {}

    if event == "SubagentStart":
        # Parity for delegated work: a subagent is a fresh context window, so it
        # gets the short orientation a SessionStart gets (resume card + dead
        # ends + provenance), without the full project banner that would eat
        # the subagent's budget before it reads anything.
        try:
            # Its tool calls are bound to its own window, so it needs its own turn.
            if window_id != session_id:
                try:
                    from tokensafe.adapter_core import record_turn_start
                    from tokensafe.metrics import MetricsTracker
                    record_turn_start(MetricsTracker(), window_id, root=str(payload.get("cwd") or os.getcwd()), agent=agent)
                except Exception:
                    pass
            parts = []
            try:
                from tokensafe.session_handoff import resume_card_for_session
                # Key the one-shot marker per subagent (agent_id), not on the
                # parent session: the parent's SessionStart already consumed its
                # own marker, and every subagent starts with an empty context.
                _sub_key = "%s:subagent:%s" % (session_id or payload.get("cwd") or "", payload.get("agent_id") or "agent")
                _card = resume_card_for_session(
                    _sub_key, str(payload.get("cwd") or os.getcwd()),
                    source=str(payload.get("source") or "startup"), max_chars=500,
                )
                if _card:
                    parts.append(_card)
            except Exception:
                pass
            try:
                from tokensafe.mistakes import MistakesLedger
                _guard = MistakesLedger.get_guard_prompt(project_root=str(payload.get("cwd") or os.getcwd()))
                if _guard:
                    parts.append(_guard)
            except Exception:
                pass
            if not parts:
                return {}
            try:
                from tokensafe.injection_frame import provenance_note
                parts.append(provenance_note())
            except Exception:
                pass
            from tokensafe.injection_frame import frame as _frame
            return {
                "hookSpecificOutput": {
                    "hookEventName": "SubagentStart",
                    "additionalContext": _frame("\n\n".join(parts)),
                }
            }
        except Exception:
            return {}

    if event == "SessionStart":
        # One-shot session injection (mirrors the Antigravity SessionStart
        # hook): persistent directives instead of per-turn re-injection.
        # No matcher on `source` — inject for startup/resume/clear/compact.
        # Well under the 10k-char additionalContext cap.
        try:
            from tokensafe.version_checker import VersionChecker
            VersionChecker.notify_os_update_background()
        except Exception:
            pass
        # The block names its own workspace: a host that replays a previous
        # session's hook context (ZCode was observed doing it across projects)
        # must not let another repo's brief steer this session.
        from tokensafe.adapter_core import build_directives, session_header
        from tokensafe.workspace_facts import directive_facts
        session_cwd = str(payload.get("cwd") or os.getcwd())
        extra = session_header(session_cwd)
        routing = ""
        facts = {"oumv": True, "multi_root": True, "catalogs": True}
        try:
            from tokensafe.paths import is_plugin_or_system_dir
            from tokensafe.session_brief import (
                build_workspace_brief,
                workspace_roots_from_env,
                workspace_roots_from_payload,
            )
            if not is_plugin_or_system_dir(session_cwd):
                _extra_roots = workspace_roots_from_payload(payload) + workspace_roots_from_env()
                routing = build_workspace_brief(
                    session_cwd,
                    include_live=True,
                    extra_workspaces=_extra_roots,
                )
                facts = directive_facts(routing, session_cwd, _extra_roots)
        except Exception:
            pass
        # Rules dedup: the installer already wrote this engine's rule block into
        # the host's global instructions; re-sending it costs ~1.3k tokens a
        # session and adds nothing. Only the dynamic state follows.
        try:
            from tokensafe.rule_marker import rule_block_major_current
            _rules_installed = rule_block_major_current(agent)
        except Exception:
            _rules_installed = False
        if not _rules_installed:
            extra = f"{extra}\n{build_directives(**facts)}"
        # Protocol enforcement status + the one-shot audit from the previous
        # session (Stop hook). Both are no-ops in advise mode / without a note.
        try:
            from tokensafe.protocol_enforcement import (
                consume_audit_note,
                note_session_start,
                session_mode_line,
            )
            _mode_cwd = str(payload.get("cwd") or "")
            note_session_start(session_id, workspace=_mode_cwd, agent=agent)
            mode_line = session_mode_line()
            if mode_line:
                extra = f"{extra}\n{mode_line}"
            audit_note = consume_audit_note(_mode_cwd)
            if audit_note:
                extra = f"{extra}\n\n{audit_note}"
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
        # Cold-start brief (project-gated): one-shot God Nodes topology banner,
        # parity with the Antigravity SessionStart hook. Non-project cwd
        # (plain chats, plugin/system dirs) stays banner-free.
        try:
            from tokensafe.paths import is_project_root
            start_cwd = str(payload.get("cwd") or os.getcwd())
            if is_project_root(start_cwd):
                # The FTS index is otherwise built by the first search (seconds) and a
                # cold graph crawl does not fit the hook's budget: warm both after
                # this hook returns, in a detached child.
                try:
                    from tokensafe.startup_warm import warm_async

                    warm_async(start_cwd)
                except Exception:
                    pass
                from tokensafe.graph_engine import GraphEngine
                # Use warm cache only so SessionStart does not race warm_async().
                graph = GraphEngine.get_cached(start_cwd)
                banner = graph.format_topology_banner() if graph is not None else ""
                if banner:
                    extra = f"{extra}\n\n{banner}"
                elif graph is None:
                    extra = (
                        f"{extra}\n\n"
                        "⚡ Graph index warming in background."
                    )
        except Exception:
            pass
        # Routing brief was built before the directives (its verdicts decide
        # which conditional bullets apply); append it here, after the banner.
        if routing:
            extra = f"{extra}\n\n{routing}"
        try:
            from tokensafe.burn_monitor import get_burn_warnings
            # Only this session's own transcript is measured (never the newest
            # file in the projects folder); a fresh `startup` with no transcript
            # yet gets no size-based alert.
            burn_warn = get_burn_warnings(
                agent=agent,
                session_id=session_id,
                transcript_path=transcript_path,
                source=str(payload.get("source") or ""),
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
        # Compaction survival: remember where this session's transcript lives,
        # sweep abandoned markers, and inject the one-shot recovery digest when
        # the host starts a session from a compaction (or a fallback detector
        # armed a marker on the previous Stop).
        try:
            from tokensafe.transcript_recall import remember_session
            from tokensafe.compaction_recovery import sweep_stale, mark_pending
            remember_session(window_id, window_transcript, agent=agent, cwd=str(payload.get("cwd") or ""))
            sweep_stale()
            if str(payload.get("source") or "").strip().lower() == "compact":
                mark_pending(window_id, window_transcript, agent=agent, reason="session_start_compact")
            digest = _restore_card(window_id, window_transcript, agent)
            if digest:
                extra = f"{extra}\n\n{digest}"
        except Exception:
            pass
        # Resume card: a fresh session in a project with a prior handoff gets
        # one compact orientation (goal, files, standing decisions, open TODOs).
        # Skipped after a compaction, where the restore card already carries it.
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
        try:
            from tokensafe.injection_frame import provenance_note
            extra = f"{extra}\n\n{provenance_note()}"
        except Exception:
            pass
        from tokensafe.injection_frame import frame as _frame
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": _frame(extra),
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

        # Footer audit for the turn that just ended: before the new TURN_START,
        # so the latest marker is still the previous user turn.
        try:
            from tokensafe.protocol_enforcement import audit_footer
            audit_footer(tracker, session_id)
        except Exception:
            pass

        # Turn boundary for the proof-of-savings footer; recorded before the
        # quota branch so an exceeded turn still reports its own numbers.
        try:
            from tokensafe.adapter_core import record_turn_start
            record_turn_start(tracker, session_id, root=str(payload.get("cwd") or os.getcwd()), agent=agent)
        except Exception:
            pass
        try:
            from tokensafe.host_session import record_prompt
            record_prompt(session_id, str(payload.get("cwd") or os.getcwd()), agent)
        except Exception:
            pass

        # Measured context-budget warning: the harness can compute this, so the
        # protocol rule no longer has to tell the model to poll for it.
        try:
            from tokensafe.agent import context as _ctx_kernel
            from tokensafe.budget_warn import budget_warning
            _history = (_ctx_kernel.measure_transcript(transcript_path)
                        if transcript_path else 0)
            _warn = budget_warning(
                tracker, session_id,
                model=str(payload.get("model") or payload.get("modelName") or ""),
                history_tokens=_history,
                transcript_path=transcript_path,
                agent=agent,
            )
            if _warn.get("text"):
                parts.append(_warn["text"])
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
                from tokensafe.injection_frame import frame as _frame
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "additionalContext": _frame("\n\n".join(parts)),
                    }
                }
            return {}

        from tokensafe.adapter_core import compact_for_injection
        context, meta = compact_for_injection(prompt, agent, session_id, transcript_path=str(payload.get("transcript_path") or ""))
        if context and meta.get("compacted"):
            parts.append(
                f"{context}\n"
                f"(TokenSafe: local intent hint, {meta.get('hint_tokens', 0)} tokens; "
                f"the original prompt is unchanged.)"
            )

        transcript_path = str(payload.get("transcript_path") or "")
        # Routing brief is a session-level injection (SessionStart + MCP
        # instructions). The per-turn copy that used to live here wrote to an
        # undefined `extra` and was swallowed by its own except: reviving it
        # would re-send ~1 KB on every prompt, so it stays out.
        try:
            from tokensafe.burn_monitor import get_burn_warnings
            burn_warn = get_burn_warnings(
                agent=agent,
                session_id=session_id,
                transcript_path=transcript_path,
            )
            if burn_warn:
                parts.append(burn_warn)
        except Exception:
            pass
        if transcript_path:
            try:
                from tokensafe.agent import context as kernel
                from tokensafe.metrics import MetricsTracker
                from tokensafe.history_compactor import HistoryCompactor
                # Reads only what was appended since the previous prompt
                # (state persisted across hook processes); the fold below
                # reuses the same in-process state.
                turn = HistoryCompactor.transcript_turns(transcript_path, persist=True)
                min_pct = 0.0
                try:
                    raw_pct = (os.environ.get("TOKENSAFE_HISTORY_FOLD_MIN_PCT") or "").strip()
                    if not raw_pct:
                        from tokensafe.config_store import get_config
                        raw_pct = str(get_config("history_fold_min_pct") or "").strip()
                    if raw_pct:
                        min_pct = max(0.0, float(raw_pct))
                except Exception:
                    min_pct = 0.0
                if turn >= 3:
                    folded, orig_hist, folded_tok, stats = kernel.fold_history(
                        transcript_path, turn
                    )
                    window_cap = 200_000
                    fill_pct = (float(orig_hist or 0) * 100.0) / float(window_cap)
                    above_floor = orig_hist >= 1500 and (min_pct <= 0.0 or fill_pct >= min_pct)
                    if folded and above_floor and stats.get("saved_tokens", 0) > 0:
                        if tracker is None:
                            tracker = MetricsTracker()
                        prev_event = tracker.get_last_event(session_id, "HISTORY_FOLD")
                        prev_orig = 0
                        if prev_event and isinstance(prev_event.get("details"), dict):
                            prev_orig = prev_event["details"].get("total_accum_orig", 0) or prev_event.get("original_tokens", 0)
                        delta_orig = max(0, orig_hist - prev_orig)
                        # The history is still in the window, so a repeat only
                        # costs tokens: 108 real digests came one per prompt.
                        # Compaction recovery has its own digest (below).
                        if prev_event is None or delta_orig >= window_cap // 2:
                            inc_orig = orig_hist if prev_event is None else delta_orig
                            # The digest is ADDED to the context; the history it
                            # summarizes stays there. Record the injected mass
                            # with zero savings (see METRICS.md, HISTORY_FOLD).
                            tracker.record_event(
                                session_id=session_id,
                                event_type="HISTORY_FOLD",
                                original_tokens=folded_tok,
                                optimized_tokens=folded_tok,
                                details={"turns": turn, "total_accum_orig": orig_hist, "agent": agent,
                                         "history_tokens": inc_orig, "injected": True},
                            )
                            parts.append(
                                f"{folded}\n"
                                f"(TokenSafe History Compactor: digest of {orig_hist:,} tokens of previous "
                                f"turns, +{folded_tok:,} tokens; the history itself is unchanged.)"
                            )
            except Exception:
                pass

        # Delegated task digest: the child already read these files (one injection
        # per delegation; the digest file is consumed on read).
        try:
            from tokensafe.delegation import render as _render_delegation, take as _take_delegation
            _delegated = _take_delegation(session_id)
            if _delegated:
                parts.append(_render_delegation(_delegated))
        except Exception:
            pass

        # One-shot post-compaction recovery (PreCompact/PostCompact marker or a
        # fallback detection on the previous Stop).
        try:
            from tokensafe.transcript_recall import maybe_match_first_prompt, remember_session
            cwd_val = str(payload.get("cwd") or "")
            remember_session(session_id, transcript_path, agent=agent, cwd=cwd_val)
            digest = _restore_card(session_id, transcript_path, agent)
            if digest:
                parts.append(digest)
            prior_match = maybe_match_first_prompt(
                tracker=tracker,
                session_id=session_id,
                prompt=prompt,
                cwd=cwd_val,
                transcript_path=transcript_path,
            )
            if prior_match:
                parts.append(prior_match)
        except Exception:
            pass

        # MCP bypass reminder: a raw read/search/edit slipped past the MCP
        # tools since the last prompt. One compact note per new bypass.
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

        # Footer reminder: previous turn used TokenSafe tools but did not call
        # session_context(action='turn'). One compact note per missing turn.
        try:
            from tokensafe.protocol_enforcement import footer_reminder
            if tracker is None:
                from tokensafe.metrics import MetricsTracker
                tracker = MetricsTracker()
            footer_note = footer_reminder(tracker, session_id)
            if footer_note:
                parts.append(footer_note)
        except Exception:
            pass

        if parts:
            from tokensafe.injection_frame import frame as _frame
            return {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": _frame("\n\n".join(parts)),
                }
            }
        return {}

    if event == "PreToolUse":
        try:
            from tokensafe.host_session import record_tool_call
            if window_id != session_id:
                # The MCP server finds a window's transcript through this map.
                from tokensafe.transcript_recall import lookup_session, remember_session
                if (lookup_session(window_id) or {}).get("path") != window_transcript:
                    remember_session(window_id, window_transcript, agent=agent, cwd=str(payload.get("cwd") or ""))
            record_tool_call(
                window_id,
                str(payload.get("cwd") or os.getcwd()),
                agent,
                str(payload.get("tool_name") or ""),
                payload.get("tool_input") or {},
            )
        except Exception:
            pass
        from tokensafe.adapter_core import evaluate_cc_pre_tool_use
        return evaluate_cc_pre_tool_use(payload, agent=agent)

    if event == "PostToolUse":
        # Auto-mute noisy stdout of successful shell commands (tests/linters/builds):
        # feed the model a compact summary instead of letting it parse the full dump.
        # Fail-open: {} leaves the raw output untouched.
        tool = str(payload.get("tool_name") or "")
        # MCP protocol accounting: ZCode/Kimi deliver every tool call here, so
        # a TokenSafe MCP call is observed and strict enforcement stays armed.
        try:
            from tokensafe.protocol_enforcement import note_mcp_tool_used
            note_mcp_tool_used(tool, session_id=session_id, agent=agent)
        except Exception:
            pass
        # `steps` counts real host work: without a zero-value HOST_TOOL_CALL a
        # turn that only ran Bash reported "0 steps" on ZCode/Claude. MCP tools
        # are already counted by MCP_TOOL_USED, so they are skipped here (same
        # rule as the Antigravity PostToolUse hook).
        try:
            from tokensafe.protocol_enforcement import normalize_mcp_tool
            mcp_tool = normalize_mcp_tool(tool)
        except Exception:
            mcp_tool = ""
        if not mcp_tool and tool and tool != "session_context" and session_id:
            try:
                from tokensafe.metrics import MetricsTracker
                MetricsTracker().record_event(
                    session_id=session_id,
                    event_type="HOST_TOOL_CALL",
                    original_tokens=0,
                    optimized_tokens=0,
                    details={"tool": tool, "agent": agent},
                )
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
                    details={"agent": agent, "tool": tool, "chars": f"{orig}->{new}", "mode": "advisory"},
                )
            except Exception:
                pass
            # `decision: block` replaces output the model never saw; PostToolUse
            # `additionalContext` adds a summary beside the real output. Only the
            # second shape is truthful.
            from tokensafe.injection_frame import frame as _frame
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": _frame(
                        f"{tool} output summarized ({orig:,} -> {new:,} chars; full output above):\n{compacted}"
                    ),
                }
            }
        # File-state tracking for the stale-edit guard: snapshot the on-disk
        # hash of every file the model has just seen (Read) or rewritten
        # (Write/Edit) so PreToolUse can detect external changes later.
        try:
            # ZCode/Antigravity deliver MCP calls as mcp__tokensafe__smart_read_file;
            # the raw name never matched the tracking list, so MCP reads left no
            # snapshot and the next native Edit asked "changed on disk" falsely.
            try:
                from tokensafe.protocol_enforcement import normalize_mcp_tool
                track_tool = normalize_mcp_tool(tool) or tool
            except Exception:
                track_tool = tool
            if track_tool in ("Read", "view_file", "read_file", "smart_read_file",
                              "Write", "write_file", "Edit", "MultiEdit", "edit_file",
                              "replace_file_content"):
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
                                agent=agent,
                                session_id=window_id,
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
                record_from_hook(payload, agent=agent)
        except Exception:
            pass
        return {}

    if event == "Stop":
        try:
            from tokensafe.host_session import clear_conversation
            clear_conversation(session_id)
        except Exception:
            pass
        # Fold-at-rest (opt-in TOKENSAFE_FOLD_AT_REST=1): when the session goes
        # idle, prune superseded intermediate read results from the transcript
        # IN PLACE (structure/UUID-preserving tombstones + one-file backup), so
        # the next resume starts light without any proxy involvement.
        if os.environ.get("TOKENSAFE_FOLD_AT_REST", "").strip().lower() in ("1", "true", "yes"):
            try:
                rest_tp = str(payload.get("transcript_path") or "")
                if rest_tp:
                    from tokensafe.superseded import SupersededPruner
                    res = SupersededPruner.fold_at_rest(rest_tp)
                    if res.get("success") and res.get("pruned_count", 0) > 0:
                        from tokensafe.metrics import MetricsTracker
                        MetricsTracker().record_event(
                            session_id=session_id,
                            event_type="FOLD_AT_REST",
                            original_tokens=res.get("orig_tokens", 0),
                            optimized_tokens=res.get("pruned_tokens", 0),
                            details={
                                "agent": agent,
                                "pruned": res.get("pruned_count", 0),
                                "transcript": os.path.basename(rest_tp),
                            },
                            measurement="measured",
                        )
            except Exception:
                pass
        # Output usage ledger: incremental offset read, provider-reported only.
        try:
            usage_tp = str(payload.get("transcript_path") or "")
            if usage_tp and session_id:
                from tokensafe.usage_ledger import update_from_transcript
                update_from_transcript(usage_tp, agent=agent, session_id=session_id)
                from tokensafe.session_handoff import extract_and_save
                extract_and_save(
                    session_id=session_id,
                    transcript_path=usage_tp,
                    agent=agent,
                    cwd=str(payload.get("cwd") or ""),
                )
        except Exception:
            pass
        # MCP protocol audit: code work happened with zero TokenSafe MCP calls.
        # Metrics + a one-shot note for the next SessionStart; never a block.
        try:
            from tokensafe.metrics import MetricsTracker
            from tokensafe.protocol_enforcement import audit_session, write_audit_note
            workspace = str(payload.get("cwd") or "")
            summary = audit_session(MetricsTracker(), session_id, workspace)
            if summary:
                write_audit_note(workspace, summary)
        except Exception:
            pass
        # Footer audit with the final answer's text: a FOOTER_SERVED marker only
        # proves the tool ran, and the next-turn audit has no text to check. The
        # transcript is the authority on whether the line was printed.
        try:
            from tokensafe.metrics import MetricsTracker
            from tokensafe.protocol_enforcement import audit_footer, last_assistant_text
            final_text = last_assistant_text(
                session_id, str(payload.get("transcript_path") or ""))
            audit_footer(MetricsTracker(), session_id, final_text=final_text or None)
        except Exception:
            pass
        try:
            from tokensafe.metrics import MetricsTracker
            MetricsTracker.run_maintenance()
        except Exception:
            pass
        return {}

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

