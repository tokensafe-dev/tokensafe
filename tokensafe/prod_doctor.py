"""Production OUMV exposure check (audit §7.3).

``tokensafe doctor --prod`` answers one question: can a production build or a
deployed instance still reach ``/__oumv``? Three independent checks:

1. **Artifact scan** — frontend build outputs (``dist/``, ``build/``, ``.next/``,
   ``out/``, ``static/``, ``target/classes``) are searched for the route
   prefix. Finding it means the adapter is bundled; the runtime gate must
   unmount it in production.
2. **Environment scan** — a ``.env*``/Dockerfile/compose file that sets a
   production environment *and* enables OUMV without a token is the one
   combination that must not ship.
3. **Live probe** (``--url``) — ``GET <url>/__oumv/rpc`` must answer 404.
   Anything else means the surface is reachable in production.
4. **Build-output secrets** — text artifacts are searched for provider key
   patterns. A key baked into public JavaScript is leaked even when it never
   reached a commit.

The report is informational; nothing here mutates the workspace.
"""

from __future__ import annotations

import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from tokensafe.secret_redactor import SecretRedactor

__all__ = ["scan_artifacts", "scan_environment", "probe_endpoint", "run_prod_doctor",
           "format_report"]

ARTIFACT_DIRS = (
    "dist", "build", "out", ".next", "static", "public/build", "target/classes",
    "bin/Release", "bin/Debug",
)
ARTIFACT_EXTS = (
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".map", ".html", ".json", ".css",
    ".jar", ".dll", ".exe", ".php", ".py", ".class", ".war",
)
SKIP_DIRS = frozenset({
    "node_modules", ".git", ".venv", "venv", "__pycache__", "vendor", "Pods",
    "DerivedData", ".turbo", ".cache", "coverage",
})
ROUTE_MARKER = "/__oumv"
MAX_FILES = 20000
MAX_FILE_BYTES = 4 * 1024 * 1024
SECRET_SCAN_EXTS = (
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".map", ".json",
    ".html", ".php", ".py", ".vue", ".svelte",
)
MAX_SECRET_FILES = 100
MAX_SECRET_FILE_BYTES = 512 * 1024
MAX_SECRET_TOTAL_BYTES = 10 * 1024 * 1024

_ENV_FILE_RE = re.compile(r"(^|/)\.env(\.|$)")
_PROD_RE = re.compile(r"(?im)^\s*(?:APP_ENV|NODE_ENV|ENV|RAILS_ENV|ASPNETCORE_ENVIRONMENT)\s*[=:]\s*[\"']?production")
_OUMV_ENABLE_RE = re.compile(
    r"(?im)^\s*(?:OUMV_[A-Z_]+|AUTOMOUNT|TOKENSAFE_OUMV[A-Z_]*|OUmv[A-Za-z]*)\s*[=:]\s*[\"']?"
    r"(?:1|true|yes|on|enable[ds]?)\b"
)
_OUMV_TOKEN_RE = re.compile(r"(?im)^\s*(?:OUMV_TOKEN|OUMV_AUTH_TOKEN|TOKENSAFE_OUMV_TOKEN)\s*[=:]\s*\S+")


def scan_artifacts(root: str) -> Dict[str, Any]:
    """Searches build outputs for the OUMV route prefix."""
    root = os.path.abspath(root or ".")
    matches: List[Dict[str, Any]] = []
    secrets: List[Dict[str, Any]] = []
    secret_files = 0
    secret_bytes = 0
    scanned = 0
    scanned_dirs: List[str] = []

    for artifact_dir in ARTIFACT_DIRS:
        base = os.path.join(root, artifact_dir)
        if not os.path.isdir(base):
            continue
        scanned_dirs.append(artifact_dir)
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for name in sorted(filenames):
                if scanned >= MAX_FILES:
                    break
                if not name.endswith(ARTIFACT_EXTS):
                    continue
                full = os.path.join(dirpath, name)
                try:
                    if os.path.getsize(full) > MAX_FILE_BYTES:
                        continue
                    with open(full, "rb") as handle:
                        blob = handle.read()
                except OSError:
                    continue
                scanned += 1
                rel_path = os.path.relpath(full, root)
                if ROUTE_MARKER.encode("utf-8") in blob:
                    matches.append({
                        "path": rel_path,
                        "size": len(blob),
                    })
                if (
                    name.endswith(SECRET_SCAN_EXTS)
                    and len(blob) <= MAX_SECRET_FILE_BYTES
                    and secret_files < MAX_SECRET_FILES
                    and secret_bytes + len(blob) <= MAX_SECRET_TOTAL_BYTES
                ):
                    secret_files += 1
                    secret_bytes += len(blob)
                    secret_types = SecretRedactor.detect_secret_types(
                        blob.decode("utf-8", errors="ignore")
                    )
                    if secret_types:
                        secrets.append({"path": rel_path, "types": secret_types})
            if scanned >= MAX_FILES:
                break

    return {
        "root": root,
        "scanned_dirs": scanned_dirs,
        "scanned_files": scanned,
        "truncated": scanned >= MAX_FILES,
        "matches": matches,
        "secrets": secrets,
        "secret_files_scanned": secret_files,
    }


