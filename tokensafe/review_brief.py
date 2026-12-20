"""1-Screen Reviewer Brief renderers (Terminal ANSI & GitHub PR Markdown)."""

from __future__ import annotations

import hashlib
import re
from typing import List

from tokensafe.review_gate import ReviewReport
from tokensafe import review_coach

STICKY_COMMENT_MARKER = "<!-- tokensafe-review-brief -->"
_VERDICT_HASH_RE = re.compile(r"<!--\s*tokensafe-verdict-hash:([a-f0-9]{8,64})\s*-->")


def extract_verdict_hash(body_md: str) -> str:
    """Return embedded verdict digest from a sticky PR/MR comment, if present."""
    match = _VERDICT_HASH_RE.search(str(body_md or ""))
    return match.group(1) if match else ""


def with_verdict_hash(body_md: str) -> str:
    """Ensure a deterministic <!-- tokensafe-verdict-hash:<sha12> --> footer is embedded."""
    cleaned = _VERDICT_HASH_RE.sub("", str(body_md or "")).strip()
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]
    return f"{cleaned}\n<!-- tokensafe-verdict-hash:{digest} -->\n"

_TIER_TITLES = {
    "tier_0": "TIER 0 — Auto-Merge Eligible",
    "tier_1": "TIER 1 — Fast-Track Review",
    "tier_2": "TIER 2 — Deep Human Review Required",
}

_EST_SAVED_MIN = {
    "tier_0": 15,
    "tier_1": 8,
    "tier_2": 0,
}


