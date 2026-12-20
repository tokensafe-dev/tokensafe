"""
Terminal & Interactive HTML Dashboard for TokenSafe Context & Token Optimizer.
Provides colorful CLI reports, Markdown exports, and rich modern HTML widgets.
"""

import sys
import os
import json
import base64
import html as html_lib
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from tokensafe.metrics import MetricsTracker, USD_PER_TOKEN, source_basis
from tokensafe.license_manager import LicenseManager
try:
    from tokensafe.version_checker import VersionChecker
except ImportError:
    VersionChecker = None

RESET = "\033[0m"
BOLD = "\033[1m"
GREEN = "\033[32m"
CYAN = "\033[36m"
YELLOW = "\033[33m"
RED = "\033[31m"
MAGENTA = "\033[35m"
BLUE = "\033[34m"
DIM = "\033[2m"

def _local_clock(stamp: Any) -> str:
    """Stored timestamps are UTC: show the user's local wall-clock time."""
    from tokensafe.timeutil import parse_stored_ts

    parsed = parse_stored_ts(stamp)
    if parsed is None:
        text = str(stamp or "")
        return text.split("T")[1][:8] if "T" in text else text
    return parsed.replace(tzinfo=timezone.utc).astimezone().strftime("%H:%M:%S")


def render_bar(percentage: float, width: int = 24) -> str:
    """Renders a visual ASCII progress bar."""
    filled = int((percentage / 100.0) * width)
    filled = max(0, min(width, filled))
    bar = "█" * filled + "░" * (width - filled)
    return f"[{bar}] {percentage:.1f}%"

EVENT_NAMES = {
    "PROMPT": "Prompt Compactor (TOCP)",
    "TOOL_READ": "File Line Slicer (AST)",
    "RAW_SLICE": "Raw Line Slice (explicit range)",
    "AST_SKELETON": "AST Skeletonizer (Signatures)",
    "GRAPH_SKELETON": "Graph-Guided Slicer (Call-Graph)",
    "GRAPH_TOPOLOGY": "Architecture Graph (God Nodes)",
    "OUMV_DELEGATED": "OUMV-first read (compact brief / live observe)",
    "COMMAND_FILTER": "Command Sanitizer (CLI)",
    "OUTPUT_GUARD": "Output Guard (full-file writes metered)",
    "LOOP_GUARD": "Anti-Stuck Loop Guard",
    "ANTI_STUCK": "Repeated identical failure (metered)",
    "APPLY_EDIT_MISS": "apply_edits target misses (metered)",
    "HISTORY_FOLD": "Multi-turn History Fold",
    "COMMAND_OUTPUT": "Terminal Log Sanitizer",
    "TOOL_OUTPUT_COMPACT": "PostToolUse Stdout Compact",
    "TOOL_LEDGER": "Tool Result Ledger (proxy)",
    "TOOL_PRUNE": "Cold Tool Pruning (proxy)",
    "TOOL_PRUNE_MISS": "Tool Prune Miss (quality watch)",
    "EPOCH_ROLLOVER": "Epoch Rollover (80% window)",
    "FOLD_AT_REST": "Fold-at-Rest (Stop hook)",
    "THINKING_FOLD": "Aged Thinking Fold (proxy)",
    "STALE_EDIT_ASK": "Stale-File Edit Guard",
    "CACHE_OBS": "Cache Stability (proxy)"
}

USD_RATE_LABEL = f"${USD_PER_TOKEN * 1_000_000:.2f}/M"


def honest_totals(summary: Dict[str, Any]) -> Dict[str, Any]:
    """Measured / estimated / legacy split of a get_summary() result.

    Every report leads with the measured figure; estimated (counterfactual)
    and legacy-unclassified mass are shown on their own labelled lines and
    are never summed into the headline.
    """
    measured = int(summary.get("total_saved_tokens_measured", 0) or 0)
    estimated = int(summary.get("total_saved_tokens_estimated", 0) or 0)
    legacy = int(summary.get("total_saved_tokens_legacy", 0) or 0)
    m_orig = int(summary.get("total_original_tokens_measured", 0) or 0)
    return {
        "measured": measured,
        "estimated": estimated,
        "legacy": legacy,
        "measured_orig": m_orig,
        "measured_opt": max(0, m_orig - measured),
        "measured_pct": float(summary.get("measured_reduction_pct", 0.0) or 0.0),
        "usd_measured": float(summary.get("total_usd_saved_measured", 0.0) or 0.0),
        "usd_estimated": float(summary.get("total_usd_saved_estimated", 0.0) or 0.0),
        "usd_legacy": float(summary.get("total_usd_saved_legacy", 0.0) or 0.0),
    }


def basis_label(source: str, data: Dict[str, Any]) -> str:
    """Per-row honesty marker for the source breakdown."""
    basis = source_basis(source, data)
    if basis == "mixed":
        saved = int(data.get("saved", 0) or 0)
        est = int(data.get("estimated_saved", 0) or 0)
        share = round(est / saved * 100.0) if saved else 0
        return f"mixed ({share}% est.)"
    return basis


# Bookkeeping events that exist for observability, never for savings.
ZERO_SAVINGS_SOURCES = {"CACHE_OBS", "TOOL_CALL", "TURN_START", "TURN_END"}


