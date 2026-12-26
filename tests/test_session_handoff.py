"""Tests for automatic cross-session handoff extraction, push-recall, and memory priority."""

import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from tokensafe.metrics import MetricsTracker
from tokensafe.project_memory import MAX_AUTO_DECISIONS, ProjectMemory
from tokensafe.session_brief import build_workspace_brief
from tokensafe.session_handoff import (
    MAX_HANDOFFS,
    extract_and_save,
    handoff_summary,
    handoffs_path,
    is_handoff_stale,
    latest_handoff,
)
from tokensafe.transcript_recall import match_for_prompt, maybe_match_first_prompt


def _write_jsonl(path, records):
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def _sample_records(cwd, secret=""):
    extra = f" key {secret}" if secret else ""
    return [
        {
            "type": "user",
            "uuid": "u1",
            "timestamp": "2026-12-03T10:00:00Z",
            "cwd": cwd,
            "message": {"role": "user", "content": [{"type": "text", "text": "Fix JWT refresh race in auth_service.py"}]},
        },
        {
            "type": "assistant",
            "uuid": "a1",
            "timestamp": "2026-12-03T10:01:00Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": f"Traceback: KeyError refresh_token in auth_service.py{extra}"},
                ],
            },
        },
        {
            "type": "assistant",
            "uuid": "a2",
            "timestamp": "2026-12-03T10:02:00Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": os.path.join(cwd, "auth_service.py")}},
                    {"type": "text", "text": "I decided to serialize refresh token rotation with a per-user lock instead of optimistic retries."},
                ],
            },
        },
        {
            "type": "assistant",
            "uuid": "a3",
            "timestamp": "2026-12-03T10:03:00Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Remaining follow-up: add an integration test for concurrent refresh requests."}],
            },
        },
    ]


class SessionHandoffTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_handoff_ws_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="tokensafe_handoff_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        self.env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        self.env.start()
        self.addCleanup(self.env.stop)

        self.auth_file = os.path.join(self.ws, "auth_service.py")
        with open(self.auth_file, "w", encoding="utf-8") as fh:
            fh.write("def refresh():\n    return True\n")
        with open(os.path.join(self.ws, "package.json"), "w", encoding="utf-8") as fh:
            fh.write('{"dependencies": {"react": "^18.0.0", "vite": "^5.0.0"}}')

    def test_extract_and_save_persists_handoff_redacts_secrets_and_queues_auto_decision(self):
        tp = os.path.join(self.data, "session-one.jsonl")
        secret = "AKIA" + "1" * 16
        _write_jsonl(tp, _sample_records(self.ws, secret=secret))

        handoff = extract_and_save("session-one", tp, agent="claude_code", cwd=self.ws)
        self.assertIsNotNone(handoff)
        self.assertIn("JWT refresh", handoff["goal"])
        self.assertEqual([f["path"] for f in handoff["files_edited"]], ["auth_service.py"])
        self.assertTrue(any("per-user lock" in d["text"] for d in handoff["decisions"]))
        self.assertTrue(any("concurrent refresh" in t["text"] for t in handoff["open_todos"]))
        self.assertTrue(handoff["resolved_errors"])

        with open(handoffs_path(self.ws), "r", encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn(secret, raw)

        recalled = ProjectMemory(self.ws).recall("per-user lock")
        # The agent's own reading is a candidate; it becomes a decision only
        # after the human confirms it.
        self.assertEqual(recalled["decisions"], [])
        self.assertEqual(len(recalled["pending"]), 1)
        self.assertIn("per-user lock", recalled["pending"][0]["text"])
        confirmed = ProjectMemory(self.ws).confirm(recalled["pending"][0]["id"])
        self.assertEqual(confirmed["kind"], "decision")
        self.assertEqual(ProjectMemory(self.ws).recall("per-user lock")["pending"], [])

        # Unchanged transcript short-circuits cleanly.
        again = extract_and_save("session-one", tp, agent="claude_code", cwd=self.ws)
        self.assertEqual(again["ts"], handoff["ts"])

    def test_handoff_ring_buffer_and_staleness_detection(self):
        for idx in range(MAX_HANDOFFS + 4):
            tp = os.path.join(self.data, f"sess-{idx}.jsonl")
            _write_jsonl(tp, _sample_records(self.ws))
            extract_and_save(f"sess-{idx}", tp, agent="claude_code", cwd=self.ws)

        with open(handoffs_path(self.ws), "r", encoding="utf-8") as fh:
            stored = json.load(fh)
        self.assertEqual(len(stored["handoffs"]), MAX_HANDOFFS)
        self.assertEqual(stored["handoffs"][0]["session_id"], f"sess-{MAX_HANDOFFS + 3}")

        latest = latest_handoff(self.ws)
        self.assertFalse(is_handoff_stale(latest, self.ws)[0])

        # Advance mtime of tracked edited file.
        future = time.time() + 10.0
        os.utime(self.auth_file, (future, future))
        stale, reason = is_handoff_stale(latest, self.ws)
        self.assertTrue(stale)
        self.assertEqual(reason, "files modified")
        summary = handoff_summary(self.ws, max_chars=350)
        self.assertIn("files modified", summary)
        self.assertIn("auth_service.py", summary)

    def test_manual_decisions_survive_auto_stop_cap_and_rank_higher(self):
        mem = ProjectMemory(self.ws)
        manual = mem.remember("decision", "Keep SQLite WAL mode for metrics lock-free reads", files=["auth_service.py"])
        for i in range(MAX_AUTO_DECISIONS + 8):
            mem.remember("decision", f"Auto decision {i} for rotation lock", source="auto_stop")

        loaded = mem.load()["decisions"]
        self.assertTrue(any(d["id"] == manual["id"] for d in loaded))
        auto_count = sum(1 for d in loaded if d.get("source") == "auto_stop")
        self.assertLessEqual(auto_count, MAX_AUTO_DECISIONS)

        summary = mem.summary(max_chars=260)
        self.assertIn("SQLite WAL", summary)

    def test_session_brief_carries_handoff_for_single_and_container_workspaces(self):
        tp = os.path.join(self.data, "sess-brief.jsonl")
        _write_jsonl(tp, _sample_records(self.ws))
        extract_and_save("sess-brief", tp, agent="claude_code", cwd=self.ws)

        single_brief = build_workspace_brief(self.ws)
        self.assertIn("Last session", single_brief)
        self.assertIn("Project memory", single_brief)

        # Container folder holding self.ws as a child repo.
        container = tempfile.mkdtemp(prefix="tokensafe_container_")
        self.addCleanup(shutil.rmtree, container, ignore_errors=True)
        child = os.path.join(container, "app-repo")
        os.makedirs(child)
        with open(os.path.join(child, "package.json"), "w", encoding="utf-8") as fh:
            fh.write('{"dependencies": {"react": "^18.0.0", "vite": "^5.0.0"}}')
        child_tp = os.path.join(self.data, "sess-child.jsonl")
        _write_jsonl(child_tp, _sample_records(child))
        extract_and_save("sess-child", child_tp, agent="claude_code", cwd=child)

        container_brief = build_workspace_brief(container)
        self.assertIn("[app-repo] Last session", container_brief)
        self.assertIn("[app-repo] Project memory", container_brief)


class FirstPromptRecallTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_prompt_ws_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.other_ws = tempfile.mkdtemp(prefix="tokensafe_other_ws_")
        self.addCleanup(shutil.rmtree, self.other_ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="tokensafe_prompt_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        self.env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        self.env.start()
        self.addCleanup(self.env.stop)

        self.prior_tp = os.path.join(self.data, "prior-session-1.jsonl")
        _write_jsonl(self.prior_tp, _sample_records(self.ws))
        self.other_tp = os.path.join(self.data, "other-session-1.jsonl")
        _write_jsonl(self.other_tp, _sample_records(self.other_ws))

    def test_match_for_prompt_respects_project_scope_active_session_and_short_queries(self):
        entries = [
            ("claude_code", self.prior_tp, time.time()),
            ("claude_code", self.other_tp, time.time()),
        ]
        with mock.patch("tokensafe.transcript_analyzer.discover_transcript_paths", return_value=entries):
            # Too short -> skipped
            self.assertIsNone(match_for_prompt("fix bug", cwd=self.ws))
            # Active session excluded -> no self-match
            self.assertIsNone(
                match_for_prompt(
                    "JWT refresh token rotation lock",
                    cwd=self.ws,
                    session_id="prior-session-1",
                )
            )
            # Matches project transcript cleanly
            hit = match_for_prompt(
                "How should we handle JWT refresh token rotation lock?",
                cwd=self.ws,
                session_id="new-session-2",
                min_score=0.5,
            )
            self.assertIsNotNone(hit)
            self.assertIn("Prior Session Match", hit)
            self.assertIn("recall_transcript", hit)
            self.assertNotIn("other-session-1", hit)

    def test_match_for_prompt_requires_multi_term_overlap_and_uses_log_idf(self):
        from tokensafe.transcript_recall import tokenize
        # Russian stopwords are stripped; technical terms survive.
        self.assertEqual(
            tokenize("А мы не должны сами поднимать live OUMV bridge?"),
            ["поднимать", "live", "oumv", "bridge"],
        )
        deploy_tp = os.path.join(self.data, "deploy-session.jsonl")
        _write_jsonl(deploy_tp, [
            {
                "type": "assistant",
                "cwd": self.ws,
                "message": {"content": "tokensafe-site Deploy Site passed: Post-deploy live smoke; backend CI (oumv@v1.21.2)."},
            },
            {
                "type": "assistant",
                "cwd": self.ws,
                "message": {"content": "oumv v1.21.2 published and Playwright smoke:live passed on all routes."},
            },
            {
                "type": "assistant",
                "cwd": self.ws,
                "message": {"content": "# Resuming from a compaction\nYou are continuing work on live OUMV bridge."},
            },
        ])
        with mock.patch("tokensafe.transcript_analyzer.discover_transcript_paths",
                        return_value=[("claude_code", deploy_tp, time.time())]):
            # Only 1 overlapping token ("live", since "oumv@v1.21.2" stays intact) and compaction noise skipped.
            self.assertIsNone(match_for_prompt(
                "А мы не должны сами поднимать live OUMV bridge?",
                cwd=self.ws,
                session_id="new-session-3",
            ))

    def test_antigravity_transcript_path_uses_conversation_uuid_for_session_and_drill_down(self):
        from tokensafe.transcript_recall import drill_down, turns_from_records
        conv_uuid = "243fb0ab-6b4e-4fa5-91a4-f6829ac37946"
        ag_logs = os.path.join(self.data, ".gemini", "antigravity", "brain", conv_uuid, ".system_generated", "logs")
        os.makedirs(ag_logs, exist_ok=True)
        ag_tp = os.path.join(ag_logs, "transcript_full.jsonl")
        _write_jsonl(ag_tp, [{
            "type": "user",
            "cwd": self.ws,
            "message": {"content": "Investigate OUMV bridge startup race condition"},
        }])
        turns = list(turns_from_records(
            [{"type": "user", "cwd": self.ws, "message": {"content": "Investigate OUMV bridge startup"}}],
            ag_tp,
        ))
        self.assertEqual(turns[0].session, conv_uuid)
        with mock.patch("tokensafe.transcript_analyzer.discover_transcript_paths",
                        return_value=[("antigravity", ag_tp, time.time())]):
            self.assertIsNone(match_for_prompt(
                "Investigate OUMV bridge startup race condition",
                cwd=self.ws,
                session_id=conv_uuid,
            ))
            res = drill_down(f"{conv_uuid}:0", scope="all")
            self.assertTrue(res["ok"])
            self.assertIn("OUMV bridge", res["text"])

    def test_maybe_match_first_prompt_is_one_shot_per_session(self):
        tracker = MetricsTracker(db_path=os.path.join(self.data, "metrics.db"))
        entries = [("claude_code", self.prior_tp, time.time())]
        with mock.patch("tokensafe.transcript_analyzer.discover_transcript_paths", return_value=entries):
            with mock.patch("tokensafe.transcript_recall.match_for_prompt", return_value="[TokenSafe Prior Session Match]\n- hit") as m:
                first = maybe_match_first_prompt(
                    tracker=tracker,
                    session_id="sess-fresh",
                    prompt="Investigate JWT refresh token rotation race",
                    cwd=self.ws,
                )
                second = maybe_match_first_prompt(
                    tracker=tracker,
                    session_id="sess-fresh",
                    prompt="Investigate JWT refresh token rotation race",
                    cwd=self.ws,
                )
                self.assertIsNotNone(first)
                self.assertIsNone(second)
                self.assertEqual(m.call_count, 1)

    def test_claude_code_hook_stop_and_first_prompt_integration(self):
        from hooks.claude_code_hook import handle

        entries = [("claude_code", self.prior_tp, time.time())]
        with mock.patch("tokensafe.transcript_analyzer.discover_transcript_paths", return_value=entries):
            with mock.patch("tokensafe.transcript_recall.match_for_prompt", return_value="[TokenSafe Prior Session Match]\n- [prior-session-1#2 assistant] lock"):
                res1 = handle(
                    "UserPromptSubmit",
                    {
                        "session_id": "cc-sess-1",
                        "cwd": self.ws,
                        "prompt": "Investigate JWT refresh token rotation race",
                    },
                )
                ctx1 = res1.get("hookSpecificOutput", {}).get("additionalContext", "")
                self.assertIn("Prior Session Match", ctx1)

                res2 = handle(
                    "UserPromptSubmit",
                    {
                        "session_id": "cc-sess-1",
                        "cwd": self.ws,
                        "prompt": "Now check another unrelated thing in orders",
                    },
                )
                ctx2 = res2.get("hookSpecificOutput", {}).get("additionalContext", "")
                self.assertNotIn("Prior Session Match", ctx2)

        # Stop extracts handoff for the session
        stop_tp = os.path.join(self.data, "cc-sess-stop.jsonl")
        _write_jsonl(stop_tp, _sample_records(self.ws))
        handle(
            "Stop",
            {
                "session_id": "cc-sess-stop",
                "cwd": self.ws,
                "transcript_path": stop_tp,
            },
        )
        ho = latest_handoff(self.ws)
        self.assertIsNotNone(ho)
        self.assertEqual(ho["session_id"], "cc-sess-stop")

    def test_antigravity_pre_invocation_and_stop_hook_integration(self):
        from hooks import pre_invocation, stop_hook

        entries = [("antigravity", self.prior_tp, time.time())]
        with mock.patch("tokensafe.transcript_analyzer.discover_transcript_paths", return_value=entries):
            with mock.patch("tokensafe.transcript_recall.match_for_prompt", return_value="[TokenSafe Prior Session Match]\n- [prior-session-1#2 assistant] lock"):
                out1 = pre_invocation._handle({
                    "conversationId": "ag-sess-1",
                    "invocationNum": 1,
                    "workspacePaths": [self.ws],
                    "lastUserInput": "Investigate JWT refresh token rotation race",
                })
                msgs1 = [s["systemMessage"]["systemMessage"] for s in out1.get("injectSteps", [])]
                self.assertTrue(any("Prior Session Match" in m for m in msgs1))

                out2 = pre_invocation._handle({
                    "conversationId": "ag-sess-1",
                    "invocationNum": 2,
                    "workspacePaths": [self.ws],
                    "lastUserInput": "Another prompt in same session",
                })
                msgs2 = [s["systemMessage"]["systemMessage"] for s in out2.get("injectSteps", [])]
                self.assertFalse(any("Prior Session Match" in m for m in msgs2))

        stop_tp = os.path.join(self.data, "ag-sess-stop.jsonl")
        _write_jsonl(stop_tp, _sample_records(self.ws))
        payload = json.dumps({
            "conversationId": "ag-sess-stop",
            "workspacePaths": [self.ws],
            "transcriptPath": stop_tp,
            "fullyIdle": True,
        })
        with mock.patch("tokensafe.stdio_io.read_stdin_text", return_value=payload):
            with mock.patch("builtins.print"):
                stop_hook.main()
        ho = latest_handoff(self.ws)
        self.assertIsNotNone(ho)
        self.assertEqual(ho["session_id"], "ag-sess-stop")

def _antigravity_records(ws):
    """Real Antigravity shapes: JSON-encoded tool args, tool-result metadata, USER_EXPLICIT."""
    target = os.path.join(ws, "auth_service.py")
    second = os.path.join(ws, "second.py")
    return [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-04T11:02:50Z",
            "content": "We decided to add cross-session memory to the engine today.",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "TOOL_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-04T11:03:01Z",
            "content": (
                "Created At: 2026-12-04T11:03:01+02:00 Completed At: 2026-12-04T11:03:03+02:00 OK\n"
                "if chosen: raise Exception('boom')  # approach: retry instead of fail"
            ),
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-04T11:03:05Z",
            "content": "I decided to serialize refresh rotation with a per-user lock instead of optimistic retries.",
            "tool_calls": [
                {"name": "write_file", "args": {"Path": json.dumps(target), "Content": "x"}},
                {"name": "apply_edits", "args": {"edits": [{"path": second, "hunks": []}]}},
            ],
        },
    ]


class RealTranscriptHeuristicsTest(unittest.TestCase):
    """Regressions found by running on real host transcripts, not clean fixtures."""

    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_real_ws_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.other_ws = tempfile.mkdtemp(prefix="tokensafe_real_other_")
        self.addCleanup(shutil.rmtree, self.other_ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="tokensafe_real_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        self.env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        self.env.start()
        self.addCleanup(self.env.stop)

        self.auth_file = os.path.join(self.ws, "auth_service.py")
        with open(self.auth_file, "w", encoding="utf-8") as fh:
            fh.write("def refresh():\n    return True\n")
        with open(os.path.join(self.ws, "second.py"), "w", encoding="utf-8") as fh:
            fh.write("VALUE = 2\n")

    def _handoff(self, records, cwd=None):
        tp = os.path.join(self.data, "ag-session.jsonl")
        _write_jsonl(tp, records)
        return tp, extract_and_save("ag-session", tp, agent="antigravity", cwd=cwd or self.ws)

    def test_quoted_tool_paths_are_normalized_and_staleness_lives(self):
        _tp, handoff = self._handoff(_antigravity_records(self.ws))
        self.assertIsNotNone(handoff)
        paths = [item["path"] for item in handoff["files_edited"]]
        self.assertIn("auth_service.py", paths)
        self.assertIn("second.py", paths)  # apply_edits edits[].path
        self.assertFalse([p for p in paths if '"' in p])
        self.assertTrue([item for item in handoff["files_edited"] if item["mtime"] > 0])
        self.assertTrue(all(item["mtime"] > 0 for item in handoff["files_edited"]))

        future = time.time() + 10.0
        os.utime(self.auth_file, (future, future))
        stale, reason = is_handoff_stale(handoff, self.ws)
        self.assertTrue(stale)
        self.assertEqual(reason, "files modified")
        self.assertIn("files modified", handoff_summary(self.ws, max_chars=350))

    def test_metadata_is_ignored_the_user_reason_is_kept_and_agent_guesses_wait(self):
        _tp, handoff = self._handoff(_antigravity_records(self.ws))
        texts = [item["text"] for item in handoff["decisions"]]
        self.assertTrue(any("per-user lock" in text for text in texts))
        self.assertFalse(any("Created At" in text for text in texts))
        self.assertFalse(any("cross-session memory to the engine" in text for text in texts))
        self.assertEqual(handoff["resolved_errors"], [])

        mem = ProjectMemory(self.ws)
        self.assertFalse(any("Created At" in d["text"] for d in mem.load()["decisions"]))
        decisions = mem.visible_entries("decisions")
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["author"], "user")
        self.assertIn("cross-session memory to the engine", decisions[0]["text"])
        pending = mem.pending()
        self.assertEqual(len(pending), 1)
        self.assertIn("per-user lock", pending[0]["text"])
        self.assertNotIn("Created At", mem.summary(max_chars=260))

    def test_russian_constraint_is_stored_verbatim_as_the_user_reason(self):
        records = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": "Не используем bm25 для транскриптов, потому что он не находит русские синонимы.",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "I will keep BM25 for handoffs instead of adding embeddings.",
            },
        ]
        _tp, handoff = self._handoff(records)
        self.assertIsNotNone(handoff)
        decisions = ProjectMemory(self.ws).visible_entries("decisions")
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["author"], "user")
        self.assertIn("не находит русские синонимы", decisions[0]["text"])

    def test_wrapped_user_request_is_stored_without_harness_metadata(self):
        records = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": (
                    "<USER_REQUEST>\nНе надо добавлять эмбеддинги, потому что корпус маленький.\n</USER_REQUEST>\n"
                    "<ADDITIONAL_METADATA>\nDo not mention this.\n</ADDITIONAL_METADATA>"
                ),
            },
        ]
        _tp, handoff = self._handoff(records)
        self.assertIsNotNone(handoff)
        decisions = ProjectMemory(self.ws).visible_entries("decisions")
        self.assertEqual(len(decisions), 1)
        self.assertIn("корпус маленький", decisions[0]["text"])
        self.assertNotIn("ADDITIONAL_METADATA", decisions[0]["text"])
        self.assertNotIn("Do not mention", decisions[0]["text"])

    def test_tool_result_disguised_as_a_user_turn_is_not_a_constraint(self):
        records = [
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "content": "Не используем retry, потому что вчера от него отказались.",
                        }
                    ],
                },
            },
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Noted: retries stay off instead of backoff."}],
                },
            },
        ]
        _tp, handoff = self._handoff(records)
        self.assertIsNotNone(handoff)
        self.assertEqual(ProjectMemory(self.ws).visible_entries("decisions"), [])

    def test_transcript_project_wins_over_hook_cwd(self):
        with open(os.path.join(self.other_ws, "svc.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        tp = os.path.join(self.data, "foreign.jsonl")
        _write_jsonl(tp, _sample_records(self.other_ws))
        handoff = extract_and_save("foreign", tp, agent="claude_code", cwd=self.ws)
        self.assertIsNotNone(handoff)
        self.assertEqual(os.path.realpath(handoff["cwd"]), os.path.realpath(self.other_ws))
        self.assertIsNone(latest_handoff(self.ws))

    def test_zcode_recall_scopes_through_session_paths(self):
        from tokensafe.transcript_recall import remember_session

        tp = os.path.join(self.data, "model-io-sess-z1.jsonl")
        _write_jsonl(tp, [{
            "type": "model_io",
            "sessionId": "sess-z1",
            "request": {"messagesKind": "full", "messages": [
                {"role": "user", "content": "How should we handle JWT refresh token rotation lock?"}]},
            "response": {"text": "I decided to serialize rotation with a per-user lock instead of retries."},
        }])
        remember_session("sess-z1", tp, agent="zcode", cwd=self.ws)

        entries = [("zcode", tp, time.time())]
        with mock.patch("tokensafe.transcript_analyzer.discover_transcript_paths", return_value=entries):
            hit = match_for_prompt(
                "How should we handle JWT refresh token rotation lock?",
                cwd=self.ws,
                session_id="new-session",
                min_score=0.5,
            )
            self.assertIsNotNone(hit)
            self.assertIn("Prior Session Match", hit)
            self.assertIsNone(
                match_for_prompt(
                    "JWT refresh token rotation lock strategy please",
                    cwd=self.other_ws,
                    session_id="new-session",
                    min_score=0.5,
                )
            )

        handoff = extract_and_save("sess-z1", tp, agent="zcode", cwd=self.ws)
        self.assertIsNotNone(handoff)
        self.assertTrue(any("per-user lock" in d["text"] for d in handoff["decisions"]))

    def test_cursor_stop_writes_handoff_without_injection(self):
        from hooks.cursor_hook import handle as cursor_handle

        tp = os.path.join(self.data, "cursor-sess.jsonl")
        _write_jsonl(tp, _sample_records(self.ws))
        out = cursor_handle("stop", {
            "hook_event_name": "stop",
            "conversation_id": "cur-1",
            "cwd": self.ws,
            "transcript_path": tp,
        })
        self.assertEqual(out, {})
        self.assertEqual(latest_handoff(self.ws)["session_id"], "cur-1")

        prompt_out = cursor_handle("beforeSubmitPrompt", {
            "hook_event_name": "beforeSubmitPrompt",
            "conversation_id": "cur-2",
            "cwd": self.ws,
        })
        self.assertTrue(prompt_out.get("continue"))
        self.assertNotIn("additionalContext", json.dumps(prompt_out))


class HandoffConstraintRepeatTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_handoff_ws_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="tokensafe_handoff_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        self.env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.tp = os.path.join(self.data, "constraint-session.jsonl")

    def _records(self):
        return [
            {"type": "user", "uuid": "u1", "timestamp": "2026-12-03T10:00:00Z", "cwd": self.ws,
             "message": {"role": "user", "content": [{"type": "text", "text": "Never use retries for refresh rotation, the race repeats under load"}]}},
            {"type": "assistant", "uuid": "a1", "timestamp": "2026-12-03T10:01:00Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "I decided to serialize refresh token rotation with a per-user lock instead of optimistic retries."}]}},
        ]

    def test_growing_transcript_does_not_count_the_same_constraint_as_repeat(self):
        _write_jsonl(self.tp, self._records())
        extract_and_save("sess-c1", self.tp, agent="claude_code", cwd=self.ws)
        # A new record on the same session re-runs the extraction.
        with open(self.tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "assistant", "uuid": "a2", "timestamp": "2026-12-03T10:02:00Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Remaining follow-up: add an integration test."}]},
            }) + "\n")
        extract_and_save("sess-c1", self.tp, agent="claude_code", cwd=self.ws)
        stats = ProjectMemory(self.ws).stats(days=30)
        self.assertEqual(stats["constraints"], 1)
        self.assertEqual(stats["repeats"], 0)

        # A different session restating the same constraint is a real repeat.
        tp2 = os.path.join(self.data, "constraint-session-2.jsonl")
        _write_jsonl(tp2, self._records())
        extract_and_save("sess-c2", tp2, agent="claude_code", cwd=self.ws)
        stats = ProjectMemory(self.ws).stats(days=30)
        self.assertEqual(stats["constraints"], 1)
        self.assertEqual(stats["repeats"], 1)


if __name__ == "__main__":
    unittest.main()
