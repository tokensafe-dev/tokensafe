"""Contract tests for the Antigravity lifecycle hooks (agy-customizations contract):

- PreInvocation reads camelCase `modelName` (hooks.md payload schema)
- One-shot session banners (quota/bloat/directives) moved to SessionStart
- Stop hook: one-shot MAX_TOKEN_BUDGET_EXCEEDED nudge + fullyIdle epilogue
- PreToolUse routes view_file (IDE tool name) through the read pipeline
"""
import os
import sys
import io
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import metrics as metrics_mod
from tokensafe.metrics import MetricsTracker


def _fresh_env(tmp: str):
    os.environ["TOKENSAFE_DATA_DIR"] = tmp
    os.environ["TOKENSAFE_DB_PATH"] = os.path.join(tmp, "metrics.db")
    os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
    metrics_mod._INITIALIZED_METRICS_DBS.clear()


def _restore_env(prev: dict):
    for k, v in prev.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    metrics_mod._INITIALIZED_METRICS_DBS.clear()


_ENV_KEYS = ("TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH", "TOKENSAFE_TELEMETRY_DISABLED")
_MODULE_ENV = {key: os.environ.get(key) for key in _ENV_KEYS}


def tearDownModule():
    """Never leak _fresh_env() into the next module.

    Many tests here set it inside a TemporaryDirectory without a per-test
    restore; in the shuffled suite the next module then read a deleted DB
    (test_savings_report saw another directory's ledger)."""
    _restore_env(_MODULE_ENV)


def _session_tmpdir():
    """Temporary data dir for SessionStart tests.

    SessionStart leaves a worker (telemetry/cloud) that may still be writing
    into the data dir when the block exits, and the implicit cleanup then
    raises `OSError: [Errno 39] Directory not empty` — twice on CI while
    passing locally. The assertions are the parsed stdout; the teardown of a
    directory a background thread may touch is not."""
    return tempfile.TemporaryDirectory(ignore_cleanup_errors=True)


def _event_details(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}")
    except Exception:
        return {}


class TestPreInvocationModelName(unittest.TestCase):
    def test_camelcase_modelname_used_in_metrics(self):
        from hooks import pre_invocation
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            payload = {
                "lastUserInput": "please compress this long-winded prompt for me right now",
                "conversationId": "model_name_sess",
                "invocationNum": 5,
                "modelName": "gemini-test-model-9",
            }
            fake_compaction = {
                "saved_tokens": 42, "reduction_pct": 30, "tier": "REGEX",
                "original_tokens": 140, "compact_tokens": 98,
                "action": "test", "target_file": "", "symbol": "",
                "traits": [], "compact_text": "TOCP",
            }
            with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO), \
                 patch("tokensafe.compactor.PromptCompactor.compact", return_value=fake_compaction):
                pre_invocation.main()

            tracker = MetricsTracker(db_path=os.path.join(tmp, "metrics.db"))
            prompt_events = [e for e in tracker.get_recent_events(limit=20) if e.get("event_type") == "PROMPT"]
            self.assertTrue(prompt_events, "PROMPT event not recorded")
            details = _event_details(prompt_events[0].get("details"))
            self.assertEqual(details.get("model"), "gemini-test-model-9")

    def test_legacy_model_key_still_tolerated(self):
        from hooks import pre_invocation
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            payload = {
                "lastUserInput": "please compress this long-winded prompt for me right now",
                "conversationId": "model_name_sess_legacy",
                "invocationNum": 5,
                "model": "legacy-model-name",
            }
            fake_compaction = {
                "saved_tokens": 42, "reduction_pct": 30, "tier": "REGEX",
                "original_tokens": 140, "compact_tokens": 98,
                "action": "test", "target_file": "", "symbol": "",
                "traits": [], "compact_text": "TOCP",
            }
            with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO), \
                 patch("tokensafe.compactor.PromptCompactor.compact", return_value=fake_compaction):
                pre_invocation.main()

            tracker = MetricsTracker(db_path=os.path.join(tmp, "metrics.db"))
            prompt_events = [e for e in tracker.get_recent_events(limit=20) if e.get("event_type") == "PROMPT"]
            self.assertTrue(prompt_events, "PROMPT event not recorded")
            details = _event_details(prompt_events[0].get("details"))
            self.assertEqual(details.get("model"), "legacy-model-name")


