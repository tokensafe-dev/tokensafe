"""Mechanical review fixes: secret -> env, refusal rules, idempotence."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

from tokensafe.review_fix import plan_fixes


def _init_repo(tmp: str, files: dict) -> None:
    subprocess.run(["git", "-C", tmp, "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", tmp, "config", "user.email", "dev@tokensafe.test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", tmp, "config", "user.name", "Dev"], check=True, capture_output=True)
    for rel, body in files.items():
        with open(os.path.join(tmp, rel), "w", encoding="utf-8") as fh:
            fh.write(body)
    subprocess.run(["git", "-C", tmp, "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", tmp, "commit", "-m", "init"], check=True, capture_output=True)


def _diff(tmp: str) -> str:
    proc = subprocess.run(["git", "-C", tmp, "diff", "-U2"], capture_output=True, text=True, check=True)
    return proc.stdout


def _write(tmp: str, rel: str, body: str) -> None:
    with open(os.path.join(tmp, rel), "w", encoding="utf-8") as fh:
        fh.write(body)


def _read(tmp: str, rel: str) -> str:
    with open(os.path.join(tmp, rel), "r", encoding="utf-8") as fh:
        return fh.read()


class TestSecretToEnv(unittest.TestCase):
    def test_python_secret_becomes_env_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp, {"config.py": 'API_KEY = "unset"\n'})
            secret = "sk_live_" + "a" * 24
            _write(tmp, "config.py", f'API_KEY = "{secret}"\n')
            report = SimpleNamespace(tier="tier_1")

            preview = plan_fixes(tmp, raw_diff=_diff(tmp), report=report, run_formatter=False)
            self.assertFalse(preview["refused"])
            self.assertEqual(len(preview["fixes"]), 1)
            fix = preview["fixes"][0]
            self.assertEqual(fix["env_var"], "STRIPE_SECRET_KEY")
            self.assertIn("hunk", fix)

            applied = plan_fixes(tmp, raw_diff=_diff(tmp), report=report, apply=True, run_formatter=False)
            self.assertEqual(len(applied["fixes"]), 1)
            text = _read(tmp, "config.py")
            self.assertIn("os.environ['STRIPE_SECRET_KEY']", text)
            self.assertIn("import os", text)
            self.assertNotIn(secret, text)
            dotenv = _read(tmp, ".env.example")
            self.assertIn("STRIPE_SECRET_KEY=", dotenv)
            self.assertNotIn(secret, dotenv)

            # Idempotent: the diff now contains an env lookup, not a literal.
            again = plan_fixes(tmp, raw_diff=_diff(tmp), report=report, apply=True, run_formatter=False)
            self.assertEqual(again["fixes"], [])

    def test_js_secret_becomes_process_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp, {"client.ts": "const key = 'unset';\n"})
            secret = "AIza" + "B" * 35
            _write(tmp, "client.ts", f"const key = '{secret}';\n")
            applied = plan_fixes(
                tmp,
                raw_diff=_diff(tmp),
                report=SimpleNamespace(tier="tier_0"),
                apply=True,
                run_formatter=False,
            )
            self.assertEqual(len(applied["fixes"]), 1)
            self.assertEqual(applied["fixes"][0]["env_var"], "GOOGLE_API_KEY")
            text = _read(tmp, "client.ts")
            self.assertIn("process.env.GOOGLE_API_KEY", text)
            self.assertNotIn(secret, text)

    def test_unsupported_language_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp, {"main.go": "package main\n"})
            secret = "AKIA" + "Q" * 16
            _write(tmp, "main.go", f'package main\nvar key = "{secret}"\n')
            plan = plan_fixes(
                tmp,
                raw_diff=_diff(tmp),
                report=SimpleNamespace(tier="tier_1"),
                apply=True,
                run_formatter=False,
            )
            self.assertEqual(plan["fixes"], [])
            self.assertTrue(any("unsupported language" in note for note in plan["skipped"]))


class TestRefusals(unittest.TestCase):
    def test_tier2_is_refused_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp, {"a.py": "x = 1\n"})
            _write(tmp, "a.py", "x = 2\n")
            plan = plan_fixes(
                tmp,
                raw_diff=_diff(tmp),
                report=SimpleNamespace(tier="tier_2"),
                apply=True,
                run_formatter=False,
            )
            self.assertTrue(plan["refused"])
            self.assertFalse(plan["allowed"])
            self.assertEqual(_read(tmp, "a.py"), "x = 2\n")

    def test_allow_tier2_opts_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp, {"a.py": "x = 1\n"})
            _write(tmp, "a.py", "x = 2\n")
            plan = plan_fixes(
                tmp,
                raw_diff=_diff(tmp),
                report=SimpleNamespace(tier="tier_2"),
                apply=False,
                allow_tier2=True,
                run_formatter=False,
            )
            self.assertFalse(plan["refused"])


class TestFormatterDetection(unittest.TestCase):
    def test_no_formatter_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp, {"a.py": "x = 1\n"})
            _write(tmp, "a.py", "x = 2\n")
            plan = plan_fixes(tmp, raw_diff=_diff(tmp), report=SimpleNamespace(tier="tier_1"))
            self.assertTrue(any(item.get("skipped") for item in plan["formatter"]))


if __name__ == "__main__":
    unittest.main()
