"""P0 context-continuity: verbatim active request, recall checklist, epoch ledger persistence."""
import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import tests._isolation  # noqa: F401

from tokensafe.governor import ContextGovernor
from tokensafe.history_compactor import HistoryCompactor, _full_goal_text
from tokensafe.compaction_recovery import _pending_lines
from tokensafe.project_memory import ProjectMemory


def test_active_user_request_not_truncated_to_120_chars():
    long_prompt = "A" * 600 + " IMPORTANT_TAIL_TOKEN"
    out = ContextGovernor._format_active_user_request(long_prompt)
    assert len(out) > 600
    assert out.endswith("IMPORTANT_TAIL_TOKEN")


def test_active_user_request_oversized_is_head_tail_clipped():
    huge = "H" * 40000 + "TAIL_MARKER"
    out = ContextGovernor._format_active_user_request(huge)
    assert len(out) < len(huge)
    assert out.startswith("HHH")
    assert out.endswith("TAIL_MARKER")
    assert "middle truncated" in out


def test_epoch_summary_keeps_long_active_request_and_recall(tmp_path):
    root = str(tmp_path)
    ProjectMemory(root).remember("decision", "Use pytest -q for the project checks", source="manual", author="user")
    long_prompt = "Rewrite the importer so retries are idempotent. " * 20 + "FINAL_CONSTRAINT_MARKER"
    messages = [
        {"role": "user", "content": long_prompt},
        {"role": "assistant", "content": "working", "tool_calls": [
            {"id": "1", "type": "function", "function": {"name": "smart_read_file",
             "arguments": '{"path": "%s"}' % os.path.join(root, "app.py")}}
        ]},
        {"role": "tool", "tool_call_id": "1", "content": "ok"},
    ]
    summary = ContextGovernor._epoch_summary(messages, "Epoch Ledger", has_recent_user=False)
    assert "FINAL_CONSTRAINT_MARKER" in summary
    assert "Pinned decisions:" in summary
    assert "pytest -q" in summary


def test_epoch_ledger_persists_across_process_restart(tmp_path, monkeypatch):
    ledger = tmp_path / "epoch_ledger.json"
    monkeypatch.setattr(ContextGovernor, "_epochs_path", staticmethod(lambda: str(ledger)))
    monkeypatch.setattr(ContextGovernor, "_EPOCHS", {})
    monkeypatch.setattr(ContextGovernor, "_EPOCHS_LOADED", False)

    messages = [
        {"role": "user", "content": "first prompt"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "second prompt"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "third prompt"},
        {"role": "assistant", "content": "a3"},
        {"role": "user", "content": "fourth prompt"},
    ]
    key = ContextGovernor._conversation_key("sess-persist", messages)
    ContextGovernor._store_epoch(key, messages, cut=4, summary="ledger text")
    assert ledger.exists()

    # Simulate a fresh process: in-memory cache gone, loader not run yet.
    ContextGovernor._EPOCHS.clear()
    ContextGovernor._EPOCHS_LOADED = False
    reused = ContextGovernor._reuse_epoch(key, messages)
    assert reused == (4, "ledger text")


def test_compactor_full_goal_not_limited_to_first_line_120():
    prompt = "Line one of the request\n" + ("detail " * 60) + "\nTAIL_REQUIREMENT"
    full = _full_goal_text(prompt)
    assert "TAIL_REQUIREMENT" in full
    assert len(full) > 120

    text, digest = HistoryCompactor._compose_digest(
        "Line one of the request", None, set(), set(), [], active_request_full=full
    )
    assert "Active Request (verbatim)" in text
    assert "TAIL_REQUIREMENT" in text
    assert digest["active_request"] == full


def test_recovery_card_pending_lines():
    recalled = {"pending": [{"text": "Flaky test_login still fails under xdist"}, {"text": "Flaky test_login still fails under xdist"}]}
    lines = _pending_lines(recalled, goal="Fix login")
    assert lines == ["- Open: Flaky test_login still fails under xdist"]


class TestContextContinuity(unittest.TestCase):
    """Runs the functions above under the unittest runner, which ignores them."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = pathlib.Path(tmp.name)

    def setattr(self, target, name, value):
        patcher = patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_requests_stay_verbatim(self):
        test_active_user_request_not_truncated_to_120_chars()
        test_active_user_request_oversized_is_head_tail_clipped()
        test_compactor_full_goal_not_limited_to_first_line_120()

    def test_recovery_card(self):
        test_recovery_card_pending_lines()

    def test_epoch_summary(self):
        test_epoch_summary_keeps_long_active_request_and_recall(self.tmp_path)

    def test_epoch_ledger_persists(self):
        test_epoch_ledger_persists_across_process_restart(self.tmp_path, self)
