"""Calibration math and event classification for the Review Gatekeeper.

Pure functions only: the GitHub/GitLab handlers feed normalized events in, the
store persists outcomes, and the panel/CLI read summaries. Keeping the math
pure lets the Go hosted path replicate it against the same golden numbers.
"""

from __future__ import annotations

import math
import re
import statistics
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from tokensafe.review_contracts import outcome_record

_REVERT_RE = re.compile(r"\brevert\b", re.IGNORECASE)
_HOTFIX_RE = re.compile(r"\b(hotfix|hot-fix|rollback|emergency fix)\b", re.IGNORECASE)
_INCIDENT_LABEL_RE = re.compile(r"^(incident|sev[0-9]+|security)$", re.IGNORECASE)


def is_revert(message: str, body: str = "") -> bool:
    text = f"{message or ''}\n{body or ''}"
    return bool(_REVERT_RE.search(text))


def references_merge(message: str, body: str, pr_number: int, merge_commit: str) -> bool:
    text = f"{message or ''}\n{body or ''}"
    if pr_number and re.search(rf"#\s*{int(pr_number)}\b", text):
        return True
    commit = str(merge_commit or "").strip()
    if len(commit) >= 7 and commit[:7].lower() in text.lower():
        return True
    return False


def is_hotfix_message(message: str) -> bool:
    return bool(_HOTFIX_RE.search(message or ""))


def incident_labels(labels: Iterable[str], configured: Sequence[str]) -> List[str]:
    allowed = {str(x).strip().lower() for x in configured if str(x).strip()}
    hits: List[str] = []
    for label in labels or []:
        low = str(label).strip().lower()
        if low in allowed or (low and _INCIDENT_LABEL_RE.match(low)):
            if low not in hits:
                hits.append(low)
    return hits


def same_file_overlap(before: Iterable[str], after: Iterable[str]) -> bool:
    left = {str(p).replace("\\", "/").lower() for p in before or []}
    right = {str(p).replace("\\", "/").lower() for p in after or []}
    return bool(left & right)


