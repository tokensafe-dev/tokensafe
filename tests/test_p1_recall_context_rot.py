"""P1 recall / context-rot scenario and offline release gate."""
import os
import tempfile

from tokensafe.context_gate import run_context_continuity_gate
from tokensafe.governor import ContextGovernor


def _long_history():
    msgs = [{"role": "system", "content": "You are a coding agent."}]
    msgs.append({
        "role": "user",
        "content": ("EARLY_GOAL_MARKER: preserve this requirement. " + "x" * 500)
        + " END_OF_GOAL",
    })
    for i in range(80):
        msgs.append({"role": "assistant", "content": "step %d " % i + ("y" * 80)})
        msgs.append({"role": "tool", "tool_call_id": str(i), "content": "result " + ("z" * 120)})
    return msgs


def test_context_rot_ledger_keeps_early_goal_across_rollovers():
    msgs = _long_history()
    governed, stats = ContextGovernor.govern_messages(
        msgs, max_tokens=400, session_id="ctx-rot", append_only=True
    )
    assert stats.get("epoch_rollover") is True
    joined = "\n".join(str(m.get("content") or "") for m in governed)
    assert "EARLY_GOAL_MARKER" in joined
    assert "END_OF_GOAL" in joined

    # Appending more chatter after the rollover must not rewrite the ledger bytes.
    msgs2 = msgs + [
        {"role": "assistant", "content": "late step"},
        {"role": "tool", "tool_call_id": "late", "content": "late result"},
    ]
    governed2, _ = ContextGovernor.govern_messages(
        msgs2, max_tokens=400, session_id="ctx-rot", append_only=True
    )
    ledger1 = [m for m in governed if m.get("role") == "system"][1]["content"]
    ledger2 = [m for m in governed2 if m.get("role") == "system"][1]["content"]
    assert ledger1 == ledger2


def test_offline_context_continuity_release_gate_passes():
    report = run_context_continuity_gate()
    assert report["ok"] is True, report["blocking"]
    assert {c["name"] for c in report["checks"]} >= {
        "governor_active_request_not_silently_truncated",
        "compactor_digest_keeps_full_request",
        "epoch_summary_recall_checklist",
    }


def test_offline_context_gate_keeps_memory_out_of_the_real_store():
    store = tempfile.mkdtemp(prefix="ts_gate_store_")
    prior = os.environ.get("TOKENSAFE_DATA_DIR")
    os.environ["TOKENSAFE_DATA_DIR"] = store
    try:
        report = run_context_continuity_gate()
        after = os.environ.get("TOKENSAFE_DATA_DIR")
    finally:
        if prior is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = prior
    assert report["ok"] is True, report["blocking"]
    # The gate used to write a project entry under the caller's real data dir.
    assert os.listdir(store) == []
    assert after == store