def _md_text(value: str, limit: int = 0) -> str:
    """Neutralise PR-controlled text before it reaches a sticky comment."""
    text = (
        str(value or "")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("<!--", "&lt;!--")
        .replace("-->", "--&gt;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("`", "'")
        .replace("|", "\\|")
    )
    return text[:limit] if limit else text


def _md_code(value: str) -> str:
    return f"`{_md_text(value)}`"


def render_markdown(report: ReviewReport) -> str:
    """Render a compact 1-screen GitHub PR brief with collapsible mechanical details."""
    if not report.allowed:
        return with_verdict_hash(f"{STICKY_COMMENT_MARKER}\n### TokenSafe Review Gatekeeper\n> {_md_text(report.access_error)}\n")

    a = report.assessment
    ev = report.evidence
    tier_title = _TIER_TITLES.get(report.tier, report.tier.upper())
    mode_tag = " `[DRY-RUN SHADOW]`" if report.mode == "dry_run" else " `[ENFORCE]`"

    lines: List[str] = [
        STICKY_COMMENT_MARKER,
        f"### {tier_title}{mode_tag}",
        f"**Risk Score:** `{a.score}/100` · **Gate:** `{'PASS' if report.gate_passed else 'BLOCKED'}` · "
        f"**Semantic Critic:** `{report.critic_status}`",
        "",
        "#### 1. Blast Radius & Architecture",
        f"- **God Nodes hit:** {len(a.god_nodes_hit)}"
        + (
            " (" + ", ".join(f"{_md_code(g['file'])} ({g.get('dependents', 0)} deps)" for g in a.god_nodes_hit[:3]) + ")"
            if a.god_nodes_hit
            else ""
        ),
        f"- **Dependent files affected:** `{len(a.blast_radius_files)}`"
        + (
            " (" + ", ".join(_md_code(p) for p in a.blast_radius_files[:4]) + ")"
            if a.blast_radius_files
            else ""
        ),
        f"- **API routes impacted:** {len(a.routes_affected)}"
        + (
            " (" + ", ".join(f"{_md_code(r.get('verb'))} {_md_code(r.get('route'))}" for r in a.routes_affected[:3]) + ")"
            if a.routes_affected
            else ""
        ),
    ]
    if a.critical_paths_hit:
        lines.append(f"- **Critical paths:** {', '.join(_md_code(c) for c in a.critical_paths_hit[:4])}")
    if a.file_operations:
        lines.append(
            "- **Deletions/renames:** "
            + ", ".join(
                f"{_md_code(op.get('status'))} {_md_code(op.get('old_path'))}" for op in a.file_operations[:4]
            )
        )

    lines.extend([
        "",
        "#### 2. Proof of Verification",
        f"| Check | Status |",
        f"|---|---|",
        f"| Security & Hygiene Guard | `{ev.security_guard}` |",
        f"| Secret Leak Scan | `{ev.secret_scan}` |",
        f"| Syntax Validation | `{ev.syntax_check}` |",
        f"| Tests / Runtime | `{ev.tests_check}` (source: `{ev.tests_source}`) |",
        f"| CI Checks (GitHub/GitLab) | `{ev.ci_checks}` |",
        f"| Public Contracts Unchanged | `{'yes' if ev.contracts_unchanged else 'no (' + str(len(a.contract_changes)) + ' changed)'}` |",
    ])

    if ev.unknowns:
        lines.extend(["", "#### Unverified / Unknowns"])
        for unk in ev.unknowns[:5]:
            lines.append(f"- **`{_md_text(unk.get('area', 'unknown'))}`**: {_md_text(unk.get('reason', ''))} _(requires: `{_md_text(unk.get('requires', ''))}`)_")

    lines.extend(["", "#### 3. Attention Hotspots (Where Humans Should Look)"])
    if a.hotspots:
        for idx, h in enumerate(a.hotspots[:3], 1):
            sym_str = ", ".join(_md_text(s["name"]) for s in h.symbols[:2]) or _md_text(h.header_context or f"L{h.new_start}")
            reasons_str = _md_text("; ".join(h.hotspot_reasons[:3]))
            lines.append(f"{idx}. **{_md_code(h.file)}** `{sym_str}` (`L{h.new_start}`) — {reasons_str}")
    else:
        lines.append("- None — no architectural hubs, public contracts, or critical paths modified.")

    if report.findings:
        lines.extend(["", "#### Findings"])
        for f in report.findings[:5]:
            quote = f" — {_md_code(f.quote)}" if f.quote else ""
            lines.append(
                f"- **`{f.severity.upper()}`** {_md_code(f.file)}:{f.line} (`{_md_text(f.symbol)}`): {_md_text(f.message)}{quote}"
            )
        if report.critic_findings_dropped:
            lines.append(
                f"- `{report.critic_findings_dropped}` semantic critic finding(s) dropped: "
                "no matching quoted diff line."
            )

    mech = a.mechanical_summary
    total_mech = sum(mech.values())
    if total_mech > 0:
        lines.extend([
            "",
            "<details>",
            f"<summary>Collapsed mechanical changes ({total_mech} item(s): "
            f"tests={mech.get('tests', 0)}, docs={mech.get('docs', 0)}, "
            f"leaf={mech.get('leaf_hunks', 0)}, assets={mech.get('assets', 0)})</summary>",
            "",
            "Verified automatically with low blast radius and unchanged public contracts.",
            "</details>",
        ])

    coach_lines = review_coach.render_plan(a)
    if coach_lines:
        lines.extend(["", "#### Tier-0 Coach: Suggested PR Split"])
        lines.extend(f"- {_md_text(line)}" for line in coach_lines)

    if report.mode == "dry_run":
        est_min = _EST_SAVED_MIN.get(report.tier, 0) if report.gate_passed else 0
        lines.extend([
            "",
            f"> **Dry-Run ROI:** In `enforce` mode this PR routes to **`{report.tier}`**"
            + (f" (eligible for Tier 0 auto-merge, saving ~{est_min} min review)." if report.tier == "tier_0" and report.gate_passed else f" (est. {est_min} min saved)."),
        ])

    return with_verdict_hash("\n".join(lines) + "\n")


def render_terminal(report: ReviewReport) -> str:
    """Render a compact 1-screen terminal card for `tokensafe review`."""
    if not report.allowed:
        return f"\n\033[33m⚠ {report.access_error}\033[0m\n"

    a = report.assessment
    ev = report.evidence
    tier_color = {"tier_0": "\033[32m", "tier_1": "\033[36m", "tier_2": "\033[31m"}.get(report.tier, "\033[37m")
    reset = "\033[0m"
    bold = "\033[1m"
    tier_title = _TIER_TITLES.get(report.tier, report.tier.upper())
    mode_label = "DRY-RUN" if report.mode == "dry_run" else "ENFORCE"

    lines: List[str] = [
        "",
        f"{bold}TokenSafe Review Gatekeeper{reset} [{mode_label}]",
        f"  Verdict: {tier_color}{bold}{tier_title}{reset} (score {a.score}/100 | gate={'PASS' if report.gate_passed else 'BLOCKED'})",
        f"  Range:   {a.base_ref} -> {a.head_ref} (diff {a.orig_diff_tokens} -> {a.sliced_diff_tokens} tok, hash={a.diff_hash})",
        "",
        f"  {bold}Blast Radius:{reset} god_nodes={len(a.god_nodes_hit)}, dependents={len(a.blast_radius_files)}, routes={len(a.routes_affected)}, contracts_changed={len(a.contract_changes)}",
        f"  {bold}Verification:{reset} security={ev.security_guard} | secrets={ev.secret_scan} | syntax={ev.syntax_check} | tests={ev.tests_check} | critic={report.critic_status}",
    ]
    if ev.unknowns:
        lines.append(
            f"  {bold}Unknowns:{reset}     " + "; ".join(f"{u.get('area')}: {u.get('reason')}" for u in ev.unknowns[:3])
        )

    if a.hotspots:
        lines.append(f"\n  {bold}Attention Hotspots:{reset}")
        for idx, h in enumerate(a.hotspots[:3], 1):
            sym_str = ", ".join(s["name"] for s in h.symbols[:2]) or (h.header_context or f"L{h.new_start}")
            lines.append(f"    {idx}. {h.file}:{h.new_start} ({sym_str}) — {'; '.join(h.hotspot_reasons[:2])}")

    if report.findings:
        lines.append(f"\n  {bold}Findings:{reset}")
        for f in report.findings[:5]:
            quote = f" — line: {f.quote}" if f.quote else ""
            lines.append(f"    - [{f.severity.upper()}] {f.file}:{f.line} ({f.symbol}): {f.message}{quote}")
        if report.critic_findings_dropped:
            lines.append(
                f"    - {report.critic_findings_dropped} semantic critic finding(s) dropped: "
                "no matching quoted diff line"
            )

    coach_lines = review_coach.render_plan(a)
    if coach_lines:
        lines.append(f"\n  {bold}Tier-0 Coach (advisory split):{reset}")
        for line in coach_lines:
            lines.append(f"    {line}")

    if report.mode == "dry_run":
        est_min = _EST_SAVED_MIN.get(report.tier, 0) if report.gate_passed else 0
        lines.append(
            f"\n  \033[2mDry-run shadow mode: no blocks/merges applied. Est. review saved: ~{est_min} min.\033[0m"
        )
    lines.append("")
    return "\n".join(lines)
