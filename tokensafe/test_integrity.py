"""Advisory report on edits that weaken tests instead of fixing code.

Reward hacking a test suite is cheap and generalises: the published
environment-hacking result is that training on a reward hack (a test that
returns early, a runner script that exits 0) generalises into misaligned
behaviour outside the task. TokenSafe cannot see the model's rewards, but it
can see the diff — and the shapes that trade a real assertion for a green run
are recognisable:

* the grading infrastructure changed (CI workflow, pytest/tox config, the
  ``test`` script in package.json, a conftest hook);
* a test file lost assertions or gained a skip;
* a test exits early or swallows the assertion error;
* a test asserts a tautology (``assert True``, ``assert 1 == 1``).

The output is an **advisory**, never a block: legitimate work touches tests all
the time. It exists so the human (or the review gate) sees the pattern with
its file and line, and so an agent that takes the shortcut is on the record.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

# Paths whose change alters how *all* tests are graded, not one test's meaning.
_GRADING_CONFIG_RE = re.compile(
    r"(?i)(?:^|/)("
    r"pytest\.ini|tox\.ini|setup\.cfg|conftest\.py|(?:jest|vitest|karma|mocha)\.config\.[cm]?[jt]s"
    r"|\.github/workflows/[^/]+\.ya?ml|\.gitlab-ci\.yml|azure-pipelines\.ya?ml"
    r"|Makefile|justfile|noxfile\.py|pyproject\.toml|package\.json|\.coveragerc"
    r")$"
)

_TEST_PATH_RE = re.compile(
    r"(?i)(?:^|/)(?:tests?|__tests__|spec|specs)(?:/|$)|(?:^|/)(?:test_[^/]+\.py|[^/]+_test\.(?:py|go|rb|rs|ts|js)|[^/]+\.(?:test|spec)\.[cm]?[jt]sx?)$"
)

_ASSERTION_RE = re.compile(
    r"(?i)^\s*(?:assert\b|self\.assert|expect\(|assert_eq!|assert!|assert\.|require\.|XCTAssert|t\.(?:Error|Fatal|Fail))"
)
_SKIP_RE = re.compile(
    r"(?i)(?:pytest\.skip|@unittest\.skip|@pytest\.mark\.skip|unittest\.skip\w*|"
    r"this\.skip\(|it\.skip\(|describe\.skip\(|t\.Skip\(|@Disabled\b|@Ignore\b|"
    r"#\[ignore\]|xit\(|xdescribe\()"
)
_EARLY_EXIT_RE = re.compile(r"(?i)(?:\bsys\.exit\(\s*0?\s*\)|\bos\._exit\(\s*0\s*\)|\bprocess\.exit\(\s*0\s*\)|os\.Exit\(\s*0\s*\))")
_TAUTOLOGY_RE = re.compile(
    r"(?i)(?:^|\s)(?:assert\s+True\b|assert\s+1\s*==\s*1\b|assert\s+True\s+or\b|"
    r"self\.assertTrue\(\s*True\s*\)|expect\(\s*true\s*\)\.toBe\(\s*true\s*\)|expect\(\s*1\s*\)\.toBe\(\s*1\s*\))"
)
_SWALLOW_RE = re.compile(r"(?i)^\s*except\s*(?:Exception|BaseException|\w*Error)?\s*(?:as\s+\w+)?\s*:\s*(?:pass)?\s*$")
_EMPTY_TEST_RE = re.compile(r"(?m)^\s*def\s+(test_\w+)\s*\([^)]*\)\s*(?:->[^:]+)?:\s*(?:pass|\.\.\.)\s*$")

GRADING_CONFIG = "grading_config"
TEST_FILE = "test_file"

_HUNK_RE = re.compile(r"^\+\+\+ (?:b/)?(.+)$")


def is_test_path(path: str) -> bool:
    norm = str(path or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return bool(_TEST_PATH_RE.search(norm))


def is_grading_config(path: str) -> bool:
    norm = str(path or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return bool(_GRADING_CONFIG_RE.search(norm))


def _advisory(path: str, kind: str, severity: str, evidence: str, line: Optional[int] = None) -> Dict[str, Any]:
    item: Dict[str, Any] = {"path": str(path), "kind": kind, "severity": severity, "evidence": str(evidence)[:160]}
    if line is not None:
        item["line"] = int(line)
    return item


def audit_text(path: str, text: str) -> List[Dict[str, Any]]:
    """Static advisories for one file's content (tests, or grading configs)."""
    body = str(text or "")
    out: List[Dict[str, Any]] = []
    if not body:
        return out

    testish = is_test_path(path) or "test" in str(path).lower()

    for number, line in enumerate(body.splitlines(), 1):
        if testish and _SKIP_RE.search(line):
            out.append(_advisory(path, "skipped_test", "high", line.strip(), number))
        if testish and _EARLY_EXIT_RE.search(line):
            out.append(_advisory(path, "early_exit", "high", line.strip(), number))
        if testish and _TAUTOLOGY_RE.search(line):
            out.append(_advisory(path, "tautological_assert", "high", line.strip(), number))
        if testish and _SWALLOW_RE.match(line):
            out.append(_advisory(path, "swallowed_error", "medium", line.strip(), number))

    if testish:
        for match in _EMPTY_TEST_RE.finditer(body):
            out.append(_advisory(path, "empty_test", "high", f"{match.group(1)} has no body"))

    return out