class TestPreInvocationLeanTurn(unittest.TestCase):
    def test_first_turn_injects_no_oneshot_banners(self):
        """Quota/bloat banners and full directives live in session_start.py now;
        PreInvocation turn 1 must stay lean."""
        from hooks import pre_invocation
        prev = {k: os.environ.get(k) for k in ("TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH", "TOKENSAFE_TELEMETRY_DISABLED")}
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            try:
                payload = {"lastUserInput": "x", "conversationId": "lean_sess", "invocationNum": 1}
                with patch("tokensafe.license_manager.LicenseManager.check_quota",
                           return_value={"is_quota_exceeded": False, "warning": "QUOTA_BANNER", "tier": "free"}), \
                     patch("tokensafe.environment_auditor.EnvironmentAuditor.get_bloat_warning",
                           return_value="BLOAT_BANNER"), \
                     patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                     patch("sys.stdout", new_callable=io.StringIO) as out:
                    pre_invocation.main()
                output = out.getvalue()
                self.assertNotIn("QUOTA_BANNER", output)
                self.assertNotIn("BLOAT_BANNER", output)
                self.assertNotIn("Mandatory Directives", output)
            finally:
                # _fresh_env writes the process env; without this restore the
                # shuffled suite leaks a deleted DB path into later tests.
                _restore_env(prev)
            self.assertNotIn("BLOAT_BANNER", output)
            self.assertNotIn("Mandatory Directives", output)

    def test_turn_marker_is_recorded_for_the_footer(self):
        from hooks import pre_invocation
        prev = {k: os.environ.get(k) for k in ("TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH", "TOKENSAFE_TELEMETRY_DISABLED")}
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            try:
                payload = {
                    "lastUserInput": "x",
                    "conversationId": "turn_sess",
                    "invocationNum": 1,
                    "cwd": tmp,
                }
                with patch("tokensafe.license_manager.LicenseManager.check_quota",
                           return_value={"is_quota_exceeded": False, "tier": "free"}), \
                     patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                     patch("sys.stdout", new_callable=io.StringIO):
                    pre_invocation.main()

                tracker = MetricsTracker(db_path=os.path.join(tmp, "metrics.db"))
                with tracker._get_connection() as conn:
                    row = conn.execute(
                        "SELECT session_id, details FROM events WHERE event_type = 'TURN_START'"
                    ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["session_id"], "turn_sess")
                self.assertEqual(_event_details(row["details"]).get("root"), tmp)
            finally:
                _restore_env(prev)

    def test_multistep_turn_keeps_single_turn_start_until_stop_or_new_prompt(self):
        from hooks import pre_invocation, stop_hook
        prev = {k: os.environ.get(k) for k in ("TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH", "TOKENSAFE_TELEMETRY_DISABLED")}
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            try:
                def _invoke(prompt_text: str, inv: int):
                    payload = {
                        "lastUserInput": prompt_text,
                        "conversationId": "multi_sess",
                        "invocationNum": inv,
                        "cwd": tmp,
                    }
                    with patch("tokensafe.license_manager.LicenseManager.check_quota",
                               return_value={"is_quota_exceeded": False, "tier": "free"}), \
                         patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                         patch("sys.stdout", new_callable=io.StringIO):
                        pre_invocation.main()

                _invoke("fix the bug", 1)
                tracker = MetricsTracker(db_path=os.path.join(tmp, "metrics.db"))
                tracker.record_event("mcp:antigravity-client", "TOOL_CALL", 0, 0, {"tool": "smart_read_file"})
                tracker.record_event("mcp:antigravity-client", "AST_SLICE", 1000, 200, measurement="measured")

                # Duplicate invocationNum=1 and continuation invocationNum=2 inside
                # the same user turn must not wipe out earlier steps/savings.
                _invoke("fix the bug", 1)
                _invoke("fix the bug", 2)

                turn = tracker.get_turn_summary(root=tmp, session_id="mcp:antigravity-client")
                self.assertEqual(turn["basis"], "measured")
                self.assertEqual(turn["saved_tokens"], 800)
                self.assertEqual(turn["steps"], 1)

                with tracker._get_connection() as conn:
                    starts = conn.execute(
                        "SELECT COUNT(*) FROM events WHERE event_type = 'TURN_START'"
                    ).fetchone()[0]
                self.assertEqual(starts, 1)

                # A mid-turn Stop (background task, budget nudge) must not close
                # the turn: the same prompt continues and the footer keeps its
                # earlier steps.
                with patch("sys.stdin", io.StringIO(json.dumps({
                    "conversationId": "multi_sess",
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": False,
                }))), patch("sys.stdout", new_callable=io.StringIO):
                    stop_hook.main()
                _invoke("fix the bug", 1)
                with tracker._get_connection() as conn:
                    starts = conn.execute(
                        "SELECT COUNT(*) FROM events WHERE event_type = 'TURN_START'"
                    ).fetchone()[0]
                self.assertEqual(starts, 1)
                turn_after_mid_stop = tracker.get_turn_summary(
                    root=tmp, session_id="mcp:antigravity-client"
                )
                self.assertEqual(turn_after_mid_stop["saved_tokens"], 800)

                # A final Stop closes the turn; an identical prompt next turn
                # starts a fresh window.
                with patch("sys.stdin", io.StringIO(json.dumps({
                    "conversationId": "multi_sess",
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                }))), patch("sys.stdout", new_callable=io.StringIO):
                    stop_hook.main()

                _invoke("fix the bug", 1)
                with tracker._get_connection() as conn:
                    starts = conn.execute(
                        "SELECT COUNT(*) FROM events WHERE event_type = 'TURN_START'"
                    ).fetchone()[0]
                self.assertEqual(starts, 2)
                turn2 = tracker.get_turn_summary(root=tmp, session_id="mcp:antigravity-client")
                self.assertEqual(turn2["steps"], 0)
                self.assertEqual(turn2["saved_tokens"], 0)
            finally:
                _restore_env(prev)

    def test_different_prompt_opens_new_turn_without_stop(self):
        from hooks import pre_invocation
        prev = {k: os.environ.get(k) for k in ("TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH", "TOKENSAFE_TELEMETRY_DISABLED")}
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            try:
                for text in ("first prompt", "second prompt"):
                    payload = {
                        "lastUserInput": text,
                        "conversationId": "interrupt_sess",
                        "invocationNum": 1,
                        "cwd": tmp,
                    }
                    with patch("tokensafe.license_manager.LicenseManager.check_quota",
                               return_value={"is_quota_exceeded": False, "tier": "free"}), \
                         patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                         patch("sys.stdout", new_callable=io.StringIO):
                        pre_invocation.main()
                tracker = MetricsTracker(db_path=os.path.join(tmp, "metrics.db"))
                with tracker._get_connection() as conn:
                    starts = conn.execute(
                        "SELECT COUNT(*) FROM events WHERE event_type = 'TURN_START'"
                    ).fetchone()[0]
                self.assertEqual(starts, 2)
            finally:
                _restore_env(prev)


