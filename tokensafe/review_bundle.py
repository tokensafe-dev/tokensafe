"""Portable verification_bundle export and verification for Review Gatekeeper.

Captures baseline behavior fingerprints (`exit_code`, normalized `stdout`/`stderr`
SHA-256 digests, and per-case pass/fail statuses) into a portable JSON bundle
pinned by an independent `bundle_sha256` digest in CI or PR checks.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shlex
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.atomic_io import write_text_atomic
from tokensafe.review_safety import scrub_subprocess_env

BUNDLE_REVISION = "tokensafe-bundle-v1"
_ALLOWED_POSIX_DEVICES = frozenset({"/dev/null", "/dev/zero", "/dev/stdin", "/dev/stdout", "/dev/stderr"})
_ABS_POSIX_PATH_RE = re.compile(r"(?:^|[\s'\"=:(])(/[^\s'\";:,)]+)")
_ABS_WIN_PATH_RE = re.compile(r"(?:^|[\s'\"=:(])([A-Za-z]:\\[^\s'\";:,)]+)")

# Case parsers for common test runners (unittest -v, pytest -v, go test -v, node --test)
_PYTEST_CASE_RE = re.compile(r"^([^\s]+::[^\s\[]+(?:\[[^\]]+\])?)\s+(PASSED|FAILED|SKIPPED|XFAIL|ERROR)\b", re.MULTILINE)
_UNITTEST_CASE_RE = re.compile(r"^([^\s]+)\s+\(([^)]+)\)\s+\.\.\.\s+(ok|FAIL|ERROR|skipped)\b", re.MULTILINE)
_GO_CASE_RE = re.compile(r"^---\s+(PASS|FAIL|SKIP):\s+(\S+)\s+\(", re.MULTILINE)
_NODE_CASE_RE = re.compile(r"^\s*(ok|not ok)\s+\d+\s+-\s+(.+?)\s*(?:#\s*(SKIP|TODO))?$", re.MULTILINE)


class BundleError(ValueError):
    """Raised when a verification bundle fails portability, revision, or SHA-256 checks."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _canonical_json(payload: Dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def compute_bundle_sha256(bundle: Dict[str, Any]) -> str:
    clean = {k: v for k, v in bundle.items() if k != "bundle_sha256"}
    return hashlib.sha256(_canonical_json(clean)).hexdigest()


def _normalize_command(cmd: str, repo_root: str) -> str:
    text = str(cmd or "").strip()
    if not text:
        raise BundleError("bundle_unportable", "test_cmd cannot be empty")
    ws_real = os.path.realpath(repo_root)
    ws_abs = os.path.abspath(repo_root)
    for root in dict.fromkeys((ws_real, ws_abs)):
        if root:
            text = text.replace(root, "{repo}")
    exe_candidates = [sys.executable, os.path.realpath(sys.executable)]
    for exe in dict.fromkeys(exe_candidates):
        if exe:
            text = text.replace(exe, "{python}")

    for match in _ABS_POSIX_PATH_RE.finditer(text):
        found = match.group(1)
        if found in _ALLOWED_POSIX_DEVICES:
            continue
        raise BundleError("bundle_unportable", f"command contains non-portable local path: {found}")
    for match in _ABS_WIN_PATH_RE.finditer(text):
        raise BundleError("bundle_unportable", f"command contains non-portable Windows path: {match.group(1)}")
    return text


def _normalize_output(raw: str, repo_root: str) -> Tuple[str, bool]:
    text = str(raw or "")
    ws_real = os.path.realpath(repo_root)
    ws_abs = os.path.abspath(repo_root)
    tree_dep = False
    for root in dict.fromkeys((ws_real, ws_abs)):
        if root and root in text:
            tree_dep = True
            text = text.replace(root, "{repo}")
    # Strip non-deterministic test-runner timings so stdout_sha256 is reproducible.
    text = re.sub(r"\b(?:in\s+)?\d+\.\d+s\b", "{duration}", text)
    return text, tree_dep


