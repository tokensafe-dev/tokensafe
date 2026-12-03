#!/usr/bin/env python3
"""Reproducible Review Gatekeeper benchmark (protocol: docs/REVIEW_BENCHMARK_PROTOCOL.md).

Runs the real gate over the last N first-parent commits of an opt-in repository
(public clone or a local private checkout) and reports only aggregates:

    python3 scripts/review_benchmark.py --repo /path/to/checkout --commits 30
    python3 scripts/review_benchmark.py --repo /path/to/checkout --commits 30 --json

The script needs an active Team/Enterprise license because it executes
`tokensafe review`; it never uploads repository content anywhere.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from typing import Any, Dict, List

MIN_SAMPLE = 30


def _git(repo: str, *args: str) -> str:
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _commits(repo: str, count: int) -> List[str]:
    out = _git(repo, "log", "--first-parent", "--format=%H", f"-{max(1, count)}")
    return [line.strip() for line in out.splitlines() if line.strip()]


def _run_gate(repo: str, base: str, head: str) -> Dict[str, Any]:
    started = time.time()
    proc = subprocess.run(
        [sys.executable, "-m", "tokensafe.cli", "review", "--json", "--project", repo, "--base", base, "--head", head],
        capture_output=True,
        text=True,
        timeout=600,
    )
    elapsed = time.time() - started
    if proc.returncode not in (0, 1):
        return {"error": (proc.stderr or proc.stdout or "").strip()[:300], "seconds": elapsed}
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"error": "review --json did not return JSON", "seconds": elapsed}
    return {
        "tier": str(payload.get("tier") or ""),
        "score": int(((payload.get("assessment") or {}).get("score")) or 0),
        "action": str(payload.get("action") or "none"),
        "gate_passed": bool(payload.get("gate_passed")),
        "seconds": elapsed,
    }


def _percentile(values: List[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    low, high = int(pos), min(len(ordered) - 1, int(pos) + 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def benchmark(repo: str, count: int) -> Dict[str, Any]:
    commits = _commits(repo, count)
    results: List[Dict[str, Any]] = []
    for head in commits:
        parent = _git(repo, "rev-parse", f"{head}^").strip() if _git(repo, "rev-list", "--parents", "-n1", head).count(" ") >= 1 else ""
        if not parent:
            continue
        results.append(_run_gate(repo, parent, head))
    ok = [item for item in results if not item.get("error")]
    tiers = {tier: sum(1 for item in ok if item.get("tier") == tier) for tier in ("tier_0", "tier_1", "tier_2")}
    durations = [float(item["seconds"]) for item in ok]
    errors = [item for item in results if item.get("error")]
    return {
        "repo": repo,
        "commits_requested": count,
        "commits_evaluated": len(ok),
        "sample_sufficient": len(ok) >= MIN_SAMPLE,
        "tiers": tiers,
        "tier_0_share": round(tiers["tier_0"] / len(ok), 4) if ok else 0.0,
        "gate_seconds": {
            "median": round(statistics.median(durations), 2) if durations else 0.0,
            "p25": round(_percentile(durations, 0.25), 2),
            "p75": round(_percentile(durations, 0.75), 2),
        },
        "errors": len(errors),
        "error_samples": [item["error"] for item in errors[:3]],
        "evaluator": "engine-graph",
        "protocol": "docs/REVIEW_BENCHMARK_PROTOCOL.md",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Review Gatekeeper benchmark (aggregates only)")
    parser.add_argument("--repo", required=True, help="opt-in checkout (public clone or local private repo)")
    parser.add_argument("--commits", type=int, default=MIN_SAMPLE, help="first-parent commits to evaluate (>=30)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args()
    payload = benchmark(args.repo, args.commits)
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    print(f"Review Gatekeeper benchmark — {payload['repo']}")
    print(f"  commits: {payload['commits_evaluated']}/{payload['commits_requested']} (sufficient={payload['sample_sufficient']})")
    print(f"  tiers: {payload['tiers']}  tier_0 share={payload['tier_0_share']:.1%}")
    print(
        f"  gate seconds: median={payload['gate_seconds']['median']} "
        f"p25={payload['gate_seconds']['p25']} p75={payload['gate_seconds']['p75']}"
    )
    if payload["errors"]:
        print(f"  errors: {payload['errors']} (e.g. {payload['error_samples'][0]})")
    if not payload["sample_sufficient"]:
        print("  NOTE: fewer than 30 commits — report as a pilot, not a benchmark.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
