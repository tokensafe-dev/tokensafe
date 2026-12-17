"""Tests for GitHub Check Run inline annotations."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from tokensafe.review_github_app import build_review_annotations


def _finding(file: str, line: int, severity: str = "warning", category: str = "security") -> SimpleNamespace:
    return SimpleNamespace(
        file=file,
        line=line,
        severity=severity,
        category=category,
        message="bad thing",
        fix_hint="fix it",
    )


def _report(findings, files):
    return SimpleNamespace(assessment=SimpleNamespace(files=files), findings=findings)


class TestReviewAnnotations(unittest.TestCase):
    def test_keeps_only_findings_inside_hunks(self):
        files = [
            SimpleNamespace(
                path="src/app.py",
                hunks=[SimpleNamespace(new_start=10, new_count=5)],
            )
        ]
        findings = [
            _finding("src/app.py", 12, severity="blocker"),
            _finding("src/app.py", 30),
            _finding("other.py", 12),
        ]
        annotations = build_review_annotations(_report(findings, files))
        self.assertEqual(len(annotations), 1)
        self.assertEqual(annotations[0]["path"], "src/app.py")
        self.assertEqual(annotations[0]["start_line"], 12)
        self.assertEqual(annotations[0]["end_line"], 12)
        self.assertEqual(annotations[0]["annotation_level"], "failure")
        self.assertIn("Hint: fix it", annotations[0]["message"])

    def test_limit_50(self):
        files = [SimpleNamespace(path="src/app.py", hunks=[SimpleNamespace(new_start=1, new_count=100)])]
        findings = [_finding("src/app.py", i) for i in range(1, 80)]
        annotations = build_review_annotations(_report(findings, files))
        self.assertEqual(len(annotations), 50)

    def test_no_files_no_annotations(self):
        annotations = build_review_annotations(_report([_finding("a.py", 1)], []))
        self.assertEqual(annotations, [])

    def test_deletion_hunk_uses_start_line(self):
        files = [SimpleNamespace(path="a.py", hunks=[SimpleNamespace(new_start=4, new_count=0)])]
        annotations = build_review_annotations(_report([_finding("a.py", 4)], files))
        self.assertEqual(len(annotations), 1)


if __name__ == "__main__":
    unittest.main()