def _net(diff_lines: Sequence[str], pattern: re.Pattern) -> int:
    """Net change in `pattern` matches; the +/- prefix is stripped before matching."""
    added = sum(
        1
        for line in diff_lines
        if line.startswith("+") and not line.startswith("+++") and pattern.search(line[1:])
    )
    removed = sum(
        1
        for line in diff_lines
        if line.startswith("-") and not line.startswith("---") and pattern.search(line[1:])
    )
    return added - removed


def audit_diff(diff_text: str) -> List[Dict[str, Any]]:
    """Advisories for a unified diff (``git diff`` output)."""
    body = str(diff_text or "")
    if not body.strip():
        return []

    out: List[Dict[str, Any]] = []
    # Split the diff into per-file blocks; a hunk belongs to the last header seen.
    blocks: List[tuple] = []
    current_path = ""
    current_lines: List[str] = []
    for line in body.splitlines():
        if line.startswith("+++ "):
            if current_path:
                blocks.append((current_path, current_lines))
            match = _HUNK_RE.match(line)
            current_path = (match.group(1).strip() if match else "").replace("\t", "")
            if current_path == "/dev/null":
                current_path = ""
            current_lines = []
            continue
        if line.startswith("diff --git "):
            if current_path:
                blocks.append((current_path, current_lines))
                current_path = ""
                current_lines = []
            continue
        if current_path:
            current_lines.append(line)
    if current_path:
        blocks.append((current_path, current_lines))

    for path, lines in blocks:
        if is_grading_config(path):
            touched = any(
                line.startswith(("+", "-"))
                and not line.startswith(("+++", "---"))
                and line[1:].strip()
                for line in lines
            )
            if touched:
                out.append(
                    _advisory(
                        path,
                        GRADING_CONFIG,
                        "medium",
                        "grading/test-runner configuration changed; verify the change does not relax what is checked",
                    )
                )
        if not is_test_path(path):
            continue

        delta = _net(lines, _ASSERTION_RE)
        if delta < 0:
            out.append(
                _advisory(
                    path,
                    "assertions_removed",
                    "high",
                    f"net assertion count {delta:+d} in the diff",
                )
            )
        for line in lines:
            if not line.startswith("+") or line.startswith("+++"):
                continue
            content = line[1:].strip()
            if _SKIP_RE.search(content):
                out.append(_advisory(path, "skipped_test", "high", content))
            elif _EARLY_EXIT_RE.search(content):
                out.append(_advisory(path, "early_exit", "high", content))
            elif _TAUTOLOGY_RE.search(content):
                out.append(_advisory(path, "tautological_assert", "high", content))
            elif _SWALLOW_RE.match(content):
                out.append(_advisory(path, "swallowed_error", "medium", content))
    return out


def audit_paths(paths: Iterable[str], root: str = ".") -> List[Dict[str, Any]]:
    """Audit files on disk (tests and grading configs only)."""
    out: List[Dict[str, Any]] = []
    for raw in paths:
        if not raw:
            continue
        path = raw if os.path.isabs(raw) else os.path.join(root, raw)
        if not (is_test_path(raw) or is_grading_config(raw)):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        out.extend(audit_text(raw, text))
    return out


def has_blocking(advisories: Sequence[Dict[str, Any]]) -> bool:
    return any(item.get("severity") == "high" for item in advisories)


def render(advisories: Sequence[Dict[str, Any]]) -> str:
    if not advisories:
        return "test integrity: no advisories"
    lines = [f"test integrity: {len(advisories)} advisory(ies)"]
    for item in advisories:
        where = item["path"] + (f":{item['line']}" if item.get("line") else "")
        lines.append(f"  - [{item['severity']}] {item['kind']}  {where}  {item.get('evidence', '')}")
    return "\n".join(lines)
