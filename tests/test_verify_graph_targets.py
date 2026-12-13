"""Verify picks the tests the import graph reaches, and says when it cannot.

Name mapping (`tests/test_<module>.py`) misses the common shape where a helper
is imported by a module whose test checks it. The graph fills that in from the
cached index; a cold graph or an empty answer falls back, never narrows.
"""

import json
import os
import shutil
import tempfile
import unittest

from tokensafe import project_commands
from tokensafe.batch_editor import _select_python_test_targets
from tokensafe.graph_engine import GraphEngine

FILES = {
    "pkg/__init__.py": "",
    "pkg/a.py": "value = 1\n",
    "pkg/b.py": "from pkg.a import value\n\nvalue2 = value + 1\n",
    "tests/test_b.py": "from pkg.b import value2\n\n\ndef test_value2():\n    assert value2 == 2\n",
}


class ImpactGraphTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_impact_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for rel, body in FILES.items():
            path = os.path.join(self.tmp, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(body)
        self.addCleanup(self._drop_graph)

    def _drop_graph(self):
        with GraphEngine._instances_lock:
            GraphEngine._instances.pop(os.path.abspath(self.tmp), None)

    def test_transitive_import_reaches_the_test(self):
        GraphEngine.get_instance(self.tmp)
        targets, note = project_commands.select_impact_tests(self.tmp, ["pkg/a.py"])
        self.assertEqual(targets, ["tests/test_b.py"])
        self.assertEqual(note, "")

    def test_cold_graph_reports_instead_of_guessing(self):
        targets, note = project_commands.select_impact_tests(self.tmp, ["pkg/a.py"])
        self.assertEqual(targets, [])
        self.assertEqual(note, "graph-cold")

    def test_no_importer_is_not_an_empty_silence(self):
        with open(os.path.join(self.tmp, "orphan.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        GraphEngine.get_instance(self.tmp)
        targets, note = project_commands.select_impact_tests(self.tmp, ["orphan.py"])
        self.assertEqual(targets, [])
        self.assertEqual(note, "no-impact-tests")

    def test_python_targets_use_the_graph(self):
        GraphEngine.get_instance(self.tmp)
        targets, note = _select_python_test_targets(self.tmp, ["pkg/a.py"])
        self.assertEqual(targets, ["tests/test_b.py"])
        self.assertEqual(note, "")

    def test_js_command_gets_impacted_tests_appended(self):
        with open(os.path.join(self.tmp, "package.json"), "w", encoding="utf-8") as fh:
            json.dump({"name": "x", "scripts": {"test": "vitest run"}}, fh)
        with open(os.path.join(self.tmp, "src_b.test.ts"), "w", encoding="utf-8") as fh:
            fh.write("import './src_b';\n")
        with open(os.path.join(self.tmp, "src_b.ts"), "w", encoding="utf-8") as fh:
            fh.write("export const b = 1;\n")
        with GraphEngine._instances_lock:
            GraphEngine._instances.pop(os.path.abspath(self.tmp), None)
        GraphEngine.get_instance(self.tmp)
        resolved = project_commands.resolve(self.tmp, "test", files=["src_b.ts"])
        self.assertIsNotNone(resolved.argv)
        self.assertEqual(resolved.argv[:3], ["npm", "test", "--silent"])
        self.assertEqual(resolved.argv[3:], ["--", "src_b.test.ts"])
        self.assertIn("import graph", resolved.note)

    def test_js_command_without_impact_says_so(self):
        with open(os.path.join(self.tmp, "package.json"), "w", encoding="utf-8") as fh:
            json.dump({"name": "x", "scripts": {"test": "vitest run"}}, fh)
        GraphEngine.get_instance(self.tmp)
        resolved = project_commands.resolve(self.tmp, "test", files=["orphan.py"])
        self.assertIn("no-impact-tests", resolved.note)


if __name__ == "__main__":
    unittest.main()