class TestSessionStartHook(unittest.TestCase):
    def test_injects_directives_and_quota_banner_once(self):
        from hooks import session_start
        with _session_tmpdir() as tmp:
            _fresh_env(tmp)
            payload = {"conversationId": "ss_sess", "workspacePaths": [tmp]}
            with patch("tokensafe.license_manager.LicenseManager.check_quota",
                       return_value={"is_quota_exceeded": False, "warning": "QUOTA_BANNER"}), \
                 patch("tokensafe.version_checker.VersionChecker.notify_os_update_background"), \
                 patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                session_start.main()
            data = json.loads(out.getvalue())
            steps = data["injectSteps"]
            texts = [s["systemMessage"]["systemMessage"] for s in steps if "systemMessage" in s]
            markdowns = " ".join(
                s["systemMessage"].get("render_info", {}).get("markdown", "")
                for s in steps if "systemMessage" in s
            )
            self.assertTrue(any("Mandatory Directives" in t for t in texts))
            self.assertIn("QUOTA_BANNER", markdowns)

    def test_workspace_paths_drive_bloat_audit(self):
        from hooks import session_start
        with _session_tmpdir() as tmp:
            _fresh_env(tmp)
            payload = {"conversationId": "ss_ws", "workspacePaths": [tmp]}
            with patch("tokensafe.license_manager.LicenseManager.check_quota",
                       return_value={"is_quota_exceeded": False}), \
                 patch("tokensafe.version_checker.VersionChecker.notify_os_update_background"), \
                 patch("tokensafe.environment_auditor.EnvironmentAuditor.get_bloat_warning",
                       return_value="BLOAT_BANNER") as bloat_mock, \
                 patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO):
                session_start.main()
            bloat_mock.assert_called_once_with(workspace_root=tmp)

    def test_topology_banner_injected_in_session_start(self):
        from hooks import session_start
        with _session_tmpdir() as tmp:
            _fresh_env(tmp)
            payload = {"conversationId": "ss_topo", "workspacePaths": [tmp]}
            with patch("tokensafe.graph_engine.GraphEngine.get_cached") as mock_get_cached, \
                 patch("tokensafe.license_manager.LicenseManager.check_quota", return_value={"is_quota_exceeded": False}), \
                 patch("tokensafe.version_checker.VersionChecker.notify_os_update_background"), \
                 patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                mock_graph = mock_get_cached.return_value
                mock_graph.format_topology_banner.return_value = "[TokenSafe Architecture Map | Core Hubs: foo.py (10 deps)]"
                session_start.main()
            data = json.loads(out.getvalue())
            steps = data["injectSteps"]
            texts = [s["systemMessage"]["systemMessage"] for s in steps if "systemMessage" in s and s["systemMessage"]["systemMessage"]]
            self.assertEqual(len(texts), 1, "Directives and topology banner should be unified into a single systemMessage card")
            self.assertTrue(any("TokenSafe Architecture Map" in t for t in texts))
            self.assertTrue(any("Core God Nodes and dependency hubs mapped above" in t for t in texts))

    def test_directives_and_mistake_guard_unified_into_single_system_message(self):
        from hooks import session_start
        with _session_tmpdir() as tmp:
            _fresh_env(tmp)
            payload = {"conversationId": "ss_mistake", "workspacePaths": [tmp]}
            with patch("tokensafe.mistakes.MistakesLedger.get_guard_prompt", return_value="[TokenSafe Anti-Stuck Guard: Prior Dead-Ends]"), \
                 patch("tokensafe.license_manager.LicenseManager.check_quota", return_value={"is_quota_exceeded": False}), \
                 patch("tokensafe.version_checker.VersionChecker.notify_os_update_background"), \
                 patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                session_start.main()
            data = json.loads(out.getvalue())
            steps = data["injectSteps"]
            texts = [s["systemMessage"]["systemMessage"] for s in steps if "systemMessage" in s and s["systemMessage"]["systemMessage"]]
            self.assertEqual(len(texts), 1, "Directives and mistake guard must be unified into exactly one systemMessage step")
            self.assertIn("Mandatory Directives", texts[0])
            self.assertIn("Anti-Stuck Guard", texts[0])

    def test_installed_gemini_rule_suppresses_directives(self):
        """The installed ~/.gemini/GEMINI.md already carries the protocol: the
        SessionStart card must state the workspace, not repeat the rules."""
        from hooks import session_start
        from tokensafe.version_checker import CURRENT_VERSION
        with _session_tmpdir() as tmp:
            _fresh_env(tmp)
            os.makedirs(os.path.join(tmp, ".gemini"), exist_ok=True)
            with open(os.path.join(tmp, ".gemini", "GEMINI.md"), "w", encoding="utf-8") as fh:
                fh.write(
                    f"<!-- tokensafe:rules v{CURRENT_VERSION} -->\n"
                    "Zero Hardcoded Fallbacks\n"
                )
            payload = {"conversationId": "ss_dedupe", "workspacePaths": [tmp]}
            with patch.dict(os.environ, {"HOME": tmp}), \
                 patch("tokensafe.license_manager.LicenseManager.check_quota",
                       return_value={"is_quota_exceeded": False}), \
                 patch("tokensafe.version_checker.VersionChecker.notify_os_update_background"), \
                 patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                session_start.main()
            data = json.loads(out.getvalue())
            text = "\n".join(
                s["systemMessage"]["systemMessage"]
                for s in data["injectSteps"] if "systemMessage" in s
            )
            self.assertNotIn("Mandatory Directives", text)
            self.assertIn("[TokenSafe SessionStart", text)
            self.assertIn("workspace-scoped", text)

    def test_guest_pitch_fires_once_for_guest_quota(self):
        from hooks import session_start
        with _session_tmpdir() as tmp:
            _fresh_env(tmp)
            payload = {"conversationId": "ss_pitch", "workspacePaths": [tmp]}
            guest_quota = {"tier": "free", "is_quota_exceeded": False,
                           "monthly_limit": 50000, "monthly_saved": 0, "warning": None}
            with patch("tokensafe.license_manager.LicenseManager.check_quota", return_value=guest_quota), \
                 patch("tokensafe.version_checker.VersionChecker.notify_os_update_background"), \
                 patch("tokensafe.paths.resolve_data_dir", return_value=tmp), \
                 patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                session_start.main()
            data = json.loads(out.getvalue())
            markdowns = " ".join(
                s["systemMessage"].get("render_info", {}).get("markdown", "")
                for s in data["injectSteps"] if "systemMessage" in s
            )
            self.assertIn("Guest mode", markdowns)
            self.assertIn("tokensafe login", markdowns)
            self.assertTrue(os.path.exists(os.path.join(tmp, ".guest_pitch_shown")))

            # Second session: the marker exists, so the pitch must stay silent.
            repeat_quota = dict(guest_quota, monthly_saved=100)
            with patch("tokensafe.license_manager.LicenseManager.check_quota", return_value=repeat_quota), \
                 patch("tokensafe.version_checker.VersionChecker.notify_os_update_background"), \
                 patch("tokensafe.paths.resolve_data_dir", return_value=tmp), \
                 patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                session_start.main()
            data = json.loads(out.getvalue())
            markdowns = " ".join(
                s["systemMessage"].get("render_info", {}).get("markdown", "")
                for s in data["injectSteps"] if "systemMessage" in s
            )
            self.assertNotIn("Guest mode", markdowns)

    def test_guest_pitch_skipped_for_full_community_tier(self):
        from hooks import session_start
        with _session_tmpdir() as tmp:
            _fresh_env(tmp)
            payload = {"conversationId": "ss_nopitch", "workspacePaths": [tmp]}
            with patch("tokensafe.license_manager.LicenseManager.check_quota",
                       return_value={"tier": "free", "is_quota_exceeded": False,
                                     "monthly_limit": 500000, "monthly_saved": 0, "warning": None}), \
                 patch("tokensafe.version_checker.VersionChecker.notify_os_update_background"), \
                 patch("tokensafe.paths.resolve_data_dir", return_value=tmp), \
                 patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                session_start.main()
            data = json.loads(out.getvalue())
            markdowns = " ".join(
                s["systemMessage"].get("render_info", {}).get("markdown", "")
                for s in data["injectSteps"] if "systemMessage" in s
            )
            self.assertNotIn("Guest mode", markdowns)
            self.assertFalse(os.path.exists(os.path.join(tmp, ".guest_pitch_shown")))


