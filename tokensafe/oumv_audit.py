"""Safety & Readiness Audit report for OUMV sandbox verification (`tokensafe oumv audit`).

Produces an objective, PII-free readiness report covering:
  1. Stack & adapter capabilities (`sandboxRollback`, `sandboxEphemeral`, `sideEffects`, `observeQuery`).
  2. Static sandbox escape-hatch scan (`REQUIRES_NEW`, `@Async`/`BackgroundTasks`/`go func`,
     unwrapped outbound HTTP & broker clients, route safety classification).
  3. Synthetic PII redaction self-test verifying canary secrets/emails/SSNs never leak.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Tuple

_IGNORE_DIRS = frozenset({
    ".git", "node_modules", "dist", "build", ".venv", "venv", "__pycache__",
    "target", "bin", "obj", ".next", ".nuxt", "vendor", "coverage", ".tokensafe",
})
_SOURCE_EXTS = frozenset({
    ".py", ".go", ".ts", ".tsx", ".js", ".jsx", ".java", ".cs", ".php",
})

_NESTED_TX_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("REQUIRES_NEW", re.compile(r"\bREQUIRES_NEW\b|PROPAGATION_REQUIRES_NEW")),
    ("TransactionScope.RequiresNew", re.compile(r"TransactionScopeOption\.RequiresNew")),
    ("createQueryRunner", re.compile(r"\bcreateQueryRunner\s*\(")),
)
_ASYNC_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("@Async", re.compile(r"@Async\b")),
    ("BackgroundTasks", re.compile(r"\bBackgroundTasks\b")),
    ("asyncio.create_task", re.compile(r"asyncio\.create_task\s*\(")),
    ("go func", re.compile(r"\bgo\s+func\s*\(")),
    ("Task.Run", re.compile(r"\bTask\.Run\s*\(")),
    ("Queue::push", re.compile(r"Queue::(?:push|later)\s*\(")),
)
_OUTBOUND_HTTP_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("requests", re.compile(r"\brequests\.(?:post|put|patch|delete|get|request)\s*\(")),
    ("httpx", re.compile(r"\bhttpx\.(?:post|put|patch|delete|get|AsyncClient|Client)\b")),
    ("RestTemplate", re.compile(r"\bRestTemplate\b")),
    ("WebClient", re.compile(r"\bWebClient\b")),
    ("FeignClient", re.compile(r"@FeignClient\b")),
    ("http.DefaultClient", re.compile(r"http\.DefaultClient\b")),
    ("fetch", re.compile(r"(?<![.\w])fetch\s*\(")),
    ("HttpClient", re.compile(r"\bHttpClient\b")),
)
_BROKER_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("kafka", re.compile(r"KafkaProducer|kafka\..*Publish|kafkaTemplate\.send", re.IGNORECASE)),
    ("rabbitmq", re.compile(r"basic_publish|RabbitTemplate|amqp.*Publish", re.IGNORECASE)),
    ("sqs", re.compile(r"send_message.*QueueUrl|SqsClient", re.IGNORECASE)),
    ("nats", re.compile(r"\bnc\.Publish\b|nats\.publish", re.IGNORECASE)),
)
_GUARD_SYMBOLS = (
    "NewSandboxRoundTripper",
    "GuardBrokerPublish",
    "intercept_outbound_side_effects",
    "guard_broker_publish",
    "runWithSideEffectGuard",
    "guardBrokerPublish",
    "OumvOutboundGuard",
    "OumvDataSourceBeanPostProcessor",
    "OumvDryRunDataSourceProxy",
    "OumvOutboundSideEffectHandler",
)
_ROUTE_HINT_RE = re.compile(
    r"@(?:app|router|bp)\.(?:get|post|put|patch|delete)|@(?:Get|Post|Put|Patch|Delete|Request)Mapping|"
    r"\.(?:GET|POST|PUT|PATCH|DELETE|HandleFunc)\s*\(|Map(?:Get|Post|Put|Delete|Patch)\s*\("
)


def scan_sandbox_risks(workspace_dir: str, max_files: int = 1500) -> Dict[str, Any]:
    """Scans source files for sandbox escape hatches and unwrapped outbound clients."""
    findings: List[Dict[str, Any]] = []
    guards_detected: List[str] = []
    guard_set = set()
    route_files: List[Dict[str, Any]] = []
    scanned = 0

    for dirpath, dirnames, filenames in os.walk(workspace_dir):
        dirnames[:] = [d for d in sorted(dirnames) if d not in _IGNORE_DIRS]
        for fname in sorted(filenames):
            if scanned >= max_files:
                break
            ext = os.path.splitext(fname)[1].lower()
            if ext not in _SOURCE_EXTS:
                continue
            fpath = os.path.join(dirpath, fname)
            rel = os.path.relpath(fpath, workspace_dir).replace("\\", "/")
            if "/test" in f"/{rel.lower()}" or rel.lower().startswith("test_") or "_test." in rel.lower() or ".test." in rel.lower():
                continue
            try:
                if os.path.getsize(fpath) > 256 * 1024:
                    continue
                text = open(fpath, "r", encoding="utf-8", errors="ignore").read()
            except OSError:
                continue
            scanned += 1

            for sym in _GUARD_SYMBOLS:
                if sym in text and sym not in guard_set:
                    guard_set.add(sym)
                    guards_detected.append(sym)

            file_nested = False
            file_async = False
            file_outbound = False

            for label, pat in _NESTED_TX_PATTERNS:
                if pat.search(text):
                    file_nested = True
                    findings.append({
                        "severity": "high",
                        "category": "nested_transaction",
                        "pattern": label,
                        "file": rel,
                        "remediation": "Use sandbox={mode:'ephemeral'} or wrap DataSource with OumvDryRunDataSourceProxy.",
                    })
                    break

            for label, pat in _ASYNC_PATTERNS:
                if pat.search(text):
                    file_async = True
                    findings.append({
                        "severity": "medium",
                        "category": "async_escape",
                        "pattern": label,
                        "file": rel,
                        "remediation": "Async workers escape request-scoped rollback; verify with sandbox={mode:'ephemeral'}.",
                    })
                    break

            for label, pat in _OUTBOUND_HTTP_PATTERNS:
                if pat.search(text):
                    file_outbound = True
                    findings.append({
                        "severity": "medium",
                        "category": "outbound_http",
                        "pattern": label,
                        "file": rel,
                        "remediation": "Wrap outbound HTTP client with OUMV side-effect guard (fail_closed/record_stub).",
                    })
                    break

            for label, pat in _BROKER_PATTERNS:
                if pat.search(text):
                    file_outbound = True
                    findings.append({
                        "severity": "high",
                        "category": "outbound_broker",
                        "pattern": label,
                        "file": rel,
                        "remediation": "Call guard_broker_publish / GuardBrokerPublish inside dry-run sandbox.",
                    })
                    break

            if _ROUTE_HINT_RE.search(text):
                if file_nested or file_async:
                    cls = "ephemeral_recommended"
                elif file_outbound:
                    cls = "needs_outbound_guard"
                else:
                    cls = "rollback_safe"
                route_files.append({"file": rel, "classification": cls})

    # If outbound guards are explicitly wired in the repo, downgrade generic outbound_http findings to info.
    if guards_detected:
        for f in findings:
            if f["category"] == "outbound_http" and f["severity"] == "medium":
                f["severity"] = "low"
                f["remediation"] = "Outbound guard symbol detected in repo; confirm this client is wired through it."

    return {
        "files_scanned": scanned,
        "guards_detected": sorted(guards_detected),
        "findings": findings,
        "route_classification": {
            "rollback_safe": sum(1 for r in route_files if r["classification"] == "rollback_safe"),
            "ephemeral_recommended": sum(1 for r in route_files if r["classification"] == "ephemeral_recommended"),
            "needs_outbound_guard": sum(1 for r in route_files if r["classification"] == "needs_outbound_guard"),
            "routes": route_files[:50],
        },
    }


def run_pii_redaction_check() -> Dict[str, Any]:
    """Synthetic canary self-test proving diagnostics & redactors do not leak PII/secrets."""
    synthetic_key = "sk_" + "live_" + "99887766554433221100aabbcc"
    canaries = [
        "alice.canary@example.test",
        "ssn-999-00-1234",
        synthetic_key,
        "4111-1111-1111-9999",
    ]
    leaks: List[str] = []
    from tokensafe.secret_redactor import SecretRedactor
    from tokensafe.oumv_expect import evaluate_expect
    import shutil
    import tempfile
    from tokensafe.schema_constraints import validate_payload_against_schema

    # 1. SecretRedactor should scrub API key & token shapes
    sample_secret = f"token={synthetic_key}"
    redacted, _, _ = SecretRedactor.redact_text(sample_secret)
    if ("sk_" + "live_" + "99887766554433221100aabbcc") in redacted:
        leaks.append("secret_redactor:sk_live_synthetic")

    # 2. Schema constraint violation report must not echo canary row values
    tmp_ddl = tempfile.mkdtemp(prefix="tokensafe_pii_")
    try:
        with open(os.path.join(tmp_ddl, "schema.sql"), "w", encoding="utf-8") as fh:
            fh.write("CREATE TABLE users (id INT PRIMARY KEY, email TEXT NOT NULL);")
        res = validate_payload_against_schema(
            tmp_ddl,
            "POST /users",
            {"email": 123, "ssn": canaries[1], "card": canaries[3], "note": canaries[0]},
        )
    finally:
        shutil.rmtree(tmp_ddl, ignore_errors=True)
    rendered = str(res)
    for c in canaries:
        if c in rendered:
            leaks.append(f"schema_constraints:{c}")

    # 3. Expect evaluator with non-matching redacted values returns structured keys
    st, mm = evaluate_expect({"predicates": [{"path": "email", "op": "type", "value": "integer"}]}, status_code=200, body={"ok": True})
    if st not in ("passed", "failed"):
        leaks.append("expect_evaluator:unexpected_status")

    return {
        "passed": len(leaks) == 0,
        "canaries_tested": len(canaries),
        "leaks": leaks,
    }


def run_oumv_audit(
    workspace_dir: str,
    *,
    live_probe: bool = True,
    pii_check: bool = True,
) -> Dict[str, Any]:
    """Builds the full OUMV safety & readiness report."""
    from tokensafe.retrofit import run_doctor

    ws = os.path.abspath(workspace_dir)
    doc = run_doctor(ws, deep_check=False) if live_probe else {
        "detected_stack": {},
        "runtimes": {},
        "adapter_readiness": {},
        "ready_for_agent": False,
        "permissions": {},
    }
    risks = scan_sandbox_risks(ws)
    pii = run_pii_redaction_check() if pii_check else {"passed": True, "canaries_tested": 0, "leaks": []}

    findings = risks["findings"]
    high = sum(1 for f in findings if f.get("severity") == "high")
    medium = sum(1 for f in findings if f.get("severity") == "medium")
    low = sum(1 for f in findings if f.get("severity") == "low")

    score = 100 - (high * 15) - (medium * 7) - (low * 2) - (0 if pii["passed"] else 40)
    score = max(0, min(100, score))
    if score >= 90:
        grade = "A"
    elif score >= 80:
        grade = "B"
    elif score >= 65:
        grade = "C"
    elif score >= 50:
        grade = "D"
    else:
        grade = "F"

    recommendations: List[str] = []
    if any(f["category"] == "nested_transaction" for f in findings):
        recommendations.append("Enable sandbox={mode:'ephemeral'} or OumvDataSourceBeanPostProcessor for nested/REQUIRES_NEW transactions.")
    if any(f["category"] == "outbound_broker" for f in findings) and not risks["guards_detected"]:
        recommendations.append("Guard broker publishes (Kafka/RabbitMQ/SQS/NATS) via GuardBrokerPublish / guard_broker_publish.")
    if any(f["category"] == "outbound_http" for f in findings) and not risks["guards_detected"]:
        recommendations.append("Attach an OUMV outbound HTTP interceptor (fail_closed or record_stub) during dry-run verify.")
    if any(f["category"] == "async_escape" for f in findings):
        recommendations.append("Run async/background write endpoints under sandbox={mode:'ephemeral'} instead of rollback.")
    if not pii["passed"]:
        recommendations.append("Investigate PII canary leak findings before enabling live sandbox diagnostics.")

    return {
        "workspace": ws,
        "score": score,
        "grade": grade,
        "high_risk_count": high,
        "medium_risk_count": medium,
        "low_risk_count": low,
        "pii_redaction": pii,
        "detected_stack": doc.get("detected_stack") or {},
        "runtimes": doc.get("runtimes") or {},
        "adapter_readiness": doc.get("adapter_readiness") or {},
        "ready_for_agent": bool(doc.get("ready_for_agent")),
        "files_scanned": risks["files_scanned"],
        "guards_detected": risks["guards_detected"],
        "route_classification": risks["route_classification"],
        "findings": findings[:100],
        "recommendations": recommendations,
    }


def format_oumv_audit(report: Dict[str, Any]) -> str:
    """Renders a concise terminal summary of `run_oumv_audit()`."""
    lines = [
        "",
        "⚡ TOKENSAFE OUMV SAFETY & READINESS AUDIT ⚡",
        f"  Workspace:       {report['workspace']}",
        f"  Safety Grade:    {report['grade']} ({report['score']}/100)",
        f"  Files Scanned:   {report['files_scanned']}",
        f"  Risks:           high={report['high_risk_count']} medium={report['medium_risk_count']} low={report['low_risk_count']}",
    ]
    guards = report.get("guards_detected") or []
    lines.append(f"  Guards Detected: {', '.join(guards) if guards else 'none'}")
    rc = report.get("route_classification") or {}
    lines.append(
        f"  Routes:          rollback_safe={rc.get('rollback_safe', 0)} "
        f"ephemeral_recommended={rc.get('ephemeral_recommended', 0)} "
        f"needs_outbound_guard={rc.get('needs_outbound_guard', 0)}"
    )
    pii = report.get("pii_redaction") or {}
    lines.append(
        f"  PII Redaction:   {'✔ PASS' if pii.get('passed') else '✗ FAIL'} "
        f"({pii.get('canaries_tested', 0)} canaries, {len(pii.get('leaks') or [])} leaks)"
    )
    recs = report.get("recommendations") or []
    if recs:
        lines.append("  Recommendations:")
        for r in recs:
            lines.append(f"    - {r}")
    lines.append("")
    return "\n".join(lines)