def saving_breakdown(summary: Dict[str, Any]) -> list:
    """Breakdown rows that actually saved tokens, biggest first.

    Events with saved == 0 (RAW_SLICE misses, PROMPT hint-mode records and
    other bookkeeping markers) inflate the event counts and render as
    "+0 tokens saved" noise, so they stay out of every savings table. The raw
    summary["breakdown"] still carries them for anyone who wants them.
    """
    rows = []
    for source, data in (summary.get("breakdown") or {}).items():
        if source in ZERO_SAVINGS_SOURCES:
            continue
        saved = int(data.get("saved", 0) or 0)
        if saved <= 0:
            continue
        rows.append((source, data))
    rows.sort(key=lambda item: int(item[1].get("saved", 0) or 0), reverse=True)
    return rows


class Dashboard:
    """Generates visual terminal, markdown, and interactive HTML dashboards."""

    def __init__(self, tracker: MetricsTracker):
        self.tracker = tracker

    def render_terminal(self) -> str:
        """Returns styled ANSI string for terminal display."""
        summary = self.tracker.get_summary()
        recent = self.tracker.get_recent_events(limit=6)

        ht = honest_totals(summary)
        orig = summary["total_original_tokens"]
        opt = summary["total_optimized_tokens"]
        events_count = summary["total_events"]

        out = []
        out.append(f"\n{BOLD}{CYAN}╔════════════════════════════════════════════════════════════════════╗{RESET}")
        out.append(f"{BOLD}{CYAN}║           ⚡ TOKENSAFE CONTEXT OPTIMIZER DASHBOARD ⚡            ║{RESET}")
        out.append(f"{BOLD}{CYAN}╚════════════════════════════════════════════════════════════════════╝{RESET}\n")

        # Top summary cards
        tier, payload = LicenseManager.get_active_license()
        quota = LicenseManager.check_quota(self.tracker)
        tier_upper = tier.upper()
        if tier == "guest":
            monthly_saved = int(quota.get("monthly_saved") or self.tracker.get_monthly_saved_tokens())
            limit = int(quota.get("monthly_limit") or LicenseManager.tier_monthly_limit("guest"))
            free_limit = LicenseManager.tier_monthly_limit("free")
            q_pct = min(100.0, (monthly_saved / limit * 100.0)) if limit > 0 else 0.0
            if monthly_saved >= limit:
                out.append(f"  {BOLD}Subscription Tier:{RESET}   {YELLOW}GUEST (Offline){RESET} • {RED}{BOLD}{limit // 1000}k Monthly Limit Reached ({monthly_saved:,}/{limit:,}){RESET}")
                out.append(f"  {BOLD}Quota Usage:{RESET}         {RED}{render_bar(q_pct)}{RESET} (Optimizers paused · Unlock {free_limit // 1000}k: run 'tokensafe login')")
            else:
                out.append(f"  {BOLD}Subscription Tier:{RESET}   {YELLOW}GUEST (Offline){RESET} • {monthly_saved:,} / {limit:,} tokens this month")
                out.append(f"  {BOLD}Quota Usage:{RESET}         {YELLOW}{render_bar(q_pct)}{RESET} (Unlock {free_limit // 1000}k: run 'tokensafe login')")
        elif tier == "free":
            monthly_saved = int(quota.get("monthly_saved") or self.tracker.get_monthly_saved_tokens())
            limit = int(quota.get("monthly_limit") or LicenseManager.tier_monthly_limit("free"))
            q_pct = min(100.0, (monthly_saved / limit * 100.0)) if limit > 0 else 0.0
            if monthly_saved >= limit:
                out.append(f"  {BOLD}Subscription Tier:{RESET}   {YELLOW}COMMUNITY (Free){RESET} • {RED}{BOLD}{limit // 1000}k Monthly Measured Quota Reached ({monthly_saved:,}/{limit:,}){RESET}")
                out.append(f"  {BOLD}Quota Usage:{RESET}         {RED}{render_bar(q_pct)}{RESET} (Pro optimizations paused · Upgrade: tokensafe activate <key> | https://tokensafe.dev/signup)")
            else:
                out.append(f"  {BOLD}Subscription Tier:{RESET}   {YELLOW}COMMUNITY (Free){RESET} • {monthly_saved:,} / {limit:,} measured tokens this month")
                out.append(f"  {BOLD}Quota Usage:{RESET}         {YELLOW}{render_bar(q_pct)}{RESET} (Upgrade to Solo for Unlimited · https://tokensafe.dev/signup)")
        else:
            email_info = f" ({payload.get('email', '')})" if payload.get('email') else ""
            out.append(f"  {BOLD}Subscription Tier:{RESET}   {GREEN}{BOLD}{tier_upper} (Unlimited){RESET}{email_info}")
        out.append("")

        out.append(f"  {BOLD}Measured Tokens Saved:{RESET} {GREEN}{BOLD}{ht['measured']:,}{RESET} tokens {DIM}(metered I/O reduction){RESET}")
        out.append(f"  {BOLD}Measured Reduction:{RESET}  {YELLOW}{BOLD}{render_bar(ht['measured_pct'])}{RESET} {DIM}({ht['measured_orig']:,} raw ➔ {ht['measured_opt']:,}){RESET}")
        out.append(f"  {BOLD}Measured Value:{RESET}      {GREEN}≈${ht['usd_measured']:.2f} USD{RESET} {DIM}(measured tokens × {USD_RATE_LABEL} baseline — approximation, not a bill){RESET}")
        out.append(f"  {BOLD}Estimated (not measured):{RESET} {ht['estimated']:,} tokens ≈${ht['usd_estimated']:.2f} {DIM}(counterfactual: blocked/redirected calls, injected folds — not added to the measured total){RESET}")
        if ht["legacy"]:
            out.append(f"  {BOLD}Legacy (unclassified):{RESET} {ht['legacy']:,} tokens ≈${ht['usd_legacy']:.2f} {DIM}(rolled up before the measured/estimated split was tracked — not counted as measured){RESET}")
        weekly = self.tracker.get_weekly_saved()
        out.append(
            f"  {BOLD}This Week:{RESET}          {GREEN}{BOLD}{weekly['saved_tokens']:,}{RESET} measured tokens saved across "
            f"{weekly['events']:,} events (≈${weekly['usd_saved']:.2f})"
            f" {DIM}+{weekly.get('saved_tokens_estimated', 0):,} estimated{RESET}"
        )

        # Per-agent breakdown (honest Cumulative Total across ALL agents)
        by_agent = summary.get("by_agent") or {}
        if by_agent:
            out.append(f"\n  {BOLD}By Agent:{RESET}")
            for agent, stats in by_agent.items():
                out.append(
                    f"    • {agent:<14} {stats['saved_tokens']:>12,} tok "
                    f"({stats['saved_tokens_measured']:,} metered / {stats['saved_tokens_estimated']:,} est.) "
                    f"≈${stats['est_usd_saved']:.2f}"
                )
            out.append("")
        out.append(f"  {BOLD}Context Traffic:{RESET}     {orig:,} raw ➔ {opt:,} optimized ({events_count} events, all bases incl. estimated)\n")

        # OUMV adoption: the tool that returns graph truth must be visible,
        # not inferred from savings.
        try:
            adoption = self.tracker.get_oumv_adoption()
        except Exception:
            adoption = {}
        if adoption and adoption.get("tool_calls"):
            def _adopt_pct(value):
                return f"{value * 100:.1f}%" if value is not None else "n/a"
            out.append(
                f"  {BOLD}OUMV Adoption (30d):{RESET}  {adoption['oumv_calls_in_oumv_scope']:,} / "
                f"{adoption['tool_calls_in_oumv_scope']:,} tool calls in OUMV-capable workspaces "
                f"({_adopt_pct(adoption.get('oumv_call_share'))}) · "
                f"followthrough {_adopt_pct(adoption.get('oumv_followthrough'))} · "
                f"backed edits {_adopt_pct(adoption.get('oumv_backed_share'))}"
                + (
                    f" · {adoption['tool_calls_no_adapter']:,} calls without an adapter"
                    if adoption.get("tool_calls_no_adapter")
                    else ""
                )
                + "\n"
            )


        # Egress economy (v3.0.0): output tokens cost ~4x input — surfaced apart
        breakdown_early = summary.get("breakdown", {})
        og = breakdown_early.get("OUTPUT_GUARD") or {}
        tl = breakdown_early.get("TOOL_LEDGER") or {}
        tp = breakdown_early.get("TOOL_PRUNE") or {}
        if og.get("count") or tl.get("count") or tp.get("count"):
            out.append(f"{BOLD}── Egress Economy (output ≈4× input price) ──────────────────────────{RESET}")
            if og.get("count"):
                out.append(f"  • {BOLD}{'Output re-emitted by rewrites':<34}{RESET} : {YELLOW}{int(summary.get('output_overspend_tokens') or 0):,} output tokens{RESET} over a surgical edit ({og['count']} metered writes)")
            if tl.get("count"):
                out.append(f"  • {BOLD}{'Aged tool results folded (proxy)':<34}{RESET} : {GREEN}{tl['saved']:,} input tokens{RESET} ({tl['count']} events)")
            if tp.get("count"):
                out.append(f"  • {BOLD}{'Cold MCP tools pruned (proxy)':<34}{RESET} : {GREEN}{tp['saved']:,} floor tokens{RESET} ({tp['count']} events)")
            out.append("")

        # Measured output (Stop-hook transcript ledger): provider-reported only.
        try:
            usage = self.tracker.get_usage_summary()
        except Exception:
            usage = None
        if usage and usage.get("measured_sessions"):
            out.append(f"{BOLD}── Measured Output (transcript ledger) ─────────────────────────────{RESET}")
            out.append(f"  • {BOLD}{'Output tokens':<34}{RESET} : {GREEN}{usage['output_tokens']:,}{RESET} over {usage['llm_turns']:,} model calls")
            out.append(f"  • {BOLD}{'Output / model call':<34}{RESET} : {usage['output_per_call']}")
            out.append(f"  • {BOLD}{'Output / tool call':<34}{RESET} : {usage['output_per_tool_call']}")
            out.append(f"  • {BOLD}{'Reasoning share':<34}{RESET} : {usage['reasoning_share_pct']}% of generated chars")
            out.append("")

        # Cache stability (proxy): does history mutation erode KV-cache hits?
        try:
            cache_obs = self.tracker.get_cache_obs()
        except Exception:
            cache_obs = None
        if cache_obs and cache_obs.get("total"):
            mut_c = cache_obs.get("mutated") or {}
            clean_c = cache_obs.get("clean") or {}
            out.append(f"{BOLD}── Cache Stability (proxy KV-cache) ────────────────────────────────{RESET}")
            if clean_c.get("hit_pct") is not None:
                out.append(f"  • {BOLD}{'Clean requests':<34}{RESET} : {GREEN}{clean_c['hit_pct']:.1f}% avg cache-hit{RESET} ({clean_c['n']} samples)")
            if mut_c.get("hit_pct") is not None:
                out.append(f"  • {BOLD}{'Mutated (folded) requests':<34}{RESET} : {YELLOW}{mut_c['hit_pct']:.1f}% avg cache-hit{RESET} ({mut_c['n']} samples)")
            out.append(f"  {DIM}Mutation stages should not erode hits — a persistent gap means a fold is cache-breaking.{RESET}")
            out.append("")

        # Breakdown by category
        out.append(f"{BOLD}── Breakdown by Source ──────────────────────────────────────────────{RESET}")
        breakdown = summary.get("breakdown", {})
        if not breakdown:
            out.append(f"  {DIM}No events recorded yet. Run a prompt to see live optimization.{RESET}\n")
        else:
            rows = saving_breakdown(summary)
            if not rows:
                out.append(f"  {DIM}No savings recorded yet.{RESET}")
            for source, data in rows:
                s_name = EVENT_NAMES.get(source, source)
                out.append(
                    f"  • {BOLD}{s_name:<32}{RESET} : {GREEN}{data['saved']:,} tokens saved{RESET} "
                    f"({data['count']} events) {DIM}[{basis_label(source, data)}]{RESET}"
                )
            out.append("")

        # Recent events log
        out.append(f"{BOLD}── Recent Optimizations ─────────────────────────────────────────────{RESET}")
        if not recent:
            out.append(f"  {DIM}No activity recorded yet.{RESET}")
        else:
            for ev in recent:
                t_str = _local_clock(ev["timestamp"])
                ev_type = ev["event_type"]
                saved = ev["saved_tokens"]
                pct_ev = ev["reduction_pct"]
                raw_details = ev.get("details")
                details = raw_details if isinstance(raw_details, dict) else {}
                detail_desc = details.get("action", "") or details.get("target_file", "") or ""
                if detail_desc:
                    detail_desc = f"({detail_desc})"

                out.append(f"  [{DIM}{t_str}{RESET}] {CYAN}{ev_type:<15}{RESET} {detail_desc:<20} ➔ {GREEN}+{saved:,} saved{RESET} ({pct_ev:.1f}%)")

        out.append(f"\n{DIM}Run `tokensafe test \"<prompt>\"` to test compression on custom input.{RESET}")
        out.append(f"{DIM}Run `tokensafe html` to view interactive browser dashboard.{RESET}")

        if VersionChecker:
            banner = VersionChecker.get_banner(cache_only=True)
            if banner:
                out.append(banner)
        else:
            out.append("")

        return "\n".join(out)

    def render_markdown(self, session_id: Optional[str] = None) -> str:
        """Returns GitHub-flavored Markdown report."""
        summary = self.tracker.get_summary()
        recent = self.tracker.get_recent_events(limit=10, session_id=session_id)
        self._recent_scoped = bool(session_id)

        ht = honest_totals(summary)
        orig = summary["total_original_tokens"]
        opt = summary["total_optimized_tokens"]

        md = []
        md.append("# ⚡ TokenSafe Context & Token Optimizer Report\n")
        quota = LicenseManager.check_quota(self.tracker)
        if quota.get("tier") in ("free", "guest"):
            plan_name = "Guest" if quota.get("tier") == "guest" else "Community"
            m_saved = int(quota.get("monthly_saved", 0))
            m_limit = int(quota.get("monthly_limit") or LicenseManager.tier_monthly_limit(str(quota.get("tier") or "free")))
            status_tag = "QUOTA REACHED — Optimizers paused" if quota.get("is_quota_exceeded") else "Active"
            md.append(f"> **Plan:** {plan_name} (`{m_saved:,} / {m_limit:,}` measured tokens/mo · **{status_tag}**)\n")
        md.append(
            f"> **Measured savings:** **{ht['measured']:,} tokens** "
            f"({ht['measured_pct']:.1f}% reduction of metered I/O). "
            f"Estimated and legacy figures below are reported separately and are NOT part of this total.\n"
        )
        md.append("| Metric | Value |")
        md.append("| :--- | :--- |")
        md.append(f"| **Measured Tokens Saved** | **{ht['measured']:,} tokens** (metered I/O reduction) |")
        md.append(f"| **Measured Context Ratio** | {ht['measured_orig']:,} raw ➔ {ht['measured_opt']:,} optimized |")
        md.append(f"| **Measured Reduction** | `{render_bar(ht['measured_pct'])}` |")
        md.append(
            f"| **Measured Value** | **≈${ht['usd_measured']:.2f} USD** "
            f"(measured tokens × {USD_RATE_LABEL} baseline; approximation, not a bill) |"
        )
        md.append(
            f"| Estimated savings (counterfactual, not measured) | {ht['estimated']:,} tokens ≈${ht['usd_estimated']:.2f} "
            f"— guessed size of blocked/redirected calls and injected folds |"
        )
        if ht["legacy"]:
            md.append(
                f"| Legacy rollup (unclassified) | {ht['legacy']:,} tokens ≈${ht['usd_legacy']:.2f} "
                f"— history rolled up before measured/estimated were tracked separately; not counted as measured |"
            )
        md.append(f"| Context traffic (all bases) | {orig:,} raw ➔ {opt:,} across {summary['total_events']:,} events |\n")

        try:
            adoption = self.tracker.get_oumv_adoption()
        except Exception:
            adoption = {}
        if adoption and adoption.get("tool_calls"):
            def _adopt_pct(value):
                return f"{value * 100:.1f}%" if value is not None else "n/a"
            md.append("\n### OUMV Adoption (last 30 days)\n")
            md.append("| Metric | Value |")
            md.append("| :--- | :--- |")
            md.append(
                f"| **oumv calls** | {adoption['oumv_calls_in_oumv_scope']:,} / "
                f"{adoption['tool_calls_in_oumv_scope']:,} tool calls in OUMV-capable workspaces "
                f"({_adopt_pct(adoption.get('oumv_call_share'))}) |"
            )
            if adoption.get("tool_calls_no_adapter"):
                md.append(
                    f"| **No adapter** | {adoption['tool_calls_no_adapter']:,} tool calls in workspaces "
                    f"without an OUMV adapter — the brief says not to call oumv there, so they are "
                    f"excluded from the share |"
                )
            actions = adoption.get("oumv_by_action") or {}
            if actions:
                md.append("| **By action** | " + " · ".join(f"{k} {v}" for k, v in list(actions.items())[:6]) + " |")
            md.append(
                f"| **Followthrough** | {adoption['oumv_informed_edit_sessions']} / "
                f"{adoption.get('supported_edit_sessions', adoption['edit_sessions'])} supported edit sessions "
                f"({_adopt_pct(adoption.get('oumv_followthrough'))}) |"
            )
            md.append(
                f"| **Backed edits** | {adoption['oumv_backed_edits']} / {adoption['supported_edits']} "
                f"({_adopt_pct(adoption.get('oumv_backed_share'))}) |"
            )
            if adoption.get("oumv_delegated"):
                md.append(
                    f"| **OUMV-first reads** | {adoption['oumv_delegated']:,} delegated "
                    f"(live {adoption.get('oumv_delegated_live', 0):,}, "
                    f"static {adoption.get('oumv_delegated_static', 0):,}), "
                    f"{adoption['oumv_delegated_saved_tokens']:,} tokens saved |"
                )
            if adoption.get("oumv_verified_live"):
                md.append(
                    f"| **Live verify** | {adoption.get('oumv_verified_live_passed', 0):,} / "
                    f"{adoption['oumv_verified_live']:,} passed "
                    f"({adoption.get('oumv_verified_live_sessions', 0):,} sessions) |"
                )
            if adoption.get("oumv_skipped_non_code_edits"):
                md.append(
                    f"| **Non-code skip** | {adoption['oumv_skipped_non_code_edits']:,} "
                    f"edits (CSS/docs/config/i18n) |"
                )
            md.append(f"| **Basis** | event details, {adoption['window_days']}d window |")


        try:
            usage = self.tracker.get_usage_summary()
        except Exception:
            usage = None
        if usage and usage.get("measured_sessions"):
            md.append("\n### Measured Output (transcript ledger)\n")
            md.append("| Metric | Value |")
            md.append("| :--- | :--- |")
            md.append(f"| **Output tokens** | **{usage['output_tokens']:,}** |")
            md.append(f"| **Output / model call** | {usage['output_per_call']} |")
            md.append(f"| **Output / tool call** | {usage['output_per_tool_call']} |")
            md.append(f"| **Reasoning share** | {usage['reasoning_share_pct']}% |")

        md.append("\n### Source Breakdown\n")
        md.append("| Pipeline Stage | Basis | Events | Tokens Saved |")
        md.append("| :--- | :--- | :--- | :--- |")
        for source, data in saving_breakdown(summary):
            s_name = EVENT_NAMES.get(source, source)
            md.append(f"| **{s_name}** | {basis_label(source, data)} | {data['count']} | `{data['saved']:,}` |")

        try:
            cache_obs = self.tracker.get_cache_obs()
        except Exception:
            cache_obs = None
        if cache_obs and cache_obs.get("total"):
            mut_c = cache_obs.get("mutated") or {}
            clean_c = cache_obs.get("clean") or {}
            md.append("\n### Cache Stability (proxy KV-cache)\n")
            md.append("| Request Kind | Samples | Avg Cache-Hit |")
            md.append("| :--- | :--- | :--- |")
            clean_pct = clean_c.get("hit_pct")
            mut_pct = mut_c.get("hit_pct")
            md.append(f"| Clean | {clean_c.get('n', 0)} | {f'{clean_pct:.1f}%' if clean_pct is not None else '—'} |")
            md.append(f"| Mutated (folded) | {mut_c.get('n', 0)} | {f'{mut_pct:.1f}%' if mut_pct is not None else '—'} |")

        _ev_label = "this session" if getattr(self, "_recent_scoped", False) else "all workspaces"
        md.append(f"\n### Recent Optimization Events ({_ev_label})\n")
        md.append("| Timestamp | Event Type | Basis | Scope | Tokens Before ➔ After | Saved |")
        md.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for ev in recent:
            t_str = _local_clock(ev["timestamp"])
            raw_details = ev.get("details")
            details = raw_details if isinstance(raw_details, dict) else {}
            scope = details.get("target_file") or details.get("action") or "General"
            basis = ev.get("measurement") or "measured"
            md.append(f"| `{t_str}` | `{ev['event_type']}` | {basis} | `{scope}` | {ev['original_tokens']} ➔ {ev['optimized_tokens']} | **+{ev['saved_tokens']:,} (-{ev['reduction_pct']}%)** |")

        return "\n".join(md)

    def render_html(self, script_nonce: str = "") -> str:
        """Standalone local dashboard — the instrument-panel layout."""
        nonce_attr = f' nonce="{html_lib.escape(script_nonce, quote=True)}"' if script_nonce else ""
        summary = self.tracker.get_summary()
        recent = self.tracker.get_recent_events(limit=15)

        logo_b64 = ""
        for candidate in (
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel", "assets", "logo.png"),
            os.path.join(BASE_DIR, "assets", "logo.png"),
        ):
            try:
                with open(candidate, "rb") as handle:
                    logo_b64 = base64.b64encode(handle.read()).decode("ascii")
                break
            except OSError:
                continue
        logo_tag = (
            f'<img class="logo" src="data:image/png;base64,{logo_b64}" alt="TokenSafe">'
            if logo_b64 else '<span class="logo logo-fallback">TS</span>'
        )

        ht = honest_totals(summary)
        total_saved = summary["total_saved_tokens"]  # share denominator only, never shown as a headline
        orig = summary["total_original_tokens"]
        opt = summary["total_optimized_tokens"]

        breakdown_rows = ""
        breakdown_items = []
        for source, data in saving_breakdown(summary):
            breakdown_items.append({
                "name": html_lib.escape(str(EVENT_NAMES.get(source, source))),
                "saved": int(data.get("saved", 0) or 0),
                "count": int(data.get("count", 0) or 0),
                "pct": round((data['saved'] / total_saved * 100.0), 1) if total_saved > 0 else 0,
                "basis": html_lib.escape(basis_label(source, data)),
            })
        breakdown_items.sort(key=lambda item: item["saved"], reverse=True)
        max_saved = max((item["saved"] for item in breakdown_items), default=1) or 1
        for item in breakdown_items:
            width = max(1.0, round(item["saved"] / max_saved * 100.0, 1))
            breakdown_rows += f"""
            <div class="stage-row">
              <span class="stage-name">{item['name']}</span>
              <span class="stage-bar"><i style="width: {width}%"></i></span>
              <span class="stage-value">+{item['saved']:,}</span>
              <span class="stage-meta">{item['count']:,} · {item['basis']} · {item['pct']}%</span>
            </div>"""

        recent_rows = ""
        for ev in recent:
            t_str = html_lib.escape(_local_clock(ev["timestamp"]))
            raw_details = ev.get("details")
            details = raw_details if isinstance(raw_details, dict) else {}
            scope = html_lib.escape(str(details.get("target_file") or details.get("action") or ev["event_type"]))
            ev_type_esc = html_lib.escape(str(ev['event_type']))
            basis = html_lib.escape(str(ev.get("measurement") or "measured"))
            recent_rows += f"""
            <tr>
              <td class="mono dim">{t_str}</td>
              <td class="mono">{ev_type_esc}</td>
              <td class="scope-cell">{scope}</td>
              <td class="mono dim">{ev['original_tokens']:,} → {ev['optimized_tokens']:,}</td>
              <td class="mono dim">{basis}</td>
              <td class="saved-cell">+{ev['saved_tokens']:,}</td>
            </tr>"""

        tier, payload = LicenseManager.get_active_license()
        if tier in ("guest", "free"):
            quota = LicenseManager.check_quota(self.tracker)
            monthly_saved = int(quota.get("monthly_saved") or self.tracker.get_monthly_saved_tokens())
            limit = int(quota.get("monthly_limit") or LicenseManager.tier_monthly_limit(tier))
            q_pct = min(100.0, round(monthly_saved / limit * 100.0, 1)) if limit > 0 else 0.0
            edition = "Guest mode" if tier == "guest" else "Community"
            cta_text = "Upgrade" if tier == "guest" else "Upgrade to Solo"
            banner_html = f"""
    <div class="license-strip">
      <span class="license-text"><b>{edition}</b> · {monthly_saved:,} / {limit:,} measured tokens this month ({q_pct}%)</span>
      <span class="license-meter"><i style="width: {q_pct}%"></i></span>
      <a class="license-cta" href="https://tokensafe.dev/pricing" target="_blank" rel="noreferrer">{cta_text}</a>
    </div>"""
        else:
            email_esc = html_lib.escape(str(payload.get('email', '')))
            tier_label = html_lib.escape(str(tier).capitalize())
            banner_html = f"""
    <div class="license-strip">
      <span class="license-text"><b>{tier_label}</b> · unlimited local optimization</span>
      <span class="license-email">{email_esc}</span>
    </div>"""

        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="color-scheme" content="dark">
  <title>TokenSafe · Local dashboard</title>
  <style>
    :root {{
      --canvas: #0d0d0e;
      --surface: #151517;
      --surface-2: #1b1b1e;
      --line: rgba(255, 255, 255, 0.07);
      --ink: #ededef;
      --ink-2: #a1a1aa;
      --ink-3: #8e8e96;
      --ink-4: #6b6b73;
      --accent: #10b981;
      --accent-light: #34d399;
      --mono: "JetBrains Mono", ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      min-height: 100vh; padding: 20px 16px 40px;
      background: var(--canvas); color: var(--ink);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Sans", sans-serif;
      font-size: 14px; line-height: 1.55; -webkit-font-smoothing: antialiased;
    }}
    .page {{ max-width: 1100px; margin: 0 auto; }}
    .topbar {{
      display: flex; align-items: center; justify-content: space-between; gap: 16px;
      padding: 10px 14px; margin-bottom: 14px;
      border: 1px solid var(--line); border-radius: 14px; background: var(--surface);
    }}
    .brand {{ display: flex; align-items: center; gap: 10px; min-width: 0; }}
    .logo {{ width: 30px; height: 30px; border-radius: 8px; display: block; flex: none; }}
    .logo-fallback {{
      display: grid; place-items: center; background: var(--surface-2);
      color: var(--accent-light); font-family: var(--mono); font-size: 11px; font-weight: 600;
    }}
    .brand h1 {{ font-size: 14px; font-weight: 500; letter-spacing: -0.01em; line-height: 1.2; }}
    .brand p {{ font-size: 11px; color: var(--ink-3); }}
    .live {{ display: inline-flex; align-items: center; gap: 7px; font-size: 11px; color: var(--ink-3); white-space: nowrap; }}
    .live i {{ width: 6px; height: 6px; border-radius: 50%; background: var(--ink-4); }}
    .live[data-state="live"] i {{ background: var(--accent); }}
    .live[data-state="offline"] i {{ background: var(--danger, #e05572); }}

    .license-strip {{
      display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
      padding: 10px 14px; margin-bottom: 14px;
      border: 1px solid var(--line); border-radius: 12px; background: var(--surface);
      font-size: 12px; color: var(--ink-3);
    }}
    .license-text b {{ color: var(--ink-2); font-weight: 500; }}
    .license-meter {{ flex: 1; min-width: 120px; height: 4px; border-radius: 2px; background: rgba(255, 255, 255, 0.07); overflow: hidden; }}
    .license-meter i {{ display: block; height: 100%; background: var(--accent); }}
    .license-cta {{ color: var(--accent-light); text-decoration: none; font-size: 12px; }}
    .license-cta:hover {{ text-decoration: underline; }}
    .license-email {{ margin-left: auto; font-family: var(--mono); font-size: 11px; }}

    .hero {{
      display: grid; grid-template-columns: minmax(0, 1.6fr) minmax(0, 1fr);
      margin-bottom: 24px; border: 1px solid var(--line); border-radius: 16px;
      background: var(--surface); overflow: hidden;
    }}
    .hero-main {{ padding: 22px; border-right: 1px solid var(--line); }}
    .hero-side {{ padding: 22px; display: flex; flex-direction: column; justify-content: center; gap: 12px; }}
    .label {{ font-size: 11px; color: var(--ink-3); }}
    .big {{
      margin: 6px 0 0; font-size: clamp(38px, 5vw, 58px); font-weight: 400;
      letter-spacing: -0.035em; line-height: 1; font-variant-numeric: tabular-nums;
    }}
    .hero-sub {{ margin: 8px 0 0; font-size: 12.5px; color: var(--ink-2); font-variant-numeric: tabular-nums; }}
    .hero-sub .accent {{ color: var(--accent-light); font-weight: 500; }}
    .hero-legend {{ display: flex; flex-wrap: wrap; gap: 10px 28px; margin-top: 18px; padding-top: 14px; border-top: 1px solid var(--line); }}
    .hero-legend div {{ display: flex; flex-direction: column; gap: 1px; }}
    .hero-legend span {{ font-size: 11px; color: var(--ink-3); }}
    .hero-legend b {{ font-family: var(--mono); font-weight: 500; font-size: 12px; color: var(--ink-2); font-variant-numeric: tabular-nums; }}
    .side-row {{ display: flex; align-items: baseline; justify-content: space-between; gap: 12px; padding-bottom: 10px; border-bottom: 1px solid var(--line); }}
    .side-row:last-child {{ border-bottom: 0; padding-bottom: 0; }}
    .side-row span {{ font-size: 11px; color: var(--ink-3); }}
    .side-row b {{ font-family: var(--mono); font-weight: 500; font-size: 13px; color: var(--ink-2); font-variant-numeric: tabular-nums; }}

    .block {{ margin-bottom: 24px; }}
    .block-head {{ display: flex; align-items: baseline; justify-content: space-between; gap: 12px; margin-bottom: 10px; }}
    .block-head h2 {{ font-size: 16px; font-weight: 500; letter-spacing: -0.01em; }}
    .block-head .meta {{ font-family: var(--mono); font-size: 10.5px; color: var(--ink-4); }}
    .rows {{ border: 1px solid var(--line); border-radius: 14px; background: var(--surface); overflow: hidden; }}
    .stage-row {{
      display: grid; grid-template-columns: minmax(0, 1.4fr) minmax(80px, 1fr) auto auto;
      align-items: center; gap: 14px; padding: 9px 14px; border-bottom: 1px solid var(--line);
    }}
    .stage-row:last-child {{ border-bottom: 0; }}
    .stage-name {{ font-size: 12px; color: var(--ink-2); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
    .stage-bar {{ height: 4px; border-radius: 2px; background: rgba(255, 255, 255, 0.06); overflow: hidden; }}
    .stage-bar i {{ display: block; height: 100%; background: var(--accent); }}
    .stage-value {{ font-family: var(--mono); font-size: 11.5px; color: var(--ink-2); text-align: right; font-variant-numeric: tabular-nums; }}
    .stage-meta {{ font-family: var(--mono); font-size: 10px; color: var(--ink-4); white-space: nowrap; }}

    .table-wrap {{ border: 1px solid var(--line); border-radius: 14px; background: var(--surface); overflow: auto; }}
    table {{ width: 100%; border-collapse: collapse; text-align: left; font-size: 12px; }}
    th {{ padding: 10px 14px; font-size: 11px; font-weight: 500; color: var(--ink-3); border-bottom: 1px solid var(--line); white-space: nowrap; }}
    td {{ padding: 9px 14px; border-bottom: 1px solid var(--line); }}
    tr:last-child td {{ border-bottom: 0; }}
    .mono {{ font-family: var(--mono); font-variant-numeric: tabular-nums; }}
    .dim {{ color: var(--ink-3); }}
    .scope-cell {{ color: var(--ink-2); max-width: 320px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
    .saved-cell {{ font-family: var(--mono); color: var(--accent-light); text-align: right; font-variant-numeric: tabular-nums; }}
    .foot {{ margin-top: 28px; font-size: 11px; color: var(--ink-4); text-align: center; }}
    @media (max-width: 760px) {{
      .hero {{ grid-template-columns: 1fr; }}
      .hero-main {{ border-right: 0; border-bottom: 1px solid var(--line); }}
      .stage-row {{ grid-template-columns: minmax(0, 1fr) auto; }}
      .stage-bar, .stage-meta {{ display: none; }}
    }}
  </style>
</head>
<body>
  <div class="page">
    <header class="topbar">
      <div class="brand">
        {logo_tag}
        <div>
          <h1>TokenSafe</h1>
          <p>Local dashboard · SQLite telemetry</p>
        </div>
      </div>
      <div id="live-pill" class="live" data-state="static"><i></i><span>Static snapshot</span></div>
    </header>

    {banner_html}

    <section class="hero">
      <div class="hero-main">
        <span class="label">Measured Tokens Saved</span>
        <p class="big" id="val-total-saved">{ht['measured']:,}</p>
        <p class="hero-sub">≈ <span class="accent" id="val-usd-saved">${ht['usd_measured']:.2f}</span> at {USD_RATE_LABEL} · <span id="val-efficiency-gain">{ht['measured_pct']:.1f}%</span> reduction</p>
        <div class="hero-legend">
          <div><span>Estimated (not measured)</span><b id="val-estimated">{ht['estimated']:,}</b></div>
          <div><span>Legacy (unclassified)</span><b id="val-legacy">{ht['legacy']:,}</b></div>
          <div><span>Context traffic (all bases)</span><b id="val-traffic">{orig:,} → {opt:,}</b></div>
        </div>
      </div>
      <div class="hero-side">
        <div class="side-row"><span>Events</span><b>{summary.get('total_events', 0):,}</b></div>
        <div class="side-row"><span>Sessions</span><b>{summary.get('session_count', 0):,}</b></div>
        <div class="side-row"><span>Rate basis</span><b>{USD_RATE_LABEL}</b></div>
      </div>
    </section>

    <section class="block">
      <div class="block-head"><h2>Pipeline breakdown</h2><span class="meta">{len(summary.get("breakdown", {}))} stages</span></div>
      <div class="rows">
        {breakdown_rows}
      </div>
    </section>

    <section class="block">
      <div class="block-head"><h2>Recent optimization stream</h2><span class="meta">last {len(recent)} events</span></div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Time</th>
              <th>Stage</th>
              <th>Target scope</th>
              <th>Context window</th>
              <th>Basis</th>
              <th style="text-align: right;">Savings</th>
            </tr>
          </thead>
          <tbody id="events-tbody">
            {recent_rows}
          </tbody>
        </table>
      </div>
    </section>

    <p class="foot">Local SQLite metrics · live over SSE when served by the proxy</p>
  </div>
  <script{nonce_attr}>
    (function() {{
      const pill = document.getElementById('live-pill');
      const setPill = (state, text) => {{
        if (!pill) return;
        pill.dataset.state = state;
        const label = pill.querySelector('span');
        if (label) label.textContent = text;
      }};
      if (location.protocol === 'file:' || !window.EventSource) {{
        setPill('static', 'Static snapshot');
        return;
      }}
      const source = new EventSource('/api/events');
      source.onopen = () => setPill('live', 'Live');
      const applyStats = (e) => {{
        try {{
          const data = JSON.parse(e.data);
          if (data.total_saved_tokens_measured !== undefined) {{
            const el = document.getElementById('val-total-saved');
            if (el) el.innerText = Number(data.total_saved_tokens_measured).toLocaleString();
          }}
          if (data.measured_reduction_pct !== undefined) {{
            const el = document.getElementById('val-efficiency-gain');
            if (el) el.innerText = data.measured_reduction_pct.toFixed(1) + '%';
          }}
          if (data.total_usd_saved_measured !== undefined) {{
            const el = document.getElementById('val-usd-saved');
            if (el) el.innerText = '$' + data.total_usd_saved_measured.toFixed(2);
          }}
          if (data.total_saved_tokens_estimated !== undefined) {{
            const el = document.getElementById('val-estimated');
            if (el) el.innerText = Number(data.total_saved_tokens_estimated).toLocaleString();
          }}
          if (data.total_saved_tokens_legacy !== undefined) {{
            const el = document.getElementById('val-legacy');
            if (el) el.innerText = Number(data.total_saved_tokens_legacy).toLocaleString();
          }}
          if (data.total_original_tokens !== undefined && data.total_optimized_tokens !== undefined) {{
            const el = document.getElementById('val-traffic');
            if (el) el.innerText = Number(data.total_original_tokens).toLocaleString() + ' → ' + Number(data.total_optimized_tokens).toLocaleString();
          }}
        }} catch (err) {{}}
      }};
      source.addEventListener('init', applyStats);
      source.addEventListener('stats_update', applyStats);
      source.onerror = () => setPill('offline', 'Reconnecting');
    }})();
  </script>
</body>
</html>
"""
        return html

def main():
    tracker = MetricsTracker()
    dash = Dashboard(tracker)
    if "--html" in sys.argv:
        print(dash.render_html())
    elif "--markdown" in sys.argv or "--md" in sys.argv:
        print(dash.render_markdown())
    else:
        print(dash.render_terminal())

if __name__ == "__main__":
    main()
