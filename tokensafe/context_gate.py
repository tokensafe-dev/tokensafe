"""Offline release gate for context continuity (no provider, no network).

Guards the P0 contract: the active user request is never silently truncated,
project decisions survive an epoch rollover, and the compactor digest keeps the
full request. `scripts/release.py` calls this before packaging so a regression
stops a release without needing an API key.
"""

from __future__ import annotations

import os
import tempfile
from contextlib import contextmanager
from typing import Any, Dict, List


@contextmanager
def _temp_data_dir(path: str):
    """Point data-dir resolution at a scratch dir for the duration of the gate."""
    prior = os.environ.get("TOKENSAFE_DATA_DIR")
    os.environ["TOKENSAFE_DATA_DIR"] = path
    try:
        yield
    finally:
        if prior is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = prior


def run_context_continuity_gate() -> Dict[str, Any]:
    from tokensafe.governor import ContextGovernor
    from tokensafe.history_compactor import HistoryCompactor, _full_goal_text
    from tokensafe.project_memory import ProjectMemory

    checks: List[Dict[str, Any]] = []

    huge = "H" * 40000 + "TAIL_MARKER"
    out = ContextGovernor._format_active_user_request(huge)
    checks.append({
        "name": "governor_active_request_not_silently_truncated",
        "ok": out.startswith("HHH") and out.endswith("TAIL_MARKER") and len(out) > 32000,
    })

    prompt = "Line one\n" + ("detail " * 80) + "\nTAIL_REQUIREMENT"
    full = _full_goal_text(prompt)
    digest_text, digest = HistoryCompactor._compose_digest(
        "Line one", None, set(), set(), [], active_request_full=full
    )
    checks.append({
        "name": "compactor_digest_keeps_full_request",
        "ok": "TAIL_REQUIREMENT" in digest_text and digest.get("active_request") == full,
    })

    with tempfile.TemporaryDirectory(prefix="ts_ctx_gate_") as tmp, _temp_data_dir(
        os.path.join(tmp, "data")
    ):
        ProjectMemory(tmp).remember(
            "decision", "Gate decision: keep pytest -q", source="manual", author="user"
        )
        target = os.path.join(tmp, "app.py")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        messages = [
            {"role": "user", "content": "Long task: " + ("x" * 800) + " FINAL_CONSTRAINT"},
            {"role": "assistant", "content": "working", "tool_calls": [
                {"id": "1", "type": "function", "function": {
                    "name": "smart_read_file", "arguments": '{"path": "%s"}' % target}}
            ]},
            {"role": "tool", "tool_call_id": "1", "content": "ok"},
        ]
        summary = ContextGovernor._epoch_summary(messages, "Epoch Ledger", has_recent_user=False)
        checks.append({
            "name": "epoch_summary_recall_checklist",
            "ok": "FINAL_CONSTRAINT" in summary and "Pinned decisions:" in summary
            and "pytest -q" in summary,
        })

    blocking = [check["name"] for check in checks if not check["ok"]]
    return {"ok": not blocking, "checks": checks, "blocking": blocking}