def _normalize_case_id(raw_id: str) -> str:
    text = str(raw_id or "").strip()
    if "[" in text and text.endswith("]"):
        head, _, tail = text.partition("[")
        inner = tail[:-1]
        if any(ch in inner for ch in ("/", "\\", "=", "'", '"', " ")):
            digest = hashlib.sha256(inner.encode("utf-8")).hexdigest()[:16]
            return f"{head}[case-sha256:{digest}]"
    return text


def extract_test_cases(output: str) -> Dict[str, str]:
    """Parse per-case pass/fail/skipped statuses from common test runner outputs."""
    cases: Dict[str, str] = {}
    text = str(output or "")

    for m in _PYTEST_CASE_RE.finditer(text):
        st = m.group(2).upper()
        cases[_normalize_case_id(m.group(1))] = "passed" if st == "PASSED" else ("skipped" if st == "SKIPPED" else "failed")

    for m in _UNITTEST_CASE_RE.finditer(text):
        st = m.group(3).lower()
        cid = _normalize_case_id(f"{m.group(2)}.{m.group(1)}")
        cases[cid] = "passed" if st == "ok" else ("skipped" if st == "skipped" else "failed")

    for m in _GO_CASE_RE.finditer(text):
        st = m.group(1).upper()
        cid = _normalize_case_id(m.group(2))
        cases[cid] = "passed" if st == "PASS" else ("skipped" if st == "SKIP" else "failed")

    for m in _NODE_CASE_RE.finditer(text):
        ok_flag = m.group(1).lower()
        note = (m.group(3) or "").upper()
        cid = _normalize_case_id(m.group(2))
        if note in ("SKIP", "TODO"):
            cases[cid] = "skipped"
        else:
            cases[cid] = "passed" if ok_flag == "ok" else "failed"

    return cases


