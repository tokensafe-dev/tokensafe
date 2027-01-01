"""Local Deterministic Auto-Fix Micro-Loop for `apply_edits`.

Runs strictly safe, non-semantic import/format fixes (`ruff check --fix --select I,F401`
for Python, `gofmt -w` for Go) ONLY on the edited file(s) with a bounded 3s timeout
before `verify` executes, eliminating wasted frontier round-trips on trivial lint issues.
Pure Python stdlib. Fail-open everywhere. Kill switch: `TOKENSAFE_EDIT_AUTOFIX=0`.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from typing import Dict, List

_TIMEOUT_S = 3.0


def edit_autofix_enabled() -> bool:
    return os.environ.get("TOKENSAFE_EDIT_AUTOFIX", "1").strip().lower() not in ("0", "false", "no", "off")


def run_safe_autofix(edited_paths: List[str], *, cwd: str = "") -> Dict[str, List[str]]:
    """Run safe local import/format fixes on edited files; returns `{fixed, skipped}`.

    `fixed` holds the given paths whose bytes really changed."""
    fixed: List[str] = []
    skipped: List[str] = []
    if not edit_autofix_enabled() or not edited_paths:
        return {"fixed": fixed, "skipped": skipped}

    def _bytes(path: str) -> bytes:
        try:
            with open(path, "rb") as handle:
                return handle.read()
        except OSError:
            return b""

    py_files = [p for p in edited_paths if p.endswith(".py") and os.path.isfile(p)]
    go_files = [p for p in edited_paths if p.endswith(".go") and os.path.isfile(p)]

    before = {p: _bytes(p) for p in py_files + go_files}
    if py_files and shutil.which("ruff"):
        try:
            proc = subprocess.run(
                ["ruff", "check", "--fix", "--select", "I,F401", "--quiet", "--", *py_files],
                check=False,
                cwd=cwd or None,
                capture_output=True,
                text=True,
                timeout=_TIMEOUT_S,
            )
            if proc.returncode == 0:
                fixed.extend(p for p in py_files if _bytes(p) != before[p])
            else:
                skipped.extend(os.path.basename(p) for p in py_files)
        except Exception:
            skipped.extend(os.path.basename(p) for p in py_files)

    if go_files and shutil.which("gofmt"):
        try:
            proc = subprocess.run(
                ["gofmt", "-w", "--", *go_files],
                check=False,
                cwd=cwd or None,
                capture_output=True,
                text=True,
                timeout=_TIMEOUT_S,
            )
            if proc.returncode == 0:
                fixed.extend(p for p in go_files if _bytes(p) != before[p])
            else:
                skipped.extend(os.path.basename(p) for p in go_files)
        except Exception:
            skipped.extend(os.path.basename(p) for p in go_files)

    return {"fixed": fixed, "skipped": skipped}
