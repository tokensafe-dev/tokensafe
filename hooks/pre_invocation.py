#!/usr/bin/env python3
"""
Antigravity Lifecycle Hook: PreInvocation
Fires before the LLM is invoked.
1. Intercepts lastUserInput and compresses it to TOCP Intent IR
2. Folds multi-turn history into Consolidated State Ledger if turns >= 3
3. Records metrics in SQLite
4. Injects compressed context and visual savings badge

One-shot session concerns (quota/bloat banners, protocol directives, version
check) live in session_start.py per the SessionStart hook contract — this
hook stays per-turn lean.
"""

import sys
import os
import json
import hashlib

HOOK_DIR = os.path.dirname(os.path.realpath(__file__))
PROJECT_ROOT = os.path.dirname(HOOK_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe.adapter_core import (
    TOKENSAFE_DIRECTIVES as PROTOCOL_DIRECTIVES,
    record_turn_start,
    resolve_event_model,
)
from tokensafe.license_manager import LicenseManager
from tokensafe.metrics import MetricsTracker
from tokensafe.paths import resolve_data_dir

def _model_name(payload: dict) -> str:
    """hooks.md contract: all payload keys are camelCase, the model arrives as
    'modelName'. Tolerate the legacy 'model' key and env fallbacks."""
    return (
        payload.get("modelName")
        or payload.get("model")
        or os.environ.get("AGY_MODEL")
        or os.environ.get("MODEL")
        or ""
    )

def _proxy_is_active() -> bool:
    """True when the local tokensafe-proxy recently served agent traffic.

    The proxy REPLACES the last user message with its TOCP form (real
    replace-mode); injecting a second compressed copy from the hook would
    duplicate the optimization and double-count it in metrics."""
    try:
        import time as _time
        marker = os.path.join(resolve_data_dir(), ".proxy_active")
        if os.path.exists(marker):
            return _time.time() - os.path.getmtime(marker) < 120.0
    except Exception:
        pass
    return False

def _prompt_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16] if text else ""


def _turn_end_is_final(last_end: dict) -> bool:
    """True only for a real end-of-turn Stop.

    Antigravity also stops the loop while it waits for a background task and
    when the token budget is exhausted; those Stops are continuations, not a
    new user turn. The host's fullyIdle flag is the reliable signal; legacy
    rows without it are final unless their reason is a known continuation.
    """
    details = (last_end or {}).get("details") or {}
    if details.get("fullyIdle") is True:
        return True
    reason = str(details.get("terminationReason") or "")
    return bool(reason) and reason not in ("NO_TOOL_CALL", "MAX_TOKEN_BUDGET_EXCEEDED")


