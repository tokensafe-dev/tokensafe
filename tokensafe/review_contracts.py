"""Shared Review Gatekeeper contract: policy hash, decision/outcome records.

The Python engine and the hosted Go GitHub App must produce the same decision
shape. Schemas live in ``schemas/`` at the repo root and are validated by both
runtimes; this module is the Python constructor/validator and the canonical JSON
used for hashing and for the append-only audit chain.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any, Dict, List, Optional

SCHEMA_VERSION = 1

STAGES = ("report", "approval", "full")
ACTIONS = ("none", "label", "request_approval", "enable_auto_merge", "enqueue")
EVALUATORS = ("engine-graph", "cloud-files")
SIGNALS = ("files", "graph", "ci", "tests")
OUTCOME_STATES = ("merged", "closed_unmerged")
ACTOR_TYPES = ("cli", "hook", "github_app", "cloud", "user", "system")

_VOLATILE_POLICY_KEYS = frozenset({"policy_source", "policy_hash"})


def canonical_json(value: Any) -> str:
    """Stable JSON for hashing: sorted keys, no whitespace, UTF-8 preserved."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def policy_material(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Policy dict without run-specific provenance, safe to hash and compare."""
    return {k: v for k, v in (cfg or {}).items() if k not in _VOLATILE_POLICY_KEYS}


def canonical_policy_hash(cfg: Dict[str, Any]) -> str:
    """Return the SHA-256 hex digest of the canonical review policy fields."""
    return hashlib.sha256(canonical_json(policy_material(cfg)).encode("utf-8")).hexdigest()


def new_decision_id() -> str:
    """Generate a unique hex decision identifier."""
    return uuid.uuid4().hex


def new_outcome_id() -> str:
    """Generate a unique hex outcome identifier."""
    return uuid.uuid4().hex


def decision_action(
    stage: str,
    mode: str,
    tier: str,
    gate_passed: bool,
    freeze: bool = False,
) -> str:
    """Stage/action mapping shared by both runtimes (mirrored in Go).

    ``report`` labels, ``approval`` waits for a CODEOWNER, ``full`` enables
    auto-merge; anything outside a clean enforced tier_0 is ``none``.
    """
    if str(tier or "") != "tier_0" or not gate_passed or str(mode or "") != "enforce" or freeze:
        return "none"
    stage = str(stage or "report").strip().lower()
    if stage == "report":
        return "label"
    if stage == "approval":
        return "request_approval"
    if stage == "full":
        return "enable_auto_merge"
    return "none"


def entry_hash(prev_hash: str, core: Dict[str, Any]) -> str:
    """Compute the hash-chain link for one audit record."""
    payload = f"{prev_hash or ''}\n{canonical_json(core)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def decision_core(record: Dict[str, Any]) -> Dict[str, Any]:
    """The hashed part of a decision record (everything except the hashes)."""
    return {k: v for k, v in record.items() if k not in ("prev_hash", "entry_hash", "schema_version")}


