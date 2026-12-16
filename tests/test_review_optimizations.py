"""Tests for Review Gatekeeper Wave 1C optimizations (3.2.2 - 3.2.4)."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import review_brief, review_gate, review_github_app, review_gitlab, review_policy  # noqa: E402
from tokensafe.graph_engine import GraphEngine  # noqa: E402
from tokensafe.review_router import _is_critical_path, assess_risk  # noqa: E402


def _git(cwd: str, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


class TestReviewOptimizations(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_cat_file_batch_fetches_blobs_in_single_git_call(self):
        repo = self.tmp.name
        _git(repo, "init")
        _git(repo, "config", "user.email", "t@example.com")
        _git(repo, "config", "user.name", "Tester")
        with open(os.path.join(repo, "a.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        _git(repo, "add", "a.py")
        _git(repo, "commit", "-m", "init")
        with open(os.path.join(repo, "a.py"), "w", encoding="utf-8") as fh:
            fh.write("def ok():\n    return 2\n")
        with open(os.path.join(repo, "b.py"), "w", encoding="utf-8") as fh:
            fh.write("def also_ok():\n    return 3\n")
        _git(repo, "add", "a.py", "b.py")
        assessment = assess_risk(repo, staged=True)

        batch_calls = []
        real_cat = review_gate._git_cat_file_batch

        def _spy_batch(ws, specs):
            batch_calls.append(list(specs))
            return real_cat(ws, specs)

        real_subproc = review_gate.subprocess.run
        def _spy_subproc(cmd, *args, **kwargs):
            if isinstance(cmd, (list, tuple)) and "show" in cmd:
                raise AssertionError(f"per-file git show must not run: {cmd}")
            return real_subproc(cmd, *args, **kwargs)

        with patch.object(review_gate, "_git_cat_file_batch", _spy_batch), \
             patch.object(review_gate.subprocess, "run", side_effect=_spy_subproc):
            ev, findings = review_gate.run_deterministic_gate(repo, assessment)
        self.assertEqual(len(batch_calls), 1)
        self.assertEqual(ev.syntax_check, "passed")
        self.assertEqual(findings, [])

    def test_incremental_update_files_updates_only_changed_file(self):
        repo = self.tmp.name
        open(os.path.join(repo, ".git"), "w").close()
        a_path = os.path.join(repo, "a.py")
        b_path = os.path.join(repo, "b.py")
        with open(a_path, "w", encoding="utf-8") as fh:
            fh.write("def alpha():\n    return 1\n")
        with open(b_path, "w", encoding="utf-8") as fh:
            fh.write("def beta():\n    return 2\n")

        g = GraphEngine.get_instance(repo)
        g.scan()
        self.assertIn("a.py::alpha", g.symbols)
        with open(b_path, "w", encoding="utf-8") as fh:
            fh.write("def beta_v2():\n    return 3\n")
        os.utime(b_path, (os.stat(b_path).st_atime + 2, os.stat(b_path).st_mtime + 2))

        updated = g.update_files(["b.py"])
        self.assertEqual(updated, 1)
        self.assertIn("b.py::beta_v2", g.symbols)
        self.assertNotIn("b.py::beta", g.symbols)
        self.assertIn("a.py::alpha", g.symbols)

    def test_critic_cache_and_byok_response_schema(self):
        with patch.dict(os.environ, {"TOKENSAFE_HOME": os.path.join(self.tmp.name, ".thome"), "GEMINI_API_KEY": "fake-key"}):
            seen_bodies = []

            class _FakeResp:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self):
                    payload = {
                        "candidates": [{
                            "content": {
                                "parts": [{
                                    "text": json.dumps([{
                                        "file": "app.py",
                                        "symbol": "f",
                                        "line": 2,
                                        "severity": "warning",
                                        "category": "bug",
                                        "quote": "return 1 / 0",
                                        "fix_hint": "guard divisor",
                                    }])
                                }]
                            }
                        }]
                    }
                    return json.dumps(payload).encode("utf-8")

            def _fake_open(req, timeout=0):
                seen_bodies.append(json.loads(req.data.decode("utf-8")))
                return _FakeResp()

            with patch("urllib.request.urlopen", side_effect=_fake_open):
                status1, f1 = review_gate.run_semantic_critic("bundle text", provider="byok", cache_key="k123")
            self.assertEqual(status1, "byok_gemini_ok")
            self.assertEqual(len(f1), 1)
            gen_cfg = seen_bodies[0]["generationConfig"]
            self.assertEqual(gen_cfg["responseMimeType"], "application/json")
            self.assertIn("responseSchema", gen_cfg)

            with patch("urllib.request.urlopen", side_effect=AssertionError("should hit cache")):
                status2, f2 = review_gate.run_semantic_critic("bundle text", provider="byok", cache_key="k123")
            self.assertEqual(status2, "byok_gemini_ok")
            self.assertEqual(len(f2), 1)
            self.assertEqual(f2[0].quote, "return 1 / 0")

    def test_idempotent_sticky_comments_github_and_gitlab(self):
        body = review_brief.with_verdict_hash(f"{review_brief.STICKY_COMMENT_MARKER}\n### TIER 0\n")
        gh_calls = []

        def _fake_gh(method, url, token, body_obj=None):
            gh_calls.append(method)
            if method == "GET":
                return 200, [{"id": 77, "body": body}]
            raise AssertionError("PATCH must be skipped when verdict hash is unchanged")

        with patch.object(review_github_app, "_gh_request", side_effect=_fake_gh):
            res_gh = review_github_app._upsert_sticky_comment("o", "r", 1, "tok", body)
        self.assertEqual(res_gh["action"], "unchanged")
        self.assertEqual(gh_calls, ["GET"])

        gl_calls = []

        def _fake_gl(method, path, token, body_obj=None, *, base_url=""):
            gl_calls.append(method)
            if method == "GET":
                return 200, [{"id": 88, "body": body}]
            raise AssertionError("PUT must be skipped when verdict hash is unchanged")

        with patch.object(review_gitlab, "_gl_request", side_effect=_fake_gl):
            res_gl = review_gitlab.publish_note(10, 2, "tok", body)
        self.assertTrue(res_gl["unchanged"])
        self.assertEqual(gl_calls, ["GET"])

    def test_critical_paths_segment_matching_and_policy_cli(self):
        self.assertEqual(_is_critical_path("src/auth/login.py", ["auth", "acl"]), ["auth"])
        self.assertEqual(_is_critical_path("src/auth_middleware.py", ["auth"]), ["auth"])
        self.assertEqual(_is_critical_path("src/userAuth.ts", ["auth"]), ["auth"])
        self.assertEqual(_is_critical_path("src/author.py", ["auth"]), [])
        self.assertEqual(_is_critical_path("src/oracle_firewall.py", ["acl"]), [])
        self.assertEqual(_is_critical_path("billing/stripe_client.ts", ["billing/*"]), ["billing/*"])

        ok_res = review_policy.validate_policy_config({"mode": "enforce", "tier0_max_score": 15, "tier1_max_score": 50})
        self.assertTrue(ok_res["valid"])
        bad_res = review_policy.validate_policy_config({"mode": "bogus", "tier0_max_score": 70, "tier1_max_score": 20})
        self.assertFalse(bad_res["valid"])
        self.assertGreaterEqual(len(bad_res["errors"]), 2)

        from tokensafe.cli import main as cli_main
        buf = io.StringIO()
        with patch("sys.argv", ["tokensafe", "review", "policy", "test", "src/auth/login.py", "src/author.py", "--json"]), \
             patch("sys.stdout", buf):
            cli_main()
        tested = json.loads(buf.getvalue())
        self.assertEqual(tested["tier"], "tier_2")
        self.assertEqual(tested["files"][0]["critical_hits"], ["auth"])
        self.assertEqual(tested["files"][1]["critical_hits"], [])


if __name__ == "__main__":
    unittest.main()