def _history_fold_min_pct() -> float:
    """Minimum measured context use before a history digest is injected.

    The digest is ADDED to the context; at low utilization it is pure cost
    (the 2026-12-08 paidz session injected 25 digests at 16%). 0 disables
    the gate."""
    raw = os.environ.get("TOKENSAFE_HISTORY_FOLD_MIN_PCT", "").strip()
    if not raw:
        try:
            from tokensafe.paths import resolve_data_dir
            with open(os.path.join(resolve_data_dir(), "config.json"), "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg, dict):
                _hf = cfg.get("history_fold_min_pct")
                raw = "" if _hf is None else str(_hf).strip()
        except Exception:
            raw = ""
    try:
        return max(0.0, float(raw)) if raw else 50.0
    except (TypeError, ValueError):
        return 50.0


def _should_record_turn_start(recent_events: dict, prompt_hash: str, invocation_num: int) -> bool:
    """True only when this PreInvocation opens a new user turn.

    Antigravity invokes PreInvocation before every LLM call inside a tool loop
    (invocationNum is 1 on every step in practice, so it cannot separate a
    continuation from a new prompt). A mid-turn Stop (background task, budget
    nudge) used to reset TURN_START and made the footer report "no TokenSafe
    calls" for a turn with dozens of calls; a history fold did the same. Only
    a changed prompt or a final Stop opens a new turn when the prompt repeats.
    """
    last_start = recent_events.get("TURN_START")
    if not last_start:
        return True
    # UserPromptSubmit already opened this turn before the model ran. Skip the
    # duplicate when the text matches (or is absent); a genuinely different
    # prompt means the prompt hook did not fire, so PreInvocation is the fallback.
    if str((last_start.get("details") or {}).get("source") or "") == "prompt":
        prev = str((last_start.get("details") or {}).get("prompt_hash") or "")
        if not prompt_hash or prompt_hash == prev:
            last_end = recent_events.get("TURN_END")
            if not (last_end and int(last_end.get("id", 0) or 0) > int(last_start.get("id", 0) or 0)):
                return False
    prev_hash = str((last_start.get("details") or {}).get("prompt_hash") or "")
    same_prompt = bool(prompt_hash) and prompt_hash == prev_hash
    last_end = recent_events.get("TURN_END")
    end_is_newer = bool(
        last_end and int(last_end.get("id", 0) or 0) > int(last_start.get("id", 0) or 0)
    )
    if prompt_hash and prev_hash != prompt_hash:
        if prev_hash or invocation_num <= 1:
            return True
    if end_is_newer:
        # A changed/unknown prompt starts a turn; a repeated prompt only after
        # a final Stop. A background-task or budget Stop keeps the same turn.
        return (not same_prompt) or _turn_end_is_final(last_end)
    last_fold = recent_events.get("HISTORY_FOLD")
    if (
        invocation_num <= 1
        and last_fold
        and int(last_fold.get("id", 0) or 0) > int(last_start.get("id", 0) or 0)
        and int((last_fold.get("details") or {}).get("turns", 0) or 0) > 1
        and not same_prompt
    ):
        return True
    return False


def _handle(payload: dict) -> dict:
    last_user_input = str(payload.get("lastUserInput") or "")
    conversation_id = str(payload.get("conversationId") or "default_session")
    try:
        invocation_num = int(payload.get("invocationNum", 1) or 1)
    except (TypeError, ValueError):
        invocation_num = 1
    transcript_path = str(payload.get("transcriptPath") or "")

    try:
        from tokensafe.paths import save_active_workspace
        raw_ws = payload.get("workspacePaths")
        if raw_ws and isinstance(raw_ws, list) and raw_ws[0]:
            save_active_workspace(str(raw_ws[0]))
    except Exception:
        pass

    tracker = MetricsTracker()
    # One query for every "did this already happen?" check below. The five
    # per-type lookups ran on every invocation and each paid a round trip.
    recent_events: dict = {}
    try:
        recent_events = tracker.get_last_events(conversation_id, (
            "TURN_START",
            "TURN_END",
            "HISTORY_FOLD",
            "GUARD_RAW_CODE_SEARCH",
            "MCP_BYPASS",
            "PROTOCOL_REMINDER",
            "BUDGET_WARNING",
            "NOTIFICATION_TURN",
            "PRIOR_CONTEXT_INJECTED",
            "ANTI_STUCK_INJECTED",
            "QUOTA_AUTOPILOT_NUDGE",
        ))
    except Exception:
        recent_events = {}
    inject_steps = []
    workspace_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else []
    try:
        from tokensafe.paths import pick_workspace_root
        hook_cwd = pick_workspace_root(workspace_paths, str(payload.get("cwd") or ""))
    except Exception:
        hook_cwd = str((workspace_paths[0] if workspace_paths else "") or payload.get("cwd") or os.getcwd())

    # Cross-process hint the MCP server reads when no per-call PreToolUse
    # marker exists (single live conversation for this workspace only).
    try:
        from tokensafe.host_session import record_prompt
        record_prompt(conversation_id, hook_cwd, "antigravity")
    except Exception:
        pass

    # The footer audit lives in the final Stop hook: PreInvocation runs before
    # every LLM step, so auditing here flagged the in-progress turn on every
    # tool round (102 FOOTER_MISSING rows in the 2026-12-08 paidz replay). The
    # reminder below still consumes a missing footer written by Stop.

    # Turn boundary for the proof-of-savings footer: recorded only when a new
    # user turn begins, never on intermediate tool-loop invocations.
    prompt_hash = _prompt_digest(last_user_input)
    is_new_turn = _should_record_turn_start(recent_events, prompt_hash, invocation_num)
    if is_new_turn:
        record_turn_start(
            tracker,
            conversation_id,
            root=hook_cwd,
            agent="antigravity",
            invocation=invocation_num,
            prompt_hash=prompt_hash or None,
        )

    # 0. Asynchronous telemetry sync (detached & throttled to 20s)
    try:
        from tokensafe.telemetry_sync import TelemetrySync
        TelemetrySync.sync_background(throttle_seconds=20.0)
    except Exception:
        pass

    # 1. Quota check gates compaction tiers. Its warning banner is injected
    #    once per session by session_start.py, not on every turn here.
    quota = LicenseManager.check_quota(tracker)

    # 2. Prompt Compaction (Paused completely once 500k Community measured quota is reached).
    #    Skipped while the proxy is in the loop: it already replaced the prompt.
    #    Only emitted on new user turns so intermediate tool-loop steps do not
    #    inject duplicate system messages or bust KV-cache prefixes.
    is_quota_exceeded = bool(quota.get("is_quota_exceeded", False))
    if is_quota_exceeded:
        if is_new_turn and LicenseManager.should_emit_quota_banner(tracker, conversation_id, every_n_turns=5) and quota.get("warning"):
            inject_steps.append({
                "systemMessage": {
                    "systemMessage": "",
                    "render_info": {
                        "markdown": quota["warning"]
                    }
                }
            })
    elif is_new_turn and last_user_input and len(last_user_input.strip()) >= 5 and not _proxy_is_active():
        from tokensafe.agent import context as kernel
        compaction = kernel.compact_prompt(last_user_input)
        hint_text = str(compaction.get("hint_text") or compaction["compact_text"])
        hint_tokens = int(compaction.get("hint_tokens") or compaction.get("compact_tokens") or 0)
        original_tokens = compaction["original_tokens"]
        counterfactual = max(0, original_tokens - hint_tokens)

        # The hint is injected alongside the original prompt (the host does not
        # replace it), so it never counts as a token saving; the proxy path is
        # the only place that truly replaces prompt text.
        if hint_text and counterfactual >= 5:
            tier = compaction.get("tier", "REGEX")
            tracker.record_event(
                session_id=conversation_id,
                event_type="PROMPT",
                original_tokens=original_tokens,
                optimized_tokens=original_tokens,
                details={
                    "action": compaction["action"],
                    "target_file": compaction["target_file"],
                    "symbol": compaction["symbol"],
                    "traits": compaction["traits"],
                    "tier": tier,
                    "mode": "hint",
                    "hint_tokens": hint_tokens,
                    "counterfactual_saved": counterfactual,
                    "model": _model_name(payload) or resolve_event_model(transcript_path, conversation_id)
                }
            )

            if os.environ.get("TOKENSAFE_TOCP_HOOK_HINT", "0").strip().lower() in ("1", "true", "yes"):
                badge_markdown = (
                    f"⚡ **Token Optimizer:** Intent hint applied ({tier}) — "
                    f"context unchanged; hint is {hint_tokens} tokens."
                )

                inject_steps.append({
                    "systemMessage": {
                        "systemMessage": f"[TOCP Compressed Intent]: {hint_text}",
                        "render_info": {
                            "markdown": badge_markdown
                        }
                    }
                })

    # 2.5 Proactive Anti-Stuck Guard (Inject recent failure lessons from MistakesLedger)
    #     Only inject on new user turns AND only when the normalized dead-end
    #     content changed (stripping volatile relative-age labels like "27m ago").
    if is_new_turn:
        try:
            import re as _re
            from tokensafe.mistakes import MistakesLedger
            active_guard = MistakesLedger.get_guard_prompt(project_root=hook_cwd, session_id=conversation_id)
            if active_guard:
                norm_guard = _re.sub(r"(?m)^•\s+(?:just now|\d+[smhd]\s+ago|earlier):\s*", "• ", active_guard)
                guard_items = [
                    hashlib.sha256(ln.encode("utf-8", errors="replace")).hexdigest()[:12]
                    for ln in norm_guard.splitlines()
                    if ln.startswith("• ")
                ][:6]
                guard_hash = hashlib.sha256(norm_guard.encode("utf-8", errors="replace")).hexdigest()[:16]
                last_guard = recent_events.get("ANTI_STUCK_INJECTED")
                lg_details = (last_guard.get("details") or {}) if isinstance(last_guard, dict) else {}
                if isinstance(lg_details, str):
                    try:
                        lg_details = json.loads(lg_details)
                    except Exception:
                        lg_details = {}
                if not isinstance(lg_details, dict):
                    lg_details = {}
                prev_hash = str(lg_details.get("guard_hash") or "")
                prev_items = set(lg_details.get("guard_items") or []) if isinstance(lg_details.get("guard_items"), list) else set()
                # Skip if exact match OR if every active line was already injected
                # (prevents A -> A+B -> A churn when B expires).
                is_subset = bool(guard_items and prev_items and set(guard_items).issubset(prev_items))
                if guard_hash != prev_hash and not is_subset:
                    inject_steps.append({
                        "systemMessage": {
                            "systemMessage": f"{active_guard}",
                            "render_info": {
                                "markdown": "🛡️ **TokenSafe Anti-Stuck Guard**: Active dead-end warnings injected to prevent repeating prior failures."
                            }
                        }
                    })
                    try:
                        tracker.record_event(
                            session_id=conversation_id,
                            event_type="ANTI_STUCK_INJECTED",
                            original_tokens=0,
                            optimized_tokens=0,
                            details={"guard_hash": guard_hash, "guard_items": guard_items},
                        )
                    except Exception:
                        pass
        except Exception:
            pass

    # 3. Multi-turn History Compaction (Paused when community quota is exceeded)
    #    Only inject into context on first fold or >= 1500 token delta so
    #    intermediate turns do not churn prefix tokens unnecessarily. The
    #    digest is additive: skip it while the measured context is small.
    folded_text = None
    fresh_fold = False
    orig_hist_tokens = 0
    fold_allowed = True
    _fold_min_pct = _history_fold_min_pct()
    if _fold_min_pct > 0 and transcript_path:
        try:
            from tokensafe.agent import context as _ctx_kernel
            _prior_mass = _ctx_kernel.measure_transcript(transcript_path)
            _pre_budget = _ctx_kernel.estimate_budget(
                tracker,
                conversation_id,
                model=_model_name(payload) or "",
                history_tokens=_prior_mass,
                transcript_path=transcript_path,
            )
            _used_pct = _pre_budget.get("used_pct")
            if (
                _pre_budget.get("measurement") == "measured"
                and _used_pct is not None
                and float(_used_pct) < _fold_min_pct
            ):
                fold_allowed = False
        except Exception:
            fold_allowed = True
    if not is_quota_exceeded and invocation_num >= 3 and transcript_path and fold_allowed:
        from tokensafe.agent import context as kernel
        folded_text, orig_hist_tokens, folded_tokens, stats = kernel.fold_history(
            transcript_path, invocation_num
        )
        if folded_text and stats.get("saved_tokens", 0) > 0:
            # Prevent quadratic double-counting: only record incremental new history mass
            prev_event = recent_events.get("HISTORY_FOLD")
            prev_orig = 0
            if prev_event and isinstance(prev_event.get("details"), dict):
                prev_orig = prev_event["details"].get("total_accum_orig", 0) or prev_event.get("original_tokens", 0)

            delta_orig = max(0, orig_hist_tokens - prev_orig)
            if prev_event is None or delta_orig >= 1500:
                fresh_fold = True
                inc_orig = orig_hist_tokens if prev_event is None else delta_orig
                # The digest is ADDED to the context; the history it summarizes
                # stays there. Record the injected mass with zero savings.
                tracker.record_event(
                    session_id=conversation_id,
                    event_type="HISTORY_FOLD",
                    original_tokens=folded_tokens,
                    optimized_tokens=folded_tokens,
                    details={
                        "turns": invocation_num,
                        "total_accum_orig": orig_hist_tokens,
                        "history_tokens": inc_orig,
                        "injected": True,
                        "read_files": stats.get("read_files_count", 0),
                        "edited_files": stats.get("edited_files_count", 0),
                        "model": _model_name(payload) or resolve_event_model(transcript_path, conversation_id)
                    }
                )

                hist_badge = (
                    f"⚡ **History Compactor:** orientation digest of {orig_hist_tokens:,} tokens of "
                    f"previous turns (+{folded_tokens:,} tokens; history unchanged)."
                )

                inject_steps.append({
                    "systemMessage": {
                        "systemMessage": folded_text,
                        "render_info": {
                            "markdown": hist_badge
                        }
                    }
                })

    # 3b. Real history mass for the Context Budget HUD
    history_mass = 0
    if folded_text is not None:
        history_mass = orig_hist_tokens
    elif transcript_path:
        from tokensafe.agent import context as _mass_kernel
        history_mass = _mass_kernel.measure_transcript(transcript_path)

    # 4. Adaptive Protocol Enforcement Reminder (Guard-triggered or fresh fold only)
    recent_guard = recent_events.get("GUARD_RAW_CODE_SEARCH")
    guard_unreminded = False
    rem_dict: dict = {}
    if isinstance(recent_guard, dict):
        last_remind = recent_events.get("PROTOCOL_REMINDER")
        is_valid_remind = isinstance(last_remind, dict) and last_remind.get("event_type") == "PROTOCOL_REMINDER"
        if not is_valid_remind:
            guard_unreminded = True
        else:
            rem_details = last_remind.get("details")
            if isinstance(rem_details, str):
                try:
                    rem_details = json.loads(rem_details)
                except (ValueError, TypeError):
                    rem_details = {}
            rem_dict = rem_details if isinstance(rem_details, dict) else {}
            try:
                reminded_id = int(rem_dict.get("guard_id", 0) or 0)
                recent_id = int(recent_guard.get("id", 0) or 0)
            except (TypeError, ValueError):
                reminded_id = 0
                recent_id = 0
            guard_unreminded = recent_id > reminded_id
    if guard_unreminded or (fresh_fold and os.environ.get("TOKENSAFE_FULL_DIRECTIVES_ON_FOLD", "0").strip().lower() in ("1", "true", "yes")):
        if guard_unreminded and not (fresh_fold and os.environ.get("TOKENSAFE_FULL_DIRECTIVES_ON_FOLD", "0").strip().lower() in ("1", "true", "yes")):
            reminder_text = (
                "[TokenSafe Mandatory Directives] Raw terminal code search blocked. "
                "Use tokensafe:scoped_search(query, scope) for searches and "
                "tokensafe:smart_read_file(path, symbol) for code reads; never use 2>/dev/null."
            )
        else:
            reminder_text = PROTOCOL_DIRECTIVES
        inject_steps.append({
            "systemMessage": {
                "systemMessage": reminder_text,
                "metadata": {}
            }
        })
        if guard_unreminded and recent_guard.get("id") is not None:
            try:
                _rem_payload = {"guard_id": int(recent_guard["id"])}
                if rem_dict.get("bypass_id"):
                    try:
                        _rem_payload["bypass_id"] = int(rem_dict["bypass_id"])
                    except (TypeError, ValueError):
                        pass
                tracker.record_event(
                    session_id=conversation_id,
                    event_type="PROTOCOL_REMINDER",
                    original_tokens=0,
                    optimized_tokens=0,
                    details=_rem_payload,
                )
            except Exception as _rem_exc:
                try:
                    from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
                    _ts_record_swallowed("hooks.pre_invocation", _rem_exc)
                except Exception:
                    pass

    # 4b. MCP bypass reminder: a raw read/search/edit slipped past the MCP
    # tools in the previous step. One compact note per new bypass; the dedup
    # event is written by protocol_reminder itself.
    try:
        from tokensafe.protocol_enforcement import protocol_reminder
        mcp_note = protocol_reminder(tracker, conversation_id)
        if mcp_note:
            inject_steps.append({
                "systemMessage": {"systemMessage": mcp_note, "metadata": {}}
            })
    except Exception:
        pass

    # 4c. Footer reminder: the previous turn used TokenSafe tools but did not
    # call session_context(action='turn'). One compact note per missing turn.
    try:
        from tokensafe.protocol_enforcement import footer_reminder
        footer_note = footer_reminder(tracker, conversation_id)
        if footer_note:
            inject_steps.append({
                "systemMessage": {"systemMessage": footer_note, "metadata": {}}
            })
    except Exception:
        pass
    # 5. Context Budget HUD warning: one measured warning per (turn, band).
    #    The helper is shared with the Claude Code family hook, so both hosts
    #    signal the budget instead of asking the model to poll for it.
    try:
        from tokensafe.budget_warn import budget_warning
        warn = budget_warning(
            tracker, conversation_id,
            model=_model_name(payload) or resolve_event_model(transcript_path, conversation_id),
            history_tokens=history_mass,
            transcript_path=transcript_path,
            agent="antigravity",
        )
        if warn.get("text"):
            inject_steps.append({
                "systemMessage": {
                    # Model-visible text; render_info.markdown renders the banner.
                    "systemMessage": warn["text"],
                    "render_info": {"markdown": warn["text"]}
                }
            })
    except Exception:
        pass
    # 5b. Proactive Cold-Cache & Model-Switch Guard (catches 250k-500k fresh spikes).
    try:
        from tokensafe.budget_warn import cold_cache_warning
        _cold = cold_cache_warning(
            tracker, conversation_id,
            model=_model_name(payload) or resolve_event_model(transcript_path, conversation_id),
            transcript_path=transcript_path,
            agent="antigravity",
            workspace=hook_cwd,
        )
        if _cold.get("text"):
            inject_steps.append({
                "systemMessage": {
                    "systemMessage": _cold["text"],
                    "render_info": {"markdown": _cold["text"]},
                }
            })
    except Exception:
        pass
    #     context costs more than the work it describes, so say so once.
    try:
        last_input = str(payload.get("lastUserInput") or payload.get("prompt") or "").strip()
        if invocation_num >= 2 and not last_input:
            if not recent_events.get("NOTIFICATION_TURN"):
                _notif_text = (
                    "⏳ **Notification turn:** no new user message in this invocation — a task "
                    "notification woke you. Reply in at most two lines, call no tools, and do not "
                    "re-read files. Batch the remaining notifications."
                )
                inject_steps.append({
                    "systemMessage": {
                        "systemMessage": _notif_text,
                        "render_info": {"markdown": _notif_text},
                    }
                })
                tracker.record_event(
                    session_id=conversation_id,
                    event_type="NOTIFICATION_TURN",
                    original_tokens=0,
                    optimized_tokens=0,
                    details={"invocation_num": invocation_num},
                )
    except Exception:
        pass

    # 5.6 Delegated result digest: consume once per delegation.
    try:
        from tokensafe.delegation import render as _render_delegation, take as _take_delegation
        _delegated = _take_delegation(conversation_id)
        if _delegated:
            inject_steps.append({
                "systemMessage": {
                    "systemMessage": "",
                    "render_info": {"markdown": _render_delegation(_delegated)}
                }
            })
    except Exception:
        pass

    # 6. Multi-Agent Live Burn Monitor (rate-limited, only fires on real burn spikes)
    if invocation_num >= 2 or transcript_path:
        try:
            from tokensafe.burn_monitor import get_burn_warnings
            burn_warn = get_burn_warnings(
                agent="antigravity",
                session_id=conversation_id,
                transcript_path=transcript_path,
            )
            if burn_warn:
                inject_steps.append({
                    "systemMessage": {
                        "systemMessage": "",
                        "render_info": {"markdown": burn_warn},
                    }
                })
            try:
                from tokensafe.quota_autopilot import evaluate_autopilot as _qa_eval
                _qa = _qa_eval(provider="antigravity")
                if _qa.enabled and _qa.gear >= 2:
                    _last_qa = recent_events.get("QUOTA_AUTOPILOT_NUDGE")
                    _raw_qa_d = _last_qa.get("details") if isinstance(_last_qa, dict) else None
                    if isinstance(_raw_qa_d, str):
                        try:
                            _raw_qa_d = json.loads(_raw_qa_d)
                        except (ValueError, TypeError):
                            _raw_qa_d = None
                    _prev_gear = _raw_qa_d.get("gear") if isinstance(_raw_qa_d, dict) else None
                    if _prev_gear != _qa.gear:
                        inject_steps.append({
                            "systemMessage": {
                                "systemMessage": f"[TokenSafe Quota Autopilot Gear {_qa.gear} ({_qa.gear_name})]: keep answers concise, prefer compact slices/AST ops, handoff threshold {_qa.handoff_threshold_tokens // 1000}k.",
                                "render_info": {"markdown": f"⚡ **Quota Autopilot**: {_qa.hud_line}"},
                            }
                        })
                        try:
                            tracker.record_event(
                                session_id=conversation_id,
                                event_type="QUOTA_AUTOPILOT_NUDGE",
                                original_tokens=0,
                                optimized_tokens=0,
                                details={"gear": _qa.gear},
                            )
                        except Exception:
                            pass
                try:
                    from tokensafe.session_budgets import (
                        classify_session as _classify_sess,
                        is_antigravity_subagent_transcript as _is_ag_sub_tr,
                        mark_subagent as _mark_sub,
                        subagent_gear_advisory as _sub_adv,
                    )
                    if (
                        conversation_id
                        and transcript_path
                        and int(invocation_num or 0) <= 2
                        and _classify_sess(conversation_id) != "subagent"
                        and _is_ag_sub_tr(transcript_path)
                    ):
                        _mark_sub(conversation_id)
                    _sg_msg = _sub_adv(
                        conversation_id,
                        context_tokens=int(history_mass or 0),
                        llm_turns=int(invocation_num or 0),
                        provider="antigravity",
                    )
                    if _sg_msg:
                        _last_sg = tracker.get_last_event(conversation_id, "SUBAGENT_GEAR_WARN") or {}
                        _prev_sg_gear = (_last_sg.get("details") or {}).get("gear") if isinstance(_last_sg, dict) else None
                        if _prev_sg_gear != _qa.gear:
                            inject_steps.append({
                                "systemMessage": {
                                    "systemMessage": _sg_msg,
                                    "render_info": {"markdown": _sg_msg},
                                }
                            })
                            tracker.record_event(
                                session_id=conversation_id,
                                event_type="SUBAGENT_GEAR_WARN",
                                original_tokens=0,
                                optimized_tokens=0,
                                details={"gear": _qa.gear, "context_tokens": int(history_mass or 0)},
                            )
                except Exception:
                    pass
            except Exception:
                pass
        except Exception:
            pass
    # 6.5 Compaction survival + one-shot first-prompt prior-session match.
    try:
        from tokensafe.transcript_recall import maybe_match_first_prompt, remember_session
        from tokensafe.compaction_recovery import consume_digest
        remember_session(conversation_id, transcript_path, agent="antigravity", cwd=hook_cwd)
        _digest = consume_digest(conversation_id, transcript_path, "antigravity", cwd=hook_cwd)
        if _digest:
            inject_steps.append({
                "systemMessage": {
                    "systemMessage": _digest,
                    "render_info": {
                        "markdown": "♻️ **TokenSafe**: restored the context the last compaction dropped."
                    },
                }
            })
        if last_user_input:
            # 6.6 Deterministic OUMV Intent Pre-Brief (new user turn only, <= 220 tok, EN+RU)
            if is_new_turn and hook_cwd:
                try:
                    from tokensafe.oumv_intent import build_oumv_prebrief
                    _pb = build_oumv_prebrief(last_user_input, hook_cwd)
                    if _pb:
                        inject_steps.append({
                            "systemMessage": {
                                "systemMessage": _pb,
                                "render_info": {"markdown": "🧭 **TokenSafe OUMV**: pre-brief attached."},
                            }
                        })
                except Exception:
                    pass
            _prior = maybe_match_first_prompt(
                tracker=tracker,
                session_id=conversation_id,
                prompt=last_user_input,
                cwd=hook_cwd,
                transcript_path=transcript_path,
                already_checked=bool(recent_events.get("PRIOR_CONTEXT_INJECTED")),
            )
            if _prior:
                inject_steps.append({
                    "systemMessage": {
                        "systemMessage": _prior,
                        "render_info": {
                            "markdown": "🧠 **TokenSafe Memory**: surfaced relevant prior-session pointers."
                        },
                    }
                })
    except Exception:
        pass
    # 6.7 Drain one-shot advisories queued by PreToolUse on `allow` decisions
    #     (Antigravity hides PreToolUse `reason` when decision == "allow").
    try:
        from tokensafe.protocol_enforcement import drain_pending_advisories
        _notes = drain_pending_advisories(conversation_id, max_items=3)
        if _notes:
            _joined = "\n".join(f"• {n}" for n in _notes)
            inject_steps.append({
                "systemMessage": {
                    "systemMessage": f"[TokenSafe Hints]\n{_joined}",
                    "render_info": {"markdown": "💡 **TokenSafe Hints**: optimization advisories queued from recent tool calls."},
                }
            })
    except Exception:
        pass

    return {"injectSteps": inject_steps} if inject_steps else {}


def main():
    try:
        from tokensafe.stdio_io import read_stdin_text
        raw_input = read_stdin_text()
        if not raw_input.strip():
            print(json.dumps({}))
            return
        payload = json.loads(raw_input)
        if not isinstance(payload, dict):
            print(json.dumps({}))
            return
        response = _handle(payload)
        if not isinstance(response, dict):
            response = {}
    except Exception:
        # Fail-open: never block user prompt submission on internal/SQLite errors
        response = {}

    print(json.dumps(response))

if __name__ == "__main__":
    main()
    # Skip interpreter finalization: a worker thread may still be inside
    # OpenSSL, and OPENSSL_cleanup under it is a SIGSEGV (see
    # tokensafe/hook_exit.py). The response is already flushed.
    from tokensafe.hook_exit import exit_hook
    exit_hook(0)