def scan_environment(root: str) -> Dict[str, Any]:
    """Finds a production environment that also enables OUMV."""
    root = os.path.abspath(root or ".")
    findings: List[Dict[str, Any]] = []

    candidates: List[str] = []
    try:
        for name in sorted(os.listdir(root)):
            if _ENV_FILE_RE.search(name) or name.lower().startswith("dockerfile"):
                candidates.append(os.path.join(root, name))
            elif name.lower() in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
                candidates.append(os.path.join(root, name))
    except OSError:
        pass

    for path in candidates:
        try:
            if os.path.getsize(path) > MAX_FILE_BYTES:
                continue
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        if not _PROD_RE.search(text):
            continue
        enables = bool(_OUMV_ENABLE_RE.search(text))
        has_token = bool(_OUMV_TOKEN_RE.search(text))
        if enables and not has_token:
            findings.append({
                "path": os.path.basename(path),
                "reason": "production environment enables OUMV without an auth token",
            })
        elif enables and has_token:
            findings.append({
                "path": os.path.basename(path),
                "reason": "production environment enables OUMV with a token (reachable for holders of the token)",
                "acknowledged": True,
            })

    return {"root": root, "files_checked": len(candidates), "findings": findings}


def probe_endpoint(url: str, timeout: float = 5.0) -> Dict[str, Any]:
    """GETs <url>/__oumv/rpc; only 404 counts as unmounted."""
    base = (url or "").rstrip("/")
    target = base + ROUTE_MARKER + "/rpc"
    result: Dict[str, Any] = {"url": target, "status": None, "exposed": False, "error": None}
    req = urllib.request.Request(
        target,
        headers={"User-Agent": "TokenSafe-Doctor/1.0", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 0) or 0)
            result["status"] = status
            result["exposed"] = status != 404
    except urllib.error.HTTPError as exc:
        result["status"] = int(exc.code)
        result["exposed"] = int(exc.code) != 404
    except Exception as exc:  # network error: unknown, not proof of exposure
        result["error"] = str(exc)
    return result


def run_prod_doctor(workspace: str, url: Optional[str] = None) -> Dict[str, Any]:
    artifacts = scan_artifacts(workspace)
    environment = scan_environment(workspace)
    probe = probe_endpoint(url) if url else None

    if probe and probe.get("exposed"):
        verdict = "exposed"
    elif probe and probe.get("status") == 404:
        verdict = "ok"
    elif (
        artifacts["matches"]
        or artifacts.get("secrets")
        or any(not f.get("acknowledged") for f in environment["findings"])
    ):
        verdict = "warning"
    elif probe and probe.get("error"):
        verdict = "unknown"
    else:
        verdict = "ok"

    return {
        "workspace": os.path.abspath(workspace or "."),
        "verdict": verdict,
        "artifacts": artifacts,
        "environment": environment,
        "probe": probe,
    }


def format_report(report: Dict[str, Any]) -> str:
    lines: List[str] = []
    verdict = report.get("verdict", "unknown")
    label = {
        "ok": "\033[32m✔ not exposed\033[0m",
        "warning": "\033[33m⚠ review required\033[0m",
        "exposed": "\033[31m✖ EXPOSED\033[0m",
        "unknown": "\033[33m? reachability unknown\033[0m",
    }.get(verdict, verdict)
    lines.append("\n\033[1m\033[36m⚡ OUMV PRODUCTION EXPOSURE ⚡\033[0m")
    lines.append(f"  Verdict: {label}")

    artifacts = report.get("artifacts") or {}
    if artifacts.get("scanned_dirs"):
        state = "found in %d file(s)" % len(artifacts.get("matches") or [])
        if not artifacts.get("matches"):
            state = "no /__oumv reference"
        lines.append(
            "  Build artifacts: %s (scanned %d files in %s)"
            % (state, artifacts.get("scanned_files", 0), ", ".join(artifacts["scanned_dirs"]))
        )
        for match in (artifacts.get("matches") or [])[:5]:
            lines.append(f"    • {match['path']}")
        if artifacts.get("truncated"):
            lines.append("    … scan truncated at %d files" % MAX_FILES)
    else:
        lines.append("  Build artifacts: none of the known output dirs exist")

    secrets = artifacts.get("secrets") or []
    if secrets:
        lines.append(
            "  Build output secrets: %d file(s) contain provider credentials" % len(secrets)
        )
        for item in secrets[:5]:
            lines.append(f"    • {item['path']} ({', '.join(item['types'][:3])})")

    env = report.get("environment") or {}
    for finding in (env.get("findings") or []):
        marker = "✔" if finding.get("acknowledged") else "⚠"
        lines.append(f"  {marker} {finding['path']}: {finding['reason']}")
    if not (env.get("findings") or []):
        lines.append("  Environment: no production file enables OUMV")

    probe = report.get("probe")
    if probe:
        if probe.get("error"):
            lines.append(f"  Probe: {probe['url']} — {probe['error']}")
        else:
            lines.append(
                "  Probe: %s → HTTP %s%s"
                % (probe["url"], probe.get("status"),
                   " (must be 404)" if probe.get("exposed") else " (unmounted)")
            )
    lines.append(
        "\n  CI snippet:\n"
        "    - run: tokensafe doctor --prod --url \"$PREVIEW_URL\"\n"
        "      env:\n"
        "        PREVIEW_URL: ${{ steps.deploy.outputs.url }}"
    )
    lines.append("")
    return "\n".join(lines)
