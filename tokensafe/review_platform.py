"""Platform interface for publishing Review Gatekeeper verdicts.

GitHub (App/self-hosted) and GitLab (self-hosted) implement the same four
operations, so the evaluator, rollout stages and calibration never depend on a
specific forge:

    publish(verdict)            # commit status / check run + note/brief
    request_reviewers(logins)   # optional ownership routing
    enable_merge(verdict)       # merge when the required check passes
    fetch_outcomes(...)         # merge/close/revert signals for calibration

The implementations are thin adapters; policy, tiers and the audit chain live in
the shared engine (`review_gate`, `review_policy`, `review_store`).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional


class ReviewPlatform(ABC):
    """Minimal forge contract used by the gate."""

    name = "unknown"

    @abstractmethod
    def publish(self, verdict: Dict[str, Any]) -> Dict[str, Any]:
        """Publish the verdict (status/check + sticky brief + label)."""

    def request_reviewers(self, logins: List[str]) -> Dict[str, Any]:
        """Ask the routed logins for review; no-op by default."""
        _ = logins
        return {"skipped": True}

    def enable_merge(self, verdict: Dict[str, Any]) -> Dict[str, Any]:
        """Arm auto-merge for a clean tier_0 verdict; no-op by default."""
        _ = verdict
        return {"skipped": True}

    def fetch_outcomes(self, since: int = 0) -> List[Dict[str, Any]]:
        """Merged/closed PRs for the outcome ledger; empty by default."""
        _ = since
        return []


class NullPlatform(ReviewPlatform):
    """Fallback ReviewPlatform implementation when no forge is configured."""

    name = "none"

    def publish(self, verdict: Dict[str, Any]) -> Dict[str, Any]:
        _ = verdict
        return {"skipped": True, "reason": "no platform configured"}


def platform_name(cfg: Optional[Dict[str, Any]]) -> str:
    """Return the active platform identifier ('gitlab', 'github', or 'none')."""
    platforms = (cfg or {}).get("platforms") or {}
    gitlab = platforms.get("gitlab") or {}
    github = platforms.get("github") or {}
    if bool(gitlab.get("enabled")):
        return "gitlab"
    if github.get("enabled", True):
        return "github"
    return "none"
