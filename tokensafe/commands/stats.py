"""Auto-modularized CLI command handlers for ``tokensafe.cli``."""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

from typing import Any, List

import time

def _describe_age(timestamp: float) -> str:
    """`3h ago` for an epoch stamp; "just now" under a minute.

    A raw epoch in a status line reads as noise, and rounding 40 seconds up to
    "1m ago" makes a command that just ran look stale."""
    delta = max(0.0, time.time() - float(timestamp or 0))
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"




def handle_status(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.installer import AgentInstaller
    from tokensafe.license_manager import LicenseManager
    from tokensafe.telemetry_sync import TelemetrySync
    tracker = MetricsTracker()
    print("\n\033[1m\033[36m⚡ TOKENSAFE STATUS ⚡\033[0m\n")
    # Hooks wiring (best-effort scan of agent config files and plugin dirs)
    active_agents = []
    for key, info in AgentInstaller.detect_available_agents().items():
        hit = any(info.get(pk) and os.path.exists(info[pk]) for pk in
                  ("target_path", "plugin_path", "skills_path", "agents_md_path", "rules_path", "extension_path"))
        cfg = info.get("config_path")
        if not hit and cfg and os.path.exists(cfg):
            try:
                with open(cfg, "r", encoding="utf-8", errors="replace") as f:
                    hit = "tokensafe" in f.read().lower()
            except Exception as _ts_exc:
                _ts_record_swallowed('commands.stats', _ts_exc)
        if hit:
            active_agents.append(key)
    if active_agents:
        print(f"  Hooks:     \033[32m✔ active\033[0m in {len(active_agents)} agent(s): {', '.join(active_agents)}")
    else:
        print("  Hooks:     \033[33m○ not detected\033[0m — run \033[1mtokensafe install\033[0m to configure your agents")
    # Context Quality Health Indicator (S/A/B/C/F)
    try:
        from tokensafe.quality_score import ContextQualityScore
        q_score = ContextQualityScore.evaluate(tracker)
        color = "\033[32m" if q_score["grade"] in ("S", "A") else ("\033[33m" if q_score["grade"] == "B" else "\033[31m")
        tax_str = f"~{q_score['static_tax_tokens']:,} tok/turn" if q_score['static_tax_tokens'] else "0 tok/turn"
        print(f"  Context:   {color}\033[1mGrade {q_score['grade']} ({q_score['label']})\033[0m — {q_score['headroom_pct']:.0f}% headroom (static tax: {tax_str})")
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.stats', _ts_exc)
    # The value moment: recent measured savings
    weekly = tracker.get_weekly_saved()
    _est_w = int(weekly.get("saved_tokens_estimated", 0) or 0)
    _est_suffix = f" (+{_est_w:,} est.)" if _est_w else ""
    print(f"  This Week: \033[32m\033[1m{weekly['saved_tokens']:,} measured tokens saved\033[0m{_est_suffix} across {weekly['events']:,} events")
    # Tier + quota state
    tier, payload = LicenseManager.get_active_license()
    quota = LicenseManager.check_quota(tracker)
    if tier == "guest":
        q_saved = int(quota.get("monthly_saved", 0))
        q_limit = int(quota.get("monthly_limit") or LicenseManager.tier_monthly_limit("guest"))
        free_limit = LicenseManager.tier_monthly_limit("free")
        q_pct = min(100, int(q_saved / q_limit * 100)) if q_limit else 0
        q_state = "\033[31mQUOTA REACHED (Optimizers paused)\033[0m" if quota.get("is_quota_exceeded") else f"{q_pct}% of monthly guest limit"
        print(f"  Tier:      \033[33mGUEST (Offline)\033[0m — {q_saved:,} / {q_limit:,} tokens ({q_state})")
        print(f"  Unlock {free_limit // 1000}k: Run \033[36mtokensafe login\033[0m for free Community account & Web Dashboard")
    elif tier == "free":
        q_saved = int(quota.get("monthly_saved", 0))
        q_limit = int(quota.get("monthly_limit") or LicenseManager.tier_monthly_limit("free"))
        q_pct = min(100, int(q_saved / q_limit * 100)) if q_limit else 0
        q_state = "\033[31mQUOTA REACHED — Pro optimizations paused\033[0m" if quota.get("is_quota_exceeded") else f"{q_pct}% of monthly measured quota"
        print(f"  Tier:      \033[33mCOMMUNITY (Free Account)\033[0m — {q_saved:,} / {q_limit:,} tokens ({q_state})")
        print("  Upgrade:   https://tokensafe.dev/signup ($9/mo Solo · 7-Day Team Trial)")
    else:
        print(f"  Tier:      \033[32m{tier.upper()}\033[0m (Unlimited)")
    for notice in LicenseManager.license_notices():
        print(f"  License:   \033[33m⚠ {notice}\033[0m")

    profile, _sextant_tier = oumv_policy.current()
    if profile == oumv_policy.PROFILE_READ_ONLY:
        print(f"  Sextant:   \033[33mread-only\033[0m (observe everywhere; change/verify on Solo+)")
    else:
        print(f"  Sextant:   \033[32mfull\033[0m (change and verify the running app)")
    # Verifiable egress transparency: what left this machine today
    try:
        from tokensafe.egress_counter import today_counts
        _eg = today_counts()
        print(f"  Egress:    today — {_eg['telemetry']} telemetry outbound requests")
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.stats', _ts_exc)
    # Cloud heartbeat (non-blocking; keeps the machine visible server-side)
    try:
        TelemetrySync.sync_background()
        sync_status = TelemetrySync.get_sync_status()
        pending = int(sync_status.get("pending_events", 0) or 0)
        state = str(sync_status.get("license_state") or "")
        failures = int(sync_status.get("consecutive_failures", 0) or 0)
        if state == "invalid" and not failures:
            print("  Cloud:     \033[33m⚠ license invalid — syncing anonymously\033[0m")
        elif state in ("invalid", "revoked", "deleted", "expired"):
            reason = sync_status.get("last_error") or f"license {state}"
            print(f"  Cloud:     \033[33m⚠ {reason}\033[0m ({pending:,} events queued)")
        elif pending:
            if failures:
                reason = sync_status.get("last_error") or f"{failures} consecutive sync failure(s)"
                print(f"  Cloud:     \033[33m⚠ {pending:,} events queued — last sync error: {reason}\033[0m")
            else:
                print(f"  Cloud:     {pending:,} events queued for telemetry sync (background)")
        elif failures:
            reason = sync_status.get("last_error") or "last sync failed"
            print(f"  Cloud:     \033[33m⚠ {reason}\033[0m")
        else:
            print("  Cloud:     \033[32m✔ telemetry up to date\033[0m")
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.stats', _ts_exc)
    # Distillation cache visibility (get_stats existed but was never surfaced anywhere)
    try:
        from tokensafe.distiller_cache import DistillationCache
        cstats = DistillationCache.get_stats()
        lookups = cstats["hits"] + cstats["misses"]
        if lookups:
            print(f"  Cache:     \033[32m{cstats['hit_ratio_pct']}% distillation cache hit ratio\033[0m ({cstats['hits']:,}/{lookups:,} lookups · {cstats['persistent_entries']:,} entries on disk)")
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.stats', _ts_exc)
    print()


def handle_budget(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.governor import ContextBudget
    from tokensafe.quality_score import ContextQualityScore
    from tokensafe.environment_auditor import EnvironmentAuditor
    tracker = MetricsTracker()
    model = args[1] if len(args) > 1 and not args[1].startswith("-") else ""
    transcript = ""
    for a in args[1:]:
        if a.startswith("--transcript="):
            transcript = a.split("=", 1)[1]
        elif a.endswith(".jsonl"):
            transcript = a
    budget = ContextBudget.estimate(tracker, session_id="mcp_session", model=model, transcript_path=transcript)
    audit = EnvironmentAuditor.audit()
    q_score = ContextQualityScore.calculate(budget=budget, audit=audit)

    color = "\033[32m" if q_score["grade"] in ("S", "A") else ("\033[33m" if q_score["grade"] == "B" else "\033[31m")
    print("\n\033[1m\033[36m⚡ TOKENSAFE CONTEXT QUALITY & BUDGET HUD ⚡\033[0m\n")
    points = "not scored" if q_score["score"] is None else f"{q_score['score']}/100 pts"
    print(f"  Health Grade:    {color}\033[1mGrade {q_score['grade']} ({q_score['label']})\033[0m — {points}")
    if q_score["headroom_pct"] is None:
        print(f"  Window Headroom: not measured yet (window: {budget['window_tokens']:,} tokens)")
    else:
        print(f"  Window Headroom: {color}{q_score['headroom_pct']:.1f}% free\033[0m ({budget['used_estimated']:,} / {budget['window_tokens']:,} tokens estimated)")
    print(f"  Static Tax:      ~{q_score['static_tax_tokens']:,} tokens on every API turn")
    print(f"  Breakdown:       tools: {budget['breakdown']['tools']:,} | history: {budget['breakdown']['history']:,} | prompts: {budget['breakdown']['prompts']:,}")
    composition = budget.get("request_composition") or {}
    if composition.get("measured"):
        print(
            f"  Last request:    {composition['total']:,} tokens = "
            f"schema {composition['schema']:,} + history {composition['history']:,} "
            f"+ tool results {composition['tool_results']:,}"
        )
        if composition.get("inlined_history"):
            print(
                f"                   (history counted in the body: {composition['inlined_history']:,}; "
                "the rest is the prefix the host keeps)"
            )
    intake = int(budget.get("session_intake_tokens") or 0)
    if intake:
        print(f"  Session intake:  {intake:,} tokens read across this session (not the prompt size)")
    if q_score["deductions"]:
        print(f"  Deductions:      {', '.join(q_score['deductions'])}")
    print(f"  Recommendation:  {budget['recommendation']}\n")


def handle_compact(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    if len(args) < 2:
        print("Usage: tokensafe compact <path_to_transcript.jsonl>")
        sys.exit(1)
    transcript_path = args[1].strip()
    from tokensafe.history_compactor import HistoryCompactor
    ledger, orig_t, fold_t, stats = HistoryCompactor.fold_transcript(transcript_path, invocation_num=3)
    if not ledger:
        print("\n\033[33m○ Transcript not compactable (requires >= 4 steps and >= 1,000 history tokens).\033[0m\n")
        sys.exit(0)
    print("\n\033[1m\033[36m⚡ TOKENSAFE COMPACT CONVERSATION ⚡\033[0m\n")
    print(f"  Original history: {orig_t:,} tokens")
    print(f"  Compacted ledger: {fold_t:,} tokens")
    print(f"  Tokens saved:     \033[32m\033[1m+{orig_t - fold_t:,} tokens\033[0m\n")
    print(ledger)
    print()


def handle_savings(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.savings import build_savings_report

    report = build_savings_report()
    if "--json" in args:
        import json as _json
        print(_json.dumps(report, indent=2, ensure_ascii=False))
    else:
        last = report.get("last_event") or {}
        print("\n\033[1m\033[36m⚡ TOKENSAFE SAVINGS (canonical) ⚡\033[0m\n")
        print(f"  Data dir:            {report['data_dir']}")
        print(f"  Events / sessions:   {report['total_events']} / {report['sessions']}")
        print(f"  Measured saved:      {report['saved_tokens_measured']:,} tokens")
        print(f"  Estimated (not measured): {report['saved_tokens_estimated']:,} tokens")
        if report.get("saved_tokens_legacy_unclassified"):
            print(f"  Legacy (unclassified): {report['saved_tokens_legacy_unclassified']:,} tokens")
        print(f"  Synced to cloud:     {report['pruned_synced_saved_tokens']:,} tokens (subset of live)")
        if last:
            print(f"  Last event:          {last.get('event_type')} — {last.get('saved_tokens'):,} tokens at {last.get('timestamp')}")
        print()


def handle_statusline(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.statusline import render_statusline
    line = render_statusline()
    if line:
        print(line)


def handle_ingress(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    sub = args[1] if len(args) > 1 else "stats"
    as_json = "--json" in args
    if sub in ("show", "get"):
        hash_ref = args[2] if len(args) > 2 else ""
        if not hash_ref:
            print("Usage: tokensafe ingress show <hash> [--section N] [--query TEXT] [--max-tokens N] [--json]")
            sys.exit(1)
        section = None
        query = ""
        max_tokens = 1500
        idx = 3
        while idx < len(args):
            arg = args[idx]
            if arg in ("--section", "--query", "--max-tokens") and idx + 1 < len(args):
                value = args[idx + 1]
                idx += 1
                if arg == "--section":
                    try:
                        section = int(value)
                    except ValueError:
                        pass
                elif arg == "--query":
                    query = value
                else:
                    try:
                        max_tokens = int(value)
                    except ValueError:
                        pass
            idx += 1
        from tokensafe.ingress_staging import show
        result = show(hash_ref, section=section, query=query, max_tokens=max_tokens)
        if as_json:
            import json as _json
            print(json.dumps(result, indent=2, ensure_ascii=False))
        elif result.get("ok") and result.get("text"):
            print(result["text"])
        elif result.get("ok"):
            for item in result.get("sections") or []:
                lines = item.get("lines") or ["", ""]
                print(f"  {item['index']}. {item.get('title') or 'section'} "
                      f"(~{item.get('tokens')} tok, L{lines[0]}-L{lines[1]})")
        else:
            print(result.get("reason") or "not found")
    else:
        from tokensafe.ingress_staging import stats
        result = stats()
        if as_json:
            import json as _json
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print(
                f"Ingress: {result['staged']} staged · {result['fetched']} fetched · "
                f"fetch rate {result['fetch_rate_pct']}%"
            )


def handle_recall(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    query, scope, turn_id = "", "project", ""
    since = until = transcript_path = ""
    limit = 10
    as_json = "--json" in args
    idx = 1
    while idx < len(args):
        arg = args[idx]
        value = ""
        key = arg
        if arg.startswith("--") and "=" in arg:
            key, value = arg.split("=", 1)
        if key in ("--sessions", "--scope") and not value and idx + 1 < len(args):
            value = args[idx + 1]
            idx += 1
        if key in ("--limit",) and not value and idx + 1 < len(args):
            value = args[idx + 1]
            idx += 1
        if key in ("--since", "--until", "--transcript", "--id") and not value and idx + 1 < len(args):
            value = args[idx + 1]
            idx += 1
        if key in ("--sessions", "--scope"):
            scope = value or scope
        elif key == "--limit":
            try:
                limit = int(value)
            except ValueError:
                pass
        elif key == "--since":
            since = value
        elif key == "--until":
            until = value
        elif key == "--transcript":
            transcript_path = value
        elif key == "--id":
            turn_id = value
        elif not arg.startswith("-") and not query:
            query = arg
        idx += 1
    from tokensafe.transcript_recall import drill_down, search
    session_id = os.environ.get("TOKENSAFE_SESSION_ID", "")
    if turn_id:
        result = drill_down(
            turn_id,
            scope="all",
            cwd=os.getcwd(),
            session_id=session_id,
            transcript_path=transcript_path,
        )
    else:
        result = search(
            query=query,
            scope=scope,
            cwd=os.getcwd(),
            session_id=session_id,
            transcript_path=transcript_path,
            since=since,
            until=until,
            limit=limit,
        )
    if as_json:
        import json as _json
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(result.get("text") or result.get("reason") or "(no results)")


def handle_memory(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.project_memory import ProjectMemory

    action = "list"
    root = os.getcwd()
    positional: list = []
    kind, why, files = "decision", "", []
    supersedes, topic = "", ""
    min_score = None
    show_all = "--all" in args
    as_json = "--json" in args
    dry_run = "--dry-run" in args or not ("--yes" in args or "--force" in args)
    limit = 20
    stats_days = 30
    idx = 1
    while idx < len(args):
        arg = args[idx]
        value = ""
        key = arg
        if arg.startswith("--") and "=" in arg:
            key, value = arg.split("=", 1)
        if key in ("--root", "--kind", "--why", "--files", "--limit", "--days", "--supersedes", "--topic", "--min-score") and not value and idx + 1 < len(args):
            value = args[idx + 1]
            idx += 1
        if key == "--root":
            root = value or root
        elif key == "--kind":
            kind = (value or kind).strip().lower()
        elif key == "--why":
            why = value
        elif key == "--files":
            files = [part.strip() for part in value.split(",") if part.strip()]
        elif key == "--supersedes":
            supersedes = value.strip()
        elif key == "--topic":
            topic = value.strip()
        elif key == "--min-score":
            try:
                min_score = float(value)
            except ValueError:
                pass
        elif key == "--limit":
            try:
                limit = int(value)
            except ValueError:
                pass
        elif key == "--days":
            try:
                stats_days = int(value)
            except ValueError:
                pass
        elif not arg.startswith("-"):
            positional.append(arg)
        idx += 1
    if positional and positional[0] in ("add", "list", "pending", "confirm", "drop", "prune", "stats"):
        action = positional.pop(0)
    memory = ProjectMemory(root)

    def _row(entry: dict) -> str:
        age = "now"
        try:
            seconds = max(0, int(time.time() - float(entry.get("ts") or 0.0)))
            age = f"{seconds // 3600}h" if seconds >= 3600 else f"{seconds // 60}m"
        except (TypeError, ValueError):
            pass
        from tokensafe.memory_guard import resolve_trust_ring
        ring = str(entry.get("trust_ring") or "").strip().upper() or resolve_trust_ring(
            str(entry.get("author") or ""), str(entry.get("source") or ""),
        )
        who = "user" if entry.get("author") == "user" else str(entry.get("source") or "manual")
        topic_tag = f" #{entry['topic']}" if entry.get("topic") else ""
        sup_tag = f" [superseded -> {entry.get('superseded_by')}]" if entry.get("status") == "superseded" else ""
        return f"  {str(entry.get('id')):<12} [{ring}] {who:<10} {age:<5} {' '.join(str(entry.get('text') or '').split())[:100]}{topic_tag}{sup_tag}"

    if action == "add":
        text = " ".join(positional).strip()
        if not text:
            print("usage: tokensafe memory add \"<text>\" [--why \"reason\"] [--files a,b] [--kind decision] [--supersedes <id>] [--topic <name>]")
            sys.exit(2)
        entry = memory.remember(
            kind, text, files=files, source="manual", author="user", why=why,
            supersedes=supersedes, topic=topic,
        )
        sup_note = f", supersedes={entry['supersedes']}" if entry.get("supersedes") else ""
        print(f"stored {entry.get('id')} ({entry.get('kind')}, [{entry.get('trust_ring', 'U')}], author=user{sup_note}): {' '.join(str(entry.get('text') or '').split())[:120]}")
        return
    if action == "confirm":
        if not positional:
            print("usage: tokensafe memory confirm <id>"); sys.exit(2)
        entry = memory.confirm(positional[0])
        if not entry:
            print(f"no pending entry {positional[0]}")
            sys.exit(1)
        print(f"confirmed {positional[0]}")
        return
    if action == "drop":
        if not positional:
            print("usage: tokensafe memory drop <id>"); sys.exit(2)
        dropped = memory.drop(positional[0])
        if not dropped:
            print(f"no pending entry {positional[0]}")
            sys.exit(1)
        print(f"dropped {positional[0]}")
        return
    if action == "prune":
        if "--all" in args:
            from tokensafe.project_memory import prune_all_projects

            report = prune_all_projects(dry_run=dry_run)
            if as_json:
                print(json.dumps(report, indent=2, ensure_ascii=False))
                return
            mode = "dry-run" if dry_run else "removed"
            print(f"memory prune --all ({mode}): {report['removed']} noise row(s) in {report['projects']} project(s)")
            for name, row in sorted(report["by_project"].items()):
                print(f"  {name[:12]}: {row['removed']}")
            if dry_run and report["removed"]:
                print("rerun with --yes to delete these rows")
            return
        result = memory.prune_noise(dry_run=dry_run)
        if as_json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return
        mode = "dry-run" if dry_run else "removed"
        print(f"memory prune ({mode}): {result['removed']} noise row(s) · kept {result['decisions_kept']} decision(s), {result['notes_kept']} note(s)")
        for sample in result["samples"]:
            print(f"  - {sample}")
        if dry_run and result["removed"]:
            print("rerun with --yes to delete these rows")
        return
    if action == "stats":
        from tokensafe.project_memory import all_projects_stats

        report = all_projects_stats(days=stats_days)
        current = memory.stats(days=stats_days)
        report["current"] = current
        if as_json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return
        totals = report["totals"]
        accept = "n/a" if totals["acceptance_pct"] is None else f"{totals['acceptance_pct']}%"
        print(f"memory stats ({report['days']}d): {totals['constraints']} user constraint(s) · "
              f"{totals['agent_decisions']} agent decision(s) · {totals['pending']} pending")
        print(f"  confirmed {totals['confirmed']} / dropped {totals['dropped']} → acceptance {accept} · "
              f"repeats {totals['repeats']} · superseded {totals.get('superseded', 0)} · "
              f"trust_blocked {totals.get('trust_blocked', 0)} · noise hidden {totals['noise_hidden']}")
        print(f"  projects with memory: {report['projects']} · this project: "
              f"{current['constraints']} constraint(s), {current['pending']} pending, "
              f"{current.get('superseded', 0)} superseded, {current.get('trust_blocked', 0)} trust_blocked")
        print("  targets before sync: acceptance >= 50%, repeats < 10% of constraints")
        return
    if action == "pending":
        pending = memory.pending()
        if as_json:
            print(json.dumps({"root": root, "pending": pending}, indent=2, ensure_ascii=False))
            return
        if not pending:
            print("no pending decisions")
            return
        print(f"{len(pending)} pending decision(s):")
        for entry in pending:
            print(_row(entry))
            print(f"               tokensafe memory confirm {entry.get('id')}  |  tokensafe memory drop {entry.get('id')}")
        return
    list_query = " ".join(positional).strip()
    recalled = memory.recall(list_query, limit=limit, min_score=min_score, include_superseded=show_all)
    if as_json:
        print(json.dumps(recalled, indent=2, ensure_ascii=False))
        return
    if list_query and recalled.get("zero_inject"):
        print(f"zero-inject: no memory matched '{list_query}' (score {recalled.get('gate_score')} < {recalled.get('gate_threshold')})")
        return
    decisions = (recalled.get("decisions") or []) if list_query else memory.visible_entries("decisions", include_superseded=show_all)[:limit]
    if not decisions:
        hidden = len(memory.load()["decisions"])
        if hidden:
            print(f"no stored decisions ({hidden} hidden as noise/superseded; run tokensafe memory list --all or prune --noise)")
        else:
            print("no stored decisions")
        return
    print(f"{len(decisions)} decision(s):")
    for entry in decisions:
        print(_row(entry))


def handle_prices(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe import pricing as _pricing
    table = _pricing.table()
    if "--json" in args:
        print(json.dumps({"snapshot": _pricing.snapshot(), "models": table}, indent=2, ensure_ascii=False))
        return
    print("\n\033[1m\033[36m⚡ PRICE TABLE (USD per 1M tokens) ⚡\033[0m\n")
    print(f"  {'model match':<20} {'fresh':>8} {'cached':>8} {'write':>8} {'output':>8}")
    for name, rates in sorted(table.items()):
        print(
            f"  {name:<20} {rates['input_miss']:>8.2f} {rates['input_hit']:>8.2f} "
            f"{rates['input_write']:>8.2f} {rates['output']:>8.2f}"
        )
    print(f"\n  Snapshot: {_pricing.snapshot()} · file: {_pricing.config_path()}\n")


def handle_usage(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    tracker = MetricsTracker()
    if "--backfill" in args:
        from tokensafe.usage_ledger import backfill_from_transcripts
        bf = backfill_from_transcripts(tracker=tracker)
        if "--json" not in args:
            print(f"\n  Backfill: {bf['updated']} session(s) updated, {bf['skipped']} skipped · by agent {bf['by_agent']}")
    if "--calibrate" in args:
        from tokensafe.usage_ledger import compute_output_budgets, write_output_budgets
        cal = compute_output_budgets(tracker=tracker)
        written = write_output_budgets(cal) if "--write" in args else ""
        if "--json" in args:
            import json as _json
            print(_json.dumps({**cal, "written": written or None}, indent=2, ensure_ascii=False))
        else:
            print("\n\033[1m\033[36m⚡ OUTPUT BUDGET CALIBRATION (p90 output/call) ⚡\033[0m\n")
            for agent, stats in (cal.get("agents") or {}).items():
                print(f"  {agent:<14} sessions={stats['sessions']:<4} p50={stats['p50']:<8} p90={stats['p90']:<8} budget={stats['budget']}")
            print(f"\n  Default: {cal['default']}" + (f" · written: {written}" if written else "") + "\n")
        return
    session_filter = ""
    for i, a in enumerate(args):
        if a.startswith("--session="):
            session_filter = a.split("=", 1)[1]
        elif a == "--session" and i + 1 < len(args):
            session_filter = str(args[i + 1])
    if session_filter:
        row = tracker.get_usage_session(session_filter)
        if "--json" in args:
            import json as _json
            print(_json.dumps({"source": "transcript-ledger", "session": row}, indent=2, ensure_ascii=False))
        elif not row:
            print(f"\n\033[33m○ No usage recorded for session {session_filter}.\033[0m\n")
            sys.exit(0)
        else:
            out = int(row.get("output_tokens") or 0)
            turns = int(row.get("llm_turns") or 0)
            tools = int(row.get("tool_calls") or 0)
            reason = int(row.get("reasoning_chars") or 0)
            vis = int(row.get("visible_chars") or 0)
            share = round(reason / (reason + vis) * 100, 1) if (reason + vis) else None
            print("\n\033[1m\033[36m⚡ TOKENSAFE OUTPUT USAGE (measured) ⚡\033[0m\n")
            print(f"  Session:             {row['session_id']}  ({row.get('source')})")
            print(f"  Model:               {row.get('model') or 'unknown'}")
            print(f"  Output tokens:       {out:,}")
            print(f"  Model calls / tools: {turns:,} / {tools:,}")
            peak = int(row.get("peak_context_tokens") or 0)
            last_ctx = int(row.get("last_context_tokens") or 0)
            comps = int(row.get("compactions") or 0)
            miss = int(row.get("miss_tokens") or 0)
            miss_events = int(row.get("miss_events") or 0)
            cache_read = int(row.get("cache_read_tokens") or 0)
            total_in = int(row.get("input_tokens") or 0)
            cache_pct = round(cache_read / total_in * 100, 1) if total_in else None
            cache_label = f"{cache_pct}%" if cache_pct is not None else "unknown"
            print(f"  Context:             last {last_ctx:,} · peak {peak:,} · compactions {comps}")
            print(f"  Cache:               read {cache_read:,} ({cache_label}) · miss {miss:,} · miss events {miss_events}")
            cache_write = int(row.get("cache_write_tokens") or 0)
            from tokensafe import pricing as _pricing
            spend = _pricing.usd(row.get("model") or "", miss, cache_read, out, cache_write)
            spend_note = "" if spend["priced"] else " · model not in the price table, tokens only"
            print(f"  Spend (API list):    ${spend['usd']:.4f}{spend_note}")
            print(f"  Output / call:       {round(out / turns, 1) if turns else 'unknown'}")
            print(f"  Output / tool call:  {round(out / tools, 1) if tools else 'unknown'}")
            print(f"  Reasoning share:     {f'{share}%' if share is not None else 'unknown'}\n")
    else:
        u = tracker.get_usage_summary()
        if "--json" in args:
            import json as _json
            print(_json.dumps({"source": "transcript-ledger", **u}, indent=2, ensure_ascii=False))
        else:
            print("\n\033[1m\033[36m⚡ TOKENSAFE OUTPUT USAGE (measured) ⚡\033[0m\n")
            print(f"  Sessions:            {u['sessions']} ({u['measured_sessions']} measured / {u['steps_only_sessions']} steps-only)")
            if u["measured_sessions"]:
                print(f"  Output tokens:       {u['output_tokens']:,}")
                print(f"  Model calls:         {u['llm_turns']:,}")
                print(f"  Output / call:       {u['output_per_call']}")
                print(f"  Tool calls:          {u['tool_calls']:,}")
                print(f"  Output / tool call:  {u['output_per_tool_call']}")
                print(f"  Reasoning share:     {u['reasoning_share_pct']}%")
                cost = tracker.get_cost_summary()
                if cost.get("prompt_tokens"):
                    print(
                        f"  Spend (API list):    ${cost['usd_api_equiv']:,.4f} · "
                        f"cache hit {cost['cache_hit_pct']}% · snapshot {cost['pricing_snapshot']}"
                    )
                    print(
                        f"    fresh {cost['fresh']:,} · cached {cost['cache_read']:,} · "
                        f"written {cost['cache_write']:,} · output {cost['output']:,}"
                    )
                    if cost.get("unpriced_tokens"):
                        print(
                            f"    {cost['unpriced_tokens']:,} tokens on models without a published price"
                        )
                top = u.get("top") or []
                if top:
                    print("\n  Top sessions:")
                    for r in top[:5]:
                        print(f"    • {r['session_id'][:18]:<18} {int(r.get('output_tokens') or 0):>12,} output")
            else:
                print("  No measured output yet — the Stop-hook ledger fills on the next session turn.")
            print()


def handle_stats(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    if "--json" in args:
        # Same canonical numbers as `savings --json`; agents cite one shape.
        from tokensafe.savings import build_savings_report
        print(json.dumps(build_savings_report(), indent=2, ensure_ascii=False))
        return
    from tokensafe.dashboard import Dashboard
    tracker = MetricsTracker()
    dashboard = Dashboard(tracker)
    try:
        from tokensafe.telemetry_sync import TelemetrySync
        TelemetrySync.sync_background()
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.stats', _ts_exc)
    print(dashboard.render_terminal())
    try:
        cost = tracker.get_cost_summary()
    except Exception:
        cost = {}
    if cost.get("prompt_tokens"):
        print(
            f"\n  \033[2mSpend (API-equivalent, list prices):\033[0m "
            f"${cost['usd_api_equiv']:,.4f} · fresh {cost['fresh']:,} · "
            f"cached {cost['cache_read']:,} · written {cost['cache_write']:,} · "
            f"output {cost['output']:,} · cache hit {cost['cache_hit_pct']}%"
        )
    adoption = tracker.get_tool_adoption()
    graph = adoption.get("god_nodes") or {}
    smart = adoption.get("smart_read_file") or {}
    repo = adoption.get("repo_map") or {}
    print(
        f"\n  \033[2mGod Nodes:\033[0m {graph.get('calls', 0):,} calls / "
        f"{graph.get('sessions', 0):,} sessions  \u00b7  "
        f"smart_read_file: {smart.get('calls', 0):,} calls / {smart.get('sessions', 0):,} sessions  \u00b7  "
        f"repo_map tree/api: {repo.get('tree', 0):,}/{repo.get('api', 0):,}"
    )


def handle_html(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    print("\n  The HTML dashboard moved into `tokensafe panel` — starting it now.\n")
    from tokensafe import panel as _panel
    sys.exit(_panel.run(open_browser=True))


def handle_burn(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.burn_monitor import collect_live_burn_snapshot, evaluate_burn_warnings, is_zai_peak_hour
    from tokensafe.transcript_analyzer import discover_transcript_paths, analyze_transcript, render_transcripts_report
    agent_filter = "auto"
    for i, a in enumerate(args):
        if a.startswith("--agent="):
            agent_filter = a.split("=", 1)[1]
        elif a in ("--agent", "-a") and i + 1 < len(args):
            agent_filter = args[i + 1]
    print("\n\033[1m\033[36m🔥 TOKENSAFE MULTI-AGENT LIVE BURN MONITOR 🔥\033[0m\n")
    print(f"  Z.ai Peak Hours (Mon-Fri 14:00-18:00 SST): {'ACTIVE (1.0x = 2x off-peak)' if is_zai_peak_hour() else 'OFF-PEAK (0.5x rate)'}")
    found = discover_transcript_paths(agent=agent_filter, limit=8)
    if not found:
        print("  No active session transcripts/rollouts found.\n")
        sys.exit(0)
    analyzed = [analyze_transcript(fp, agent_type=ag_type) for ag_type, fp, _ in found]
    print(render_transcripts_report(analyzed))
    for ag in ("zcode", "claude_code", "antigravity"):
        if agent_filter not in ("auto", ag):
            continue
        snap = collect_live_burn_snapshot(agent=ag)
        if snap:
            warns = evaluate_burn_warnings(snap)
            if warns:
                print(f"  [{ag}] Active session alerts:")
                for w in warns:
                    print(f"    • {w['message']}")
    sys.exit(0)


def handle_transcripts(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.transcript_analyzer import (
        discover_transcript_paths,
        analyze_transcript,
        compare_transcripts,
        render_transcripts_report,
        render_comparison_report
    )
    if "--compare" in args:
        c_idx = args.index("--compare")
        if len(args) < c_idx + 3:
            print("Usage: tokensafe transcripts --compare <before.jsonl> <after.jsonl>")
            sys.exit(1)
        before_f = args[c_idx + 1]
        after_f = args[c_idx + 2]
        res = compare_transcripts(before_f, after_f)
        print(render_comparison_report(res))
        sys.exit(0)

    agent_type = "auto"
    explicit_path = None
    limit = 10
    want_accuracy = "--accuracy" in args
    want_tools = "--tools" in args
    want_json = "--json" in args
    session_filter = None
    for i, a in enumerate(args):
        if a in ("--recent", "-n") and i + 1 < len(args):
            try:
                limit = int(args[i + 1])
            except ValueError:
                pass
        elif a.startswith("--agent="):
            agent_type = a.split("=", 1)[1]
        elif a in ("--agent", "-a") and i + 1 < len(args):
            agent_type = args[i + 1]
        elif a.startswith("--path="):
            explicit_path = a.split("=", 1)[1]
        elif a in ("--path", "-p") and i + 1 < len(args):
            explicit_path = args[i + 1]
        elif a.startswith("--session="):
            session_filter = a.split("=", 1)[1]
        elif a in ("--session", "-s") and i + 1 < len(args):
            session_filter = args[i + 1]

    if explicit_path and not os.path.exists(explicit_path):
        # Discovery silently falls back to every transcript when the path is
        # missing, so `--accuracy --path X` could report another session's numbers.
        message = f"path not found: {explicit_path}"
        if want_json:
            print(json.dumps({"results": [], "error": message}))
        else:
            print(f"Error: {message}")
        sys.exit(2)

    disc_limit = max(limit, 50) if session_filter else limit
    found = discover_transcript_paths(agent=agent_type, explicit_path=explicit_path, limit=disc_limit)
    if session_filter:
        found = [item for item in found if session_filter in item[1]]
    if not found:
        if want_json:
            print(json.dumps({"results": [], "error": "No transcripts found."}))
        else:
            print("No transcripts found. Specify path via --path <path_or_dir> or --agent <antigravity|claude|codex>.")
        sys.exit(0)

    if want_accuracy:
        from tokensafe.command_accuracy import analyze_rollout, render_accuracy_report
        acc_results = [analyze_rollout(fp) for _ag, fp, _mt in found[:limit]]
        if want_json:
            print(json.dumps({"results": acc_results}, indent=2, ensure_ascii=False))
        else:
            print(render_accuracy_report(acc_results))
        sys.exit(0)

    analyzed = []
    for ag_type, fp, _ in found[:limit]:
        analyzed.append(analyze_transcript(fp, agent_type=ag_type))

    if want_tools:
        from tokensafe.transcript_analyzer import aggregate_tools_report, render_tools_report

        report = aggregate_tools_report(analyzed)
        if want_json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(render_tools_report(report))
        sys.exit(0)

    if want_json:
        print(json.dumps({"results": analyzed}, indent=2, ensure_ascii=False))
    else:
        print(render_transcripts_report(analyzed))
    sys.exit(0)


def handle_metrics(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    if len(args) < 2 or args[1] not in ("audit", "invalidate"):
        print("Usage: tokensafe metrics audit | invalidate --reason <r> [--apply] [--ext .png,.jpg] [--event-type TOOL_READ] [--purge]")
        sys.exit(1)
    tracker = MetricsTracker()
    if args[1] == "audit":
        summary = tracker.get_summary()
        print(json.dumps({
            "measured": summary.get("total_saved_tokens_measured"),
            "estimated": summary.get("total_saved_tokens_estimated"),
            "legacy": summary.get("total_saved_tokens_legacy"),
            "invalid_saved_tokens": summary.get("invalid_saved_tokens"),
            "invalid_events": summary.get("invalid_events"),
            "breakdown": summary.get("breakdown"),
        }, indent=2, ensure_ascii=False))
        sys.exit(0)
    reason = "image-text-slice"
    event_type = "TOOL_READ"
    exts: List[str] = []
    apply = False
    purge = False
    i = 2
    while i < len(args):
        if args[i] == "--reason" and i + 1 < len(args):
            reason = args[i + 1]; i += 2
        elif args[i] == "--ext" and i + 1 < len(args):
            exts = [e.strip() for e in args[i + 1].split(",") if e.strip()]; i += 2
        elif args[i] == "--event-type" and i + 1 < len(args):
            event_type = args[i + 1]; i += 2
        elif args[i] == "--apply":
            apply = True; i += 1
        elif args[i] == "--dry-run":
            apply = False; i += 1
        elif args[i] == "--purge":
            purge = True; i += 1
        else:
            i += 1
    if not exts:
        exts = [".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".blend", ".blend1", ".glb", ".fbx", ".exr", ".hdr"]
    res = tracker.invalidate_events(
        event_type=event_type, extensions=exts, reason=reason,
        dry_run=not apply, purge=purge,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not apply:
        print("\nDry run. Re-run with --apply to write.")


def handle_telemetry(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.telemetry_sync import TelemetrySync, _get_cloud_url, _telemetry_disabled
    from tokensafe import config_store
    sub = args[1] if len(args) > 1 else "status"
    if sub == "sync":
        return cli.main(["sync"] + args[2:])
    if sub in ("off", "disable", "opt-out"):
        config_store.write_config({"telemetry_disabled": True}, reason="tokensafe telemetry off")
        print("\033[32m✔ Cloud telemetry is off.\033[0m Local metrics keep working; "
              "nothing leaves this machine.")
        print("  Turn it back on with: tokensafe telemetry on")
        return
    if sub in ("on", "enable", "opt-in"):
        config_store.write_config({"telemetry_disabled": None}, reason="tokensafe telemetry on")
        print("\033[32m✔ Cloud telemetry is on.\033[0m Queued events sync on the next "
              "prompt or `tokensafe telemetry sync`.")
        return
    if sub in ("preview", "dry-run") or "--preview" in args:
        import json as _json

        info = TelemetrySync.preview(sample=5)
        if "--json" in args:
            print(_json.dumps(info, ensure_ascii=False, indent=2))
            return
        print("\n\033[1m\033[36m⚡ TOKENSAFE TELEMETRY — PREVIEW ⚡\033[0m\n")
        message = str(info.get("message") or "")
        if message:
            print(f"  {message}")
            if info.get("url"):
                print(f"  Endpoint would be: POST {info['url']}")
            print()
            return
        print(f"  Endpoint:       POST {info['url']}")
        print(f"  Authorization:  {info['headers']['Authorization']}")
        email = str(info['body'].get("email") or "(none)")
        print(f"  Attribution:    {email}  ({info.get('license_state')})")
        print(f"  Next batch:     {info['pending_events']:,} event(s) pending, showing {info['sample_size']}")
        if info.get("db_error"):
            print(f"  \033[33mLocal database unreadable: {info['db_error']}\033[0m")
        print("\n  \033[2mRequest body (license key and machine id masked):\033[0m")
        print(_json.dumps(info["body"], ensure_ascii=False, indent=2))
        print(f"\n  \033[2mNever sent: {', '.join(info['never_sent'])}\033[0m")
        print("  \033[2mThe real sync posts this body per batch, with the key in clear as Bearer auth.\033[0m\n")
        return
    if sub not in ("status", "show"):
        print("\033[31mUsage: tokensafe telemetry [status | preview | sync [--force] | off | on]\033[0m")
        return
    status = TelemetrySync.get_sync_status()
    enabled = not _telemetry_disabled()
    print("\n\033[1m\033[36m⚡ TOKENSAFE TELEMETRY ⚡\033[0m\n")
    print(f"  Sending:            {'yes' if enabled else 'no (switched off)'}")
    print(f"  Endpoint:           {_get_cloud_url() or 'not configured'}")
    print(f"  Local events:       {int(status.get('total_local_events') or 0):,}")
    print(f"  Pending sync:       {int(status.get('pending_events') or 0):,}")
    print(f"  Total synced:       {int(status.get('total_synced_events') or 0):,}")
    last_attempt = int(status.get("last_attempt_at") or 0)
    print(f"  Last attempt:       {_describe_age(last_attempt) if last_attempt else 'never'}")
    failures = int(status.get("consecutive_failures") or 0)
    if failures:
        print(f"  Consecutive fails:  \033[33m{failures}\033[0m")
    last_error = str(status.get("last_error") or "")
    if last_error:
        print(f"  Last error:         \033[33m{last_error}\033[0m")
    print(f"  License state:      {status.get('license_state') or 'unknown'}")
    print("\n  Sync now:  tokensafe telemetry sync --force")
    print("  Off:       tokensafe telemetry off\n")


def handle_mistakes(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.mistakes import MistakesLedger
    sub = args[1] if len(args) > 1 else "list"
    if sub in ("clear", "reset"):
        c = MistakesLedger.clear_mistakes(os.getcwd())
        print(f"\033[32m✔ Cleared {c} mistake record(s).\033[0m")
    elif sub in ("prune", "migrate", "cleanup"):
        # Dead ends recorded before the empty-target filter cannot guide
        # anyone, and the guard already drops them at injection time: they are
        # only clutter in the file and in `mistakes list`. Dry run unless
        # --yes, because this rewrites a ledger in place.
        dry_run = not any(a in ("--yes", "-y") for a in args[1:])
        scope_all = "--all" in args[1:]

        def _workspace_root() -> str:
            """`--all` means every ledger in the repo, not just this package's."""
            if "--root" in args:
                idx = args.index("--root")
                if idx + 1 < len(args):
                    return os.path.abspath(args[idx + 1])
            path = os.getcwd()
            while True:
                if os.path.isdir(os.path.join(path, ".git")):
                    return path
                parent = os.path.dirname(path)
                if parent == path:
                    return os.getcwd()
                path = parent

        targets = (
            MistakesLedger.ledger_files(_workspace_root(), max_depth=4)
            if scope_all
            else [os.path.join(os.getcwd(), ".tokensafe", "mistakes.jsonl")]
        )
        total_removed = 0
        total_kept = 0
        for ledger_path in targets:
            if not os.path.exists(ledger_path):
                continue
            result = MistakesLedger.prune_ledger(ledger_path, dry_run=dry_run)
            total_removed += result["removed"]
            total_kept += result["kept"]
            if not result["removed"] and not result.get("error"):
                continue
            shown = os.path.relpath(ledger_path, os.getcwd())
            state = "\033[33mwould drop\033[0m" if dry_run else "\033[32mdropped\033[0m"
            print(f"  {state} {result['removed']} of {result['removed'] + result['kept']} "
                  f"row(s) in {shown}")
            for example in result["examples"]:
                print(f"    \033[2m·\033[0m {example}")
            if result.get("error"):
                print(f"    \033[31m{result['error']}\033[0m")
        if total_removed == 0:
            print("\033[32m✔ Nothing to prune: every recorded dead-end is actionable.\033[0m")
        elif dry_run:
            print(f"\n\033[33m○ Dry run: {total_removed} unactionable row(s) would go, "
                  f"{total_kept} kept. Re-run with --yes to rewrite the ledger.\033[0m")
        else:
            print(f"\n\033[32m✔ Pruned {total_removed} unactionable row(s); {total_kept} kept.\033[0m")
    elif sub in ("record", "add"):
        reason = "Failed hypothesis"
        f_path = None
        if "--reason" in args:
            idx = args.index("--reason")
            if idx + 1 < len(args):
                reason = args[idx + 1]
        if "--file" in args:
            idx = args.index("--file")
            if idx + 1 < len(args):
                f_path = args[idx + 1]
        entry = MistakesLedger.record_revert(f_path or "project", reason, project_root=os.getcwd())
        print(f"\033[32m✔ Recorded mistake: {entry['summary']}\033[0m")
    else:
        entries = MistakesLedger.list_mistakes(project_root=os.getcwd())
        if not entries:
            print("No recorded dead-ends or reverts for this project.")
        else:
            # Group exactly as the guard groups: fifty rows that differ only
            # in a loop counter are one dead-end, and listed as fifty they
            # hide every other entry in the ledger.
            grouped = {}
            for e in entries:
                key = MistakesLedger._guard_key(e.get("summary"))
                bucket = grouped.setdefault(key, {"entry": e, "count": 0})
                bucket["count"] += 1
                if float(e.get("timestamp") or 0) > float(bucket["entry"].get("timestamp") or 0):
                    bucket["entry"] = e
            print(f"\n\033[1m\033[36m⚡ TOKENSAFE ANTI-STUCK DEAD-ENDS LEDGER "
                  f"({len(grouped)} distinct of {len(entries)}) ⚡\033[0m\n")
            for bucket in sorted(grouped.values(),
                                 key=lambda b: float(b["entry"].get("timestamp") or 0)):
                e = bucket["entry"]
                age = MistakesLedger._age_label(e.get("timestamp"), time.time())
                times = f" \033[2m×{bucket['count']}\033[0m" if bucket["count"] > 1 else ""
                summary = " ".join(str(e.get("summary") or "").split())
                print(f"  • \033[1m{e.get('file') or 'project'}\033[0m: {summary}{times} "
                      f"[\033[2m{age}, {e.get('source')}\033[0m]")
            guard = MistakesLedger.get_guard_prompt(project_root=os.getcwd())
            if guard:
                print(f"\n\033[33mActive prompt guard:\033[0m\n{guard}\n")


def handle_report(command: str, args: List[str], cli: Any) -> None:
    """`tokensafe report --waste [--days N] [--json]` -- read-only waste report.

    Where the savings dashboards say what TokenSafe saved, this says which
    patterns still cost tokens and the one action that removes each.
    """
    from tokensafe.waste_report import build_waste_report, render_waste_report

    days = 7
    for index, arg in enumerate(args or []):
        if arg == "--days" and index + 1 < len(args):
            try:
                days = max(1, int(args[index + 1]))
            except (TypeError, ValueError):
                pass
        elif str(arg).startswith("--days="):
            try:
                days = max(1, int(str(arg).split("=", 1)[1]))
            except (TypeError, ValueError):
                pass
    tracker = cli.MetricsTracker()
    report = build_waste_report(days=days, tracker=tracker)
    if "--json" in (args or []):
        print(cli.json.dumps(report, indent=2, ensure_ascii=False))
        return
    print(render_waste_report(report))