def _resolve_head_sha(workspace: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", workspace, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def export_bundle(
    workspace: str,
    *,
    test_cmd: str,
    base_sha: str = "",
    output_path: str = "",
    env_keys: Optional[List[str]] = None,
    compare_output_digest: bool = True,
    timeout: float = 120.0,
    allow_execution: bool = True,
    precomputed: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run `test_cmd` on the baseline workspace and export a portable verification bundle."""
    ws = os.path.abspath(workspace or ".")
    norm_cmd = _normalize_command(test_cmd, ws)
    withheld = [str(k) for k in (env_keys or []) if str(k).strip()]

    if precomputed is not None:
        rc = int(precomputed.get("exit_code", 0))
        stdout = str(precomputed.get("stdout") or "")
        stderr = str(precomputed.get("stderr") or "")
    else:
        if not allow_execution:
            raise BundleError("execution_required", "export_bundle requires allow_execution=True or precomputed output")
        _q = (lambda s: subprocess.list2cmdline([s])) if os.name == "nt" else shlex.quote
        exec_cmd = norm_cmd.replace("{python}", _q(sys.executable)).replace("{repo}", _q(ws))
        proc = subprocess.run(
            exec_cmd,
            shell=True,
            cwd=ws,
            env=scrub_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=max(5.0, float(timeout)),
            check=False,
        )
        rc = int(proc.returncode)
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""

    norm_out, out_tree = _normalize_output(stdout, ws)
    norm_err, err_tree = _normalize_output(stderr, ws)
    cases = extract_test_cases(stdout + "\n" + stderr)

    bundle: Dict[str, Any] = {
        "schema_version": 1,
        "verifier_revision": BUNDLE_REVISION,
        "base_sha": base_sha or _resolve_head_sha(ws),
        "test_cmd": norm_cmd,
        "exit_code": rc,
        "stdout_sha256": hashlib.sha256(norm_out.encode("utf-8")).hexdigest(),
        "stderr_sha256": hashlib.sha256(norm_err.encode("utf-8")).hexdigest(),
        "compare_output_digest": bool(compare_output_digest),
        "tree_dependent_output": {"stdout": out_tree, "stderr": err_tree},
        "cases": cases,
        "withheld": {k: "withheld" for k in withheld},
    }
    digest = compute_bundle_sha256(bundle)
    bundle["bundle_sha256"] = digest

    if output_path:
        write_text_atomic(output_path, json.dumps(bundle, indent=2, ensure_ascii=False) + "\n")

    return {"bundle": bundle, "bundle_sha256": digest, "withheld": withheld, "output_path": output_path}


def verify_bundle(
    workspace: str,
    bundle_path: str,
    *,
    expected_sha256: str,
    python_bin: str = "",
    timeout: float = 120.0,
    allow_execution: bool = False,
    precomputed: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Verify a candidate workspace against a pinned `verification_bundle.json`."""
    if not expected_sha256 or not str(expected_sha256).strip():
        raise BundleError("bundle_integrity_mismatch", "expected_sha256 is required")
    with open(bundle_path, "r", encoding="utf-8") as fh:
        bundle = json.load(fh)

    if str(bundle.get("verifier_revision") or "") != BUNDLE_REVISION:
        raise BundleError(
            "bundle_unsupported_revision",
            f"unsupported verifier_revision {bundle.get('verifier_revision')!r}",
        )

    actual_sha = compute_bundle_sha256(bundle)
    if not hmac.compare_digest(actual_sha.lower(), str(expected_sha256).strip().lower()):
        raise BundleError(
            "bundle_integrity_mismatch",
            f"bundle sha256 mismatch: expected {expected_sha256}, got {actual_sha}",
        )

    ws = os.path.abspath(workspace or ".")
    norm_cmd = _normalize_command(str(bundle.get("test_cmd") or ""), ws)

    if precomputed is not None:
        rc = int(precomputed.get("exit_code", 0))
        stdout = str(precomputed.get("stdout") or "")
        stderr = str(precomputed.get("stderr") or "")
    else:
        if not allow_execution:
            raise BundleError("execution_required", "verify_bundle requires allow_execution=True to run checks")
        _q = (lambda s: subprocess.list2cmdline([s])) if os.name == "nt" else shlex.quote
        exec_cmd = norm_cmd.replace("{python}", _q(python_bin or sys.executable)).replace("{repo}", _q(ws))
        proc = subprocess.run(
            exec_cmd,
            shell=True,
            cwd=ws,
            env=scrub_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=max(5.0, float(timeout)),
            check=False,
        )
        rc = int(proc.returncode)
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""

    norm_out, _ = _normalize_output(stdout, ws)
    norm_err, _ = _normalize_output(stderr, ws)
    cand_out_sha = hashlib.sha256(norm_out.encode("utf-8")).hexdigest()
    cand_err_sha = hashlib.sha256(norm_err.encode("utf-8")).hexdigest()
    cand_cases = extract_test_cases(stdout + "\n" + stderr)

    base_cases = bundle.get("cases") or {}
    missing_cases = sorted(
        cid for cid, status in base_cases.items() if status == "passed" and cid not in cand_cases
    )
    regressed_cases = sorted(
        cid for cid, status in base_cases.items()
        if status == "passed" and cid in cand_cases and cand_cases[cid] != "passed"
    )
    verified_cases = sorted(
        cid for cid, status in base_cases.items()
        if status == "passed" and cand_cases.get(cid) == "passed"
    )

    exit_ok = rc == int(bundle.get("exit_code", 0))
    tree_flags = bundle.get("tree_dependent_output") or {}
    check_digest = bool(bundle.get("compare_output_digest", True))
    out_match = True
    err_match = True
    if check_digest:
        if not tree_flags.get("stdout"):
            out_match = cand_out_sha == bundle.get("stdout_sha256")
        if not tree_flags.get("stderr"):
            err_match = cand_err_sha == bundle.get("stderr_sha256")

    passed = exit_ok and out_match and err_match and not missing_cases and not regressed_cases
    return {
        "passed": passed,
        "bundle_sha256": actual_sha,
        "exit_code": rc,
        "expected_exit_code": int(bundle.get("exit_code", 0)),
        "exit_code_match": exit_ok,
        "stdout_match": out_match,
        "stderr_match": err_match,
        "missing_cases": missing_cases,
        "regressed_cases": regressed_cases,
        "verified_cases_count": len(verified_cases),
        "withheld": list((bundle.get("withheld") or {}).keys()),
    }