def decision_record(
    *,
    report: Any,
    repo: str,
    pr: Optional[int],
    base_sha: str,
    head_sha: str,
    action: str,
    stage: str,
    evaluator: str,
    signals: List[str],
    actor_type: str = "system",
    actor_id: str = "",
    policy_source: str = "",
    merge_commit: str = "",
    outcome_id: str = "",
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Build the canonical decision record from a ``ReviewReport``-like object."""
    assessment = getattr(report, "assessment", None)
    evidence = getattr(report, "evidence", None)
    findings = []
    for finding in getattr(report, "findings", []) or []:
        findings.append(
            {
                "severity": str(getattr(finding, "severity", "")),
                "category": str(getattr(finding, "category", "")),
                "file": str(getattr(finding, "file", "")),
                "line": int(getattr(finding, "line", 0) or 0),
                "symbol": str(getattr(finding, "symbol", "")),
            }
        )
    rules_fired = list(getattr(report, "rules_fired", []) or [])
    if not rules_fired and assessment is not None:
        rules_fired = list(getattr(assessment, "escalated_by", []) or [])
    ts = int(now if now is not None else time.time())
    return {
        "schema_version": SCHEMA_VERSION,
        "decision_id": getattr(report, "decision_id", "") or new_decision_id(),
        "ts": ts,
        "repo": str(repo or ""),
        "pr": int(pr or 0),
        "base_sha": str(base_sha or ""),
        "head_sha": str(head_sha or ""),
        "diff_hash": str(getattr(assessment, "diff_hash", "") or ""),
        "tier": str(getattr(report, "tier", "") or ""),
        "score": int(getattr(assessment, "score", 0) or 0),
        "stage": str(stage or "report"),
        "action": str(action or "none"),
        "mode": str(getattr(report, "mode", "dry_run") or "dry_run"),
        "gate_passed": bool(getattr(report, "gate_passed", False)),
        "policy_hash": str(getattr(report, "policy_hash", "") or ""),
        "policy_source": str(policy_source or getattr(report, "policy_source", "") or ""),
        "evaluator": str(evaluator or "engine-graph"),
        "signals": [s for s in signals if s in SIGNALS],
        "rules_fired": rules_fired,
        "findings": findings[:20],
        "critic_status": str(getattr(report, "critic_status", "") or ""),
        "tests_check": str(getattr(evidence, "tests_check", "") or ""),
        "ci_checks": str(getattr(evidence, "ci_checks", "") or ""),
        "actor": {"type": str(actor_type or "system"), "id": str(actor_id or "")},
        "merge_commit": str(merge_commit or ""),
        "outcome_id": str(outcome_id or ""),
    }


def outcome_record(
    *,
    decision_id: str,
    repo: str,
    pr: int,
    tier: str,
    evaluator: str,
    merge_commit: str = "",
    state: str = "merged",
    reverted: bool = False,
    revert_ref: str = "",
    hotfix: bool = False,
    hotfix_ref: str = "",
    incident: bool = False,
    incident_ref: str = "",
    returned: bool = False,
    first_review_at: Optional[int] = None,
    review_comments: int = 0,
    changes_requested: int = 0,
    time_to_merge_seconds: int = 0,
    window_days: int = 7,
    merged_at: Optional[int] = None,
    now: Optional[float] = None,
    outcome_id: str = "",
) -> Dict[str, Any]:
    """Build a schema-versioned merge/revert outcome record."""
    ts = int(now if now is not None else time.time())
    return {
        "schema_version": SCHEMA_VERSION,
        "outcome_id": outcome_id or new_outcome_id(),
        "decision_id": str(decision_id or ""),
        "repo": str(repo or ""),
        "pr": int(pr or 0),
        "tier": str(tier or ""),
        "evaluator": str(evaluator or "engine-graph"),
        "state": state if state in OUTCOME_STATES else "merged",
        "merge_commit": str(merge_commit or ""),
        "merged_at": int(merged_at or ts),
        "reverted": bool(reverted),
        "revert_ref": str(revert_ref or ""),
        "hotfix": bool(hotfix),
        "hotfix_ref": str(hotfix_ref or ""),
        "incident": bool(incident),
        "incident_ref": str(incident_ref or ""),
        "returned": bool(returned),
        "first_review_at": int(first_review_at or 0),
        "review_comments": int(review_comments or 0),
        "changes_requested": int(changes_requested or 0),
        "time_to_merge_seconds": int(time_to_merge_seconds or 0),
        "window_days": int(window_days or 7),
        "updated_at": ts,
    }


def decision_problems(record: Dict[str, Any]) -> List[str]:
    """Schema-level validation; returns human-readable problems (empty = valid)."""
    problems: List[str] = []
    if not isinstance(record, dict):
        return ["record is not an object"]
    if int(record.get("schema_version") or 0) != SCHEMA_VERSION:
        problems.append("schema_version mismatch")
    for key in ("decision_id", "repo", "tier", "evaluator"):
        if not str(record.get(key) or "").strip():
            problems.append(f"missing {key}")
    for key, allowed in (("stage", STAGES), ("action", ACTIONS), ("evaluator", EVALUATORS)):
        if str(record.get(key) or "") not in allowed:
            problems.append(f"invalid {key}")
    for key in ("signals", "findings", "rules_fired"):
        if not isinstance(record.get(key), list):
            problems.append(f"{key} must be a list")
    return problems


def outcome_problems(record: Dict[str, Any]) -> List[str]:
    """Validate an outcome record and return human-readable schema problems."""
    problems: List[str] = []
    if not isinstance(record, dict):
        return ["record is not an object"]
    if int(record.get("schema_version") or 0) != SCHEMA_VERSION:
        problems.append("schema_version mismatch")
    for key in ("outcome_id", "decision_id", "repo"):
        if not str(record.get(key) or "").strip():
            problems.append(f"missing {key}")
    if str(record.get("state") or "") not in OUTCOME_STATES:
        problems.append("invalid state")
    return problems


def verify_chain(records: List[Dict[str, Any]]) -> List[str]:
    """Verify prev_hash/entry_hash links over an ordered decision list."""
    problems: List[str] = []
    prev = ""
    for idx, record in enumerate(records):
        if str(record.get("prev_hash") or "") != prev:
            problems.append(f"record {idx}: prev_hash mismatch")
        expected = entry_hash(prev, decision_core(record))
        if str(record.get("entry_hash") or "") != expected:
            problems.append(f"record {idx}: entry_hash mismatch")
        prev = str(record.get("entry_hash") or "")
    return problems


def wrap_decision(record: Dict[str, Any], prev_hash: str = "") -> Dict[str, Any]:
    """Attach the hash-chain fields to a decision core (returns a new dict)."""
    core = decision_core(record)
    chained = dict(core)
    chained["schema_version"] = SCHEMA_VERSION
    chained["prev_hash"] = prev_hash
    chained["entry_hash"] = entry_hash(prev_hash, core)
    return chained
