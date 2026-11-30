#!/usr/bin/env python3
"""Measures hook latency and fails when p95 exceeds the budget.

The hook runs on every tool call, so a regression here is felt on every
keystroke path. CI runs this on a quiet runner with a generous budget; the
number is reported even when it passes, and the local default is printed with
the result so a developer can compare.
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = int(os.environ.get("TOKENSAFE_HOOK_SAMPLES", "40"))
DEFAULT_BUDGET_MS = float(os.environ.get("TOKENSAFE_HOOK_P95_BUDGET_MS", "300"))

# Per-hook budgets. ``session_start`` legitimately costs more (graph index load,
# snapshot, brief) but used to be invisible to this bench.
BUDGETS = {
    "pre_tool_use.py": DEFAULT_BUDGET_MS,
    "pre_invocation.py": DEFAULT_BUDGET_MS,
    "stop_hook.py": float(os.environ.get("TOKENSAFE_STOP_P95_BUDGET_MS", "600")),
    "session_start.py": float(os.environ.get("TOKENSAFE_SESSION_START_P95_BUDGET_MS", "1500")),
    "claude_code_hook.py": float(os.environ.get("TOKENSAFE_CC_HOOK_P95_BUDGET_MS", "1200")),
}

PRE_TOOL_USE = {
    "toolCall": {"name": "write_file", "args": {"Path": "/tmp/tokensafe_bench_probe.txt", "Content": "x"}},
    "conversationId": "tokensafe-hook-bench",
}
PRE_INVOCATION = {
    "prompt": "fix the failing test in src/app.py and run it",
    "conversationId": "tokensafe-hook-bench",
}
STOP_HOOK = {"conversationId": "tokensafe-hook-bench", "fullyIdle": True}
SESSION_START = {"workspacePaths": [str(ROOT)], "conversationId": "tokensafe-hook-bench"}
CLAUDE_CODE_SESSION_START = {
    "hook_event_name": "SessionStart",
    "session_id": "tokensafe-hook-bench",
    "cwd": str(ROOT),
    "source": "startup",
}


def _measure(script: str, payload: dict, env: dict) -> list[float]:
    samples: list[float] = []
    serialized = json.dumps(payload)
    # One untimed warm-up: in a real session the index/quota cache already
    # exist by the time the hook fires, so cold-start setup must not be
    # counted as per-call latency for every sample.
    for index in range(SAMPLES + 1):
        started = time.perf_counter()
        subprocess.run(
            [sys.executable, str(ROOT / "hooks" / script)],
            input=serialized,
            text=True,
            capture_output=True,
            cwd=str(ROOT),
            env=env,
            check=False,
        )
        elapsed = (time.perf_counter() - started) * 1000
        if index > 0:
            samples.append(elapsed)
    return samples


def _p95(samples: list[float]) -> float:
    if len(samples) < 2:
        return samples[0] if samples else 0.0
    return statistics.quantiles(samples, n=20)[18]


def main() -> int:
    workdir = tempfile.mkdtemp(prefix="tokensafe_hook_bench_")
    env = dict(os.environ)
    env["TOKENSAFE_HOME"] = workdir
    env["TOKENSAFE_DATA_DIR"] = workdir
    env["TOKENSAFE_DB_PATH"] = os.path.join(workdir, "metrics.db")
    failed = False
    for script, payload in (
        ("pre_tool_use.py", PRE_TOOL_USE),
        ("pre_invocation.py", PRE_INVOCATION),
        ("stop_hook.py", STOP_HOOK),
        ("session_start.py", SESSION_START),
        ("claude_code_hook.py", CLAUDE_CODE_SESSION_START),
    ):
        budget = BUDGETS.get(script, DEFAULT_BUDGET_MS)
        samples = _measure(script, payload, env)
        p50 = statistics.median(samples)
        p95 = _p95(samples)
        ok = p95 <= budget
        failed = failed or not ok
        print(json.dumps({
            "hook": script,
            "samples": len(samples),
            "p50_ms": round(p50, 1),
            "p95_ms": round(p95, 1),
            "budget_ms": budget,
            "ok": ok,
        }))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
