"""Advisory Tier-0 Coach: suggests a safe PR split from the existing risk clusters.

Text-only guidance for reviewers: never edits the diff, never re-routes the PR,
never blocks a merge. It only groups already-classified files into a critical
path cluster and a mechanical cluster and describes why splitting helps.
"""

from __future__ import annotations

from typing import Any, Dict, List

_MAX_FILES = 6


def _mechanical_paths(assessment: Any) -> List[str]:
    paths: List[str] = []
    for cf in getattr(assessment, "files", None) or []:
        if getattr(cf, "ignored_asset", False) or getattr(cf, "is_doc", False) or getattr(cf, "is_test", False):
            paths.append(cf.path)
    return paths


def _critical_paths(assessment: Any) -> List[str]:
    paths: List[str] = []
    seen = set()

    def add(path: str) -> None:
        if path and path not in seen:
            seen.add(path)
            paths.append(path)

    for path in getattr(assessment, "critical_paths_hit", None) or []:
        add(str(path))
    for change in getattr(assessment, "contract_changes", None) or []:
        add(str(change.get("file") or ""))
    for group in getattr(assessment, "god_nodes_hit", None) or []:
        add(str(group.get("file") or ""))
    for route in getattr(assessment, "routes_affected", None) or []:
        add(str(route.get("file") or ""))
    for cf in getattr(assessment, "files", None) or []:
        if getattr(cf, "is_schema", False) or getattr(cf, "is_infra", False) or getattr(cf, "is_policy", False):
            add(cf.path)
        elif getattr(cf, "hunks", None) and any(getattr(h, "is_hotspot", False) for h in cf.hunks):
            add(cf.path)
    for hunk in getattr(assessment, "hotspots", None) or []:
        add(getattr(hunk, "file", ""))
    return paths


def split_plan(assessment: Any) -> Dict[str, Any]:
    """Build a read-only split suggestion from an existing RiskAssessment."""
    critical = _critical_paths(assessment)
    mechanical = [p for p in _mechanical_paths(assessment) if p not in set(critical)]
    suggested = bool(critical and mechanical)
    return {
        "suggested": suggested,
        "critical_files": critical[:_MAX_FILES],
        "mechanical_files": mechanical[:_MAX_FILES],
        "critical_total": len(critical),
        "mechanical_total": len(mechanical),
    }


def render_plan(assessment: Any) -> List[str]:
    """Return plain advisory lines for a brief; empty when no split is useful."""
    plan = split_plan(assessment)
    if not plan["suggested"]:
        return []
    crit = ", ".join(plan["critical_files"])
    if plan["critical_total"] > len(plan["critical_files"]):
        crit += f" (+{plan['critical_total'] - len(plan['critical_files'])} more)"
    mech = ", ".join(plan["mechanical_files"])
    if plan["mechanical_total"] > len(plan["mechanical_files"]):
        mech += f" (+{plan['mechanical_total'] - len(plan['mechanical_files'])} more)"
    return [
        "Advisory only — no automatic split or re-routing was performed.",
        f"1. Critical-path PR (review first): {crit}",
        f"2. Mechanical PR (docs/tests/assets, can land separately): {mech}",
    ]
