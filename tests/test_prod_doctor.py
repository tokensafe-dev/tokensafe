import os
import shutil
import tempfile
import unittest
from unittest import mock

from tokensafe.prod_doctor import format_report, probe_endpoint, run_prod_doctor


class _FakeResponse:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ProdDoctorTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="prod_doctor_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def _write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path) or self.root, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_clean_build_is_ok(self):
        self._write("dist/app.js", "console.log('hello');\n")
        report = run_prod_doctor(self.root)
        self.assertEqual(report["verdict"], "ok")
        self.assertEqual(report["artifacts"]["matches"], [])
        self.assertIn("not exposed", format_report(report))

    def test_build_output_secret_is_a_warning_without_echoing_it(self):
        fake_key = "sk_" + "live_" + "b" * 28
        self._write("dist/assets/app.js", f'const k = "{fake_key}";\n')
        report = run_prod_doctor(self.root)
        self.assertEqual(report["verdict"], "warning")
        secrets = report["artifacts"]["secrets"]
        self.assertEqual(len(secrets), 1)
        self.assertIn("stripe_secret", secrets[0]["types"])
        rendered = format_report(report)
        self.assertIn("Build output secrets", rendered)
        self.assertNotIn(fake_key, rendered)

    def test_bundled_route_is_a_warning(self):
        self._write("dist/assets/app.js", 'fetch("/__oumv/rpc", {method: "POST"});\n')
        report = run_prod_doctor(self.root)
        self.assertEqual(report["verdict"], "warning")
        self.assertEqual(len(report["artifacts"]["matches"]), 1)
        self.assertEqual(report["artifacts"]["matches"][0]["path"], os.path.join("dist", "assets", "app.js"))

    def test_production_env_enabling_oumv_without_token_warns(self):
        self._write(".env.production", "APP_ENV=production\nOUMV_ENABLE=1\n")
        report = run_prod_doctor(self.root)
        self.assertEqual(report["verdict"], "warning")
        findings = report["environment"]["findings"]
        self.assertEqual(len(findings), 1)
        self.assertFalse(findings[0].get("acknowledged"))

    def test_production_env_with_token_is_acknowledged(self):
        self._write(".env.production", "APP_ENV=production\nOUMV_ENABLE=1\nOUMV_TOKEN=secret\n")
        report = run_prod_doctor(self.root)
        findings = report["environment"]["findings"]
        self.assertEqual(len(findings), 1)
        self.assertTrue(findings[0].get("acknowledged"))
        self.assertEqual(report["verdict"], "ok")

    def test_probe_404_is_unmounted(self):
        with mock.patch("urllib.request.urlopen", new=lambda *a, **k: _FakeResponse(404)):
            probe = probe_endpoint("https://app.example.com")
        self.assertEqual(probe["status"], 404)
        self.assertFalse(probe["exposed"])

    def test_probe_200_means_exposed(self):
        with mock.patch("urllib.request.urlopen", new=lambda *a, **k: _FakeResponse(200)):
            probe = probe_endpoint("https://app.example.com")
            self.assertTrue(probe["exposed"])
            report = run_prod_doctor(self.root, url="https://app.example.com")
        self.assertEqual(report["verdict"], "exposed")
        self.assertIn("EXPOSED", format_report(report))

    def test_probe_network_error_is_unknown_not_exposed(self):
        def offline(*_a, **_k):
            raise OSError("connection refused")

        with mock.patch("urllib.request.urlopen", new=offline):
            probe = probe_endpoint("https://app.example.com")
        self.assertFalse(probe["exposed"])
        self.assertTrue(probe["error"])
        report = run_prod_doctor(self.root, url="https://app.example.com")
        self.assertEqual(report["verdict"], "unknown")


if __name__ == "__main__":
    unittest.main()
