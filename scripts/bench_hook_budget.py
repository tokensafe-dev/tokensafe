#!/usr/bin/env python3
"""CI gate for hook injection token budgets.

Mirrors scripts/bench_hooks.py: one JSON object per measured hook event, exit 1
when a row exceeds its ratchet ceiling. The ceiling is max(target budget, frozen
baseline); rows already over their target may not grow, rows within target may
not cross it. Regenerate the baseline only when the change is intentional:

    python scripts/bench_hook_budget.py --write-baseline scripts/hook_budget_baseline.json
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tokensafe import hook_budget  # noqa: E402

DEFAULT_BASELINE = ROOT / "scripts" / "hook_budget_baseline.json"


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    baseline_path = str(DEFAULT_BASELINE)
    write_baseline = False
    for idx, arg in enumerate(argv):
        if arg == "--baseline" and idx + 1 < len(argv):
            baseline_path = argv[idx + 1]
        elif arg.startswith("--baseline="):
            baseline_path = arg.split("=", 1)[1]
        elif arg == "--write-baseline":
            write_baseline = True
            if idx + 1 < len(argv) and not argv[idx + 1].startswith("-"):
                baseline_path = argv[idx + 1]
        elif arg == "--budgets" and idx + 1 < len(argv):
            hook_budget.DEFAULT_BUDGETS.update(hook_budget.load_budgets(argv[idx + 1]))
        elif arg.startswith("--budgets="):
            hook_budget.DEFAULT_BUDGETS.update(hook_budget.load_budgets(arg.split("=", 1)[1]))

    rows = hook_budget.measure_hook_payloads()
    baseline = hook_budget.load_baseline(baseline_path)
    if write_baseline:
        payload = {"note": "Ratchet ceilings for hook injection tokens; regenerate with --write-baseline.", "rows": {r["key"]: r["tokens"] for r in rows}}
        os.makedirs(os.path.dirname(os.path.abspath(baseline_path)), exist_ok=True)
        with open(baseline_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        print(json.dumps({"wrote": baseline_path, "rows": len(rows)}))
        return 0

    annotated = hook_budget.apply_baseline([dict(r) for r in rows], baseline)
    failed = False
    for row in annotated:
        ok = bool(row.get("gate_ok"))
        failed = failed or not ok
        print(json.dumps(row))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
