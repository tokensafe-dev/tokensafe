"""
Terminal & Interactive HTML Dashboard for TokenSafe Context & Token Optimizer.
Provides colorful CLI reports, Markdown exports, and rich modern HTML widgets.
"""

import sys
import os
import json
import html as html_lib
from datetime import datetime
from typing import Dict, Any, List

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from tokensafe.metrics import MetricsTracker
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
    "COMMAND_FILTER": "Command Sanitizer (CLI)",
    "OUTPUT_GUARD": "Output Token Guard (write_file)",
    "LOOP_GUARD": "Anti-Stuck Loop Guard",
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

class Dashboard:
    """Generates visual terminal, markdown, and interactive HTML dashboards."""

    def __init__(self, tracker: MetricsTracker):
        self.tracker = tracker

    def render_terminal(self) -> str:
        """Returns styled ANSI string for terminal display."""
        summary = self.tracker.get_summary()
        recent = self.tracker.get_recent_events(limit=6)

        total_saved = summary["total_saved_tokens"]
        pct = summary["overall_reduction_pct"]
        usd = summary["total_usd_saved"]
        orig = summary["total_original_tokens"]
        opt = summary["total_optimized_tokens"]
        events_count = summary["total_events"]

        out = []
        out.append(f"\n{BOLD}{CYAN}╔════════════════════════════════════════════════════════════════════╗{RESET}")
        out.append(f"{BOLD}{CYAN}║           ⚡ TOKENSAFE CONTEXT OPTIMIZER DASHBOARD ⚡            ║{RESET}")
        out.append(f"{BOLD}{CYAN}╚════════════════════════════════════════════════════════════════════╝{RESET}\n")

        # Top summary cards
        tier, payload = LicenseManager.get_active_license()
        tier_upper = tier.upper()
        if tier == "guest":
            monthly_saved = self.tracker.get_monthly_saved_tokens()
            limit = 50_000
            q_pct = min(100.0, (monthly_saved / limit * 100.0))
            if monthly_saved >= limit:
                out.append(f"  {BOLD}Subscription Tier:{RESET}   {YELLOW}GUEST (Offline){RESET} • {RED}{BOLD}50k Monthly Limit Reached ({monthly_saved:,}/{limit:,}){RESET}")
                out.append(f"  {BOLD}Quota Usage:{RESET}         {RED}{render_bar(q_pct)}{RESET} (Optimizers paused · Unlock 500k: run 'tokensafe login')")
            else:
                out.append(f"  {BOLD}Subscription Tier:{RESET}   {YELLOW}GUEST (Offline){RESET} • {monthly_saved:,} / {limit:,} tokens this month")
                out.append(f"  {BOLD}Quota Usage:{RESET}         {YELLOW}{render_bar(q_pct)}{RESET} (Unlock 500k: run 'tokensafe login')")
        elif tier == "free":
            monthly_saved = self.tracker.get_monthly_saved_tokens()
            limit = 500_000
            q_pct = min(100.0, (monthly_saved / limit * 100.0))
            if monthly_saved >= limit:
                out.append(f"  {BOLD}Subscription Tier:{RESET}   {YELLOW}COMMUNITY (Free){RESET} • {RED}{BOLD}500k Monthly Measured Quota Reached ({monthly_saved:,}/{limit:,}){RESET}")
                out.append(f"  {BOLD}Quota Usage:{RESET}         {RED}{render_bar(q_pct)}{RESET} (Pro optimizations paused · Upgrade: tokensafe activate <key> | https://tokensafe.dev/signup)")
            else:
                out.append(f"  {BOLD}Subscription Tier:{RESET}   {YELLOW}COMMUNITY (Free){RESET} • {monthly_saved:,} / {limit:,} measured tokens this month")
                out.append(f"  {BOLD}Quota Usage:{RESET}         {YELLOW}{render_bar(q_pct)}{RESET} (Upgrade to Solo for Unlimited · https://tokensafe.dev/signup)")
        else:
            email_info = f" ({payload.get('email', '')})" if payload.get('email') else ""
            out.append(f"  {BOLD}Subscription Tier:{RESET}   {GREEN}{BOLD}{tier_upper} (Unlimited){RESET}{email_info}")
        out.append("")

        out.append(f"  {BOLD}Total Tokens Saved:{RESET}  {GREEN}{BOLD}{total_saved:,}{RESET} tokens")
        out.append(f"  {BOLD}Efficiency Gain:{RESET}     {YELLOW}{BOLD}{render_bar(pct)}{RESET}")
        out.append(f"  {BOLD}Estimated Savings:{RESET}   {GREEN}≈${usd:.4f} USD{RESET} {DIM}(derived: tokens × $3.0/M Claude Sonnet baseline — approximation, not a bill){RESET}")
        weekly = self.tracker.get_weekly_saved()
        out.append(f"  {BOLD}This Week:{RESET}          {GREEN}{BOLD}{weekly['saved_tokens']:,}{RESET} tokens saved across {weekly['events']:,} events (≈${weekly['usd_saved']:.2f})")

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
        out.append(f"  {BOLD}Context Traffic:{RESET}     {orig:,} raw ➔ {opt:,} optimized ({events_count} events)\n")

        # Egress economy (v3.0.0): output tokens cost ~4x input — surfaced apart
        breakdown_early = summary.get("breakdown", {})
        og = breakdown_early.get("OUTPUT_GUARD") or {}
        tl = breakdown_early.get("TOOL_LEDGER") or {}
        tp = breakdown_early.get("TOOL_PRUNE") or {}
        if og.get("count") or tl.get("count") or tp.get("count"):
            out.append(f"{BOLD}── Egress Economy (output ≈4× input price) ──────────────────────────{RESET}")
            if og.get("count"):
                out.append(f"  • {BOLD}{'Full-file writes steered to Edit':<34}{RESET} : {GREEN}{og['saved']:,} output tokens{RESET} ({og['count']} events)")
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
            for source, data in breakdown.items():
                if source == "CACHE_OBS":
                    continue  # zero-savings observability event — has its own panel above
                s_name = EVENT_NAMES.get(source, source)
                out.append(f"  • {BOLD}{s_name:<32}{RESET} : {GREEN}{data['saved']:,} tokens saved{RESET} ({data['count']} events)")
            out.append("")

        # Recent events log
        out.append(f"{BOLD}── Recent Optimizations ─────────────────────────────────────────────{RESET}")
        if not recent:
            out.append(f"  {DIM}No activity recorded yet.{RESET}")
        else:
            for ev in recent:
                t_str = ev["timestamp"].split("T")[1][:8] if "T" in ev["timestamp"] else ev["timestamp"]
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

    def render_markdown(self) -> str:
        """Returns GitHub-flavored Markdown report."""
        summary = self.tracker.get_summary()
        recent = self.tracker.get_recent_events(limit=10)

        total_saved = summary["total_saved_tokens"]
        pct = summary["overall_reduction_pct"]
        usd = summary["total_usd_saved"]
        orig = summary["total_original_tokens"]
        opt = summary["total_optimized_tokens"]

        md = []
        md.append("# ⚡ TokenSafe Context & Token Optimizer Report\n")
        quota = LicenseManager.check_quota(self.tracker)
        if quota.get("tier") in ("free", "guest"):
            plan_name = "Guest" if quota.get("tier") == "guest" else "Community"
            m_saved = int(quota.get("monthly_saved", 0))
            m_limit = int(quota.get("monthly_limit") or (50_000 if quota.get("tier") == "guest" else 500_000))
            status_tag = "QUOTA REACHED — Optimizers paused" if quota.get("is_quota_exceeded") else "Active"
            md.append(f"> **Plan:** {plan_name} (`{m_saved:,} / {m_limit:,}` measured tokens/mo · **{status_tag}**)\n")
        md.append(f"> **Cumulative Resource Efficiency:** **{pct:.1f}% Reduction** across {summary['total_events']} events.\n")
        md.append("| Metric | Value |")
        md.append("| :--- | :--- |")
        md.append(f"| **Total Tokens Saved** | **{total_saved:,} tokens** |")
        md.append(f"| **Context Ratio** | {orig:,} raw ➔ {opt:,} optimized |")
        md.append(f"| **Net Efficiency Gain** | `{render_bar(pct)}` |")
        md.append(f"| **Estimated Value Saved** | **≈${usd:.4f} USD** (derived approximation) |\n")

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

        md.append("### Source Breakdown\n")
        md.append("| Pipeline Stage | Events | Tokens Saved |")
        md.append("| :--- | :--- | :--- |")
        for source, data in summary.get("breakdown", {}).items():
            if source == "CACHE_OBS":
                continue  # zero-savings observability event — has its own panel below
            s_name = EVENT_NAMES.get(source, source)
            md.append(f"| **{s_name}** | {data['count']} | `{data['saved']:,}` |")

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

        md.append("\n### Recent Optimization Events\n")
        md.append("| Timestamp | Event Type | Scope | Tokens Before ➔ After | Saved |")
        md.append("| :--- | :--- | :--- | :--- | :--- |")
        for ev in recent:
            t_str = ev["timestamp"].split("T")[1][:8] if "T" in ev["timestamp"] else ev["timestamp"]
            raw_details = ev.get("details")
            details = raw_details if isinstance(raw_details, dict) else {}
            scope = details.get("target_file") or details.get("action") or "General"
            md.append(f"| `{t_str}` | `{ev['event_type']}` | `{scope}` | {ev['original_tokens']} ➔ {ev['optimized_tokens']} | **+{ev['saved_tokens']:,} (-{ev['reduction_pct']}%)** |")

        return "\n".join(md)

    def render_html(self) -> str:
        """Returns modern, Apple-style interactive HTML dashboard."""
        summary = self.tracker.get_summary()
        recent = self.tracker.get_recent_events(limit=15)

        total_saved = summary["total_saved_tokens"]
        pct = summary["overall_reduction_pct"]
        usd = summary["total_usd_saved"]
        orig = summary["total_original_tokens"]
        opt = summary["total_optimized_tokens"]
        events_count = summary["total_events"]

        breakdown_rows = ""
        for source, data in summary.get("breakdown", {}).items():
            if source == "CACHE_OBS":
                continue  # zero-savings observability event — kept out of the savings cards
            s_name = html_lib.escape(str(EVENT_NAMES.get(source, source)))
            s_pct = round((data['saved'] / total_saved * 100.0), 1) if total_saved > 0 else 0
            breakdown_rows += f"""
            <div class="source-card">
              <div class="source-header">
                <span class="source-name">{s_name}</span>
                <span class="source-saved">+{data['saved']:,} tokens</span>
              </div>
              <div class="progress-track">
                <div class="progress-fill" style="width: {s_pct}%;"></div>
              </div>
              <div class="source-footer">
                <span>{data['count']} events</span>
                <span>{s_pct}% of total savings</span>
              </div>
            </div>
            """

        recent_rows = ""
        for ev in recent:
            t_str = html_lib.escape(str(ev["timestamp"].split("T")[1][:8] if "T" in ev["timestamp"] else ev["timestamp"]))
            raw_details = ev.get("details")
            details = raw_details if isinstance(raw_details, dict) else {}
            scope = html_lib.escape(str(details.get("target_file") or details.get("action") or ev["event_type"]))
            ev_type_esc = html_lib.escape(str(ev['event_type']))
            recent_rows += f"""
            <tr>
              <td><span class="badge time">{t_str}</span></td>
              <td><span class="badge type">{ev_type_esc}</span></td>
              <td class="scope-cell">{scope}</td>
              <td class="tokens-cell">{ev['original_tokens']:,} ➔ {ev['optimized_tokens']:,}</td>
              <td class="saved-cell">+{ev['saved_tokens']:,} (-{ev['reduction_pct']}%)</td>
            </tr>
            """

        tier, payload = LicenseManager.get_active_license()
        if tier in ("guest", "free"):
            monthly_saved = self.tracker.get_monthly_saved_tokens()
            limit = 50_000 if tier == "guest" else 500_000
            q_pct = min(100.0, round(monthly_saved / limit * 100.0, 1))
            edition_label = "Guest Mode (50k):" if tier == "guest" else "Community Edition:"
            cta_text = "Login / Upgrade" if tier == "guest" else "Upgrade to Solo (Unlimited)"
            banner_html = f"""
    <div style="background: rgba(234, 179, 8, 0.1); border: 1px solid rgba(234, 179, 8, 0.3); border-radius: 12px; padding: 14px 18px; margin-bottom: 24px; display: flex; justify-content: space-between; align-items: center; font-size: 13px;">
      <div>
        <strong style="color: #eab308;">⚡ {edition_label}</strong> {monthly_saved:,} / {limit:,} free measured tokens saved this month ({q_pct}%).
      </div>
      <a href="https://tokensafe.dev/pricing" target="_blank" style="background: #10b981; color: #090a0f; font-weight: 700; padding: 6px 14px; border-radius: 8px; text-decoration: none; font-size: 12px;">{cta_text}</a>
    </div>
            """
        else:
            email_esc = html_lib.escape(str(payload.get('email', '')))
            tier_esc = html_lib.escape(str(tier.upper()))
            banner_html = f"""
    <div style="background: rgba(16, 185, 129, 0.1); border: 1px solid rgba(16, 185, 129, 0.3); border-radius: 12px; padding: 14px 18px; margin-bottom: 24px; display: flex; justify-content: space-between; align-items: center; font-size: 13px;">
      <div>
        <strong style="color: #10b981;">⚡ License Active:</strong> TokenSafe {tier_esc} Plan (Unlimited Tokens).
      </div>
      <span style="color: #9ca3af; font-size: 12px;">{email_esc}</span>
    </div>
            """

        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>⚡ TokenSafe Context Optimizer Dashboard</title>
  <style>
    :root {{
      --bg: #090a0f;
      --card-bg: rgba(22, 27, 34, 0.7);
      --border: rgba(255, 255, 255, 0.08);
      --accent: #00f2fe;
      --accent-grad: linear-gradient(135deg, #4facfe 0%, #00f2fe 100%);
      --green: #10b981;
      --text: #f3f4f6;
      --text-dim: #9ca3af;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", Roboto, sans-serif; }}
    body {{ background: var(--bg); color: var(--text); padding: 40px 20px; display: flex; justify-content: center; }}
    .container {{ width: 100%; max-width: 1000px; }}
    .header {{ margin-bottom: 32px; display: flex; justify-content: space-between; align-items: flex-end; }}
    .title {{ font-size: 28px; font-weight: 700; background: var(--accent-grad); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }}
    .subtitle {{ color: var(--text-dim); font-size: 14px; margin-top: 4px; }}
    
    .stats-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 16px; margin-bottom: 32px; }}
    .stat-card {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: 16px; padding: 20px; backdrop-filter: blur(12px); }}
    .stat-label {{ font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-dim); margin-bottom: 8px; }}
    .stat-value {{ font-size: 32px; font-weight: 800; color: #fff; }}
    .stat-value.highlight {{ color: var(--green); }}

    .section-title {{ font-size: 18px; font-weight: 700; margin-bottom: 16px; display: flex; align-items: center; gap: 8px; }}
    .sources-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 16px; margin-bottom: 32px; }}
    .source-card {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: 14px; padding: 18px; }}
    .source-header {{ display: flex; justify-content: space-between; font-weight: 600; font-size: 14px; margin-bottom: 10px; }}
    .source-saved {{ color: var(--green); }}
    .progress-track {{ height: 8px; background: rgba(255,255,255,0.06); border-radius: 4px; overflow: hidden; margin-bottom: 8px; }}
    .progress-fill {{ height: 100%; background: var(--accent-grad); border-radius: 4px; }}
    .source-footer {{ display: flex; justify-content: space-between; font-size: 12px; color: var(--text-dim); }}

    .table-card {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: 16px; overflow: hidden; }}
    table {{ width: 100%; border-collapse: collapse; text-align: left; font-size: 13px; }}
    th {{ background: rgba(255,255,255,0.03); padding: 14px 18px; color: var(--text-dim); font-weight: 600; border-bottom: 1px solid var(--border); }}
    td {{ padding: 14px 18px; border-bottom: 1px solid var(--border); }}
    tr:last-child td {{ border-bottom: none; }}
    .badge {{ padding: 3px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; font-family: monospace; }}
    .badge.time {{ background: rgba(255,255,255,0.06); color: var(--text-dim); }}
    .badge.type {{ background: rgba(79, 172, 254, 0.15); color: #4facfe; }}
    .scope-cell {{ font-weight: 500; }}
    .tokens-cell {{ color: var(--text-dim); font-family: monospace; }}
    .saved-cell {{ color: var(--green); font-weight: 600; }}
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <div>
        <h1 class="title">⚡ TokenSafe</h1>
        <p class="subtitle">Local-First AI Coding Guardrails &amp; Context Telemetry</p>
      </div>
      <div id="live-pill" class="subtitle" style="display: flex; align-items: center; gap: 6px;">
        <span style="color: #10b981;">●</span> Live SQLite Tracking
      </div>
    </div>

    {banner_html}

    <div class="stats-grid">
      <div class="stat-card">
        <div class="stat-label">Total Tokens Saved</div>
        <div id="val-total-saved" class="stat-value highlight">{total_saved:,}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Net Efficiency Gain</div>
        <div id="val-efficiency-gain" class="stat-value">{pct:.1f}%</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Estimated Value Saved</div>
        <div id="val-usd-saved" class="stat-value highlight">${usd:.4f}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Context Traffic</div>
        <div id="val-traffic" class="stat-value" style="font-size: 20px; line-height: 38px;">{orig:,} ➔ {opt:,}</div>
      </div>
    </div>

    <h2 class="section-title">Pipeline Breakdown</h2>
    <div class="sources-grid">
      {breakdown_rows}
    </div>

    <h2 class="section-title">Recent Optimization Stream</h2>
    <div class="table-card">
      <table>
        <thead>
          <tr>
            <th>Time</th>
            <th>Stage</th>
            <th>Target Scope</th>
            <th>Context Window</th>
            <th>Savings</th>
          </tr>
        </thead>
        <tbody id="events-tbody">
          {recent_rows}
        </tbody>
      </table>
    </div>
  </div>
  <script>
    (function() {{
      const pill = document.getElementById('live-pill');
      if (location.protocol === 'file:' || !window.EventSource) {{
        if (pill) pill.innerHTML = '<span style="color: #64748b;">●</span> Static Snapshot (local HTML)';
        return;
      }}
      const source = new EventSource('/api/events');
      source.onopen = () => {{
        if (pill) pill.innerHTML = '<span style="color: #10b981;">●</span> LIVE SSE STREAMING';
      }};
      const applyStats = (e) => {{
        try {{
          const data = JSON.parse(e.data);
          if (data.total_saved_tokens !== undefined) {{
            const el = document.getElementById('val-total-saved');
            if (el) el.innerText = Number(data.total_saved_tokens).toLocaleString();
          }}
          if (data.overall_reduction_pct !== undefined) {{
            const el = document.getElementById('val-efficiency-gain');
            if (el) el.innerText = data.overall_reduction_pct.toFixed(1) + '%';
          }}
          if (data.total_usd_saved !== undefined) {{
            const el = document.getElementById('val-usd-saved');
            if (el) el.innerText = '≈$' + data.total_usd_saved.toFixed(4);
          }}
          if (data.total_original_tokens !== undefined && data.total_optimized_tokens !== undefined) {{
            const el = document.getElementById('val-traffic');
            if (el) el.innerText = Number(data.total_original_tokens).toLocaleString() + ' ➔ ' + Number(data.total_optimized_tokens).toLocaleString();
          }}
        }} catch (err) {{}}
      }};
      source.addEventListener('init', applyStats);
      source.addEventListener('stats_update', applyStats);
      source.onerror = () => {{
        if (pill) pill.innerHTML = '<span style="color: #64748b;">○</span> Disconnected (Reconnecting)';
      }};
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
