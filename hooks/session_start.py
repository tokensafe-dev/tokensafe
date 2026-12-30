#!/usr/bin/env python3
"""
Antigravity Lifecycle Hook: SessionStart
Fires once when a new session starts. Accepts the same injectSteps step types
as PreInvocation (hooks.md contract) and carries the one-shot context that
used to run inside PreInvocation on every turn — mirroring the SessionStart
pattern of Claude Code / Cursor / Gemini CLI: session-scoped state is injected
once as a persistent systemMessage, not re-sent on every turn.

Injects:
1. TokenSafe protocol directives (persistent systemMessage — replaces the
   per-turn ephemeral reminders and the every-5th-turn re-nudge)
2. Quota / community-limit warning banner (user-facing markdown)
3. Environment bloat warning (heavy MCP servers, oversized rule files)
Also kicks off the background OS update notification check and the
zero-config community-license issuance (anonymous free-tier identity).
"""

import sys
import os
import json

HOOK_DIR = os.path.dirname(os.path.realpath(__file__))
PROJECT_ROOT = os.path.dirname(HOOK_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe.metrics import MetricsTracker
from tokensafe.license_manager import LicenseManager
from tokensafe.environment_auditor import EnvironmentAuditor
from tokensafe.adapter_core import build_directives, session_header


def _rendered_step(markdown: str) -> dict:
    """systemMessage step with a user-facing banner; the model sees only the
    systemMessage text (empty here), the user sees render_info.markdown."""
    return {
        "systemMessage": {
            "systemMessage": "",
            # render_info.markdown, not metadata: Antigravity 2.40.0 panics in
            # scrubMessage when a hook returns a non-empty map<string,string>
            # (proto_utils.go:34 -> mapReflect.Range), and the whole hook
            # result is then discarded fail-open.
            "render_info": {"markdown": markdown},
        }
    }


def _guest_pitch_step(quota: dict):
    """One-shot Guest-mode pitch: fires on the first session of a machine that
    runs below the 500K free tier (offline guest or a fresh anonymous 50K
    community license), then never again (marker file in the data dir). The
    80%/100% quota banners cover every later nudge, so this must not become
    per-turn nagging. Anonymous guest machines never see the interactive
    installer prompt, so this is their only 500K-for-login touchpoint."""
    try:
        limit = quota.get("monthly_limit")
        if limit is None or int(limit) >= 500000:
            return None
        from tokensafe.paths import resolve_data_dir
        marker_path = os.path.join(resolve_data_dir(), ".guest_pitch_shown")
        os.makedirs(os.path.dirname(marker_path), exist_ok=True)
        try:
            _fd = os.open(marker_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return None
        with os.fdopen(_fd, "w", encoding="utf-8") as marker:
            marker.write("1")
        return _rendered_step(
            "⚡ **TokenSafe Guest mode**: savings pause at 50,000 tokens/month. "
            "Run `tokensafe login` in your terminal to unlock 500,000 free tokens/month (10x) "
            "plus your personal savings dashboard. Takes about a minute."
        )
    except Exception:
        return None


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

    # hooks.md: hook CWD is the plugin directory, not the workspace — use the
    # workspacePaths from the payload for project-scoped audits. Hosts that omit
    # workspacePaths still expose cwd; accepting it lets a folder-of-repos
    # session get the per-subproject routing brief instead of nothing.
    raw_ws = payload.get("workspacePaths")
    workspace_paths = [str(w) for w in raw_ws if str(w).strip()] if isinstance(raw_ws, list) else []
    declared_workspace = bool(workspace_paths)
    payload_cwd = str(payload.get("cwd") or "").strip()
    # workspace_root stays the audit root (cwd fallback included); explicit_root
    # is what the host actually opened, and the ONLY gate for the cold-start
    # brief. A plain chat with neither field must stay banner-free.
    workspace_root = workspace_paths[0] if workspace_paths else (payload_cwd or os.getcwd())
    explicit_root = workspace_paths[0] if workspace_paths else payload_cwd
    conversation_id = str(payload.get("conversationId") or payload.get("sessionId") or "")
    try:
        from tokensafe.paths import save_active_workspace, ensure_tokensafe_gitignore
        from tokensafe.paths import is_project_root, is_plugin_or_system_dir
        if explicit_root and os.path.isdir(explicit_root) and not is_plugin_or_system_dir(explicit_root):
            save_active_workspace(explicit_root)
            ensure_tokensafe_gitignore(explicit_root)
    except Exception:
        pass

    try:
        from tokensafe.protocol_enforcement import note_session_start
        note_session_start(
            str(payload.get("conversationId") or ""),
            workspace=workspace_root,
            agent="antigravity",
        )
    except Exception:
        pass

    _is_subagent = bool(payload.get("isSubagent") or payload.get("parentConversationId"))
    if not _is_subagent and conversation_id:
        try:
            from tokensafe.session_budgets import classify_session as _classify_sess
            _is_subagent = _classify_sess(conversation_id) == "subagent"
        except Exception:
            pass

    # Routing brief first: its verdicts decide which conditional directive
    # bullets apply, and the block states the workspace it describes so a
    # replayed payload is inert.
    routing = ""
    facts = {"oumv": True, "multi_root": True, "catalogs": True}
    if not _is_subagent:
        try:
            from tokensafe.paths import is_plugin_or_system_dir as _is_system_dir
            from tokensafe.session_brief import (
                build_workspace_brief as _build_brief,
                workspace_roots_from_env as _roots_from_env,
            )
            if explicit_root and os.path.isdir(explicit_root) and not _is_system_dir(explicit_root):
                _extra_roots = workspace_paths[1:] + _roots_from_env()
                routing = _build_brief(explicit_root, include_live=True, extra_workspaces=_extra_roots)
                from tokensafe.workspace_facts import directive_facts
                facts = directive_facts(routing, explicit_root, _extra_roots)
        except Exception:
            pass
    # Rules dedup: the installed ~/.gemini/GEMINI.md already carries the
    # protocol for an Antigravity install; only the dynamic state follows.
    try:
        from tokensafe.rule_marker import rule_block_current, rule_block_major_current
        _rules_installed = rule_block_current("gemini") or rule_block_major_current("gemini")
    except Exception:
        _rules_installed = False
    try:
        directives = session_header(explicit_root or workspace_root)
        if not _rules_installed:
            directives = f"{directives}\n{build_directives(**facts)}"
    except Exception:
        directives = ""
    try:
        from tokensafe.protocol_enforcement import session_mode_line
        mode_line = session_mode_line()
        if mode_line:
            directives = f"{directives}\n{mode_line}"
    except Exception:
        pass
    # Cold-start brief: the God Nodes banner is mapped only for a real project
    # (declared workspacePaths or a project-marked cwd). A plain chat's cwd
    # (home, plugin/system dir) must stay banner-free. The routing brief also
    # accepts a container-of-repos folder, where God Nodes has no single root.
    try:
        from tokensafe.paths import is_project_root, is_plugin_or_system_dir
        if explicit_root and os.path.isdir(explicit_root) and not is_plugin_or_system_dir(explicit_root):
            extra = []
            # The FTS index is otherwise built by the first search (seconds) and a
            # cold graph crawl does not fit the hook's 10 s budget: warm both after
            # this hook returns, in a detached child.
            try:
                from tokensafe.startup_warm import warm_async

                if declared_workspace or is_project_root(explicit_root):
                    warm_async(explicit_root)
            except Exception:
                pass
            if not _is_subagent and (declared_workspace or is_project_root(explicit_root)):
                from tokensafe.graph_engine import GraphEngine
                # Use the warm cache only: on a cold repo, warm_async() already builds
                # the graph in the background, so running get_instance() synchronously
                # here would race the child process and stall SessionStart.
                graph = GraphEngine.get_cached(explicit_root)
                banner = graph.format_topology_banner() if graph is not None else ""
                if banner:
                    extra.append(
                        f"{banner}\n"
                        "⚡ Core God Nodes and dependency hubs mapped above. "
                        "Call 'tokensafe:repo_map(view=\"graph\", project_path=...)' for full dependency trees."
                    )
                elif graph is None:
                    extra.append(
                        "⚡ Graph index warming in background; call 'tokensafe:repo_map(view=\"graph\", project_path=...)' if needed immediately."
                    )
            # Routing brief was built before the directives (its verdicts
            # decide which conditional bullets apply).
            if routing:
                extra.append(routing)
            if extra:
                directives = f"{directives}\n\n" + "\n".join(extra)
    except Exception:
        pass

    system_sections = [directives]

    mistake_guard = None
    try:
        from tokensafe.mistakes import MistakesLedger
        if workspace_root:
            MistakesLedger.revalidate_against_code(project_root=workspace_root)
        mistake_guard = MistakesLedger.get_guard_prompt(project_root=workspace_root, session_id=conversation_id)
        if mistake_guard:
            system_sections.append(mistake_guard)
    except Exception:
        pass
    try:
        if not _is_subagent and explicit_root and os.path.isdir(explicit_root):
            from tokensafe.session_handoff import latest_capsule_banner
            _cap = latest_capsule_banner(explicit_root)
            if _cap:
                system_sections.append(_cap)
    except Exception:
        pass

    try:
        if workspace_paths and not _is_subagent:
            from tokensafe.snapshot import build_workspace_snapshot
            _snap_cap = 750 if _rules_installed else 1400
            snapshot = build_workspace_snapshot(workspace_root, max_bytes=_snap_cap)
            if snapshot:
                system_sections.append(snapshot)
    except Exception:
        pass

    try:
        if not _is_subagent:
            from tokensafe.adapter_core import format_cumulative_banner
            cum_banner = format_cumulative_banner()
            if cum_banner:
                system_sections.append(cum_banner)
    except Exception:
        pass

    inject_steps = [
        {"systemMessage": {"systemMessage": "\n\n".join(system_sections), "metadata": {}}}
    ]

    # One-shot audit from the previous session (Stop hook): surface a session
    # that did code work with zero TokenSafe MCP calls, then delete the marker.
    try:
        from tokensafe.protocol_enforcement import consume_audit_note
        audit_note = consume_audit_note(workspace_root)
        if audit_note:
            inject_steps.append(_rendered_step(audit_note))
    except Exception:
        pass

    try:
        tracker = MetricsTracker()
        if mistake_guard:
            try:
                import hashlib as _hashlib
                import re as _re
                _norm = _re.sub(r"(?m)^•\s+(?:just now|\d+[smhd]\s+ago|earlier):\s*", "• ", mistake_guard)
                _ghash = _hashlib.sha256(_norm.encode("utf-8", errors="replace")).hexdigest()[:16]
                tracker.record_event(
                    session_id=conversation_id,
                    event_type="ANTI_STUCK_INJECTED",
                    original_tokens=0,
                    optimized_tokens=0,
                    details={"guard_hash": _ghash, "source": "session_start"},
                )
            except Exception:
                pass
        quota = LicenseManager.check_quota(tracker)
        if quota.get("warning"):
            inject_steps.append(_rendered_step(quota["warning"]))
        pitch = _guest_pitch_step(quota)
        if pitch:
            inject_steps.append(pitch)
    except Exception:
        pass

    try:
        from tokensafe.version_checker import VersionChecker
        VersionChecker.notify_os_update_background()
    except Exception:
        pass

    # Variant A: Anonymous installs stay on 50k Guest mode until `tokensafe login`
    # unlocks the 500k Community license (never auto-issue 500k in SessionStart).

    try:
        bloat_warning = EnvironmentAuditor.get_bloat_warning(workspace_root=workspace_root)
        if bloat_warning:
            inject_steps.append(_rendered_step(bloat_warning))
    except Exception:
        pass

    try:
        from tokensafe.burn_monitor import get_burn_warnings
        burn_warn = get_burn_warnings(
            agent="antigravity",
            session_id=str(payload.get("conversationId") or ""),
            transcript_path=str(payload.get("transcriptPath") or ""),
            source=str(payload.get("source") or ""),
        )
        if burn_warn:
            inject_steps.append(_rendered_step(burn_warn))
    except Exception:
        pass

    # Compaction survival (the host has no PreCompact/PostCompact event, so the
    # marker comes from the usage-ledger fallback on the previous Stop).
    try:
        from tokensafe.transcript_recall import remember_session
        from tokensafe.compaction_recovery import consume_digest
        _sid = str(payload.get("conversationId") or "")
        _tp = str(payload.get("transcriptPath") or "")
        remember_session(_sid, _tp, agent="antigravity", cwd=workspace_root)
        _digest = consume_digest(_sid, _tp, "antigravity")
        if _digest:
            inject_steps.append({
                "systemMessage": {
                    "systemMessage": _digest,
                    "render_info": {
                        "markdown": "♻️ **TokenSafe**: restored the context the last compaction dropped."
                    },
                }
            })
    except Exception:
        pass

    # Resume card: a fresh session in a project with prior work starts from
    # the last handoff + standing decisions instead of re-reading.
    try:
        from tokensafe.session_handoff import resume_card_for_session
        _card = resume_card_for_session(
            str(payload.get("conversationId") or ""),
            workspace_root,
            source=str(payload.get("source") or ""),
        )
        if _card:
            inject_steps.append(_rendered_step(_card))
    except Exception:
        pass

    print(json.dumps({"injectSteps": inject_steps}))


if __name__ == "__main__":
    main()
    # Skip interpreter finalization: a worker thread may still be inside
    # OpenSSL, and OPENSSL_cleanup under it is a SIGSEGV (see
    # tokensafe/hook_exit.py). The response is already flushed.
    from tokensafe.hook_exit import exit_hook
    exit_hook(0)

