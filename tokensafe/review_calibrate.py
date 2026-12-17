"""What-If policy calibration over recorded decisions and outcomes.

Pure read-only math: no decision is changed, nothing is written to the store.
It answers "if Tier 0 accepted every gate-passing PR with score <= X, how many
PRs would route there and what share of their merged outcomes would be dirty?"
using the same Wilson interval and dirty predicate as ``review_outcomes``.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence

from tokensafe.review_outcomes import _outcome_is_dirty, wilson_interval


def _hard_escalations(decision: Dict[str, Any]) -> bool:
    """Any recorded escalation rule keeps a PR out of simulated Tier 0.

    The router fails closed to tier_2 on schema/critical-path/contract/hub
    markers; a threshold change must not silently override them.
    """
    return bool(decision.get("rules_fired") or decision.get("escalated_by"))


def simulate_threshold(
    decisions: Sequence[Dict[str, Any]],
    outcomes: Sequence[Dict[str, Any]],
    threshold: int,
    *,
    min_sample: int = 30,
) -> Dict[str, Any]:
    """Simulate Tier 0 membership for a single score threshold."""
    by_decision = {str(o.get("decision_id") or ""): o for o in outcomes}
    total = 0
    simulated_tier0 = 0
    merged = 0
    dirty = 0
    clean = 0
    base_tier0 = 0
    base_merged = 0
    base_dirty = 0

    for decision in decisions:
        total += 1
        recorded_tier = str(decision.get("tier") or "")
        if recorded_tier == "tier_0":
            base_tier0 += 1
        score = int(decision.get("score") or 0)
        eligible = (
            bool(decision.get("gate_passed"))
            and score <= int(threshold)
            and not _hard_escalations(decision)
        )
        outcome = by_decision.get(str(decision.get("decision_id") or ""))
        merged_outcome = bool(outcome and str(outcome.get("state") or "") == "merged")
        if recorded_tier == "tier_0" and merged_outcome:
            base_merged += 1
            if _outcome_is_dirty(outcome):
                base_dirty += 1
        if not eligible:
            continue
        simulated_tier0 += 1
        if not merged_outcome:
            continue
        merged += 1
        if _outcome_is_dirty(outcome):
            dirty += 1
        else:
            clean += 1

    dirty_share = (dirty / merged) if merged else 0.0
    lo, hi = wilson_interval(dirty, merged)
    base_dirty_share = (base_dirty / base_merged) if base_merged else 0.0
    return {
        "threshold": int(threshold),
        "total_decisions": total,
        "simulated_tier0": simulated_tier0,
        "pr_to_tier0_share": round((simulated_tier0 / total) if total else 0.0, 4),
        "n_merged": merged,
        "clean": clean,
        "dirty": dirty,
        "dirty_share": round(dirty_share, 4) if merged else 0.0,
        "dirty_share_ci": [round(lo, 4), round(hi, 4)],
        "clean_share": round((clean / merged) if merged else 0.0, 4),
        "baseline_tier0_share": round((base_tier0 / total) if total else 0.0, 4),
        "baseline_dirty_share": round(base_dirty_share, 4) if base_merged else 0.0,
        "baseline_merged": base_merged,
        "sample_sufficient": merged >= int(min_sample),
        "min_sample": int(min_sample),
    }


def simulate_sweep(
    decisions: Sequence[Dict[str, Any]],
    outcomes: Sequence[Dict[str, Any]],
    *,
    step: int = 5,
    min_sample: int = 30,
    thresholds: Optional[Iterable[int]] = None,
) -> List[Dict[str, Any]]:
    """Run simulate_threshold across 0..100 (or explicit thresholds)."""
    if thresholds is None:
        step = max(1, int(step))
        thresholds = list(range(0, 101, step))
    return [
        simulate_threshold(decisions, outcomes, int(t), min_sample=min_sample)
        for t in thresholds
    ]
