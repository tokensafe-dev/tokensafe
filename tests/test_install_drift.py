"""The stale-engine notice: a workspace checkout ahead of the serving process."""

import json
import os
import tempfile
import unittest

from tokensafe.install_drift import checkout_version, notice, parse_version


class TestParseVersion(unittest.TestCase):
    def test_orders_numerically(self):
        self.assertEqual(parse_version("5.17.1"), (5, 17, 1))
        self.assertLess(parse_version("5.9.0"), parse_version("5.17.0"))
        self.assertIsNone(parse_version(""))
        self.assertIsNone(parse_version("dev"))


class TestCheckoutVersion(unittest.TestCase):
    def test_reads_package_json_at_repo_root(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "package.json"), "w", encoding="utf-8") as handle:
                json.dump({"name": "tokensafe", "version": "5.17.1"}, handle)
            self.assertEqual(checkout_version(root), "5.17.1")

    def test_reads_nested_tokensafe_package(self):
        with tempfile.TemporaryDirectory() as root:
            nested = os.path.join(root, "tokensafe")
            os.makedirs(nested)
            with open(os.path.join(nested, "package.json"), "w", encoding="utf-8") as handle:
                json.dump({"name": "tokensafe", "version": "5.17.1"}, handle)
            self.assertEqual(checkout_version(root), "5.17.1")

    def test_ignores_foreign_package_json(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "package.json"), "w", encoding="utf-8") as handle:
                json.dump({"name": "my-web-app", "version": "1.0.0"}, handle)
            self.assertEqual(checkout_version(root), "")


class TestNotice(unittest.TestCase):
    def _root(self, version):
        tmp = tempfile.mkdtemp()
        with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as handle:
            json.dump({"name": "tokensafe", "version": version}, handle)
        return tmp

    def test_silent_when_checkout_not_newer(self):
        root = self._root("5.16.19")
        self.assertIsNone(notice("5.16.19", root))
        self.assertIsNone(notice("5.17.1", root))

    def test_warns_when_checkout_ahead(self):
        root = self._root("5.17.1")
        line = notice("5.16.19", root)
        self.assertTrue(line)
        self.assertIn("v5.16.19", line)
        self.assertIn("v5.17.1", line)
        self.assertIn(f"cd {root} && npm i -g .", line)
        self.assertIn("restart", line)

    def test_warns_with_nested_checkout_path(self):
        with tempfile.TemporaryDirectory() as root:
            nested = os.path.join(root, "tokensafe")
            os.makedirs(nested)
            with open(os.path.join(nested, "package.json"), "w", encoding="utf-8") as handle:
                json.dump({"name": "tokensafe", "version": "5.17.1"}, handle)
            line = notice("5.16.19", root)
            self.assertTrue(line)
            self.assertIn(f"cd {nested} && npm i -g .", line)

    def test_silent_without_a_checkout_or_version(self):
        self.assertIsNone(notice("5.16.19", ""))
        with tempfile.TemporaryDirectory() as empty:
            self.assertIsNone(notice("5.16.19", empty))
        self.assertIsNone(notice("", self._root("5.17.1")))


class TestTurnSummaryWiring(unittest.TestCase):
    def test_turn_summary_carries_the_notice(self):
        from tokensafe.metrics import MetricsTracker
        tmp = tempfile.mkdtemp()
        with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as handle:
            json.dump({"name": "tokensafe", "version": "99.0.0"}, handle)
        tracker = MetricsTracker(db_path=os.path.join(tmp, "metrics.db"))
        summary = tracker.get_turn_summary(root=tmp)
        self.assertIn("install_notice", summary)
        self.assertIn("v99.0.0", summary["install_notice"])
        self.assertIsNone(tracker.get_turn_summary(root=tempfile.mkdtemp())["install_notice"])


if __name__ == "__main__":
    unittest.main()
