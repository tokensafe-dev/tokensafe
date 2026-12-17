"""Tests for the advisory Tier-0 Coach split plan."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from tokensafe.review_coach import render_plan, split_plan


def _cf(path: str, **flags):
    base = {
        "path": path,
        "is_doc": False,
        "is_test": False,
        "ignored_asset": False,
        "is_schema": False,
        "is_infra": False,
        "is_policy": False,
        "hunks": [],
    }
    base.update(flags)
    return SimpleNamespace(**base)


def _assessment(**kwargs):
    base = {
        "files": [],
        "critical_paths_hit": [],
        "contract_changes": [],
        "god_nodes_hit": [],
        "routes_affected": [],
        "hotspots": [],
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


class TestReviewCoach(unittest.TestCase):
    def test_no_split_when_only_docs(self):
        a = _assessment(files=[_cf("README.md", is_doc=True)])
        self.assertFalse(split_plan(a)["suggested"])
        self.assertEqual(render_plan(a), [])

    def test_no_split_when_only_critical(self):
        a = _assessment(
            files=[_cf("src/auth.py")],
            critical_paths_hit=["src/auth.py"],
        )
        self.assertFalse(split_plan(a)["suggested"])

    def test_split_critical_and_mechanical(self):
        a = _assessment(
            files=[
                _cf("src/auth.py"),
                _cf("tests/test_auth.py", is_test=True),
                _cf("README.md", is_doc=True),
            ],
            critical_paths_hit=["src/auth.py"],
        )
        plan = split_plan(a)
        self.assertTrue(plan["suggested"])
        self.assertEqual(plan["critical_files"], ["src/auth.py"])
        self.assertEqual(plan["mechanical_files"], ["tests/test_auth.py", "README.md"])
        lines = render_plan(a)
        self.assertIn("Advisory only", lines[0])
        self.assertTrue(any("src/auth.py" in line for line in lines))
        self.assertTrue(any("README.md" in line for line in lines))

    def test_mechanical_file_not_duplicated_in_critical(self):
        a = _assessment(
            files=[_cf("tests/test_auth.py", is_test=True), _cf("src/app.py")],
            contract_changes=[{"file": "src/app.py"}],
        )
        plan = split_plan(a)
        self.assertEqual(plan["critical_files"], ["src/app.py"])
        self.assertEqual(plan["mechanical_files"], ["tests/test_auth.py"])


if __name__ == "__main__":
    unittest.main()
