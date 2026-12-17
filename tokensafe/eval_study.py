"""Task-effort A/B study harness: frozen configs, incremental runs, 95% CI.

Extends `tokensafe.eval_harness` with reproducible multi-run studies:
- Stores state in an external `--study DIR` protected by `oracle_firewall`.
- Freezes task-suite SHA-256, model, arms, and run limits once the first verdict
  lands; subsequent `--runs N` calls append only missing runs.
- Computes weighted token costs (`uncached_input`, `cached_input`, `cache_write`,
  `output`) and 95% confidence intervals for candidate/baseline ratios using only
  the Python standard library.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from tokensafe.atomic_io import write_text_atomic

DEFAULT_WEIGHTS: Dict[str, float] = {
    "uncached_input": 1.0,
    "cached_input": 0.1,
    "cache_write": 1.25,
    "output": 5.0,
}

VALID_TASK_TYPES = frozenset({"understand", "diagnose", "modify", "execute"})

# Two-sided 97.5th percentile critical values of Student's t for small df (1..4).
_T_975 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776}


class StudyConfigError(ValueError):
    """Raised when a study directory or frozen parameter conflicts with a new run."""


def parse_weights(specs: Sequence[str]) -> Dict[str, float]:
    """Parse `--weights key=val ...` into a validated weights dict."""
    weights = dict(DEFAULT_WEIGHTS)
    for item in specs:
        text = str(item or "").strip()
        if not text:
            continue
        if "=" not in text:
            raise StudyConfigError(f"invalid weight {text!r}; expected NAME=NUMBER")
        key, raw_val = text.split("=", 1)
        key = key.strip()
        if key not in DEFAULT_WEIGHTS:
            raise StudyConfigError(
                f"unknown weight key {key!r}; valid keys: {', '.join(sorted(DEFAULT_WEIGHTS))}"
            )
        try:
            val = float(raw_val)
        except ValueError as exc:
            raise StudyConfigError(f"invalid weight number for {key}: {raw_val!r}") from exc
        if val < 0 or math.isnan(val) or math.isinf(val):
            raise StudyConfigError(f"weight for {key} must be finite and >= 0")
        weights[key] = val
    return weights


def compute_weighted_tokens(usage: Optional[Dict[str, Any]], weights: Optional[Dict[str, float]] = None) -> float:
    """Compute weighted token cost from a provider usage dictionary."""
    w = weights or DEFAULT_WEIGHTS
    u = usage or {}
    total_in = max(0, int(u.get("input_tokens") or 0))
    cached = max(0, int(u.get("cache_hit_tokens") or u.get("cached_input_tokens") or 0))
    cache_write = max(0, int(u.get("cache_write_tokens") or 0))
    uncached = max(0, total_in - cached)
    output = max(0, int(u.get("output_tokens") or 0)) + max(0, int(u.get("reasoning_tokens") or 0))
    score = (
        uncached * float(w.get("uncached_input", 1.0))
        + cached * float(w.get("cached_input", 0.1))
        + cache_write * float(w.get("cache_write", 1.25))
        + output * float(w.get("output", 5.0))
    )
    return round(score, 2)


def infer_task_type(task: Dict[str, Any]) -> str:
    explicit = str(task.get("type") or task.get("task_type") or "").strip().lower()
    if explicit:
        if explicit not in VALID_TASK_TYPES:
            raise StudyConfigError(
                f"task {task.get('id', '?')}: unknown type {explicit!r}; "
                f"expected one of {', '.join(sorted(VALID_TASK_TYPES))}"
            )
        return explicit
    return "modify" if task.get("kind") == "edit" else "understand"


def bootstrap_ratio_ci(
    baseline_vals: Sequence[float],
    candidate_vals: Sequence[float],
    *,
    n_resamples: int = 10_000,
    seed: int = 42,
    paired: bool = True,
) -> Optional[Dict[str, Any]]:
    """Compute ratio (`mean(candidate) / mean(baseline)`) and 95% confidence interval.

    Uses deterministic percentile bootstrap for N >= 5 and a paired log-ratio
    Student-t fallback for small samples (2 <= N < 5). Returns None when the
    baseline mean is <= 0 or fewer than 1 value exists.
    """
    base = [float(x) for x in baseline_vals]
    cand = [float(x) for x in candidate_vals]
    if not base or not cand:
        return None
    mean_base = sum(base) / len(base)
    mean_cand = sum(cand) / len(cand)
    if mean_base <= 0:
        return None
    point = mean_cand / mean_base

    if paired and len(base) == len(cand):
        n = len(base)
        if n == 1:
            return {
                "ratio": round(point, 4),
                "ci_95_low": None,
                "ci_95_high": None,
                "distinguishable_from_one": False,
                "n": 1,
                "method": "single_sample",
            }
        if n < 5 and all(b > 0 and c > 0 for b, c in zip(base, cand)):
            logs = [math.log(c / b) for b, c in zip(base, cand)]
            m = sum(logs) / n
            var = sum((v - m) ** 2 for v in logs) / (n - 1)
            se = math.sqrt(max(0.0, var) / n)
            t_crit = _T_975[n - 1]
            lo = math.exp(m - t_crit * se)
            hi = math.exp(m + t_crit * se)
            return {
                "ratio": round(point, 4),
                "ci_95_low": round(lo, 4),
                "ci_95_high": round(hi, 4),
                "distinguishable_from_one": bool(hi < 1.0 or lo > 1.0),
                "n": n,
                "method": "lognormal_t",
            }

        rng = random.Random(seed)
        ratios: List[float] = []
        for _ in range(n_resamples):
            idxs = [rng.randrange(n) for _ in range(n)]
            sb = sum(base[i] for i in idxs)
            sc = sum(cand[i] for i in idxs)
            if sb > 0:
                ratios.append(sc / sb)
    else:
        nb, nc = len(base), len(cand)
        if nb < 2 or nc < 2:
            return {
                "ratio": round(point, 4),
                "ci_95_low": None,
                "ci_95_high": None,
                "distinguishable_from_one": False,
                "n": min(nb, nc),
                "method": "insufficient_samples",
            }
        rng = random.Random(seed)
        ratios = []
        for _ in range(n_resamples):
            sb = sum(base[rng.randrange(nb)] for _ in range(nb)) / nb
            sc = sum(cand[rng.randrange(nc)] for _ in range(nc)) / nc
            if sb > 0:
                ratios.append(sc / sb)

    if not ratios:
        return None
    ratios.sort()
    lo_idx = max(0, int(0.025 * len(ratios)))
    hi_idx = min(len(ratios) - 1, int(0.975 * len(ratios)))
    lo = ratios[lo_idx]
    hi = ratios[hi_idx]
    return {
        "ratio": round(point, 4),
        "ci_95_low": round(lo, 4),
        "ci_95_high": round(hi, 4),
        "distinguishable_from_one": bool(hi < 1.0 or lo > 1.0),
        "n": len(base) if (paired and len(base) == len(cand)) else min(len(base), len(cand)),
        "method": "bootstrap_percentile",
    }


def _sha256_canonical(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class StudyStore:
    """Persistent, freeze-checked study directory for A/B task-effort experiments."""

    def __init__(self, study_dir: str, repo_paths: Sequence[str] = ()):
        abs_study = os.path.realpath(os.path.abspath(os.path.expanduser(study_dir)))
        for repo in repo_paths:
            if not repo:
                continue
            abs_repo = os.path.realpath(os.path.abspath(repo))
            if abs_study == abs_repo or abs_study.startswith(abs_repo + os.sep):
                raise StudyConfigError(
                    f"--study directory must live outside the evaluated repository ({abs_study})"
                )
        self.study_dir = abs_study
        os.makedirs(self.study_dir, exist_ok=True)
        self.meta_path = os.path.join(self.study_dir, "study.json")
        self.runs_path = os.path.join(self.study_dir, "runs.jsonl")
        self.report_path = os.path.join(self.study_dir, "report.json")

    def load_meta(self) -> Optional[Dict[str, Any]]:
        if not os.path.isfile(self.meta_path):
            return None
        with open(self.meta_path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def load_rows(self) -> List[Dict[str, Any]]:
        if not os.path.isfile(self.runs_path):
            return []
        rows: List[Dict[str, Any]] = []
        with open(self.runs_path, "r", encoding="utf-8") as fh:
            for line in fh:
                text = line.strip()
                if not text:
                    continue
                try:
                    rows.append(json.loads(text))
                except json.JSONDecodeError:
                    continue
        return rows

    def ensure_compatible(
        self,
        *,
        tasks: List[Dict[str, Any]],
        arms: Sequence[str],
        model: str,
        max_steps: int,
        weights: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        for t in tasks:
            infer_task_type(t)
        tasks_digest = _sha256_canonical(tasks)
        norm_arms = list(arms)
        w = dict(weights or DEFAULT_WEIGHTS)
        existing = self.load_meta()
        if existing and existing.get("frozen"):
            if existing.get("tasks_sha256") != tasks_digest:
                raise StudyConfigError("study tasks are frozen and differ from the existing study.json")
            if existing.get("model") != model:
                raise StudyConfigError(
                    f"study model is frozen as {existing.get('model')!r}, got {model!r}"
                )
            if list(existing.get("arms") or []) != norm_arms:
                raise StudyConfigError(
                    f"study arms are frozen as {existing.get('arms')}, got {norm_arms}"
                )
            if int(existing.get("max_steps") or 0) != int(max_steps):
                raise StudyConfigError(
                    f"study max_steps is frozen as {existing.get('max_steps')}, got {max_steps}"
                )
            return existing

        meta = {
            "schema_version": 1,
            "tasks_sha256": tasks_digest,
            "task_ids": [t["id"] for t in tasks],
            "task_types": {t["id"]: infer_task_type(t) for t in tasks},
            "arms": norm_arms,
            "model": model,
            "max_steps": int(max_steps),
            "weights": w,
            "frozen": False,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        write_text_atomic(self.meta_path, json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
        return meta

    def freeze(self) -> None:
        meta = self.load_meta()
        if meta and not meta.get("frozen"):
            meta["frozen"] = True
            meta["frozen_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            write_text_atomic(self.meta_path, json.dumps(meta, indent=2, ensure_ascii=False) + "\n")

    def completed_keys(self) -> set:
        keys = set()
        for row in self.load_rows():
            if row.get("error"):
                continue
            keys.add((str(row.get("repo") or ""), int(row.get("run") or 1), str(row.get("task") or ""), str(row.get("arm") or "")))
        return keys

    def append_row(self, row: Dict[str, Any]) -> None:
        with open(self.runs_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        if not row.get("error"):
            self.freeze()

    def build_report(self, *, weights_override: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
        from tokensafe.eval_harness import gate_verdict, stats_protocol, summarize

        meta = self.load_meta() or {}
        weights = dict(weights_override or meta.get("weights") or DEFAULT_WEIGHTS)
        rows = self.load_rows()
        enriched_rows: List[Dict[str, Any]] = []
        for row in rows:
            copy_row = dict(row)
            copy_row["weighted_tokens"] = compute_weighted_tokens(copy_row.get("tokens"), weights)
            enriched_rows.append(copy_row)

        summary = summarize(enriched_rows)
        comparisons = compute_study_comparisons(enriched_rows, weights=weights)
        report = {
            **summary,
            "study_dir": self.study_dir,
            "model": meta.get("model"),
            "weights": weights,
            "rows": enriched_rows,
            "comparisons": comparisons,
            "stats_protocol": stats_protocol(),
            "provenance": {
                "task_set_sha256": meta.get("tasks_sha256"),
                "arms": list(meta.get("arms") or []),
                "prompt_sha256": {
                    str(row.get("task")): row.get("prompt_sha256")
                    for row in enriched_rows
                    if row.get("prompt_sha256")
                },
                "task_sha256": {
                    str(row.get("task")): row.get("task_sha256")
                    for row in enriched_rows
                    if row.get("task_sha256")
                },
            },
        }
        report["verdict"] = gate_verdict(report)
        write_text_atomic(self.report_path, json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        return report


def compute_study_comparisons(
    rows: List[Dict[str, Any]],
    *,
    baseline_arm: str = "plain",
    weights: Optional[Dict[str, float]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Compute paired ratios + 95% CI against `baseline_arm` for each (repo, candidate_arm)."""
    w = weights or DEFAULT_WEIGHTS
    valid = [r for r in rows if not r.get("smoke") and not r.get("error")]
    by_repo_arm: Dict[Tuple[str, str], Dict[Tuple[int, str], Dict[str, Any]]] = {}
    for row in valid:
        repo = str(row.get("repo") or "")
        arm = str(row.get("arm") or "")
        key = (int(row.get("run") or 1), str(row.get("task") or ""))
        by_repo_arm.setdefault((repo, arm), {})[key] = row

    comparisons: Dict[str, Dict[str, Any]] = {}
    repos = sorted({repo for repo, _ in by_repo_arm})
    for repo in repos:
        base_map = by_repo_arm.get((repo, baseline_arm))
        if not base_map:
            continue
        for (r, arm), cand_map in by_repo_arm.items():
            if r != repo or arm == baseline_arm:
                continue
            shared_keys = sorted(set(base_map) & set(cand_map))
            paired = len(shared_keys) >= 2
            b_rows = [base_map[k] for k in shared_keys] if paired else list(base_map.values())
            c_rows = [cand_map[k] for k in shared_keys] if paired else list(cand_map.values())

            wt_ci = bootstrap_ratio_ci(
                [compute_weighted_tokens(x.get("tokens"), w) for x in b_rows],
                [compute_weighted_tokens(x.get("tokens"), w) for x in c_rows],
                paired=paired,
            )
            usd_ci = bootstrap_ratio_ci(
                [float(x.get("cost_usd") or 0.0) for x in b_rows],
                [float(x.get("cost_usd") or 0.0) for x in c_rows],
                paired=paired,
            )
            wall_ci = bootstrap_ratio_ci(
                [float(x.get("wall_s") or 0.0) for x in b_rows],
                [float(x.get("wall_s") or 0.0) for x in c_rows],
                paired=paired,
            )
            label = f"{arm}@{repo}" if len(repos) > 1 and repo else arm
            comparisons[label] = {
                "arm": arm,
                "baseline": baseline_arm,
                "repo": repo,
                "weighted_tokens_ratio": wt_ci,
                "cost_usd_ratio": usd_ci,
                "wall_s_ratio": wall_ci,
            }
    return comparisons