class TestStopHook(unittest.TestCase):
    def test_budget_nudge_fires_exactly_once(self):
        from hooks import stop_hook
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            payload = {
                "conversationId": "stop_sess",
                "terminationReason": "MAX_TOKEN_BUDGET_EXCEEDED",
                "fullyIdle": False,
            }
            outputs = []
            for _ in range(2):
                with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                     patch("sys.stdout", new_callable=io.StringIO) as out:
                    stop_hook.main()
                outputs.append(json.loads(out.getvalue()))
            self.assertEqual(outputs[0].get("decision"), "continue")
            self.assertIn("reason", outputs[0])
            self.assertEqual(outputs[1], {})

            tracker = MetricsTracker(db_path=os.path.join(tmp, "metrics.db"))
            nudges = [e for e in tracker.get_recent_events(limit=20) if e.get("event_type") == "STOP_BUDGET_NUDGE"]
            self.assertEqual(len(nudges), 1)

    def test_other_reason_allows_stop_but_idle_flushes(self):
        from hooks import stop_hook
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            payload = {"conversationId": "stop_idle", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
            with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out, \
                 patch("tokensafe.telemetry_sync.TelemetrySync.sync_background") as sync_mock:
                stop_hook.main()
            self.assertEqual(json.loads(out.getvalue()), {})
            sync_mock.assert_called_once()

    def test_garbage_input_allows_stop(self):
        from hooks import stop_hook
        with patch("sys.stdin", io.StringIO("not json")), \
             patch("sys.stdout", new_callable=io.StringIO) as out:
            stop_hook.main()
        self.assertEqual(json.loads(out.getvalue()), {})


class TestViewFileRouting(unittest.TestCase):
    def test_view_file_goes_through_read_pipeline(self):
        from hooks.pre_tool_use import main as hook_main
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            with tempfile.NamedTemporaryFile("w+", delete=False, suffix=".py") as f:
                for i in range(300):
                    f.write(f"def fn_{i}():\n    return {i}\n")
                path = f.name

            payload = {
                "toolCall": {"name": "view_file", "args": {"Path": path}},
                "conversationId": "view_file_sess",
            }
            with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                hook_main()
                res = json.loads(out.getvalue())

            self.assertEqual(res["decision"], "allow")
            tracker = MetricsTracker(db_path=os.path.join(tmp, "metrics.db"))
            types = {e.get("event_type") for e in tracker.get_recent_events(limit=20)}
            self.assertTrue(
                types & {"AST_SKELETON", "TOOL_READ", "GRAPH_SKELETON"},
                f"view_file did not hit the read pipeline; events: {types}",
            )
            if os.path.exists(path):
                os.remove(path)

    def test_view_file_filepath_key_gets_matching_overwrite(self):
        """The overwrite merge replaces top-level keys — the optimized content
        must arrive under the SAME argument key the agent sent ("FilePath"),
        not under a brand-new "Path" key."""
        from hooks.pre_tool_use import main as hook_main
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            with tempfile.NamedTemporaryFile("w+", delete=False, suffix=".py") as f:
                # One fat function: the skeleton (signature + folded body) is
                # much smaller than the raw file, so a skeleton branch fires.
                f.write("def big_fn():\n")
                for i in range(600):
                    f.write(f"    x = {i}  # filler body line\n")
                path = f.name

            payload = {
                "toolCall": {"name": "view_file", "args": {"FilePath": path}},
                "lastUserInput": "look at big_fn",
                "conversationId": "view_file_filepath_sess",
            }
            with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                hook_main()
                res = json.loads(out.getvalue())

            self.assertEqual(res["decision"], "allow")
            self.assertTrue(res.get("overwrite"), "expected a skeleton overwrite")
            self.assertIn("FilePath", res["overwrite"], "overwrite must reuse the agent's own key")
            self.assertNotIn("Path", res["overwrite"])
            if os.path.exists(path):
                os.remove(path)


class TestProtocolReminderFormat(unittest.TestCase):
    def test_guard_triggered_reminder_uses_system_message_not_ephemeral(self):
        """ephemeralMessage is deprecated by the hooks contract (converted to a
        hidden system message anyway) — reminders must be sent in the nested
        systemMessage form."""
        from hooks import pre_invocation
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            payload = {"lastUserInput": "x", "conversationId": "rem_fmt_sess", "invocationNum": 1}
            with patch("tokensafe.license_manager.LicenseManager.check_quota",
                       return_value={"is_quota_exceeded": False}), \
                 patch("tokensafe.metrics.MetricsTracker.get_last_events",
                       return_value={"GUARD_RAW_CODE_SEARCH": {"event_type": "GUARD_RAW_CODE_SEARCH"}}), \
                 patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                pre_invocation.main()
            data = json.loads(out.getvalue() or "{}")
            steps = data.get("injectSteps", [])
            self.assertTrue(steps, "guard-triggered reminder expected")
            self.assertTrue(any(
                "systemMessage" in s and "Mandatory Directives" in s["systemMessage"]["systemMessage"]
                for s in steps
            ))
            self.assertFalse(any("ephemeralMessage" in s for s in steps))

    def test_zcode_posttooluse_counts_host_tools_as_steps(self):
        from hooks import zcode_hook
        calls = []

        def _record(self, **kwargs):
            calls.append((kwargs.get("event_type"), (kwargs.get("details") or {}).get("tool")))
            return {}

        with patch("tokensafe.metrics.MetricsTracker.record_event", _record):
            zcode_hook.handle("PostToolUse", {
                "toolCall": {"name": "Bash", "input": {"command": "ls"}},
                "toolResponse": {"stdout": "ok", "exit_code": 0},
                "conversationId": "conv_hooks",
            })
            zcode_hook.handle("PostToolUse", {
                "toolCall": {"name": "mcp__tokensafe__scoped_search", "input": {"query": "x"}},
                "toolResponse": {"content": "[]"},
                "conversationId": "conv_hooks",
            })
        self.assertIn(("HOST_TOOL_CALL", "Bash"), calls)
        self.assertNotIn("mcp__tokensafe__scoped_search",
                         [t for e, t in calls if e == "HOST_TOOL_CALL"])

    def test_zcode_tool_response_and_empty_model_fallback(self):
        from hooks import zcode_hook
        raw = "\n".join(f"ok line {i}" for i in range(40)) + "\n==== 40 passed in 0.10s ===="
        out = zcode_hook.handle("PostToolUse", {
            "toolCall": {"name": "Bash", "input": {"command": "pytest"}},
            "toolResponse": {"stdout": raw, "exit_code": 0},
            "conversationId": "zcode_camel_sess",
        })
        # The summary rides beside the real output: `decision: block` would
        # replace output the model never saw, which is censorship, not compaction.
        self.assertNotIn("decision", out)
        context = (out.get("hookSpecificOutput") or {}).get("additionalContext", "")
        self.assertIn("summarized", context)
        self.assertIn("PASS: 40 passed in 0.10s", context)

        from hooks import pre_invocation
        prev = {k: os.environ.get(k) for k in ("TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH", "TOKENSAFE_TELEMETRY_DISABLED")}
        with tempfile.TemporaryDirectory() as tmp:
            _fresh_env(tmp)
            try:
                payload = {
                    "lastUserInput": "please compress this long-winded prompt for me right now",
                    "conversationId": "no_model_sess",
                    "invocationNum": 5,
                }
                with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                     patch("sys.stdout", new_callable=io.StringIO), \
                     patch("tokensafe.adapter_core.resolve_event_model", return_value=""), \
                     patch("hooks.pre_invocation.resolve_event_model", return_value=""):
                    pre_invocation.main()
                tracker = MetricsTracker(db_path=os.path.join(tmp, "metrics.db"))
                prompt_evs = [e for e in tracker.get_recent_events(limit=10) if e.get("event_type") == "PROMPT"]
                if prompt_evs:
                    self.assertEqual(_event_details(prompt_evs[0].get("details")).get("model"), "")
            finally:
                _restore_env(prev)


if __name__ == "__main__":
    unittest.main()
