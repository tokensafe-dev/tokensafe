"""Pre-PR verification gate, token-minimal Critic Bundle, and optional Gemini critic.

Deterministic checks run locally with zero LLM cost:
  1. TokenSafeGuard security & hygiene scan on added diff lines
  2. SecretRedactor leak scan
  3. Syntax validation (python-ast / node --check via syntax_guard)
  4. Optional test / OUMV verification

Semantic critic is OPT-IN (``semantic_critic.enabled: true`` or ``--critic``):
  - Sends a secret-redacted, DiffSlicer + oumv_brief bundle (~5-10x smaller than raw diffs)
    to the TokenSafe Cloud ``/api/distill`` endpoint with ``mode="review"`` (reusing the
    backend's Gemini pipeline) or BYOK Gemini when self-hosted.
  - In IDE MCP mode, the Critic Bundle can also be returned directly to the calling agent
    with zero external network calls.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.atomic_io import write_text_atomic
from tokensafe.cloud_url import cloud_base_url
from tokensafe.guard import TokenSafeGuard
from tokensafe.license_manager import LicenseManager
from tokensafe.oumv_brief import build_brief
from tokensafe.review_contracts import decision_action
from tokensafe.review_policy import (
    check_access,
    load_config,
    load_loop_state,
    record_review_run,
    save_loop_state,
)
from tokensafe.review_router import RiskAssessment, assess_risk, resolve_workspace
from tokensafe.secret_redactor import SecretRedactor
from tokensafe.syntax_guard import check_syntax
from tokensafe.tokenizer import count_tokens

# `.tokensafe/review.json` inside a working tree is attacker-controlled: a
# cloned repository, or a branch the user checked out, must not choose the
# shell command the gate runs. The GitHub App already reads that file from the
# base ref (review_github_app._load_base_policy); local callers have no
# prompt of their own, so the repo value is ignored unless the user opts in.
_UNTRUSTED_REPO_CONFIG_SOURCES = frozenset({"mcp", "acp", "panel", "hook", "hook_pre_push"})


def _is_untrusted_repo_config_source(source: Any) -> bool:
    s = str(source or "").strip().lower()
    return s in _UNTRUSTED_REPO_CONFIG_SOURCES or s.startswith("hook")
_REPO_TEST_CMD_OPT_IN_ENV = "TOKENSAFE_REVIEW_ALLOW_REPO_TEST_CMD"


def _repo_test_command_opt_in() -> bool:
    raw = os.environ.get(_REPO_TEST_CMD_OPT_IN_ENV, "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _is_panel_job() -> bool:
    raw = os.environ.get("TOKENSAFE_PANEL_JOB", "").strip().lower()
    return raw in ("1", "true", "yes", "on")


_CRITIC_SYSTEM_PROMPT = (
    "You are a senior code reviewer gatekeeper. Inspect ONLY the provided AST-sliced diff "
    "and call-site brief. Ignore style nitpicks. Report at most 3 real bugs, broken invariants, "
    "race conditions, missing edge-case guards, or architectural boundary violations.\n"
    "Every finding MUST include quote: the exact added or removed diff line it refers to, "
    "without the leading + or -. Findings without a verbatim quote are discarded.\n"
    "Output strictly valid JSON array: "
    '[{"file":"...","symbol":"...","line":1,"severity":"blocker|warning","category":"...",'
    '"quote":"exact added or removed diff line","fix_hint":"..."}]. '
    "If no real issues exist, output []."
)


@dataclass
class ReviewFinding:
    file: str
    symbol: str
    line: int
    severity: str  # "blocker" | "warning"
    category: str  # "security" | "secret" | "syntax" | "tests" | "semantic"
    message: str
    fix_hint: str
    quote: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "file": self.file,
            "symbol": self.symbol,
            "line": self.line,
            "severity": self.severity,
            "category": self.category,
            "message": self.message,
            "fix_hint": self.fix_hint,
            "quote": self.quote,
        }


@dataclass
class VerificationEvidence:
    security_guard: str = "passed"
    secret_scan: str = "passed"
    syntax_check: str = "passed"
    tests_check: str = "skipped"
    tests_source: str = "none"  # none | local | github
    ci_checks: str = "skipped"  # skipped | passed | failed | pending
    contracts_unchanged: bool = True
    details: List[str] = field(default_factory=list)
    unknowns: List[Dict[str, str]] = field(default_factory=list)
    bundle_verdict: str = "skipped"
    bundle_sha256: str = ""
    oumv_verdict: str = "skipped"  # skipped | passed | failed
    oumv_stack: str = ""
    oumv_details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "security_guard": self.security_guard,
            "secret_scan": self.secret_scan,
            "syntax_check": self.syntax_check,
            "tests_check": self.tests_check,
            "tests_source": self.tests_source,
            "ci_checks": self.ci_checks,
            "contracts_unchanged": self.contracts_unchanged,
            "details": self.details,
            "unknowns": self.unknowns,
        }
        if self.bundle_verdict != "skipped" or self.bundle_sha256:
            payload["bundle_verdict"] = self.bundle_verdict
            payload["bundle_sha256"] = self.bundle_sha256
        if self.oumv_verdict != "skipped" or self.oumv_details:
            payload["oumv_verdict"] = self.oumv_verdict
            payload["oumv_stack"] = self.oumv_stack
            payload["oumv_details"] = self.oumv_details
        return payload


@dataclass
class ReviewReport:
    allowed: bool
    tier: str
    mode: str
    auto_merge_eligible: bool
    gate_passed: bool
    assessment: RiskAssessment
    evidence: VerificationEvidence
    findings: List[ReviewFinding]
    critic_status: str
    critic_bundle: Optional[Dict[str, Any]] = None
    critic_findings_dropped: int = 0
    loop_count: int = 0
    max_loops: int = 2
    access_error: str = ""
    policy_hash: str = ""
    policy_source: str = ""
    stage: str = "report"
    action: str = "none"
    decision_id: str = ""
    evaluator: str = "engine-graph"
    rules_fired: List[str] = field(default_factory=list)
    source: str = "cli"
    routing: Dict[str, Any] = field(default_factory=dict)
    rules: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self, include_bundle: bool = False) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "allowed": self.allowed,
            "tier": self.tier,
            "mode": self.mode,
            "auto_merge_eligible": self.auto_merge_eligible,
            "gate_passed": self.gate_passed,
            "assessment": self.assessment.to_dict(),
            "evidence": self.evidence.to_dict(),
            "findings": [f.to_dict() for f in self.findings],
            "critic_status": self.critic_status,
            "critic_findings_dropped": self.critic_findings_dropped,
            "loop_count": self.loop_count,
            "max_loops": self.max_loops,
            "policy_hash": self.policy_hash,
            "policy_source": self.policy_source,
            "stage": self.stage,
            "action": self.action,
            "decision_id": self.decision_id,
            "evaluator": self.evaluator,
            "rules_fired": self.rules_fired,
            "routing": self.routing,
            "rules": self.rules,
        }
        if self.access_error:
            payload["access_error"] = self.access_error
        if include_bundle and self.critic_bundle is not None:
            payload["critic_bundle"] = self.critic_bundle
        return payload


def _git_cat_file_batch(workspace: str, specs: List[Tuple[str, str]]) -> Dict[str, str]:
    """Fetch multiple git blob specs (rel_path, git_object_spec) in one process."""
    if not specs:
        return {}
    stdin_bytes = ("\n".join(spec for _, spec in specs) + "\n").encode("utf-8", errors="surrogateescape")
    try:
        proc = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=workspace,
            input=stdin_bytes,
            capture_output=True,
            timeout=15.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0 or not proc.stdout:
        return {}
    out: Dict[str, str] = {}
    buf = proc.stdout
    pos = 0
    for rel_path, _ in specs:
        nl = buf.find(b"\n", pos)
        if nl == -1:
            break
        header = buf[pos:nl].decode("utf-8", errors="replace").strip()
        pos = nl + 1
        if header.endswith(" missing") or " missing" in header:
            continue
        parts = header.split()
        if len(parts) < 3:
            break
        try:
            size = int(parts[-1])
        except ValueError:
            break
        blob = buf[pos : pos + size]
        pos += size
        if pos < len(buf) and buf[pos : pos + 1] == b"\n":
            pos += 1
        out[rel_path] = blob.decode("utf-8", errors="replace")
    return out


def _run_oumv_verification(
    workspace: str,
    assessment: RiskAssessment,
    evidence: VerificationEvidence,
) -> None:
    """Offline OUMV static verify for changed files inside an OUMV-supported stack.

    Evidence only: nothing is executed and no finding is emitted. ``UNKNOWN``
    (target not in the static graph) is not proof of a regression, and real
    static failures (syntax, missing workspace) already block via the checks above.
    """
    try:
        from tokensafe.oumv_gateway import OUMVGateway
        from tokensafe.retrofit import is_path_in_supported_oumv_scope
    except Exception:
        return
    verify_static = getattr(OUMVGateway, "_static_verify", None)
    if verify_static is None:
        return

    targets: List[str] = []
    providers: List[str] = []
    for cf in assessment.files:
        if cf.ignored_asset or cf.is_doc:
            continue
        try:
            pkg = is_path_in_supported_oumv_scope(workspace, cf.path, use_cache=True)
        except Exception:
            pkg = None
        if not isinstance(pkg, dict):
            continue
        targets.append(cf.path)
        provider = str(pkg.get("provider") or pkg.get("role") or "").strip()
        if provider and provider not in providers:
            providers.append(provider)
    if not targets:
        return

    evidence.oumv_stack = ",".join(providers)
    details: Dict[str, Any] = {}
    passed = 0
    failed = 0
    for rel in targets[:10]:
        try:
            res = verify_static(rel, "invoke", {}, workspace, None) or {}
        except Exception as exc:
            details[rel] = {"status": "ERROR", "reason": str(exc)[:160]}
            continue
        status = str(res.get("status") or "UNKNOWN").upper()
        checks = res.get("checks") if isinstance(res.get("checks"), dict) else {}
        surface = checks.get("staticSurface") if isinstance(checks.get("staticSurface"), dict) else {}
        entry: Dict[str, Any] = {"status": status, "mode": res.get("mode")}
        if surface:
            entry["staticSurface"] = surface
        syntax = checks.get("syntax") if isinstance(checks.get("syntax"), dict) else {}
        if syntax:
            entry["syntax"] = syntax.get("status")
        details[rel] = entry
        if status == "FAILED":
            failed += 1
        elif status == "STATIC_PASSED":
            passed += 1
    evidence.oumv_details = details
    if failed:
        evidence.oumv_verdict = "failed"
        evidence.details.append(
            f"OUMV static verify: {failed} of {len(details)} changed file(s) failed static checks"
        )
    elif passed:
        evidence.oumv_verdict = "passed"


def run_deterministic_gate(
    workspace: str,
    assessment: RiskAssessment,
    *,
    test_cmd: Optional[str] = None,
    test_timeout: float = 120.0,
    oumv_verify: bool = False,
) -> Tuple[VerificationEvidence, List[ReviewFinding]]:
    """Run zero-LLM security, secret, syntax, and optional test checks."""
    ws = os.path.abspath(workspace or ".")
    evidence = VerificationEvidence(contracts_unchanged=(len(assessment.contract_changes) == 0))
    findings: List[ReviewFinding] = []

    head_ref = str(getattr(assessment, "head_ref", "") or "")
    batch_blobs: Dict[str, str] = {}
    if head_ref == "STAGED":
        specs = [(cf.path, f":{cf.path}") for cf in assessment.files if not cf.ignored_asset and not cf.is_doc]
        batch_blobs = _git_cat_file_batch(ws, specs)
    elif head_ref and head_ref not in ("WORKING", "HEAD"):
        specs = [(cf.path, f"{head_ref}:{cf.path}") for cf in assessment.files if not cf.ignored_asset and not cf.is_doc]
        batch_blobs = _git_cat_file_batch(ws, specs)

    syntax_ran = False
    for cf in assessment.files:
        if cf.ignored_asset:
            continue

        added_chunks = [txt for hunk in cf.hunks for _, txt in hunk.added_lines]
        added_text = "\n".join(added_chunks)
        first_line = cf.hunks[0].added_lines[0][0] if (cf.hunks and cf.hunks[0].added_lines) else 1
        first_sym = (
            cf.hunks[0].symbols[0]["name"]
            if (cf.hunks and cf.hunks[0].symbols)
            else os.path.basename(cf.path)
        )

        if added_text.strip():
            guard_res = TokenSafeGuard.inspect_file_write(cf.path, added_text)
            if guard_res.blocked:
                evidence.security_guard = "failed"
                findings.append(
                    ReviewFinding(
                        file=cf.path,
                        symbol=first_sym,
                        line=first_line,
                        severity="blocker",
                        category="security",
                        message=str(guard_res.reason or f"Blocked by {guard_res.check_name}"),
                        fix_hint=f"Resolve {guard_res.check_name or 'security guard'} violation in {cf.path}.",
                    )
                )

            _, sec_count, sec_types = SecretRedactor.redact_text(added_text)
            if sec_count > 0:
                evidence.secret_scan = "failed"
                findings.append(
                    ReviewFinding(
                        file=cf.path,
                        symbol=first_sym,
                        line=first_line,
                        severity="blocker",
                        category="secret",
                        message=f"Detected {sec_count} potential secret(s): {', '.join(sec_types)}",
                        fix_hint="Move credentials to environment variables; never commit secrets or fallback keys.",
                    )
                )

        abs_path = os.path.join(ws, cf.path)
        if not cf.is_doc:
            head_ref = str(getattr(assessment, "head_ref", "") or "")
            full_content = batch_blobs.get(cf.path)
            try:
                if full_content is None and os.path.isfile(abs_path):
                    with open(abs_path, "r", encoding="utf-8", errors="replace") as fh:
                        full_content = fh.read()
                if full_content is not None:
                    syn = check_syntax(abs_path, full_content)
                    if syn.get("status") == "passed":
                        syntax_ran = True
                    elif syn.get("status") == "failed":
                        evidence.syntax_check = "failed"
                        findings.append(
                            ReviewFinding(
                                file=cf.path,
                                symbol=first_sym,
                                line=first_line,
                                severity="blocker",
                                category="syntax",
                                message=f"Syntax check failed ({syn.get('tool')}): {syn.get('error')}",
                                fix_hint=f"Fix syntax error in {cf.path}: {syn.get('error')}",
                            )
                        )
            except OSError:
                pass

    if not syntax_ran and evidence.syntax_check == "passed":
        evidence.syntax_check = "skipped"

    if oumv_verify:
        _run_oumv_verification(ws, assessment, evidence)

    if test_cmd:
        evidence.tests_source = "local"
        try:
            proc = subprocess.run(
                test_cmd,
                shell=True,
                cwd=ws,
                capture_output=True,
                text=True,
                timeout=max(10.0, float(test_timeout or 120.0)),
                check=False,
            )
            if proc.returncode == 0:
                evidence.tests_check = "passed"
            else:
                evidence.tests_check = "failed"
                tail = "\n".join((proc.stderr or proc.stdout or "").splitlines()[-8:])
                findings.append(
                    ReviewFinding(
                        file="(test suite)",
                        symbol=test_cmd,
                        line=1,
                        severity="blocker",
                        category="tests",
                        message=f"Test command failed (exit {proc.returncode}): {tail[:240]}",
                        fix_hint="Fix failing tests before pushing or opening PR.",
                    )
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            evidence.tests_check = "failed"
            findings.append(
                ReviewFinding(
                    file="(test suite)",
                    symbol=test_cmd,
                    line=1,
                    severity="blocker",
                    category="tests",
                    message=f"Test command failed/timed out: {exc}",
                    fix_hint="Verify test suite completes within budget.",
                )
            )

    return evidence, findings


def build_critic_bundle(
    workspace: str,
    assessment: RiskAssessment,
    *,
    max_tokens: int = 4000,
) -> Dict[str, Any]:
    """Assemble a token-minimal semantic critic payload (DiffSlicer + oumv_brief)."""
    ws = os.path.abspath(workspace or ".")
    sections: List[str] = [
        f"RISK_ROUTER: tier={assessment.tier} score={assessment.score} "
        f"god_nodes={len(assessment.god_nodes_hit)} routes={len(assessment.routes_affected)} "
        f"blast_radius_files={len(assessment.blast_radius_files)}",
    ]
    if assessment.reasons:
        sections.append("REASONS: " + " | ".join(assessment.reasons[:4]))

    brief_seen = set()
    brief_blocks: List[str] = []
    for hunk in assessment.hotspots[:3]:
        if hunk.file in brief_seen:
            continue
        brief_seen.add(hunk.file)
        sym_name = hunk.symbols[0]["name"] if hunk.symbols else None
        try:
            # Symbol targets resolve across the graph; a relative path only works
            # when the repo root name is not also a top-level package directory.
            brief = build_brief(ws, sym_name or hunk.file, symbol=sym_name)
            call_sites = brief.get("callSites") or {}
            brief_blocks.append(
                json.dumps(
                    {
                        "file": hunk.file,
                        "symbol": sym_name,
                        "reasons": hunk.hotspot_reasons,
                        "exports": (brief.get("exports") or [])[:10],
                        "callers": (call_sites.get("edges") or [])[:8],
                        "skeleton": str(brief.get("skeleton") or "")[:1200],
                    },
                    ensure_ascii=False,
                )
            )
        except Exception:
            continue

    if brief_blocks:
        sections.append("HOTSPOT_BRIEFS:\n" + "\n".join(brief_blocks))

    diff_part = assessment.sliced_diff or ""
    if diff_part and assessment.hotspots:
        hotspot_files = {h.file for h in assessment.hotspots}
        chunks = re.split(r"(?=^diff --git )", diff_part, flags=re.MULTILINE)
        prioritized, rest = [], []
        for chunk in chunks:
            if not chunk.strip():
                continue
            if any(f" b/{hf}" in chunk.splitlines()[0] or f" a/{hf} " in chunk.splitlines()[0] for hf in hotspot_files):
                prioritized.append(chunk)
            else:
                rest.append(chunk)
        if prioritized:
            diff_part = "".join(prioritized + rest)
    header_text = "\n\n".join(sections)
    combined = f"{header_text}\n\nSLICED_DIFF:\n{diff_part}".strip()

    # Enforce strict token cap by trimming diff tail if needed
    cur_tokens = count_tokens(combined)
    if cur_tokens > max_tokens and diff_part:
        ratio = max(0.2, (max_tokens - count_tokens(header_text)) / max(1, count_tokens(diff_part)))
        char_budget = max(400, int(len(diff_part) * ratio))
        combined = f"{header_text}\n\nSLICED_DIFF (truncated to budget):\n{diff_part[:char_budget]}".strip()
        cur_tokens = count_tokens(combined)

    # Last resort: hotspot briefs + reasons can exceed the budget on their own.
    if cur_tokens > max_tokens and combined:
        char_budget = max(400, int(len(combined) * (max_tokens / max(1, cur_tokens))))
        combined = combined[:char_budget] + "\n[critic bundle truncated to token budget]"
        cur_tokens = count_tokens(combined)

    return {
        "text": combined,
        "tokens": cur_tokens,
        "orig_diff_tokens": assessment.orig_diff_tokens,
        "hotspot_files": sorted(brief_seen),
    }


def _parse_critic_findings(raw_text: str) -> Tuple[List[ReviewFinding], bool]:
    """Parse the critic JSON array. Returns (findings, parsed_ok).

    `parsed_ok=False` means the provider answered but not in the review shape
    (e.g. a version-skewed API returning an S-expression); the caller must not
    report that as a clean review. An empty array is only trusted when the whole
    answer is a JSON array — a stray `[ ]` inside prose is not a review.
    """
    text = (raw_text or "").strip()
    if not text:
        return [], False
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()

    def _build(arr: Any) -> Optional[List[ReviewFinding]]:
        if not isinstance(arr, list):
            return None
        parsed: List[ReviewFinding] = []
        for item in arr[:3]:
            if not isinstance(item, dict):
                return None
            sev = str(item.get("severity") or "warning").lower()
            if sev not in ("blocker", "warning"):
                sev = "warning"
            parsed.append(
                ReviewFinding(
                    file=str(item.get("file") or ""),
                    symbol=str(item.get("symbol") or ""),
                    line=int(item.get("line") or 1),
                    severity=sev,
                    category="semantic",
                    message=str(item.get("category") or "semantic_review"),
                    fix_hint=str(item.get("fix_hint") or ""),
                    quote=str(item.get("quote") or ""),
                )
            )
        return parsed

    # A bare (optionally fenced) JSON array is authoritative, including [].
    try:
        whole = json.loads(text)
    except json.JSONDecodeError:
        whole = None
    if isinstance(whole, list):
        built = _build(whole)
        if built is not None:
            return built, True

    # Prose-wrapped arrays are accepted only when they carry review objects.
    m = re.search(r"\[.*\]", text, re.DOTALL)
    if m:
        try:
            arr = json.loads(m.group(0))
        except json.JSONDecodeError:
            arr = None
        built = _build(arr) if arr else None
        if built:
            return built, True
    return [], False


def _normalize_path(value: str) -> str:
    path = str(value or "").replace("\\", "/").strip()
    while path.startswith("./"):
        path = path[2:]
    return path


def _normalize_quote(value: str) -> str:
    return " ".join(str(value or "").split())


def _filter_critic_findings(
    findings: List[ReviewFinding], assessment: RiskAssessment
) -> Tuple[List[ReviewFinding], int]:
    """Drop findings that do not quote an exact added/removed diff line.

    A model objection is only actionable when it points at a line that is really
    in the change. Findings with an empty quote, an unknown file, or a quote
    that does not appear verbatim in that file's hunks are discarded.
    """
    evidence: Dict[str, set] = {}
    for changed in assessment.files:
        lines = evidence.setdefault(_normalize_path(changed.path), set())
        for hunk in changed.hunks:
            for _, text in hunk.added_lines:
                lines.add(_normalize_quote(text))
            for text in hunk.removed_lines:
                lines.add(_normalize_quote(text))
    kept: List[ReviewFinding] = []
    for finding in findings:
        path = _normalize_path(finding.file)
        quote = _normalize_quote(finding.quote)
        if quote and path in evidence and quote in evidence[path]:
            kept.append(finding)
    return kept, len(findings) - len(kept)


_CRITIC_PROMPT_VERSION = "v2"
_CRITIC_CACHE_TTL_SEC = 7 * 86400.0
_CRITIC_CACHE_MAX_ENTRIES = 256
_CRITIC_RESPONSE_SCHEMA: Dict[str, Any] = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "file": {"type": "STRING"},
            "symbol": {"type": "STRING"},
            "line": {"type": "INTEGER"},
            "severity": {"type": "STRING", "enum": ["blocker", "warning"]},
            "category": {"type": "STRING"},
            "quote": {"type": "STRING"},
            "fix_hint": {"type": "STRING"},
        },
        "required": ["file", "severity", "quote", "fix_hint"],
    },
}


def _critic_cache_file() -> str:
    home = os.environ.get("TOKENSAFE_HOME") or os.path.expanduser("~/.tokensafe")
    return os.path.join(home, "cache", "review_critic", "cache.json")


def _load_critic_cache(key: str) -> Optional[Tuple[str, List[ReviewFinding]]]:
    if not key:
        return None
    path = _critic_cache_file()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return None
        entry = data.get(key)
        if not isinstance(entry, dict):
            return None
        if (time.time() - float(entry.get("ts") or 0)) > _CRITIC_CACHE_TTL_SEC:
            return None
        status = str(entry.get("status") or "cloud_gemini_ok")
        findings = [
            ReviewFinding(
                file=str(f.get("file") or ""),
                symbol=str(f.get("symbol") or ""),
                line=int(f.get("line") or 1),
                severity=str(f.get("severity") or "warning"),
                category=str(f.get("category") or "semantic"),
                message=str(f.get("message") or f.get("fix_hint") or "Semantic critic finding"),
                fix_hint=str(f.get("fix_hint") or ""),
                quote=str(f.get("quote") or ""),
            )
            for f in entry.get("findings") or []
            if isinstance(f, dict)
        ]
        return status, findings
    except Exception:
        return None


def _store_critic_cache(key: str, status: str, findings: List[ReviewFinding]) -> None:
    if not key or not status.endswith("_ok"):
        return
    path = _critic_cache_file()
    try:
        data: Dict[str, Any] = {}
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}
        now = time.time()
        data = {
            k: v
            for k, v in data.items()
            if isinstance(v, dict) and (now - float(v.get("ts") or 0)) <= _CRITIC_CACHE_TTL_SEC
        }
        data[key] = {
            "ts": now,
            "status": status,
            "findings": [f.to_dict() for f in findings],
        }
        if len(data) > _CRITIC_CACHE_MAX_ENTRIES:
            ordered = sorted(data.items(), key=lambda kv: float((kv[1] or {}).get("ts") or 0), reverse=True)
            data = dict(ordered[:_CRITIC_CACHE_MAX_ENTRIES])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_text_atomic(path, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    except Exception:
        pass


def run_semantic_critic(
    bundle_text: str,
    *,
    provider: str = "cloud",
    timeout: float = 25.0,
    cache_key: Optional[str] = None,
) -> Tuple[str, List[ReviewFinding]]:
    """Invoke optional backend Gemini critic (/api/distill mode='review') or BYOK Gemini."""
    if cache_key:
        cached = _load_critic_cache(cache_key)
        if cached is not None:
            return cached

    scrubbed, _, _ = SecretRedactor.redact_text(bundle_text or "")
    prompt_body = f"{_CRITIC_SYSTEM_PROMPT}\n\n{scrubbed}"

    # 1. Preferred: TokenSafe backend (/api/distill mode='review' powered by Gemini)
    if provider in ("cloud", "auto"):
        lic_key = LicenseManager.get_active_license_key()
        if lic_key:
            endpoint = f"{cloud_base_url()}/api/distill"
            payload = {"prompt": prompt_body, "mode": "review"}
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {lic_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "TokenSafe-ReviewGatekeeper/1.0",
                },
            )
            try:
                from tokensafe.ssl_context import shared_ssl_context

                ssl_ctx = shared_ssl_context()
                ctx_mgr = (
                    urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx)
                    if ssl_ctx is not None
                    else urllib.request.urlopen(req, timeout=timeout)
                )
                with ctx_mgr as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        if isinstance(data, dict) and data.get("success") is False:
                            return "cloud_gemini_unparsed", []
                        raw = str(data.get("distilled") or data.get("result") or "")
                        findings, parsed_ok = _parse_critic_findings(raw)
                        status = "cloud_gemini_ok" if parsed_ok else "cloud_gemini_unparsed"
                        if parsed_ok and cache_key:
                            _store_critic_cache(cache_key, status, findings)
                        return status, findings
            except Exception:
                pass

    # 2. Optional self-hosted BYOK Gemini fallback
    gemini_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if gemini_key:
        model = (os.environ.get("TOKENSAFE_REVIEW_GEMINI_MODEL") or "gemini-2.5-flash").strip()
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        body = {
            "systemInstruction": {"parts": [{"text": _CRITIC_SYSTEM_PROMPT}]},
            "contents": [{"parts": [{"text": scrubbed}]}],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": 600,
                "responseMimeType": "application/json",
                "responseSchema": _CRITIC_RESPONSE_SCHEMA,
            },
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": gemini_key,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    cands = data.get("candidates") or []
                    parts = (cands[0].get("content") or {}).get("parts") if cands else []
                    raw = str(parts[0].get("text") or "") if parts else ""
                    findings, parsed_ok = _parse_critic_findings(raw)
                    status = "byok_gemini_ok" if parsed_ok else "byok_gemini_unparsed"
                    if parsed_ok and cache_key:
                        _store_critic_cache(cache_key, status, findings)
                    return status, findings
        except Exception:
            pass

    return "unavailable", []


def _apply_ci_evidence(
    cfg: Dict[str, Any],
    evidence: VerificationEvidence,
    ci_evidence: Optional[Dict[str, Any]],
) -> List[ReviewFinding]:
    """Fold GitHub check-runs/statuses into the deterministic verdict."""
    if not isinstance(ci_evidence, dict):
        return []
    if not bool(cfg.get("check_ci", True)):
        evidence.ci_checks = "skipped"
        return []

    status = str(ci_evidence.get("status") or "skipped").lower()
    if status not in ("passed", "failed", "pending", "skipped"):
        status = "skipped"
    provider = str(ci_evidence.get("provider") or "github").strip().lower() or "github"
    provider_label = "GitLab" if provider == "gitlab" else "GitHub"
    evidence.ci_checks = status

    if status == "failed":
        failing = [str(x) for x in (ci_evidence.get("failing") or [])][:3]
        detail = f": {', '.join(failing)}" if failing else ""
        return [
            ReviewFinding(
                file="(CI)",
                symbol=f"{provider}-checks",
                line=1,
                severity="blocker",
                category="tests",
                message=f"{provider_label} checks failed{detail}",
                fix_hint="Make the required CI checks green before requesting review.",
            )
        ]
    if status == "passed" and evidence.tests_check == "skipped":
        evidence.tests_check = "passed"
        evidence.tests_source = provider
    elif status == "pending":
        evidence.details.append(f"{provider_label} checks are still running; re-run the gate after CI completes.")
    return []


def _resolve_sha(workspace: str, ref: str) -> str:
    value = str(ref or "").strip()
    if not value or value in ("WORKING", "STAGED", "INDEX"):
        return ""
    if re.fullmatch(r"[0-9a-fA-F]{7,40}", value):
        return value
    try:
        proc = subprocess.run(
            ["git", "-C", workspace, "rev-parse", "--verify", "--quiet", value],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _decision_signals(evidence: VerificationEvidence, ci_evidence: Optional[Dict[str, Any]]) -> List[str]:
    signals = ["files", "graph"]
    if evidence.tests_source == "local":
        signals.append("tests")
    if isinstance(ci_evidence, dict):
        signals.append("ci")
    return signals


def _actor_type(source: str) -> str:
    value = str(source or "").lower()
    if value.startswith("hook_"):
        return "hook"
    if value.startswith("github_app"):
        return "github_app"
    if value in ("cli", "github_app_post", "mcp"):
        return "cli"
    return "system"


def _persist_decision(
    workspace: str,
    report: ReviewReport,
    cfg: Dict[str, Any],
    *,
    repo: Optional[str],
    pr_number: Optional[int],
    stage: str,
    action: str,
    ci_evidence: Optional[Dict[str, Any]],
) -> None:
    """Append the decision locally; never fail the review on a store error."""
    try:
        from tokensafe.review_contracts import decision_record
        from tokensafe.review_store import ReviewStore

        store = ReviewStore(
            repo
            or os.environ.get("TOKENSAFE_REVIEW_REPO")
            or os.path.basename(os.path.abspath(workspace))
            or "repo"
        )
        record = decision_record(
            report=report,
            repo=store.repo,
            pr=pr_number,
            base_sha=_resolve_sha(workspace, report.assessment.base_ref),
            head_sha=_resolve_sha(workspace, report.assessment.head_ref),
            action=action,
            stage=stage,
            evaluator="engine-graph",
            signals=_decision_signals(report.evidence, ci_evidence),
            actor_type=_actor_type(str(getattr(report, "source", "") or "")),
            policy_source=str(cfg.get("policy_source") or ""),
        )
        if report.routing:
            record["routing"] = report.routing
        if report.rules:
            record["rules"] = report.rules
        chained = store.append_decision(record)
        report.decision_id = str(chained.get("decision_id") or report.decision_id)
        try:
            from tokensafe.review_audit import enqueue_cloud, enqueue_sink

            enqueue_cloud(store, chained, cfg)
            enqueue_sink(store, chained, cfg)
        except Exception:
            pass
    except Exception:
        pass


def _populate_evidence_unknowns(
    evidence: VerificationEvidence,
    *,
    critic_status: str,
    dropped_repo_test_cmd: bool = False,
) -> None:
    """Record explicit verification gaps so skipped checks never read as proven behavior."""
    seen = {(u.get("area"), u.get("reason")) for u in evidence.unknowns}

    def _add(area: str, reason: str, requires: str) -> None:
        if (area, reason) not in seen:
            seen.add((area, reason))
            evidence.unknowns.append({"area": area, "reason": reason, "requires": requires})

    if evidence.tests_check == "skipped":
        reason = (
            "Working-tree test_command was untrusted and not executed."
            if dropped_repo_test_cmd
            else "No test command ran; runtime behavior is unverified."
        )
        _add("tests", reason, "test_execution")
    if evidence.ci_checks in ("skipped", "pending"):
        _add("ci", f"CI checks are {evidence.ci_checks}; merge checks not confirmed.", "ci_checks")
    if evidence.syntax_check == "skipped":
        _add("syntax", "No supported source file checked by syntax_guard.", "static_parse")
    if critic_status in ("disabled", "skipped", "unavailable"):
        _add("semantic_review", f"Semantic critic was {critic_status}; logic invariants rely on deterministic rules/human review.", "human_or_critic")


def evaluate_review(
    workspace: str,
    *,
    raw_diff: Optional[str] = None,
    base: Optional[str] = None,
    head: Optional[str] = None,
    staged: bool = False,
    run_critic: Optional[bool] = None,
    include_bundle: bool = False,
    test_cmd: Optional[str] = None,
    source: str = "cli",
    pr_number: Optional[int] = None,
    record_telemetry: bool = True,
    for_push: bool = False,
    config_override: Optional[Dict[str, Any]] = None,
    ci_evidence: Optional[Dict[str, Any]] = None,
    repo: Optional[str] = None,
    author: str = "",
    bundle_path: Optional[str] = None,
    expected_bundle_sha256: Optional[str] = None,
) -> ReviewReport:
    """Full Review Gatekeeper orchestration: access -> Risk Router -> Gate -> optional Critic."""
    ws = resolve_workspace(workspace)
    access = check_access()
    cfg = load_config(ws, config_override=config_override)

    if not access.get("allowed"):
        empty_risk = RiskAssessment(
            tier="tier_2",
            score=0,
            diff_hash="",
            base_ref=base or str(cfg.get("base_branch") or "main"),
            head_ref=head or "HEAD",
            reasons=[str(access.get("reason") or "Team/Enterprise license required.")],
            escalated_by=["license_required"],
            files=[],
            hotspots=[],
            god_nodes_hit=[],
            routes_affected=[],
            blast_radius_files=[],
            contract_changes=[],
            critical_paths_hit=[],
            mechanical_summary={"tests": 0, "docs": 0, "assets": 0, "leaf_hunks": 0},
            orig_diff_tokens=0,
            sliced_diff="",
            sliced_diff_tokens=0,
        )
        return ReviewReport(
            allowed=False,
            tier="tier_2",
            mode=cfg["mode"],
            auto_merge_eligible=False,
            gate_passed=False,
            assessment=empty_risk,
            evidence=VerificationEvidence(),
            findings=[],
            critic_status="skipped",
            access_error=str(access.get("reason") or ""),
            policy_hash=str(cfg.get("policy_hash") or ""),
            policy_source=str(cfg.get("policy_source") or ""),
            stage=str((cfg.get("rollout") or {}).get("stage") or "report"),
            action="none",
            evaluator="engine-graph",
            source=source,
        )

    if raw_diff is None:
        from tokensafe.review_router import collect_git_diff

        raw_diff, base, head = collect_git_diff(
            ws, base=base, head=head, staged=staged, for_push=for_push
        )

    assessment = assess_risk(
        ws,
        raw_diff=raw_diff,
        base=base,
        head=head,
        staged=staged,
        config=cfg,
        for_push=for_push,
    )
    configured_test_cmd = str(cfg.get("test_command") or "").strip() or None
    dropped_repo_test_cmd = False
    if test_cmd is not None:
        effective_test_cmd = test_cmd
    elif (
        configured_test_cmd
        and (_is_untrusted_repo_config_source(source) or _is_panel_job())
        and not _repo_test_command_opt_in()
    ):
        effective_test_cmd = None
        dropped_repo_test_cmd = True
    else:
        effective_test_cmd = configured_test_cmd
    evidence, findings = run_deterministic_gate(
        ws,
        assessment,
        test_cmd=effective_test_cmd,
        test_timeout=float(cfg.get("test_timeout_seconds") or 120),
        oumv_verify=bool(cfg.get("oumv_verify", False)),
    )
    if dropped_repo_test_cmd:
        evidence.details.append(
            "test_command from .tokensafe/review.json was not run: the working-tree policy is "
            "untrusted for this caller, so a cloned repository cannot choose the command. "
            f"Pass test_cmd explicitly, or set {_REPO_TEST_CMD_OPT_IN_ENV}=1 to trust the repo policy."
        )
    findings.extend(_apply_ci_evidence(cfg, evidence, ci_evidence))

    if bundle_path:
        from tokensafe.review_bundle import BundleError, verify_bundle

        try:
            verdict = verify_bundle(
                ws,
                bundle_path,
                expected_sha256=str(expected_bundle_sha256 or ""),
                timeout=float(cfg.get("test_timeout_seconds") or 120),
                allow_execution=True,
            )
            evidence.bundle_sha256 = str(verdict.get("bundle_sha256") or "")
            if verdict.get("passed"):
                evidence.bundle_verdict = "passed"
                if evidence.tests_check == "skipped":
                    evidence.tests_check = "passed"
                    evidence.tests_source = "bundle"
            else:
                evidence.bundle_verdict = "failed"
                evidence.tests_check = "failed"
                evidence.tests_source = "bundle"
                reasons_b: List[str] = []
                if not verdict.get("exit_code_match"):
                    reasons_b.append(f"exit={verdict['exit_code']}!=expected={verdict['expected_exit_code']}")
                if not verdict.get("stdout_match") or not verdict.get("stderr_match"):
                    reasons_b.append("output digest mismatch")
                if verdict.get("missing_cases"):
                    reasons_b.append(f"missing cases: {', '.join(verdict['missing_cases'][:3])}")
                if verdict.get("regressed_cases"):
                    reasons_b.append(f"regressed cases: {', '.join(verdict['regressed_cases'][:3])}")
                findings.append(
                    ReviewFinding(
                        file="(verification_bundle)",
                        symbol="verify_bundle",
                        line=1,
                        severity="blocker",
                        category="tests",
                        message="Verification bundle failed: " + ("; ".join(reasons_b) or "behavior mismatch"),
                        fix_hint="Restore baseline behavior or update the pinned verification bundle.",
                    )
                )
        except (BundleError, OSError) as exc:
            evidence.bundle_verdict = "failed"
            findings.append(
                ReviewFinding(
                    file="(verification_bundle)",
                    symbol="verify_bundle",
                    line=1,
                    severity="blocker",
                    category="tests",
                    message=f"Verification bundle error: {exc}",
                    fix_hint="Check --bundle path and --expected-sha256 pin.",
                )
            )

    critic_cfg = cfg.get("semantic_critic") or {}
    # Client default is True (blocks like before the flag existed); the hosted
    # app's semantic_critic_blocking defaults to False (advisory).
    critic_blocking = bool(critic_cfg.get("blocking", True))
    should_run_critic = bool(critic_cfg.get("enabled", False)) if run_critic is None else bool(run_critic)

    bundle: Optional[Dict[str, Any]] = None
    if should_run_critic or include_bundle:
        bundle = build_critic_bundle(
            ws,
            assessment,
            max_tokens=int(critic_cfg.get("max_bundle_tokens") or 4000),
        )

    critic_status = "disabled"
    critic_dropped = 0
    if should_run_critic and bundle and assessment.files:
        critic_provider = str(critic_cfg.get("provider") or "cloud")
        p_hash = str(cfg.get("policy_hash") or "")
        c_key = hashlib.sha256(
            f"{assessment.diff_hash}:{p_hash}:{_CRITIC_PROMPT_VERSION}:{critic_provider}".encode("utf-8")
        ).hexdigest()
        critic_status, critic_findings = run_semantic_critic(
            bundle["text"],
            provider=critic_provider,
            cache_key=c_key,
        )
        critic_findings, critic_dropped = _filter_critic_findings(critic_findings, assessment)
        findings.extend(critic_findings)

    blockers = [
        f for f in findings
        if f.severity == "blocker" and (critic_blocking or f.category != "semantic")
    ]
    _populate_evidence_unknowns(
        evidence,
        critic_status=critic_status,
        dropped_repo_test_cmd=dropped_repo_test_cmd,
    )
    gate_passed = len(blockers) == 0

    tier = assessment.tier
    if not gate_passed and tier != "tier_2":
        tier = "tier_2"
        assessment.tier = "tier_2"
        assessment.escalated_by.append("deterministic_gate_failed")

    rules_cfg = cfg.get("rules") or {}
    rule_hits: List[Dict[str, Any]] = []
    if rules_cfg.get("packs"):
        try:
            from tokensafe.review_router import collect_git_diff
            from tokensafe.review_rules import escalate_tier, evaluate_rules

            diff_text = raw_diff
            if diff_text is None:
                diff_text, _, _ = collect_git_diff(ws, base, head, staged=staged, for_push=for_push)
            rule_hits = evaluate_rules(
                [getattr(changed, "path", str(changed)) for changed in assessment.files],
                diff_text,
                packs=rules_cfg.get("packs"),
                overrides=rules_cfg.get("overrides"),
                critical_patterns=cfg.get("critical_paths"),
            )
            escalated = escalate_tier(tier, rule_hits)
            if escalated != tier:
                tier = escalated
                assessment.tier = escalated
            for hit in rule_hits:
                rule_id = f"rule:{hit['id']}"
                if rule_id not in assessment.escalated_by:
                    assessment.escalated_by.append(rule_id)
        except Exception:
            rule_hits = []

    rollout = cfg.get("rollout") or {}
    stage = str(rollout.get("stage") or "report")
    freeze = bool(rollout.get("freeze"))
    action = decision_action(stage, cfg["mode"], tier, gate_passed, freeze)
    auto_merge_eligible = action == "enable_auto_merge"

    # Update loop state for IDE agent loopback
    prev_state = load_loop_state(ws)
    max_loops = int(cfg.get("max_pre_review_loops") or 2)
    if prev_state.get("diff_hash") == assessment.diff_hash:
        loop_count = int(prev_state.get("loop_count") or 0)
    else:
        loop_count = 0

    if not gate_passed and cfg["mode"] == "enforce":
        loop_count += 1

    save_loop_state(
        ws,
        {
            "diff_hash": assessment.diff_hash,
            "tier": tier,
            "mode": cfg["mode"],
            "gate_passed": gate_passed,
            "loop_count": loop_count,
            "findings": [f.to_dict() for f in findings],
        },
    )

    if record_telemetry:
        record_review_run(
            ws,
            tier=tier,
            score=assessment.score,
            mode=cfg["mode"],
            diff_hash=assessment.diff_hash,
            gate_passed=gate_passed,
            source=source,
            orig_diff_tokens=assessment.orig_diff_tokens,
            bundle_tokens=int((bundle or {}).get("tokens") or assessment.sliced_diff_tokens),
            pr_number=pr_number,
            hotspots_count=len(assessment.hotspots),
            loop_count=loop_count,
        )

    from tokensafe.review_contracts import new_decision_id

    routing: Dict[str, Any] = {}
    routing_cfg = cfg.get("routing") or {}
    if routing_cfg.get("enabled") and tier in ("tier_1", "tier_2") and assessment.files:
        from tokensafe.review_owners import changed_ranges_from_diff, route_reviewers

        changes = changed_ranges_from_diff(assessment.sliced_diff or "")
        if not changes and raw_diff:
            changes = changed_ranges_from_diff(raw_diff)
        routing = route_reviewers(
            ws,
            [getattr(changed, "path", str(changed)) for changed in assessment.files],
            changes=changes,
            author=author,
            max_reviewers=int(routing_cfg.get("max_reviewers") or 2),
            exclude_bots=bool(routing_cfg.get("exclude_bots", True)),
        )

    report = ReviewReport(
        allowed=True,
        tier=tier,
        mode=cfg["mode"],
        auto_merge_eligible=auto_merge_eligible,
        gate_passed=gate_passed,
        assessment=assessment,
        evidence=evidence,
        findings=findings,
        critic_status=critic_status,
        critic_bundle=bundle if include_bundle else None,
        critic_findings_dropped=critic_dropped,
        loop_count=loop_count,
        max_loops=max_loops,
        policy_hash=str(cfg.get("policy_hash") or ""),
        policy_source=str(cfg.get("policy_source") or ""),
        stage=stage,
        action=action,
        decision_id=new_decision_id(),
        evaluator="engine-graph",
        rules_fired=list(assessment.escalated_by),
        source=source,
        routing=routing,
        rules=rule_hits,
    )
    if record_telemetry and bool((cfg.get("audit") or {}).get("enabled", True)):
        _persist_decision(
            ws,
            report,
            cfg,
            repo=repo,
            pr_number=pr_number,
            stage=stage,
            action=action,
            ci_evidence=ci_evidence,
        )
    return report


def format_agent_loopback_message(report: ReviewReport) -> str:
    """Compact structured feedback returned to IDE coding agents on pre-PR block."""
    lines = [
        f"[TokenSafe Pre-Review Gate: {report.tier.upper()} | blockers={sum(1 for f in report.findings if f.severity == 'blocker')}]",
        "Fix these issues before pushing or opening a PR:",
    ]
    for idx, f in enumerate(report.findings[:6], 1):
        lines.append(f"{idx}. [{f.severity.upper()}] {f.file}:{f.line} ({f.symbol}) — {f.message}")
        if f.quote:
            lines.append(f"   Line: {_normalize_quote(f.quote)}")
        if f.fix_hint:
            lines.append(f"   Fix: {f.fix_hint}")
    if report.critic_findings_dropped:
        lines.append(
            f"{report.critic_findings_dropped} semantic critic finding(s) dropped: "
            "no matching quoted diff line"
        )
    if report.assessment.hotspots:
        hs = ", ".join(f"{h.file}:L{h.new_start}" for h in report.assessment.hotspots[:3])
        lines.append(f"Attention Hotspots: {hs}")
    return "\n".join(lines)
