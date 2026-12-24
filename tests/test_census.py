import json
import os
import tempfile
import unittest

from tokensafe.census import classify_file, run_census, write_repo_graph_config
from tokensafe.graph_engine import CodeGraph


class TestCensus(unittest.TestCase):
    def test_classify_file_precedence_keeps_tests_excludes_fixtures(self):
        self.assertEqual(classify_file("src/app.py").role, "code")
        self.assertEqual(classify_file("tests/test_app.py").role, "test")
        self.assertEqual(classify_file("src/app.test.ts").role, "test")
        self.assertEqual(classify_file("pkg/app_test.go").role, "test")
        self.assertEqual(classify_file("src/__fixtures__/bad.ts").role, "fixture")
        self.assertEqual(classify_file("pkg/testData/sample.go").role, "fixture")
        self.assertEqual(classify_file("pkg/foo.pb.go").role, "generated")
        # Fixture beats generated
        self.assertEqual(classify_file("pkg/testData/foo.pb.go").role, "fixture")

    def test_run_census_and_graph_excludes_fixtures_while_keeping_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "__fixtures__"))
            os.makedirs(os.path.join(tmp, "tests"))
            with open(os.path.join(tmp, "src", "service.py"), "w", encoding="utf-8") as f:
                f.write("def run_service():\n    return 42\n")
            with open(os.path.join(tmp, "src", "__fixtures__", "broken.py"), "w", encoding="utf-8") as f:
                f.write("def run_service():\n    return -1\n")
            with open(os.path.join(tmp, "tests", "test_service.py"), "w", encoding="utf-8") as f:
                f.write("def test_run():\n    assert True\n")

            report = run_census(tmp)
            self.assertEqual(report.counts_by_role.get("code"), 1)
            self.assertEqual(report.counts_by_role.get("test"), 1)
            self.assertEqual(report.counts_by_role.get("fixture"), 1)
            self.assertIn("**/__fixtures__/", report.recommended_excludes)

            cfg_path = write_repo_graph_config(tmp, report)
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            self.assertIn("**/__fixtures__/", cfg["exclude"])
            self.assertNotIn("token", cfg)

            g = CodeGraph(tmp)
            g.scan(force=True)
            self.assertIn("src/service.py", g.file_symbols)
            self.assertIn("tests/test_service.py", g.file_symbols)
            self.assertNotIn("src/__fixtures__/broken.py", g.file_symbols)


if __name__ == "__main__":
    unittest.main()
