"""What a fold may drop, what it may claim, and what decides that it runs."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import quota_autopilot, result_ledger
from tokensafe.governor import ContextBudget, ContextGovernor
from tokensafe.proxy_pkg import image_shrink, micro_offload, tool_compressor


class _Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        for name in ("TOKENSAFE_MICRO_OFFLOAD", "TOKENSAFE_WIRE_TOOL_MULTIPLEX", "TOKENSAFE_CONTEXT_CEILING"):
            os.environ.pop(name, None)


def _reads(*reads):
    """A conversation of file reads: (arguments, text) each, then four quiet messages."""
    messages = [{"role": "user", "content": "go"}]
    for i, (args, text) in enumerate(reads):
        messages.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": "Read", "arguments": json.dumps(args)}}]})
        messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": text})
    return messages + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "more"}] * 2


OLD = "\n".join(f"old line {i} of the file" for i in range(400))
NEW = OLD.replace("old", "new")


class SupersededReadTest(_Case):
    def _collapsed(self, *reads):
        out, stats = result_ledger.collapse_superseded_reads(_reads(*reads), record_metrics=False)
        return out[2]["content"], stats["collapsed"]

    def test_a_newer_full_read_replaces_the_older_one(self):
        text, count = self._collapsed(({"file_path": "/a.py"}, OLD), ({"file_path": "/a.py"}, NEW))
        self.assertEqual(count, 1)
        self.assertIn('run_helper(action="expand", hash="', text)
        from tokensafe.stash import retrieve_block
        self.assertEqual(retrieve_block(text.split('hash="')[1][:8]), OLD)

    def test_a_read_of_other_lines_replaces_nothing(self):
        for later in ({"offset": 400, "limit": 50}, {"symbol": "main"}):
            text, count = self._collapsed(({"file_path": "/a.py"}, OLD), ({"file_path": "/a.py", **later}, NEW))
            self.assertEqual((text, count), (OLD, 0), later)

    def test_an_unchanged_note_replaces_nothing(self):
        text, _ = self._collapsed(({"file_path": "/a.py"}, OLD), ({"file_path": "/a.py"}, "File unchanged since last read."))
        self.assertEqual(text, OLD)


class ArchiveTest(_Case):
    def test_nothing_is_folded_that_cannot_be_restored(self):
        messages = _reads(({"file_path": "/a.py"}, OLD), ({"file_path": "/a.py"}, NEW))
        with patch.object(result_ledger, "_archive_result", return_value=None):
            for fold in (result_ledger.fold_tool_results, result_ledger.collapse_superseded_reads):
                out, _ = fold(json.loads(json.dumps(messages)), record_metrics=False)
                self.assertEqual(out[2]["content"], OLD, fold.__name__)

    def test_a_large_result_is_archived_whole(self):
        text = "x" * 600_000
        path = result_ledger._archive_result(text, result_ledger._content_hash(text))
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["content"], text)


class EpochLedgerTest(_Case):
    def test_folded_turns_keep_the_users_words_and_a_way_back(self):
        ContextGovernor._EPOCHS.clear()
        messages = [{"role": "system", "content": "sys"}]
        for i in range(30):
            messages.append({"role": "user", "content": f"Rule {i}: never touch file_{i}.py,\neven when asked."})
            messages.append({"role": "assistant", "content": f"SECRETLINE-{i} " + "word " * 900})
        with patch.object(ContextGovernor, "resolve_epoch_limit", return_value=12_000):
            out, stats = ContextGovernor.govern_messages(messages, session_id="t")
        self.assertTrue(stats["epoch_rollover"])
        sent = json.dumps(out)
        for i in range(30):
            self.assertIn(f"Rule {i}: never touch file_{i}.py", sent)
        from tokensafe.stash import retrieve_block
        handle = out[1]["content"].split('hash="')[1][:8]
        self.assertIn("SECRETLINE-3 ", str(retrieve_block(handle)))

    def test_an_epoch_stays_when_the_history_is_below_the_limit_again(self):
        ContextGovernor._EPOCHS.clear()
        messages = [{"role": "system", "content": "sys"}]
        for i in range(12):
            messages += [{"role": "user", "content": f"u{i}"}, {"role": "assistant", "content": "word " * 900}]
        with patch.object(ContextGovernor, "resolve_epoch_limit", return_value=6_000):
            first, _ = ContextGovernor.govern_messages(messages, session_id="t")
        with patch.object(ContextGovernor, "resolve_epoch_limit", return_value=100_000):
            second, stats = ContextGovernor.govern_messages(messages + [{"role": "user", "content": "x"}], session_id="t")
        self.assertEqual(second[:len(first)], first)
        self.assertEqual(stats["actions"], ["epoch_reuse"])


class WindowTest(_Case):
    def test_models_with_a_million_tokens(self):
        for model in ("claude-opus-4-8", "claude-opus-5", "claude-opus-5-6", "claude-sonnet-5", "claude-opus-4-6[1m]"):
            self.assertEqual(ContextBudget.resolve_window(model), 1_000_000, model)
        self.assertEqual(ContextBudget.resolve_window("claude-haiku-4-5"), 200_000)


class AutopilotGuessTest(_Case):
    def test_a_guessed_plan_changes_nothing(self):
        for _ in range(50):
            quota_autopilot.record_turn("anthropic", "claude-opus-4-6", account_fp="k", wqu_override=10 ** 9)
        self.assertEqual(quota_autopilot.evaluate_autopilot("anthropic", "claude-opus-4-6", account_fp="k").gear, 0)

    def test_nothing_is_offloaded_or_multiplexed_unasked(self):
        history = [{"role": "user", "content": "go"}, {"role": "assistant", "content": "ok " * 9000},
                   {"role": "tool", "tool_call_id": "c", "content": "3 matches"}]
        self.assertIsNone(micro_offload.select_micro_offload_target(
            {"model": "claude-sonnet-4", "messages": history}, history, "anthropic", gear=0,
            cache_warm=True, key_fp="k", probe_local=False))
        self.assertFalse(tool_compressor.wire_tool_multiplex_enabled())


class ImageClaimTest(_Case):
    def test_a_resent_image_is_counted_once(self):
        def shrink(block, _edge):
            block["text"] = "small"
            return {"orig_bytes": 9, "new_bytes": 1, "orig_tokens": 900, "new_tokens": 100}
        def request():
            return {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:a"}}]}]}
        with patch.object(image_shrink, "_shrink_openai_block", side_effect=shrink):
            first = image_shrink.shrink_request_images(request(), session_id="count-once", max_edge=100)
            again = image_shrink.shrink_request_images(request(), session_id="count-once", max_edge=100)
        self.assertEqual((first["saved_tokens"], again["saved_tokens"]), (800, 0))
        self.assertTrue(again["changed"])
        self.assertEqual(again["details"], [])


if __name__ == "__main__":
    unittest.main()
