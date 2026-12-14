"""Tests for tokensafe.review_bundle (portable verification_bundle export & verify)."""

import json
import os
import sys
import tempfile
import unittest

from tokensafe.review_bundle import BundleError, export_bundle, verify_bundle


class TestReviewBundle(unittest.TestCase):
    def test_export_and_verify_roundtrip_catches_output_and_missing_case_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "tests"))
            with open(os.path.join(tmp, "app.py"), "w", encoding="utf-8") as fh:
                fh.write("def greet(name: str) -> str:\n    print('GREET:' + name)\n    return 'hi ' + name\n")
            with open(os.path.join(tmp, "tests", "test_app.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    "import unittest\n"
                    "from app import greet\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_one(self):\n        self.assertEqual(greet('a'), 'hi a')\n"
                    "    def test_two(self):\n        self.assertEqual(greet('b'), 'hi b')\n"
                    "if __name__ == '__main__': unittest.main()\n"
                )

            bundle_path = os.path.join(tmp, "bundle.json")
            # Run deterministically without timing variance in stderr by disabling timing digest or using fixed print script
            cmd = f"{sys.executable} -c \"import app; print(app.greet('a')); print(app.greet('b')); print('tests.test_app::test_one PASSED'); print('tests.test_app::test_two PASSED')\""
            exported = export_bundle(tmp, test_cmd=cmd, output_path=bundle_path, allow_execution=True)
            sha = exported["bundle_sha256"]
            self.assertEqual(exported["bundle"]["test_cmd"].split()[0], "{python}")
            self.assertEqual(exported["bundle"]["cases"]["tests.test_app::test_one"], "passed")
            self.assertEqual(exported["bundle"]["cases"]["tests.test_app::test_two"], "passed")

            # 1. Exact match passes
            res_ok = verify_bundle(tmp, bundle_path, expected_sha256=sha, allow_execution=True)
            self.assertTrue(res_ok["passed"])
            self.assertEqual(res_ok["verified_cases_count"], 2)

            # 2. Wrong sha256 fails closed
            with self.assertRaises(BundleError) as ctx_sha:
                verify_bundle(tmp, bundle_path, expected_sha256="0" * 64, allow_execution=True)
            self.assertEqual(ctx_sha.exception.code, "bundle_integrity_mismatch")

            # 3. Missing allow_execution fails closed
            with self.assertRaises(BundleError) as ctx_exec:
                verify_bundle(tmp, bundle_path, expected_sha256=sha, allow_execution=False)
            self.assertEqual(ctx_exec.exception.code, "execution_required")

            # 4. Changed output with exit_code=0 fails digest comparison
            with open(os.path.join(tmp, "app.py"), "w", encoding="utf-8") as fh:
                fh.write("def greet(name: str) -> str:\n    print('CHANGED:' + name)\n    return 'hi ' + name\n")
            res_diff = verify_bundle(tmp, bundle_path, expected_sha256=sha, allow_execution=True)
            self.assertFalse(res_diff["passed"])
            self.assertFalse(res_diff["stdout_match"])

            # 5. Silently dropped test case fails even if exit code 0 and output digest ignored
            cmd_drop = f"{sys.executable} -c \"print('tests.test_app::test_one PASSED')\""
            with open(bundle_path, "r", encoding="utf-8") as fh:
                bdata = json.load(fh)
            res_drop = verify_bundle(
                tmp,
                bundle_path,
                expected_sha256=sha,
                allow_execution=True,
                precomputed={"exit_code": 0, "stdout": "tests.test_app::test_one PASSED\n", "stderr": ""},
            )
            self.assertFalse(res_drop["passed"])
            self.assertEqual(res_drop["missing_cases"], ["tests.test_app::test_two"])

    def test_rejects_unportable_local_paths_and_hashes_parameterized_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(BundleError) as ctx:
                export_bundle(
                    tmp,
                    test_cmd="pytest /Users/alice/private/test_x.py",
                    precomputed={"exit_code": 0, "stdout": "", "stderr": ""},
                )
            self.assertEqual(ctx.exception.code, "bundle_unportable")

            # /dev/null whole word is allowed
            res = export_bundle(
                tmp,
                test_cmd="pytest -c /dev/null",
                env_keys=["SECRET_TOKEN"],
                precomputed={
                    "exit_code": 0,
                    "stdout": 'tests/t.py::test_val[/etc/app/.env] PASSED\n',
                    "stderr": "",
                },
            )
            self.assertEqual(res["bundle"]["withheld"], {"SECRET_TOKEN": "withheld"})
            case_keys = list(res["bundle"]["cases"].keys())
            self.assertTrue(any(k.startswith("tests/t.py::test_val[case-sha256:") for k in case_keys))


if __name__ == "__main__":
    unittest.main()
