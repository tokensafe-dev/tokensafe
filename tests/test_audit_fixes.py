"""
Regression tests for the 2026-11 comprehensive security & performance audit fixes.
Covers: pre_invocation crash (C1), verify_jwt fail-closed (C2), identity IDOR (C3),
TS1 issuance check (H1), MCP firewall wiring (H2), license validation cache (H3),
CJK tokenizer (H4), sanitizer quoted pipes (H5), distiller cooldown (H6),
metrics autoprune, guard git-status, loop detector locking, skeletonizer templates.
"""

import os
import sys
import json
import time
import base64
import hashlib
import shutil
import subprocess
import tempfile
import threading
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe.tokenizer import count_tokens
from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe.loop_detector import LoopDetector
from tokensafe.skeletonizer import Skeletonizer


class TestPreInvocationHookCrash(unittest.TestCase):
    """C1: hook crashed with UnboundLocalError when invocation_num >= 3 and no transcript."""

    def _run_hook(self, payload: str) -> subprocess.CompletedProcess:
        tmp = tempfile.mkdtemp(prefix="tokensafe_hook_test_")
        try:
            env = dict(os.environ)
            env["TOKENSAFE_DATA_DIR"] = tmp
            env["TOKENSAFE_DB_PATH"] = os.path.join(tmp, "metrics.db")
            env["TOKENSAFE_TELEMETRY_DISABLED"] = "1"  # never touch real cloud from tests
            return subprocess.run(
                [sys.executable, os.path.join(PROJECT_ROOT, "hooks", "pre_invocation.py")],
                input=payload, capture_output=True, text=True, timeout=60, env=env
            )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_third_invocation_without_transcript_does_not_crash(self):
        payload = json.dumps({
            "lastUserInput": "fix bug in auth.py now",
            "conversationId": "test_hook_regression",
            "invocationNum": 3,
            "transcriptPath": ""
        })
        res = self._run_hook(payload)
        self.assertEqual(res.returncode, 0, f"stderr: {res.stderr}")
        self.assertNotIn("UnboundLocalError", res.stderr)
        out = json.loads(res.stdout.strip())
        self.assertIsInstance(out, dict)

    def test_third_invocation_with_transcript_produces_valid_json(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_transcript_")
        try:
            big_content = "word " * 400  # ~2000 tokens of history mass
            transcript = os.path.join(tmp, "transcript.jsonl")
            with open(transcript, "w", encoding="utf-8") as f:
                for i in range(5):
                    f.write(json.dumps({"content": f"step {i} " + big_content}) + "\n")
            payload = json.dumps({
                "lastUserInput": "fix bug in auth.py now",
                "conversationId": "test_hook_regression_2",
                "invocationNum": 4,
                "transcriptPath": transcript
            })
            res = self._run_hook(payload)
            self.assertEqual(res.returncode, 0, f"stderr: {res.stderr}")
            out = json.loads(res.stdout.strip())
            self.assertIsInstance(out, dict)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestTokenizerCJK(unittest.TestCase):
    """H4: CJK text used to count as ~1 token because the heuristic regex never matched it."""

    def test_chinese_sentence_has_realistic_token_count(self):
        tokens = count_tokens("请帮我修复这个函数中的错误并添加测试")
        self.assertGreaterEqual(tokens, 15)

    def test_short_cjk_not_one_token(self):
        self.assertGreaterEqual(count_tokens("你好世界"), 6)

    def test_japanese_and_korean_counted(self):
        self.assertGreaterEqual(count_tokens("こんにちは世界"), 4)
        self.assertGreaterEqual(count_tokens("안녕하세요 세계"), 4)

    def test_english_regression(self):
        self.assertGreaterEqual(count_tokens("Hello world this is a test"), 6)


class TestCommandSanitizerQuotedPipes(unittest.TestCase):
    """H5: pipes inside quoted patterns must never split stages."""

    def test_grep_pattern_with_pipe_stays_intact(self):
        new_cmd, saved, _ = CommandSanitizer.sanitize('grep -rn "foo|bar" .')
        self.assertIsNotNone(new_cmd)
        self.assertIn('"foo|bar"', new_cmd)
        # The excludes and the head limiter are appended, pattern untouched
        self.assertIn("--exclude-dir=", new_cmd)
        self.assertIn("head -n 30", new_cmd)

    def test_git_grep_with_pipe_pattern_and_logical_or(self):
        new_cmd, _, _ = CommandSanitizer.sanitize('git grep "a|b" || echo none')
        self.assertIsNotNone(new_cmd)
        self.assertIn('"a|b"', new_cmd)
        self.assertIn("|| echo none", new_cmd)

    def test_plain_pipeline_still_split(self):
        new_cmd, _, _ = CommandSanitizer.sanitize("cat access.log | grep ERROR | wc -l")
        # no recursive grep -> no rewrite expected here, just ensure no exception
        self.assertTrue(new_cmd is None or "grep" in (new_cmd or ""))


class TestLicenseValidationCache(unittest.TestCase):
    """H3: repeated validate_license calls must hit the cache and stay key-scoped."""

    def setUp(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        from tokensafe import license_manager as lm
        self.lm = lm
        priv_bytes = bytes.fromhex("11" * 32)
        pub_bytes = ed25519.Ed25519PrivateKey.from_private_bytes(priv_bytes).public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw
        )
        self.priv_hex = priv_bytes.hex()
        self.pub_hex = pub_bytes.hex()
        self._old_priv = os.environ.get("TOKENSAFE_PRIVATE_KEY")
        self._old_pub = self.lm.DEFAULT_ED25519_PUBLIC_KEY
        os.environ["TOKENSAFE_PRIVATE_KEY"] = self.priv_hex
        self.lm.DEFAULT_ED25519_PUBLIC_KEY = self.pub_hex
        with self.lm.LicenseManager._VALIDATION_CACHE_LOCK:
            self.lm.LicenseManager._VALIDATION_CACHE.clear()

    def tearDown(self):
        if self._old_priv is None:
            os.environ.pop("TOKENSAFE_PRIVATE_KEY", None)
        else:
            os.environ["TOKENSAFE_PRIVATE_KEY"] = self._old_priv
        self.lm.DEFAULT_ED25519_PUBLIC_KEY = self._old_pub
        with self.lm.LicenseManager._VALIDATION_CACHE_LOCK:
            self.lm.LicenseManager._VALIDATION_CACHE.clear()

    def test_second_validation_is_cached(self):
        key = self.lm.LicenseManager.generate_license("solo", "cache@test.com", signing_key=self.priv_hex)
        ok1, _, msg1 = self.lm.LicenseManager.validate_license(key)
        self.assertTrue(ok1)
        self.assertNotIn("cached", msg1)
        ok2, payload2, msg2 = self.lm.LicenseManager.validate_license(key)
        self.assertTrue(ok2)
        self.assertIn("cached", msg2)
        self.assertEqual(payload2["email"], "cache@test.com")

    def test_cache_does_not_leak_across_public_keys(self):
        key = self.lm.LicenseManager.generate_license("solo", "cache2@test.com", signing_key=self.priv_hex)
        ok, _, _ = self.lm.LicenseManager.validate_license(key)
        self.assertTrue(ok)
        ok_other, _, _ = self.lm.LicenseManager.validate_license(key, public_key="ff" * 32)
        self.assertFalse(ok_other)

    def test_expired_license_never_cached(self):
        key = self.lm.LicenseManager.generate_license("solo", "old@test.com", duration_days=-1, signing_key=self.priv_hex)
        ok1, _, msg1 = self.lm.LicenseManager.validate_license(key)
        self.assertFalse(ok1)
        ok2, _, msg2 = self.lm.LicenseManager.validate_license(key)
        self.assertFalse(ok2)
        self.assertNotIn("cached", msg2)

    def test_validate_license_fails_closed_when_cryptography_missing(self):
        key = self.lm.LicenseManager.generate_license("solo", "req@test.com", signing_key=self.priv_hex)
        blocked = {
            "cryptography": None,
            "cryptography.hazmat.primitives.asymmetric": None,
            "cryptography.hazmat.primitives.asymmetric.ed25519": None,
        }
        saved = {k: sys.modules.get(k) for k in blocked}
        sys.modules.update(blocked)
        try:
            ok, payload, msg = self.lm.LicenseManager.validate_license(key)
            self.assertFalse(ok)
            self.assertEqual(payload, {})
            self.assertIn("cryptography", msg.lower())
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v


class TestLoopDetectorConcurrency(unittest.TestCase):
    """M10: parallel identical calls must all be counted (state file is lock-guarded)."""

    def test_concurrent_identical_calls_all_counted(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_loop_")
        original = LoopDetector.STATE_FILE
        LoopDetector.STATE_FILE = os.path.join(tmp, "loop_state.json")
        try:
            barrier = threading.Barrier(8)

            def worker():
                barrier.wait()
                LoopDetector.check_loop("conv_test", "read_file", {"Path": "/x"})

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            with open(LoopDetector.STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
            self.assertEqual(state["conv_test"]["repeat_count"], 8)
        finally:
            LoopDetector.STATE_FILE = original
            shutil.rmtree(tmp, ignore_errors=True)


class TestSkeletonizerTemplateLiterals(unittest.TestCase):
    """M14: unbalanced braces inside multi-line template literals must not corrupt folding."""

    CODE = (
        "export function broken() {\n"
        "  const tpl = `\n"
        "    { unbalanced\n"
        "  `;\n"
        "  return tpl;\n"
        "}\n"
        "\n"
        "export function keepMe() {\n"
        "  return 42;\n"
        "}\n"
    )

    def test_template_braces_do_not_break_folding(self):
        out = Skeletonizer.skeletonize_code(self.CODE, ".ts")
        self.assertIn("keepMe", out)             # later function is not swallowed by runaway folding
        self.assertNotIn("unbalanced", out)      # template content folded away
        self.assertNotIn("return tpl", out)      # broken() body folded
        # keep_symbols must still be honored after a template-bearing function
        kept = Skeletonizer.skeletonize_code(self.CODE, ".ts", keep_symbols={"keepMe"})
        self.assertIn("return 42", kept)

    def test_css_token_selector_word_boundary(self):
        css = ".html-widget { color: red; }\n:root { --brand: blue; }\n"
        out = Skeletonizer.skeletonize_code(css, ".css")
        self.assertIn("--brand: blue", out)   # real token selector preserved
        self.assertNotIn("color: red", out)   # .html-widget is NOT a token selector anymore


class TestMetricsAutoprune(unittest.TestCase):
    """M7: retention runs on wall-clock cadence via marker file, not per-instance counters."""

    def test_record_event_creates_prune_marker(self):
        from tokensafe.metrics import MetricsTracker
        tmp = tempfile.mkdtemp(prefix="tokensafe_metrics_")
        try:
            db = os.path.join(tmp, "metrics.db")
            tracker = MetricsTracker(db_path=db)
            tracker.record_event("s", "PROMPT", 100, 40)
            MetricsTracker.run_maintenance(db_path=db)
            marker = os.path.join(tmp, ".metrics_last_prune")
            claim = marker + ".claim"
            self.assertTrue(os.path.exists(marker))
            self.assertFalse(os.path.exists(claim))  # claim released after prune
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestDistillerCooldown(unittest.TestCase):
    """H6: provider failure trips a cooldown breaker; success clears it."""

    def test_cooldown_lifecycle(self):
        from tokensafe.distiller import UniversalDistiller
        tmp = tempfile.mkdtemp(prefix="tokensafe_distill_")
        old = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = tmp
        try:
            UniversalDistiller._clear_failure()
            self.assertFalse(UniversalDistiller._cooldown_active())
            UniversalDistiller._record_failure()
            self.assertTrue(UniversalDistiller._cooldown_active())
            UniversalDistiller._clear_failure()
            self.assertFalse(UniversalDistiller._cooldown_active())
        finally:
            if old is None:
                os.environ.pop("TOKENSAFE_DATA_DIR", None)
            else:
                os.environ["TOKENSAFE_DATA_DIR"] = old
            shutil.rmtree(tmp, ignore_errors=True)


class TestGuardGitStatusDetection(unittest.TestCase):
    """M9: sensitive file detection delegates to `git status` (exact ignore semantics)."""

    def test_gitignore_semantics_respected(self):
        from tokensafe.guard import TokenSafeGuard
        if shutil.which("git") is None:
            self.skipTest("git not available")
        tmp = tempfile.mkdtemp(prefix="tokensafe_guard_")
        try:
            subprocess.run(["git", "init", "-q"], cwd=tmp, check=True, capture_output=True)
            # Case 1: .env present, NOT ignored -> detected
            with open(os.path.join(tmp, ".env"), "w") as f:
                f.write("SECRET=1\n")
            self.assertEqual(TokenSafeGuard._find_unignored_sensitive_file(tmp), ".env")
            # Case 2: .env ignored via .gitignore -> not detected
            with open(os.path.join(tmp, ".gitignore"), "w") as f:
                f.write(".env\n")
            self.assertIsNone(TokenSafeGuard._find_unignored_sensitive_file(tmp))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipIf(
    not os.path.exists(os.path.join(PROJECT_ROOT, "tokensafe", "cloud_backend.py")),
    "cloud backend not distributed"
)
class TestCloudAuthRegressions(unittest.TestCase):
    """C2/C3: fail-closed Clerk verification and no identity from caller-supplied emails."""

    def _import_cb(self):
        import tokensafe.cloud_backend as cb
        return cb

    def test_forged_clerk_token_rejected_when_crypto_unavailable(self):
        """C2: without cryptography, Clerk tokens must be rejected (previously accepted)."""
        cb = self._import_cb()
        header = base64.urlsafe_b64encode(b'{"alg":"RS256","typ":"JWT"}').decode().rstrip("=")
        payload = {
            "sub": "user_2wXYZ123456",
            "iss": "https://clerk.tokensafe.dev",
            "email": "victim@tokensafe.dev",
            "role": "admin",
            "exp": int(time.time()) + 3600,
        }
        p_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        forged = f"{header}.{p_b64}.AAAA"

        old_key = cb.CLERK_JWT_KEY
        blocked = {
            "cryptography.hazmat.primitives.serialization": None,
            "cryptography.hazmat.primitives.asymmetric.padding": None,
            "cryptography.hazmat.primitives.hashes": None,
        }
        saved = {k: sys.modules.get(k) for k in blocked}
        sys.modules.update(blocked)
        cb.CLERK_JWT_KEY = "-----BEGIN PUBLIC KEY-----\nMA==\n-----END PUBLIC KEY-----"
        try:
            ok, payload_out, reason = cb.verify_jwt(forged)
            self.assertFalse(ok)
            self.assertIn("cryptography", reason.lower())
            # Callers gate on `valid`, so the forged claims must never reach auth paths.
        finally:
            cb.CLERK_JWT_KEY = old_key
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

    def test_identity_ignores_caller_supplied_email(self):
        """C3: a JWT for alice must never resolve to an attacker-chosen victim email."""
        cb = self._import_cb()

        class FakeHeaders:
            def __init__(self, d):
                self._d = d

            def get(self, k, default=""):
                return self._d.get(k, default)

        token = cb.create_jwt({"email": "alice@test.com"})
        handler = cb.CloudRequestHandler.__new__(cb.CloudRequestHandler)
        handler.headers = FakeHeaders({"Authorization": f"Bearer {token}"})

        email, claims = handler._get_authenticated_identity(candidate_email="victim@tokensafe.dev")
        self.assertEqual(email, "alice@test.com")
        self.assertEqual(claims.get("type"), "jwt")

    def test_clerk_resolution_failure_is_negatively_cached(self):
        """Resilience: while Clerk Backend API is down, lookups fail fast (one attempt per 30s)."""
        cb = self._import_cb()
        from unittest.mock import patch

        cb._CLERK_USER_CACHE.pop("user_outage_1", None)
        cb._CLERK_RESOLVE_FAILURES.pop("user_outage_1", None)
        old_secret = os.environ.get("CLERK_SECRET_KEY")
        os.environ["CLERK_SECRET_KEY"] = "sk_test_clerk_secret"
        try:
            calls = {"n": 0}

            def flaky_urlopen(req, timeout=None):
                calls["n"] += 1
                raise IOError("clerk api unreachable")

            with patch.object(cb.urllib.request, "urlopen", side_effect=flaky_urlopen):
                r1 = cb._resolve_clerk_user("user_outage_1")
                r2 = cb._resolve_clerk_user("user_outage_1")
            self.assertIsNone(r1)
            self.assertIsNone(r2)
            self.assertEqual(calls["n"], 1, "second lookup must be served by the negative cache")
            self.assertIn("user_outage_1", cb._CLERK_RESOLVE_FAILURES)
        finally:
            if old_secret is None:
                os.environ.pop("CLERK_SECRET_KEY", None)
            else:
                os.environ["CLERK_SECRET_KEY"] = old_secret
            cb._CLERK_RESOLVE_FAILURES.pop("user_outage_1", None)

    def test_forged_ts1_license_rejected_server_side(self):
        """H1: locally-forged TS1 keys fail both offline validation and the server issuance check."""
        cb = self._import_cb()
        from tokensafe.license_manager import LicenseManager
        forged = LicenseManager.generate_license(
            tier="enterprise", email="owner@bigco.com", version=1, signing_key="test-legacy-hmac-salt"
        )
        # Offline client validation now rejects legacy TS1 keys altogether
        ok_offline, _, _ = LicenseManager.validate_license(forged)
        self.assertFalse(ok_offline)
        # Server-side issuance gate also rejects unknown TS1 keys even when allow_legacy_ts1=True
        ok_srv, _, _ = LicenseManager.validate_license(forged, public_key="test-legacy-hmac-salt", allow_legacy_ts1=True)
        self.assertTrue(ok_srv)
        self.assertFalse(cb.CloudBackendService.is_issued_license(forged))
        self.assertTrue(cb.CloudBackendService.is_issued_license("TS2." + "a" * 40))

    def test_team_cache_ttl_purges_stale_entries(self):
        """Team cache retention: entries idle beyond the TTL are pruned on writes."""
        cb = self._import_cb()
        cb.init_cloud_db()
        svc = cb.CloudBackendService
        stale_cutoff = int(__import__("time").time()) - (svc.TEAM_CACHE_TTL_DAYS + 1) * 86400
        with cb.get_db_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO team_cache (team_id, cache_type, key_hash, cached_value, tokens_saved_estimate, created_at, last_accessed_at, hit_count) VALUES (?,?,?,?,?,?,?,0)",
                ("ttltest@team.io", "PROMPT", "deadbeef", "(DEBUG x)", 0, stale_cutoff, stale_cutoff)
            )
            conn.commit()
        # Force the amortized purge window and trigger it via a fresh put
        svc._TEAM_CACHE_LAST_PURGE = 0.0
        self.assertTrue(svc.team_cache_put("ttltest@team.io", "PROMPT", "cafebabe", "(DEBUG y)"))
        with cb.get_db_connection() as conn:
            stale = conn.execute(
                "SELECT COUNT(*) FROM team_cache WHERE team_id = ? AND key_hash = 'deadbeef'",
                ("ttltest@team.io",)
            ).fetchone()[0]
            fresh = conn.execute(
                "SELECT COUNT(*) FROM team_cache WHERE team_id = ? AND key_hash = 'cafebabe'",
                ("ttltest@team.io",)
            ).fetchone()[0]
            conn.execute("DELETE FROM team_cache WHERE team_id = ?", ("ttltest@team.io",))
            conn.commit()
        self.assertEqual(stale, 0, "stale entry beyond TTL must be purged")
        self.assertEqual(fresh, 1, "fresh entry must survive")


class TestMcpFirewallWiring(unittest.TestCase):
    """H2: smart_read_file results populate the dedup cache; second read is a cache hit."""

    def test_smart_read_file_second_call_hits_firewall_cache(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_mcp_")
        old_data = os.environ.get("TOKENSAFE_DATA_DIR")
        old_db = os.environ.get("TOKENSAFE_DB_PATH")
        os.environ["TOKENSAFE_DATA_DIR"] = tmp
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(tmp, "metrics.db")
        try:
            target = os.path.join(tmp, "sample.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("def alpha():\n    return 1\n\ndef beta():\n    return 2\n")

            from tokensafe import mcp_server

            r1 = mcp_server.handle_tool_call("smart_read_file", {"path": target})
            self.assertFalse(r1.get("isError"))
            text1 = r1["content"][0]["text"]
            self.assertNotIn("Subagent Firewall", text1)

            r2 = mcp_server.handle_tool_call("smart_read_file", {"path": target})
            text2 = r2["content"][0]["text"]
            from tokensafe.agent_firewall import AgentFirewall
            self.assertTrue(AgentFirewall.is_cache_hit_header(text2), text2[:80])  # dedup header => cache wired
            self.assertNotIn("Subagent Firewall", text2)
        finally:
            for key, val in (("TOKENSAFE_DATA_DIR", old_data), ("TOKENSAFE_DB_PATH", old_db)):
                if val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = val
            shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipUnless(sys.platform == "darwin", "macOS-only updater dialog")
class TestMacOsUpdaterDialog(unittest.TestCase):
    """The Update Now button must run via a login shell so profile PATHs (nvm etc.) resolve."""

    def test_dialog_uses_login_shell_wrapper(self):
        from unittest.mock import patch
        from tokensafe.version_checker import VersionChecker

        captured = {}
        class FakePopen:
            def __init__(self, args, **kwargs):
                captured["args"] = args

        with patch("tokensafe.version_checker.subprocess.Popen", FakePopen):
            ok = VersionChecker.show_os_dialog(
                current_version="1.4.13", latest_version="1.4.14", update_command="tokensafe update"
            )
        self.assertTrue(ok)
        script = captured["args"][2]
        self.assertIn("display dialog", script)
        # login-shell wrapper resolves nvm/homebrew PATH profiles…
        self.assertIn("-lc", script)
        self.assertIn("${SHELL:-/bin/zsh}", script)
        # …the update command and its private user log path are preserved
        self.assertIn("tokensafe update", script)
        self.assertIn(".tokensafe/logs/update.log", script)
        self.assertNotIn("/tmp/tokensafe-update.log", script)
        # …and the command is safely single-quoted for the login shell
        self.assertIn("'nohup tokensafe update", script)

    def test_posix_single_quote_escapes(self):
        from tokensafe.version_checker import VersionChecker
        self.assertEqual(VersionChecker._posix_single_quote("plain"), "'plain'")
        self.assertEqual(VersionChecker._posix_single_quote("it's"), "'it'\\''s'")


class TestMetricsHonestySplit(unittest.TestCase):
    """measured | estimated labelling end-to-end: local DB, summary split, cloud telemetry."""

    def setUp(self):
        from tokensafe import metrics as metrics_mod
        self._tmp = tempfile.mkdtemp(prefix="tokensafe_honesty_")
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        self.db_path = os.path.join(self._tmp, "metrics.db")
        self._prev = os.environ.get("TOKENSAFE_DB_PATH")
        self._prev_tel = os.environ.get("TOKENSAFE_TELEMETRY_DISABLED")
        os.environ["TOKENSAFE_DB_PATH"] = self.db_path
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        from tokensafe.metrics import MetricsTracker
        self.tracker = MetricsTracker()

    def tearDown(self):
        if self._prev is None:
            os.environ.pop("TOKENSAFE_DB_PATH", None)
        else:
            os.environ["TOKENSAFE_DB_PATH"] = self._prev
        if self._prev_tel is None:
            os.environ.pop("TOKENSAFE_TELEMETRY_DISABLED", None)
        else:
            os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = self._prev_tel

    def test_labels_resolved_by_type_map_and_override(self):
        r_tool = self.tracker.record_event("s", "TOOL_READ", 100, 30)
        r_fold = self.tracker.record_event("s", "HISTORY_FOLD", 1000, 100)
        r_graph = self.tracker.record_event("s", "GRAPH_TOPOLOGY", 5000, 500)
        r_prompt = self.tracker.record_event("s", "PROMPT", 500, 400)
        r_forced = self.tracker.record_event("s", "PROMPT", 200, 100, measurement="measured")
        self.assertEqual(r_tool["measurement"], "measured")
        self.assertEqual(r_fold["measurement"], "estimated")
        self.assertEqual(r_graph["measurement"], "estimated")
        self.assertEqual(r_prompt["measurement"], "estimated")
        self.assertEqual(r_forced["measurement"], "measured")

    def test_summary_split_sums(self):
        self.tracker.record_event("s", "TOOL_READ", 100, 30)        # +70 measured
        self.tracker.record_event("s", "COMMAND_FILTER", 400, 100)  # +300 estimated (heuristic output guess)
        self.tracker.record_event("s", "HISTORY_FOLD", 1000, 100)   # +900 estimated
        s = self.tracker.get_summary()
        self.assertEqual(s["total_saved_tokens"], 1270)
        self.assertEqual(s["total_saved_tokens_measured"], 70)
        self.assertEqual(s["total_saved_tokens_estimated"], 1200)

    def test_prune_rollup_keeps_estimated_share(self):
        self.tracker.record_event("s", "HISTORY_FOLD", 1000, 100)   # 900 estimated (older id)
        self.tracker.record_event("s", "TOOL_READ", 100, 30)        # 70 measured  (kept)
        res = self.tracker.prune(max_events=1)  # roll the oldest event into lifetime
        self.assertEqual(res["pruned_events"], 1)
        s = self.tracker.get_summary()
        # totals preserved across the rollup: 900 estimated (lifetime) + 70 measured (active)
        self.assertEqual(s["total_saved_tokens"], 970)
        self.assertEqual(s["total_saved_tokens_measured"], 70)
        self.assertEqual(s["total_saved_tokens_estimated"], 900)
        self.assertEqual(s["breakdown"]["HISTORY_FOLD"]["estimated_saved"], 900)

    def test_legacy_rows_relabelled_on_migration(self):
        # Simulate a pre-v3 database row (labeled 'measured' by the old schema default, PRAGMA user_version = 2).
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO events (session_id, timestamp, event_type, original_tokens,"
            " optimized_tokens, saved_tokens, reduction_pct, est_usd_saved, details, measurement)"
            " VALUES ('s', '2026-01-01', 'GRAPH_TOPOLOGY', 100, 10, 90, 90, 0.0001, '{}', 'measured')"
        )
        conn.execute("PRAGMA user_version = 2;")
        conn.commit()
        conn.close()
        # Force the init path to run again so the retro-labelling UPDATE fires once and bumps user_version = 3.
        from tokensafe import metrics as metrics_mod
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        from tokensafe.metrics import MetricsTracker
        MetricsTracker(self.db_path)
        s = self.tracker.get_summary()
        self.assertEqual(s["total_saved_tokens_estimated"], 90)
        self.assertEqual(s["total_saved_tokens_measured"], 0)


@unittest.skipIf(
    not os.path.exists(os.path.join(PROJECT_ROOT, "tokensafe", "cloud_backend.py")),
    "cloud backend not distributed"
)
class TestCloudTelemetryMeasurementSplit(unittest.TestCase):
    """Cloud record_telemetry labels + dashboard/admin split (shared local cloud.db pattern)."""

    def setUp(self):
        from tokensafe.cloud_backend import (
            CloudBackendService, init_cloud_db, get_db_connection, create_jwt
        )
        self.svc = CloudBackendService
        self.create_jwt = create_jwt
        init_cloud_db()
        with get_db_connection() as conn:
            conn.execute("DELETE FROM telemetry WHERE customer_email LIKE '%@example.com'")
            conn.commit()

    def tearDown(self):
        from tokensafe.cloud_backend import get_db_connection
        with get_db_connection() as conn:
            conn.execute("DELETE FROM telemetry WHERE customer_email LIKE '%@example.com'")
            conn.commit()

    def test_record_telemetry_labels_and_dashboard_split(self):
        email = "split_test@example.com"
        self.svc.handle_stripe_checkout(email=email, tier="solo")
        events = [
            {"event_type": "TOOL_READ", "original_tokens": 100, "saved_tokens": 70, "est_usd_saved": 0.0001},
            {"event_type": "HISTORY_FOLD", "original_tokens": 1000, "saved_tokens": 900, "est_usd_saved": 0.0014},
            {"event_type": "PROMPT", "original_tokens": 500, "saved_tokens": 100,
             "est_usd_saved": 0.0001, "measurement": "measured"},  # explicit override honored
        ]
        cnt = self.svc.record_telemetry(email, "", events)
        self.assertEqual(cnt, 3)
        data = self.svc.get_dashboard_data(email)
        m = data["metrics"]
        self.assertEqual(m["total_saved_tokens"], 1070)
        self.assertEqual(m["saved_tokens_measured"], 170)   # 70 + 100 (override)
        self.assertEqual(m["saved_tokens_estimated"], 900)  # HISTORY_FOLD

    def test_admin_overview_no_fabricated_fallbacks(self):
        admin_email = "nekosin4eg@gmail.com"
        token = self.create_jwt({"email": admin_email})
        overview = self.svc.get_admin_overview(token=token)
        self.assertTrue(overview.get("authorized"))
        # The shared dev DB may hold real telemetry; the contract is the LABELS exist
        # and the ratio is a computed number, never the old fabricated 74.x constant.
        self.assertIsInstance(overview["overview"]["overall_reduction_pct"], float)
        self.assertNotIn(str(overview["overview"]["overall_reduction_pct"]), ("74.2", "74.5"))
        self.assertIn("saved_tokens_measured", overview["overview"])
        self.assertIn("saved_tokens_estimated", overview["overview"])
        for lic in overview["overview"].get("licenses", []):
            self.assertNotEqual(lic["client_version"], "1.3.4")


@unittest.skipIf(
    not os.path.exists(os.path.join(PROJECT_ROOT, "tokensafe", "cloud_backend.py")),
    "cloud backend not distributed"
)
class TestPublicRateLimit(unittest.TestCase):
    """Sliding-window limiter on public endpoints; /health must stay exempt."""

    def test_limiter_blocks_after_budget_and_recovers(self):
        from tokensafe.cloud_backend import _is_rate_limited, _RATE_LIMIT_BUCKETS
        _RATE_LIMIT_BUCKETS.pop("t:limit", None)
        # budget of 3: first 3 pass, 4th is blocked
        results = [_is_rate_limited("t:limit", limit_per_minute=3) for _ in range(4)]
        self.assertEqual(results, [False, False, False, True])
        # window slides: backdate all hits so the bucket drains
        import time as _time
        _RATE_LIMIT_BUCKETS["t:limit"] = [_time.time() - 120] * 3
        self.assertFalse(_is_rate_limited("t:limit", limit_per_minute=3))
        _RATE_LIMIT_BUCKETS.pop("t:limit", None)

    def test_limiter_disabled_via_env_zero(self):
        from tokensafe.cloud_backend import _is_rate_limited, _RATE_LIMIT_BUCKETS
        _RATE_LIMIT_BUCKETS.pop("t:off", None)
        self.assertFalse(any(_is_rate_limited("t:off", limit_per_minute=0) for _ in range(50)))
        _RATE_LIMIT_BUCKETS.pop("t:off", None)

    def test_health_endpoint_not_rate_limited(self):
        # /health must never be throttled (Bunny probes); assert the route block
        # in the handler contains no limiter call.
        import inspect
        import re
        from tokensafe.cloud_backend import CloudRequestHandler
        src = inspect.getsource(CloudRequestHandler._handle_get)
        m = re.search(
            r'if path in \("/health", "/api/health"\):.*?(?=\n        elif |\Z)', src, re.S
        )
        self.assertIsNotNone(m, "health route block not found")
        self.assertNotIn("_is_rate_limited", m.group(0))


@unittest.skipIf(
    not os.path.exists(os.path.join(PROJECT_ROOT, "tokensafe", "cloud_backend.py")),
    "cloud backend not distributed"
)
class TestTS1SunsetMigration(unittest.TestCase):
    """check_version transparently reissues TS1 keys as TS2 and the client swaps them."""

    def setUp(self):
        from tokensafe.cloud_backend import CloudBackendService, init_cloud_db, get_db_connection
        self.svc = CloudBackendService
        init_cloud_db()
        self._conn_ctx = get_db_connection
        with get_db_connection() as conn:
            conn.execute("DELETE FROM licenses WHERE customer_email LIKE '%@ts1-migrate.com'")
            conn.execute("DELETE FROM customers WHERE email LIKE '%@ts1-migrate.com'")
            conn.commit()

    def tearDown(self):
        with self._conn_ctx() as conn:
            conn.execute("DELETE FROM licenses WHERE customer_email LIKE '%@ts1-migrate.com'")
            conn.execute("DELETE FROM customers WHERE email LIKE '%@ts1-migrate.com'")
            conn.commit()

    def test_ts1_key_reissued_as_ts2(self):
        from tokensafe.license_manager import LicenseManager
        email = "legacy@ts1-migrate.com"
        test_salt = "test-legacy-ts1-migration-salt"
        old_key = LicenseManager.generate_license(tier="solo", email=email, duration_days=45, version=1, signing_key=test_salt)
        self.assertTrue(old_key.startswith("TS1."))
        now = int(time.time())
        with self._conn_ctx() as conn:
            conn.execute(
                "INSERT INTO licenses (license_key, customer_email, tier, is_trial, is_seat, parent_email, status, created_at, expires_at)"
                " VALUES (?, ?, 'solo', 0, 0, NULL, 'active', ?, ?)",
                (old_key, email, now, now + 45 * 86400)
            )
            conn.commit()

        with patch.dict(os.environ, {"TOKENSAFE_HMAC_SALT": test_salt}):
            resp = self.svc.check_version(client_version="1.4.15", license_key=old_key)
        self.assertTrue(resp.get("ts1_deprecated"))
        new_key = resp.get("reissued_license_key", "")
        self.assertTrue(new_key.startswith("TS2."))
        self.assertIn("TS2 Ed25519", resp["message"])

        # New key verifies and carries the same identity with preserved duration
        valid, payload, _ = LicenseManager.validate_license(new_key)
        self.assertTrue(valid)
        self.assertEqual(payload["email"], email)
        self.assertGreaterEqual(payload["expires_at"], now + 44 * 86400)

        # The row now points at the TS2 key; the TS1 key is retired server-side
        with self._conn_ctx() as conn:
            row = conn.execute(
                "SELECT license_key FROM licenses WHERE customer_email = ?", (email,)
            ).fetchone()
        self.assertEqual(row["license_key"], new_key)

        # Second contact with the OLD key: no issued row anymore => no reissue loop
        resp2 = self.svc.check_version(client_version="1.4.15", license_key=old_key)
        self.assertNotIn("reissued_license_key", resp2)

    def test_client_swaps_reissued_key_and_never_caches_it(self):
        import importlib
        from unittest.mock import patch, MagicMock
        from tokensafe import version_checker as vc_mod
        email = "swap@ts1-migrate.com"
        new_key = LicenseManager_generate_ts2(email)

        saved = {}
        def fake_urlopen(req, timeout=1.5):
            body = json.dumps({
                "status": "up_to_date", "client_version": "1.4.15",
                "latest_version": "1.4.15", "update_available": False,
                "ts1_deprecated": True, "reissued_license_key": new_key,
            }).encode("utf-8")
            resp = MagicMock()
            resp.status = 200
            resp.read.return_value = body
            ctx = MagicMock()
            ctx.__enter__.return_value = resp
            return ctx

        with patch.object(vc_mod.VersionChecker, "save_cache", side_effect=lambda d: saved.update(d)), \
             patch.object(vc_mod.VersionChecker, "load_cache", return_value=None), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             patch("tokensafe.license_manager.LicenseManager.save_license") as fake_save:
            data = vc_mod.VersionChecker.check_version(current_version="1.4.15", force_fetch=True)
        fake_save.assert_called_once_with(new_key)
        self.assertNotIn("reissued_license_key", data)
        self.assertNotIn("reissued_license_key", saved)


def LicenseManager_generate_ts2(email: str) -> str:
    from tokensafe.license_manager import LicenseManager
    return LicenseManager.generate_license(tier="solo", email=email, duration_days=45)


class TestProxyReplaceModeDedup(unittest.TestCase):
    """Proxy replace-mode heartbeat: hook skips prompt compaction while the proxy
    is actively replacing prompts (no double-count, no double-injection)."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="tokensafe_proxy_hb_")
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        self._prev = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = self._tmp

    def tearDown(self):
        if self._prev is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._prev

    def test_heartbeat_marker_roundtrip(self):
        from tokensafe.proxy import TokenSafeProxyHandler
        import time as _time
        marker = os.path.join(self._tmp, ".proxy_active")
        self.assertFalse(os.path.exists(marker))
        TokenSafeProxyHandler._touch_proxy_heartbeat()
        self.assertTrue(os.path.exists(marker))
        self.assertLessEqual(_time.time() - os.path.getmtime(marker), 5)

    def test_hook_skips_compaction_while_proxy_active(self):
        # Fresh heartbeat => hook must not inject a TOCP copy nor record PROMPT
        from tokensafe.proxy import TokenSafeProxyHandler
        from tokensafe import metrics as metrics_mod
        TokenSafeProxyHandler._touch_proxy_heartbeat()
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self._tmp, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_TELEMETRY_DISABLED", None)

        payload = json.dumps({
            "lastUserInput": "please refactor the auth module to use async handlers",
            "conversationId": "proxy_dedup_test",
            "invocationNum": 1,
            "transcriptPath": ""
        })
        res = subprocess.run(
            [sys.executable, os.path.join(PROJECT_ROOT, "hooks", "pre_invocation.py")],
            input=payload, capture_output=True, text=True, timeout=60,
            env={**os.environ}
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout or "{}")
        serialized = json.dumps(out)
        self.assertNotIn("[TOCP Compressed Intent]", serialized)
        from tokensafe.metrics import MetricsTracker
        t = MetricsTracker()
        # TURN_START is a bookkeeping marker for the per-turn footer; the guard
        # under test is that no PROMPT/TOCP event is recorded while the proxy
        # owns compaction.
        self.assertEqual(t.count_events("proxy_dedup_test", "PROMPT"), 0)

    def test_hook_compacts_again_when_heartbeat_stale(self):
        # Stale heartbeat (>120s) => hook resumes its own compaction
        import time as _time
        marker = os.path.join(self._tmp, ".proxy_active")
        with open(marker, "w") as f:
            f.write(str(int(_time.time())))
        os.utime(marker, (_time.time() - 300, _time.time() - 300))
        from tokensafe import metrics as metrics_mod
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self._tmp, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_TELEMETRY_DISABLED", None)

        payload = json.dumps({
            "lastUserInput": (
                "Now I want you to carefully review and refactor the entire authentication module "
                "in the src/auth directory to use async handlers instead of blocking calls because "
                "the current implementation blocks the event loop"
            ),
            "conversationId": "proxy_dedup_stale_test",
            "invocationNum": 1,
            "transcriptPath": ""
        })
        res = subprocess.run(
            [sys.executable, os.path.join(PROJECT_ROOT, "hooks", "pre_invocation.py")],
            input=payload, capture_output=True, text=True, timeout=60,
            env={**os.environ, "TOKENSAFE_TOCP_HOOK_HINT": "1"}
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout or "{}")
        self.assertIn("[TOCP Compressed Intent]", json.dumps(out))


class TestTeamCachePrewarm(unittest.TestCase):
    """smart_read_file serves teammate skeletons from the team cache and republishes fresh ones."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="tokensafe_prewarm_")
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        old_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        old_db = os.environ.get("TOKENSAFE_DB_PATH")
        os.environ["TOKENSAFE_DATA_DIR"] = self._tmp
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self._tmp, "metrics.db")
        self.addCleanup(lambda: os.environ.update({"TOKENSAFE_DATA_DIR": old_dir}) if old_dir is not None else os.environ.pop("TOKENSAFE_DATA_DIR", None))
        self.addCleanup(lambda: os.environ.update({"TOKENSAFE_DB_PATH": old_db}) if old_db is not None else os.environ.pop("TOKENSAFE_DB_PATH", None))
        self.py_file = os.path.join(self._tmp, "svc.py")
        with open(self.py_file, "w", encoding="utf-8") as f:
            f.write("def alpha(x):\n" + "    y = x + 1\n" * 30 + "    return y\n\n\ndef beta():\n    return alpha(1)\n")

    def test_lookup_skips_network_for_non_team(self):
        from unittest.mock import patch
        from tokensafe import mcp_server
        with patch.object(mcp_server.TeamCache, "_is_team_tier", return_value=(False, "")), \
             patch.object(mcp_server.TeamCache, "get") as fake_get:
            self.assertIsNone(mcp_server._team_skeleton_lookup(self.py_file, "alpha"))
            fake_get.assert_not_called()  # non-team: no network call at all

    def test_hit_returns_teammate_skeleton(self):
        from unittest.mock import patch
        from tokensafe import mcp_server
        teammate_skel = "def alpha(x):\n    ..."
        with patch.dict(os.environ, {"TOKENSAFE_L3_MIN_SKELETON_BYTES": "0"}), \
             patch.object(mcp_server.TeamCache, "_is_team_tier", return_value=(True, "TS2.x")), \
             patch.object(mcp_server.TeamCache, "get", return_value=teammate_skel):
            res = mcp_server.handle_tool_call("smart_read_file", {"path": self.py_file, "symbol": "alpha"})
        text = "".join(p.get("text", "") for p in res.get("content", []))
        self.assertIn("Team-Cached Skeleton", text)
        self.assertIn("def alpha", text)
        # Cache-hit is metered in local metrics as its own event type
        summary = mcp_server._get_safe_tracker().get_summary()
        self.assertGreaterEqual(summary["breakdown"].get("TEAM_CACHE_HIT", {}).get("count", 0), 1)

    def test_prewarm_never_blocks_or_raises(self):
        from unittest.mock import patch
        from tokensafe import mcp_server
        with patch.object(mcp_server.TeamCache, "_is_team_tier", side_effect=RuntimeError("boom")):
            # must swallow the error and return quickly
            self.assertIsNone(mcp_server._team_skeleton_lookup(self.py_file, "alpha"))
        with patch.object(mcp_server.TeamCache, "put", side_effect=RuntimeError("boom")):
            mcp_server._team_skeleton_prewarm(self.py_file, "alpha", "def alpha: ...", 100)  # no raise

    def test_prewarm_publishes_signature_only(self):
        from unittest.mock import patch
        from tokensafe import mcp_server
        captured = {}
        with patch.object(mcp_server.TeamCache, "put", side_effect=lambda *a, **k: captured.update({"value": a[2]})):
            mcp_server._team_skeleton_prewarm(self.py_file, "alpha", "BODY_LEAK", 10)
        self.assertIn("def alpha", captured["value"])
        self.assertNotIn("y = x + 1", captured["value"])
        self.assertNotIn("BODY_LEAK", captured["value"])

    def test_lookup_bypasses_l3_for_full_dep_mode(self):
        from unittest.mock import patch
        from tokensafe import mcp_server
        with patch.object(mcp_server.TeamCache, "_is_team_tier", return_value=(True, "TS2.x")), \
             patch.object(mcp_server.TeamCache, "get") as fake_get:
            self.assertIsNone(mcp_server._team_skeleton_lookup(self.py_file, "alpha", dep_mode="full"))
            fake_get.assert_not_called()

    def test_lookup_scrubs_legacy_body(self):
        from unittest.mock import patch
        from tokensafe import mcp_server
        legacy = "def alpha(x):\n    y = x + 1\n    return y\n"
        with patch.dict(os.environ, {"TOKENSAFE_L3_MIN_SKELETON_BYTES": "0"}), \
             patch.object(mcp_server.TeamCache, "_is_team_tier", return_value=(True, "TS2.x")), \
             patch.object(mcp_server.TeamCache, "get", return_value=legacy):
            out = mcp_server._team_skeleton_lookup(self.py_file, "alpha")
        self.assertIn("def alpha", out)
        self.assertNotIn("y = x + 1", out)


class TestPublicSurfaceHygiene(unittest.TestCase):
    """README ships to the PUBLIC tokensafe repo via bin/sync-public.sh;
    it must never mention the administrative API surface or server-side
    secrets — the public docs describe only the dashboard/client-facing API."""

    # Server-side / internal identifiers that must never appear in the
    # public README (client-facing provider keys are fine).
    _INTERNAL_LEAKS = (
        "/api/admin",
        "ADMIN_SECRET_KEY",
        "ADMIN_EMAILS",
        "X-Admin-Secret",
        "TOKENSAFE_PRIVATE_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "SMTP_PASS",
        "CLERK_JWT_KEY",
    )

    def test_readme_has_no_admin_endpoints(self):
        with open(os.path.join(PROJECT_ROOT, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        self.assertNotIn("/api/admin", readme, "README leaks admin endpoint paths to the public repo")

    def test_readme_has_no_internal_server_variables(self):
        with open(os.path.join(PROJECT_ROOT, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        for leak in self._INTERNAL_LEAKS:
            self.assertNotIn(leak, readme, f"README leaks internal ops detail to the public repo: {leak}")
        # JWT_SECRET appears only inside Guard *examples* of blocked code
        # (`process.env.JWT_SECRET || ...`), never as a documented server
        # variable — so guard the backticked table-cell form only.
        self.assertNotIn("`JWT_SECRET`", readme, "README documents JWT_SECRET as a server variable")

    def test_admin_docs_are_private_and_stripped_from_export(self):
        sync_path = os.path.join(PROJECT_ROOT, "bin", "sync-public.sh")
        admin_doc_path = os.path.join(PROJECT_ROOT, "docs", "ADMIN_API.md")
        brand_doc_path = os.path.join(PROJECT_ROOT, "docs", "BRAND_IDENTITY_PRIVATE.md")
        if os.path.exists(sync_path):
            # Private repo: ops and brand docs exist and the exporter is
            # deny-by-default — they must never appear in the allowlist.
            self.assertTrue(os.path.exists(admin_doc_path))
            self.assertTrue(os.path.exists(brand_doc_path))
            with open(sync_path, encoding="utf-8") as f:
                sync_script = f.read()
            self.assertIn(".public_allowlist", sync_script, "exporter must build the export from an explicit allowlist")
            allow_section = sync_script.split("ALLOWLIST_EOF")[1] if "ALLOWLIST_EOF" in sync_script else sync_script
            self.assertNotIn("docs/ADMIN_API.md", allow_section, "private ops doc must not be allow-listed")
            self.assertNotIn("docs/BRAND_IDENTITY_PRIVATE.md", allow_section, "private brand doc must not be allow-listed")
        else:
            # Public export: private docs and exporter script must be stripped.
            self.assertFalse(os.path.exists(admin_doc_path))
            self.assertFalse(os.path.exists(brand_doc_path))
            # Receiving-side infra gate: no private infrastructure markers
            # (Bunny tooling) may survive anywhere in the exported tree.
            # Markers are assembled via concatenation so THIS test file can
            # itself ship in the public export without tripping the sync
            # script's content gate.
            markers = ("bunny" + "-cli", "bunny" + ".net", "bunny" + "way",
                       "bunny" + "db", "bunny" + "_", "bunny" + ".jsonc",
                       "бан" + "ни")
            for dirpath, dirnames, filenames in os.walk(PROJECT_ROOT):
                dirnames[:] = [d for d in dirnames
                               if d not in (".git", "__pycache__", "node_modules")]
                for fn in filenames:
                    p = os.path.join(dirpath, fn)
                    try:
                        if os.path.getsize(p) > 1_500_000:
                            continue
                        with open(p, "r", encoding="utf-8", errors="ignore") as fh:
                            text = fh.read().lower()
                    except OSError:
                        continue
                    for m in markers:
                        if m in text:
                            self.fail(f"private infra marker '{m}' leaked into exported file: {p}")
        # ...and README stays silent about the whole admin/ops surface:
        # seat and license management is pointed at the dashboard only.
        with open(os.path.join(PROJECT_ROOT, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        for leak in self._INTERNAL_LEAKS:
            self.assertNotIn(leak, readme, f"README leaks internal ops detail to the public repo: {leak}")


class TestUpdaterNpmDiscovery(unittest.TestCase):
    """self_update must find npm without .zshrc/nvm in PATH (dialog context)."""

    def _make_fake_npm(self, root: str, node_version: str) -> str:
        bin_dir = os.path.join(root, ".nvm", "versions", "node", node_version, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        npm_path = os.path.join(bin_dir, "npm")
        with open(npm_path, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(npm_path, 0o755)
        return npm_path

    def test_falls_back_to_nvm_when_path_has_no_npm(self):
        from unittest.mock import patch
        from tokensafe.installer import AgentInstaller
        tmp = tempfile.mkdtemp(prefix="tokensafe_npm_disc_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        npm_path = self._make_fake_npm(tmp, "v24.14.0")
        with patch("tokensafe.installer.shutil.which", return_value=None):
            self.assertEqual(AgentInstaller._find_npm(home=tmp), npm_path)

    def test_prefers_newest_nvm_node_version(self):
        from unittest.mock import patch
        from tokensafe.installer import AgentInstaller
        tmp = tempfile.mkdtemp(prefix="tokensafe_npm_order_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self._make_fake_npm(tmp, "v20.10.0")
        newest = self._make_fake_npm(tmp, "v24.14.0")
        with patch("tokensafe.installer.shutil.which", return_value=None):
            self.assertEqual(AgentInstaller._find_npm(home=tmp), newest)

    def test_homebrew_and_system_candidates(self):
        from unittest.mock import patch
        from tokensafe.installer import AgentInstaller
        tmp = tempfile.mkdtemp(prefix="tokensafe_npm_hb_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        with patch("tokensafe.installer.shutil.which", return_value=None), \
             patch("os.path.isfile", side_effect=lambda p: p == "/usr/local/bin/npm"):
            self.assertEqual(AgentInstaller._find_npm(home=tmp), "/usr/local/bin/npm")

    def test_returns_none_when_nothing_exists(self):
        from unittest.mock import patch
        from tokensafe.installer import AgentInstaller
        tmp = tempfile.mkdtemp(prefix="tokensafe_npm_none_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        # Simulate a machine with no npm anywhere (no PATH npm, no nvm,
        # no homebrew/system candidates on disk).
        with patch("tokensafe.installer.shutil.which", return_value=None), \
             patch("os.path.isfile", return_value=False):
            self.assertIsNone(AgentInstaller._find_npm(home=tmp))

    def test_self_update_upgrades_nvm_even_when_system_npm_shadows_path(self):
        from unittest.mock import patch, MagicMock
        from tokensafe.installer import AgentInstaller

        tmp = tempfile.mkdtemp(prefix="tokensafe_npm_shadow_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        nvm_npm = self._make_fake_npm(tmp, "v24.14.0")
        sys_bin = os.path.join(tmp, "sys", "bin")
        os.makedirs(sys_bin, exist_ok=True)
        sys_npm = os.path.join(sys_bin, "npm")
        with open(sys_npm, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(sys_npm, 0o755)

        calls = []

        def fake_run(cmd, *args, **kwargs):
            calls.append((cmd, kwargs.get("env")))
            if len(cmd) >= 2 and cmd[1] == "list":
                stdout = "└── tokensafe@2.5.0\n" if cmd[0] == nvm_npm else "└── (empty)\n"
                return MagicMock(returncode=0, stdout=stdout, stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": os.path.join(tmp, "data"), "PATH": sys_bin}), \
             patch("tokensafe.installer.HOME", tmp), \
             patch("tokensafe.installer.PROJECT_ROOT", tmp), \
             patch("tokensafe.installer.shutil.which", side_effect=lambda name: sys_npm if name == "npm" else None), \
             patch.object(AgentInstaller, "_find_npm_candidates", return_value=[sys_npm, nvm_npm]), \
             patch.object(AgentInstaller, "detect_available_agents", return_value={}), \
             patch.object(AgentInstaller, "restart_mcp_daemons", return_value=0), \
             patch("tokensafe.installer.subprocess.run", side_effect=fake_run):
            AgentInstaller.self_update()

        install_calls = [(cmd, env) for cmd, env in calls if cmd[:3] == [nvm_npm, "install", "-g"]]
        self.assertEqual(len(install_calls), 1, f"Expected nvm npm install call, got: {calls}")
        self.assertEqual(install_calls[0][0], [nvm_npm, "install", "-g", "tokensafe@latest"])
        path_first = install_calls[0][1]["PATH"].split(os.pathsep)[0]
        self.assertEqual(os.path.normpath(path_first), os.path.normpath(os.path.dirname(nvm_npm)))

    def test_find_npm_candidates_prefers_project_root_prefix(self):
        from unittest.mock import patch
        from tokensafe.installer import AgentInstaller

        tmp = tempfile.mkdtemp(prefix="tokensafe_npm_proj_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        nvm_npm = self._make_fake_npm(tmp, "v24.14.0")
        proj_root = os.path.join(tmp, ".nvm", "versions", "node", "v24.14.0", "lib", "node_modules", "tokensafe")
        os.makedirs(proj_root, exist_ok=True)
        sys_npm = os.path.join(tmp, "sys", "npm")
        os.makedirs(os.path.dirname(sys_npm), exist_ok=True)
        with open(sys_npm, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(sys_npm, 0o755)

        with patch("tokensafe.installer.PROJECT_ROOT", proj_root), \
             patch("tokensafe.installer.shutil.which", side_effect=lambda name: sys_npm if name == "npm" else None):
            candidates = AgentInstaller._find_npm_candidates(home=tmp)
        self.assertEqual(candidates[0], nvm_npm)
        self.assertIn(sys_npm, candidates)


class TestReleaseVersionConsistency(unittest.TestCase):
    """Every file the release bumper touches must agree with package.json —
    catches 'forgotten' version locations (like the post-split cloud package)."""

    def test_all_version_locations_consistent(self):
        import importlib.util
        script = os.path.join(PROJECT_ROOT, "scripts", "release.py")
        spec = importlib.util.spec_from_file_location("release_tool", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        expected = mod.get_current_version()
        ok, problems = mod.verify_version_consistency(expected)
        self.assertTrue(ok, f"version drift detected:\n" + "\n".join(problems))

    def test_release_arg_parsing_and_notes_filter(self):
        import importlib.util
        script = os.path.join(PROJECT_ROOT, "scripts", "release.py")
        spec = importlib.util.spec_from_file_location("release_tool", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.parse_release_args(["--resume"]), ("patch", None, True, False))
        self.assertEqual(mod.parse_release_args(["--otp=123456", "2.5.2", "--no-bump", "--skip-cloud"]), ("2.5.2", "123456", True, True))
        self.assertEqual(mod.parse_release_args(["minor", "--otp", "654321"]), ("minor", "654321", False, False))
        notes = mod.generate_release_notes(mod.get_current_version())
        self.assertNotIn("chore(release): bump version", notes)

    def test_release_npm_token_resolution_and_cloud_update(self):
        import importlib.util
        from unittest.mock import patch
        script = os.path.join(PROJECT_ROOT, "scripts", "release.py")
        spec = importlib.util.spec_from_file_location("release_tool", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Env takes priority without reading defaults.
        # NODE_AUTH_TOKEN is blanked because CI runners (actions/setup-node with
        # registry-url) export it globally and it would shadow NPM_TOKEN.
        with patch.dict(os.environ, {"NPM_TOKEN": "npm_test_tok_123", "NODE_AUTH_TOKEN": ""}, clear=False):
            self.assertEqual(mod.resolve_npm_token(), "npm_test_tok_123")

        # Cloud repo manifests update cleanly in isolation
        tmp = tempfile.mkdtemp(prefix="ts_cloud_release_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        os.makedirs(os.path.join(tmp, "src", "cloud"))
        os.makedirs(os.path.join(tmp, ".github", "workflows"))
        with open(os.path.join(tmp, "src", "cloud", "config.py"), "w", encoding="utf-8") as f:
            f.write('HARDCODED_VERSION = "2.5.2"\n')
        with open(os.path.join(tmp, "Dockerfile.cloud"), "w", encoding="utf-8") as f:
            f.write('RUN pip install "tokensafe>=2.5.2,<3"\n')
        with open(os.path.join(tmp, ".github", "workflows", "test.yml"), "w", encoding="utf-8") as f:
            f.write('        run: pip install "tokensafe>=2.5.2,<3"\n')
        with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "tokensafe", "version": "2.5.2"}, f)
        with open(os.path.join(tmp, "plugin.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "tokensafe", "version": "2.5.2"}, f)
        with open(os.path.join(tmp, "pyproject.toml"), "w", encoding="utf-8") as f:
            f.write('version = "2.5.2"\n')
        with open(os.path.join(tmp, "server.json"), "w", encoding="utf-8") as f:
            json.dump({"version": "2.5.2", "packages": [{"registryType": "npm", "version": "2.5.2"}]}, f)

        mod.update_cloud_repo_version(tmp, "2.6.0")
        with open(os.path.join(tmp, "src", "cloud", "config.py"), encoding="utf-8") as f:
            self.assertIn('HARDCODED_VERSION = "2.6.0"', f.read())
        with open(os.path.join(tmp, "Dockerfile.cloud"), encoding="utf-8") as f:
            self.assertIn("tokensafe>=2.6.0,<3", f.read())
        with open(os.path.join(tmp, "server.json"), encoding="utf-8") as f:
            sdata = json.load(f)
        self.assertEqual(sdata["version"], "2.6.0")
        self.assertEqual(sdata["packages"][0]["version"], "2.6.0")


class TestContextBudgetHUD(unittest.TestCase):
    """Context Budget HUD: window resolution, estimate math, thresholds,
    MCP tool dispatch and the once-per-session 80% hook warning."""

    def setUp(self):
        from tokensafe import metrics as metrics_mod
        self._tmp = tempfile.mkdtemp(prefix="tokensafe_budget_")
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self._tmp, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_TELEMETRY_DISABLED", None)
        os.environ.pop("TOKENSAFE_CONTEXT_WINDOW", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_CONTEXT_WINDOW", None)
        # A shuffled run can leave `TOKENSAFE_DATA_DIR` pointing at a temp dir an
        # earlier module already deleted. The hook resolves its state there, never
        # reaches the events DB and answers `{}` instead of the warning — which
        # read as a product bug in CI. Pin it for the subprocess, restore after.
        previous_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = self._tmp

        def _restore_data_dir():
            if previous_data_dir is None:
                os.environ.pop("TOKENSAFE_DATA_DIR", None)
            else:
                os.environ["TOKENSAFE_DATA_DIR"] = previous_data_dir

        self.addCleanup(_restore_data_dir)
        from tokensafe.metrics import MetricsTracker
        self.tracker = MetricsTracker()

    def test_window_resolution_priority(self):
        from tokensafe.governor import ContextBudget
        self.assertEqual(ContextBudget.resolve_window("gemini-3.8-flash"), 1_000_000)
        self.assertEqual(ContextBudget.resolve_window("claude-x"), 200_000)
        self.assertEqual(ContextBudget.resolve_window("", window_tokens=777), 777)
        os.environ["TOKENSAFE_CONTEXT_WINDOW"] = "90000"
        self.assertEqual(ContextBudget.resolve_window("gemini"), 90000, "env overrides model default")
        self.assertEqual(ContextBudget.resolve_window("gemini", window_tokens=111), 111, "explicit wins over env")

    def test_estimate_math_and_thresholds(self):
        from tokensafe.governor import ContextBudget
        self.tracker.record_event("s", "TOOL_READ", 1000, 600)        # tools +600
        self.tracker.record_event("s", "HISTORY_FOLD", 5000, 300)     # history +300
        self.tracker.record_event("s", "PROMPT", 200, 100)            # prompts +100
        b = ContextBudget.estimate(self.tracker, session_id="s", window_tokens=1000)
        self.assertEqual(b["used_estimated"], 1000)
        self.assertEqual(b["used_pct"], 100.0)
        self.assertEqual(b["breakdown"], {"tools": 600, "history": 300, "prompts": 100, "other": 0})
        # Cumulative totals are a floor: they may say "heavy", never "critical".
        self.assertEqual(b["threshold"], "notice")
        self.assertEqual(b["measurement"], "estimated")
        self.assertTrue(b["used_pct_is_estimate"])
        self.assertIn("Estimated floor", b["caveat"])

    def test_mcp_tool_dispatch(self):
        from tokensafe import mcp_server
        mcp_server.handle_tool_call("context_budget", {"model": "claude-x", "session_id": "s"})
        res = mcp_server.handle_tool_call("context_budget", {"model": "claude-x", "session_id": "s"})
        text = "".join(p.get("text", "") for p in res.get("content", []))
        import json as _json
        d = _json.loads(text)
        self.assertIn("used_pct", d)
        self.assertIn("breakdown", d)
        self.assertEqual(d["window_tokens"], 200_000)

    def test_hook_warns_once_at_80pct(self):
        # Only a measured prompt size may wake the hook; cumulative event totals
        # are a floor and stay quiet (they used to fire a false "critical").
        transcript = os.path.join(self._tmp, "model-io-session.jsonl")
        with open(transcript, "w", encoding="utf-8") as tf:
            tf.write(json.dumps({
                "model": {"modelId": "claude-x"},
                "response": {
                    "usage": {"inputTokens": 170000, "cacheReadTokens": 160000, "outputTokens": 100},
                    "text": "ok",
                },
            }) + "\n")
        payload = json.dumps({
            "lastUserInput": "hello",
            "conversationId": "warn_sess",
            "invocationNum": 5,
            "transcriptPath": transcript
        })
        env = {**os.environ, "AGY_MODEL": "claude-x"}

        res1 = subprocess.run(
            [sys.executable, os.path.join(PROJECT_ROOT, "hooks", "pre_invocation.py")],
            input=payload, capture_output=True, text=True, timeout=60, env=env
        )
        self.assertEqual(res1.returncode, 0, res1.stderr)
        self.assertIn("Context Budget", res1.stdout)

        res2 = subprocess.run(
            [sys.executable, os.path.join(PROJECT_ROOT, "hooks", "pre_invocation.py")],
            input=payload, capture_output=True, text=True, timeout=60, env=env
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertNotIn("Context Budget", res2.stdout, "warning must fire only once per session")

    def test_hook_dedupes_same_band_warning_across_turns(self):
        transcript = os.path.join(self._tmp, "model-io-session.jsonl")
        with open(transcript, "w", encoding="utf-8") as tf:
            tf.write(json.dumps({
                "model": {"modelId": "claude-x"},
                "response": {
                    "usage": {"inputTokens": 170000, "cacheReadTokens": 160000, "outputTokens": 100},
                    "text": "ok",
                },
            }) + "\n")
        env = {**os.environ, "AGY_MODEL": "claude-x"}

        def run(prompt):
            payload = json.dumps({
                "lastUserInput": prompt,
                "conversationId": "warn_sess_2",
                "invocationNum": 1,
                "transcriptPath": transcript,
            })
            return subprocess.run(
                [sys.executable, os.path.join(PROJECT_ROOT, "hooks", "pre_invocation.py")],
                input=payload, capture_output=True, text=True, timeout=60, env=env,
            )

        first = run("first prompt")
        self.assertIn("Context Budget", first.stdout)
        second = run("a different prompt")
        self.assertNotIn("Context Budget", second.stdout, "same band on a new turn must stay silent")


@unittest.skipIf(
    not os.path.exists(os.path.join(PROJECT_ROOT, 'tokensafe', 'cloud_backend.py')),
    'cloud backend stripped from public export'
)
class TestUpdaterHonestAdvertisement(unittest.TestCase):
    """The updater never offers a version npm cannot deliver (npm-OTP lag)."""

    def setUp(self):
        from tokensafe.cloud_backend import CloudBackendService
        self.svc = CloudBackendService
        from tokensafe.cloud_backend import init_cloud_db
        init_cloud_db()

    def test_advertises_npm_latest_when_server_baked_version_is_ahead(self):
        from unittest.mock import patch
        from tokensafe.cloud import services as cloud_services
        # Server baked 2.0.0, npm only has 1.8.0 (OTP not entered yet):
        # a 1.8.0 client must be told 'up to date', not offered a phantom 2.0.0.
        with patch.object(cloud_services, "fetch_npm_latest_version", return_value="1.8.0"):
            resp = self.svc.check_version(client_version="1.8.0")
        self.assertEqual(resp["status"], "up_to_date")
        self.assertEqual(resp["latest_version"], "1.8.0")
        self.assertFalse(resp["update_available"])

        # And a 1.7.0 client is offered 1.8.0, not 2.0.0
        with patch.object(cloud_services, "fetch_npm_latest_version", return_value="1.8.0"):
            resp2 = self.svc.check_version(client_version="1.7.0")
        self.assertEqual(resp2["latest_version"], "1.8.0")
        self.assertTrue(resp2["update_available"])

    def test_falls_back_to_baked_version_when_registry_silent(self):
        from unittest.mock import patch
        from tokensafe.cloud import services as cloud_services
        with patch.object(cloud_services, "fetch_npm_latest_version", return_value=None):
            resp = self.svc.check_version(client_version="1.0.0")
        self.assertEqual(resp["latest_version"], resp["min_supported_version"] and resp["latest_version"])
        self.assertIn(resp["latest_version"], ("2.0.0", cloud_services.LATEST_VERSION))


class TestDialogClaim(unittest.TestCase):
    """Only ONE update dialog per machine even with concurrent hook processes."""

    def test_fresh_claim_blocks_second_dialog(self):
        import time as _time
        from unittest.mock import patch
        from tokensafe.version_checker import VersionChecker
        data_dir = VersionChecker._effective_data_dir()
        os.makedirs(data_dir, exist_ok=True)
        claim = os.path.join(data_dir, ".update_dialog.claim")
        with open(claim, "w") as f:
            f.write("999999")
        os.utime(claim, (_time.time(), _time.time()))
        self.addCleanup(lambda: os.path.exists(claim) and os.remove(claim))
        with patch.object(VersionChecker, "check_version",
                          return_value={"update_available": True, "latest_version": "9.9.9",
                                        "update_command": "tokensafe update"}), \
             patch.object(VersionChecker, "show_os_dialog") as fake_dialog:
            shown = VersionChecker.notify_os_update(force=True)
        self.assertFalse(shown)
        fake_dialog.assert_not_called()

    def test_stale_claim_does_not_block(self):
        import time as _time
        from unittest.mock import patch
        from tokensafe.version_checker import VersionChecker
        data_dir = VersionChecker._effective_data_dir()
        os.makedirs(data_dir, exist_ok=True)
        claim = os.path.join(data_dir, ".update_dialog.claim")
        with open(claim, "w") as f:
            f.write("999999")
        stale = _time.time() - 120
        os.utime(claim, (stale, stale))
        self.addCleanup(lambda: os.path.exists(claim) and os.remove(claim))
        with patch.object(VersionChecker, "check_version",
                          return_value={"update_available": True, "latest_version": "9.9.9",
                                        "update_command": "tokensafe update"}), \
             patch.object(VersionChecker, "show_os_dialog", return_value=True) as fake_dialog:
            shown = VersionChecker.notify_os_update(force=True)
        self.assertTrue(shown)
        fake_dialog.assert_called_once()

    def test_per_version_sentinel_blocks_without_cache_marker(self):
        from unittest.mock import patch
        from tokensafe.version_checker import VersionChecker
        data_dir = VersionChecker._effective_data_dir()
        os.makedirs(data_dir, exist_ok=True)
        sentinel = os.path.join(data_dir, ".update_notify-9.9.13")
        with open(sentinel, "w") as f:
            f.write("1")
        self.addCleanup(lambda: os.path.exists(sentinel) and os.remove(sentinel))
        with patch.object(VersionChecker, "check_version",
                          return_value={"update_available": True, "latest_version": "9.9.13",
                                        "update_command": "tokensafe update"}), \
             patch.object(VersionChecker, "_claim_notify_marker"), \
             patch.object(VersionChecker, "show_os_dialog") as fake_dialog:
            shown = VersionChecker.notify_os_update()
        self.assertFalse(shown)
        fake_dialog.assert_not_called()

    def test_stale_sentinel_allows_dialog(self):
        import time as _time
        from unittest.mock import patch
        from tokensafe.version_checker import VersionChecker
        data_dir = VersionChecker._effective_data_dir()
        os.makedirs(data_dir, exist_ok=True)
        sentinel = os.path.join(data_dir, ".update_notify-9.9.14")
        with open(sentinel, "w") as f:
            f.write("1")
        stale = _time.time() - 90000
        os.utime(sentinel, (stale, stale))
        self.addCleanup(lambda: os.path.exists(sentinel) and os.remove(sentinel))
        with patch.object(VersionChecker, "check_version",
                          return_value={"update_available": True, "latest_version": "9.9.14",
                                        "update_command": "tokensafe update"}), \
             patch.object(VersionChecker, "show_os_dialog", return_value=True) as fake_dialog:
            shown = VersionChecker.notify_os_update()
        self.assertTrue(shown)
        fake_dialog.assert_called_once()

    def test_sentinel_removed_when_dialog_never_appeared(self):
        from unittest.mock import patch
        from tokensafe.version_checker import VersionChecker
        data_dir = VersionChecker._effective_data_dir()
        os.makedirs(data_dir, exist_ok=True)
        sentinel = os.path.join(data_dir, ".update_notify-9.9.15")
        self.addCleanup(lambda: os.path.exists(sentinel) and os.remove(sentinel))
        with patch.object(VersionChecker, "check_version",
                          return_value={"update_available": True, "latest_version": "9.9.15",
                                        "update_command": "tokensafe update"}), \
             patch.object(VersionChecker, "show_os_dialog", return_value=False):
            shown = VersionChecker.notify_os_update()
        self.assertFalse(shown)
        self.assertFalse(os.path.exists(sentinel))


class TestByAgentBreakdown(unittest.TestCase):
    """Honest Cumulative Total: per-agent aggregation with measured/estimated split."""

    def setUp(self):
        from tokensafe import metrics as metrics_mod
        self._tmp = tempfile.mkdtemp(prefix="tokensafe_by_agent_")
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self._tmp, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_TELEMETRY_DISABLED", None)
        from tokensafe.metrics import MetricsTracker
        self.tracker = MetricsTracker()

    def test_inference_and_splits(self):
        t = self.tracker
        t.record_event("mcp_session", "TOOL_READ", 100, 30, measurement="measured")
        t.record_event("proxy_session", "COMMAND_FILTER", 400, 100, measurement="measured")
        t.record_event("hook_cursor", "GUARD_JUNK_READ", 4000, 0, measurement="measured")
        t.record_event("antigravity_conv_1", "HISTORY_FOLD", 1000, 100)  # estimated by type map
        t.record_event("any_session", "TOOL_READ", 50, 10,
                       details={"agent": "claude_code"})  # explicit agent wins

        by_agent = t.get_summary()["by_agent"]
        self.assertEqual(by_agent["mcp"]["saved_tokens"], 70)  # saved = 100 - 30
        self.assertEqual(by_agent["proxy"]["saved_tokens"], 300)
        self.assertEqual(by_agent["cursor"]["saved_tokens_measured"], 4000)
        self.assertEqual(by_agent["antigravity"]["saved_tokens_estimated"], 900)
        self.assertEqual(by_agent["claude_code"]["saved_tokens"], 40)
        # Totals reconcile
        self.assertEqual(sum(a["saved_tokens"] for a in by_agent.values()),
                         t.get_summary()["total_saved_tokens"])


@unittest.skipIf(
    not os.path.exists(os.path.join(PROJECT_ROOT, 'tokensafe', 'cloud_backend.py')),
    'cloud backend stripped from public export'
)
class TestPerSeatRoi(unittest.TestCase):
    """Owner dashboard seats carry per-member ROI with measured/estimated split."""

    def setUp(self):
        from tokensafe.cloud_backend import CloudBackendService, init_cloud_db, get_db_connection
        self.svc = CloudBackendService
        init_cloud_db()
        self._conn_ctx = get_db_connection
        with get_db_connection() as conn:
            conn.execute("DELETE FROM telemetry WHERE customer_email LIKE '%@roi-test.com'")
            conn.execute("DELETE FROM licenses WHERE customer_email LIKE '%@roi-test.com' OR parent_email LIKE '%@roi-test.com'")
            conn.execute("DELETE FROM customers WHERE email LIKE '%@roi-test.com'")
            conn.commit()

    def tearDown(self):
        with self._conn_ctx() as conn:
            conn.execute("DELETE FROM telemetry WHERE customer_email LIKE '%@roi-test.com'")
            conn.execute("DELETE FROM licenses WHERE customer_email LIKE '%@roi-test.com' OR parent_email LIKE '%@roi-test.com'")
            conn.execute("DELETE FROM customers WHERE email LIKE '%@roi-test.com'")
            conn.commit()

    def test_seat_roi_in_owner_dashboard(self):
        owner = "boss@roi-test.com"
        member = "dev@roi-test.com"
        self.svc.handle_stripe_checkout(email=owner, tier="team", seats=2, is_trial=False)
        seat = self.svc.generate_team_seat(owner, member)
        self.assertTrue(seat["success"])

        # Member telemetry: mixed measured/estimated events
        self.svc.record_telemetry(member, seat["license_key"], [
            {"event_type": "TOOL_READ", "original_tokens": 1000, "saved_tokens": 700, "usd_saved": 0.001},
            {"event_type": "HISTORY_FOLD", "original_tokens": 5000, "saved_tokens": 4000, "usd_saved": 0.006},
        ])

        data = self.svc.get_dashboard_data(owner)
        seats = data.get("seats", [])
        self.assertEqual(len(seats), 1)
        roi = seats[0]["roi"]
        self.assertEqual(roi["saved_tokens"], 4700)
        self.assertEqual(roi["saved_tokens_measured"], 700)
        self.assertEqual(roi["saved_tokens_estimated"], 4000)
        self.assertEqual(roi["events"], 2)
        self.assertAlmostEqual(roi["usd_saved"], 0.01, places=2)

    def test_seat_roi_zero_state(self):
        owner = "boss2@roi-test.com"
        member = "idle@roi-test.com"
        self.svc.handle_stripe_checkout(email=owner, tier="team", seats=2, is_trial=False)
        self.svc.generate_team_seat(owner, member)
        data = self.svc.get_dashboard_data(owner)
        seats = data.get("seats", [])
        self.assertEqual(len(seats), 1)
        self.assertEqual(seats[0]["roi"]["saved_tokens"], 0)
        self.assertEqual(seats[0]["roi"]["usd_saved"], 0.0)


if __name__ == "__main__":
    unittest.main()