def base_outcome(
    decision: Dict[str, Any],
    *,
    merged_at: int,
    merge_commit: str = "",
    pr_title: str = "",
    files: Optional[Sequence[str]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Create the merged outcome that later events update."""
    return outcome_record(
        decision_id=str(decision.get("decision_id") or ""),
        repo=str(decision.get("repo") or ""),
        pr=int(decision.get("pr") or 0),
        tier=str(decision.get("tier") or ""),
        evaluator=str(decision.get("evaluator") or "engine-graph"),
        merge_commit=merge_commit,
        state="merged",
        merged_at=int(merged_at),
        window_days=int(decision.get("_window_days") or 7),
        now=now,
    ) | {"pr_title": str(pr_title or ""), "files": list(files or [])}


def apply_revert(
    outcome: Dict[str, Any], *, message: str, body: str = "", ref: str = ""
) -> Dict[str, Any]:
    """Mark an outcome reverted only when the revert points at this merge."""
    if not is_revert(message, body):
        return outcome
    if not references_merge(message, body, int(outcome.get("pr") or 0), str(outcome.get("merge_commit") or "")):
        return outcome
    updated = dict(outcome)
    updated["reverted"] = True
    updated["revert_ref"] = str(ref or message or "")[:200]
    return updated


def apply_hotfix(
    outcome: Dict[str, Any],
    *,
    message: str,
    changed_files: Sequence[str],
    ref: str = "",
    window_days: Optional[int] = None,
    commit_ts: Optional[int] = None,
) -> Dict[str, Any]:
    """A post-merge fix touching the same files is a hotfix signal."""
    if outcome.get("reverted"):
        return outcome
    if not is_hotfix_message(message):
        return outcome
    if window_days is not None:
        merged_at = int(outcome.get("merged_at") or 0)
        if merged_at > 0:
            import time as _time
            ts = int(commit_ts if commit_ts is not None else _time.time())
            if ts > merged_at + max(1, int(window_days)) * 86400:
                return outcome
    if not same_file_overlap(outcome.get("files") or [], changed_files):
        return outcome
    updated = dict(outcome)
    updated["hotfix"] = True
    updated["hotfix_ref"] = str(ref or message or "")[:200]
    return updated


def apply_incident(
    outcome: Dict[str, Any], *, labels: Sequence[str], configured_labels: Sequence[str], ref: str = ""
) -> Dict[str, Any]:
    hits = incident_labels(labels, configured_labels)
    if not hits:
        return outcome
    updated = dict(outcome)
    updated["incident"] = True
    updated["incident_ref"] = str(ref or ",".join(hits))[:200]
    return updated


def apply_review_event(
    outcome: Dict[str, Any],
    *,
    submitted_at: int,
    state: str,
    is_bot: bool = False,
    comment_count: int = 1,
) -> Dict[str, Any]:
    """Track first human review, changes requested and comment volume."""
    if is_bot:
        return outcome
    updated = dict(outcome)
    if submitted_at and not int(updated.get("first_review_at") or 0):
        updated["first_review_at"] = int(submitted_at)
    if str(state or "").upper() == "CHANGES_REQUESTED":
        updated["changes_requested"] = int(updated.get("changes_requested") or 0) + 1
        updated["returned"] = True
    updated["review_comments"] = int(updated.get("review_comments") or 0) + max(0, int(comment_count))
    return updated


def _percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * q
    low = int(math.floor(pos))
    high = int(math.ceil(pos))
    if low == high:
        return float(ordered[low])
    return float(ordered[low] + (ordered[high] - ordered[low]) * (pos - low))


def wilson_interval(successes: int, total: int, z: float = 1.96) -> Tuple[float, float]:
    """Wilson score interval for a proportion (used for small-N honesty)."""
    if total <= 0:
        return (0.0, 1.0)
    p = successes / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denom
    return (max(0.0, centre - margin), min(1.0, centre + margin))


def _outcome_is_dirty(outcome: Dict[str, Any]) -> bool:
    return bool(outcome.get("reverted") or outcome.get("hotfix") or outcome.get("incident"))


def compute_stats(
    decisions: Sequence[Dict[str, Any]],
    outcomes: Sequence[Dict[str, Any]],
    *,
    min_sample: int = 30,
    estimated_minutes: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """Precision, false-escalation rate and measured ROI from real events."""
    by_decision = {str(o.get("decision_id") or ""): o for o in outcomes}
    merged_tier0 = 0
    dirty_tier0 = 0
    merged_tiers: Dict[str, int] = {"tier_0": 0, "tier_1": 0, "tier_2": 0}
    clean_tier0 = 0
    over_escalated = 0
    tier12_merged = 0
    times: Dict[str, List[float]] = {"tier_0": [], "tier_1": [], "tier_2": []}

    for decision in decisions:
        outcome = by_decision.get(str(decision.get("decision_id") or ""))
        if not outcome or str(outcome.get("state") or "") != "merged":
            continue
        tier = str(decision.get("tier") or "")
        if tier not in merged_tiers:
            continue
        merged_tiers[tier] += 1
        seconds = float(outcome.get("time_to_merge_seconds") or 0)
        if seconds > 0:
            times[tier].append(seconds)
        if tier == "tier_0":
            merged_tier0 += 1
            if _outcome_is_dirty(outcome):
                dirty_tier0 += 1
            else:
                clean_tier0 += 1
        elif tier in ("tier_1", "tier_2"):
            tier12_merged += 1
            if (
                not outcome.get("returned")
                and int(outcome.get("changes_requested") or 0) == 0
                and int(outcome.get("review_comments") or 0) <= 1
            ):
                over_escalated += 1

    precision = (clean_tier0 / merged_tier0) if merged_tier0 else 0.0
    lo, hi = wilson_interval(clean_tier0, merged_tier0)
    false_escalation = (over_escalated / tier12_merged) if tier12_merged else 0.0

    estimates = estimated_minutes or {"tier_0": 15, "tier_1": 8, "tier_2": 0}
    measured = False
    minutes_saved = 0.0
    baseline_minutes = 0.0
    tier0_minutes = 0.0
    if len(times["tier_0"]) >= min_sample and len(times["tier_1"] + times["tier_2"]) >= min_sample:
        baseline = statistics.median(times["tier_1"] + times["tier_2"]) / 60.0
        tier0 = statistics.median(times["tier_0"]) / 60.0
        baseline_minutes = round(baseline, 1)
        tier0_minutes = round(tier0, 1)
        minutes_saved = round(max(0.0, baseline - tier0), 1)
        measured = True

    per_tier: Dict[str, Any] = {}
    for tier, values in times.items():
        per_tier[tier] = {
            "n": len(values),
            "median_minutes": round(statistics.median(values) / 60.0, 1) if values else 0.0,
            "p25_minutes": round(_percentile(values, 0.25) / 60.0, 1) if values else 0.0,
            "p75_minutes": round(_percentile(values, 0.75) / 60.0, 1) if values else 0.0,
        }

    total_minutes = 0.0
    if measured:
        total_minutes = minutes_saved * merged_tier0
    else:
        total_minutes = float(estimates.get("tier_0", 15) * merged_tier0 + estimates.get("tier_1", 8) * merged_tiers["tier_1"])

    return {
        "tier_0_precision": round(precision, 4) if merged_tier0 else 0.0,
        "tier_0_precision_ci": [round(lo, 4), round(hi, 4)],
        "tier_0_merged": merged_tier0,
        "tier_0_dirty": dirty_tier0,
        "false_escalation_rate": round(false_escalation, 4) if tier12_merged else 0.0,
        "tier_1_2_merged": tier12_merged,
        "merged_by_tier": merged_tiers,
        "roi": {
            "basis": "measured" if measured else "estimated",
            "min_sample": int(min_sample),
            "baseline_minutes": baseline_minutes,
            "tier_0_minutes": tier0_minutes,
            "minutes_saved_per_pr": minutes_saved if measured else float(estimates.get("tier_0", 15)),
            "estimated_total_minutes": round(total_minutes, 1),
            "estimated_total_hours": round(total_minutes / 60.0, 2),
        },
        "per_tier": per_tier,
        "sample_sufficient": merged_tier0 >= int(min_sample),
    }
