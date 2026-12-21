"""Mechanical `review --fix`: formatting, imports and secret -> env.

Nothing semantic is auto-patched. Tier 2 diffs are refused unless the operator
opts in, secrets are only moved out of source (never into `.env.example`), and
every applied change is recorded in the review audit store.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
import shutil
import subprocess
from typing import Any, Dict, Iterable, List, Optional, Tuple

from tokensafe.atomic_io import write_atomic
from tokensafe.oracle_firewall import is_protected_review_path
from tokensafe.oumv_home import file_write_locks
from tokensafe.review_safety import resolve_in_workspace
from tokensafe.secret_redactor import SecretRedactor
from tokensafe.syntax_guard import check_syntax

SECRET_ENV_NAMES = {
    "stripe_secret": "STRIPE_SECRET_KEY",
    "stripe_webhook": "STRIPE_WEBHOOK_SECRET",
    "aws_access_key": "AWS_ACCESS_KEY_ID",
    "aws_secret_key": "AWS_SECRET_ACCESS_KEY",
    "jwt_token": "JWT_TOKEN",
    "db_connection_url": "DATABASE_URL",
    "openai_service_key": "OPENAI_API_KEY",
    "google_api_key": "GOOGLE_API_KEY",
    "openai_key": "OPENAI_API_KEY",
    "openai_legacy_key": "OPENAI_API_KEY",
    "anthropic_key": "ANTHROPIC_API_KEY",
    "github_token": "GITHUB_TOKEN",
    "gitlab_token": "GITLAB_TOKEN",
    "slack_token": "SLACK_TOKEN",
    "npm_token": "NPM_TOKEN",
    "huggingface_token": "HF_TOKEN",
    "sendgrid_key": "SENDGRID_API_KEY",
    "slack_webhook": "SLACK_WEBHOOK_URL",
    "discord_webhook": "DISCORD_WEBHOOK_URL",
}

_PY_EXTS = (".py",)
_JS_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
_IMPORT_OS_RE = re.compile(r"(?m)^\s*(?:import\s+os\b|from\s+os\s+import\b)")
_FORMATTER_FILES = _PY_EXTS + _JS_EXTS


def _norm(rel: str) -> str:
    path = str(rel or "").replace("\\", "/").strip()
    while path.startswith("./"):
        path = path[2:]
    return path


def added_lines(raw_diff: str) -> Dict[str, List[str]]:
    """Map file -> added lines from a unified diff."""
    out: Dict[str, List[str]] = {}
    current = ""
    for line in str(raw_diff or "").splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target.startswith("b/"):
                target = target[2:]
            current = "" if target == "/dev/null" else _norm(target)
            if current:
                out.setdefault(current, [])
            continue
        if current and line.startswith("+") and not line.startswith("+++"):
            out[current].append(line[1:])
    return out


def _secret_literals(line: str) -> List[Tuple[str, str]]:
    """[(pattern_name, literal)] for high-confidence secrets on one line."""
    found: List[Tuple[str, str]] = []
    lowered = line.lower()
    for name, pattern, _ in SecretRedactor.PATTERNS:
        if name == "private_key":
            continue
        for match in pattern.finditer(line):
            literal = match.group(0)
            if any(marker in lowered for marker in SecretRedactor.SAFE_PLACEHOLDERS):
                continue
            if len(literal) < 8:
                continue
            found.append((name, literal))
    return found


def _env_expression(name: str, rel: str) -> str:
    if rel.lower().endswith(_PY_EXTS):
        return f"os.environ[{name!r}]"
    return f"process.env.{name}"


def _ensure_python_import_os(text: str) -> str:
    if _IMPORT_OS_RE.search(text):
        return text
    lines = text.splitlines(keepends=True)
    idx = 0
    if idx < len(lines) and lines[idx].startswith("#!"):
        idx += 1
    if idx < len(lines) and re.match(r"^#.*coding[:=]", lines[idx]):
        idx += 1
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    # Skip leading module docstring
    if idx < len(lines):
        stripped = lines[idx].lstrip()
        for quote in ('"""', "'''"):
            if stripped.startswith(quote):
                if stripped.count(quote) >= 2 and len(stripped) > len(quote) * 2:
                    idx += 1
                else:
                    idx += 1
                    while idx < len(lines) and quote not in lines[idx]:
                        idx += 1
                    if idx < len(lines):
                        idx += 1
                break
    while idx < len(lines) and (not lines[idx].strip() or lines[idx].lstrip().startswith("from __future__ import ")):
        idx += 1
    return "".join(lines[:idx] + ["import os\n"] + lines[idx:])


def _read(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError):
        return ""


def _dotenv_append(workspace: str, name: str) -> Optional[str]:
    path = resolve_in_workspace(workspace, ".env.example")
    if not path:
        return None
    text = _read(path)
    if re.search(rf"(?m)^{re.escape(name)}=", text):
        return None
    if text and not text.endswith("\n"):
        text += "\n"
    write_atomic(path, text + f"{name}=\n")
    return ".env.example"


def _compute_secret_edits(
    workspace: str,
    raw_diff: str,
    *,
    apply: bool,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    fixes: List[Dict[str, Any]] = []
    skipped: List[str] = []
    changes = added_lines(raw_diff)
    resolved_paths: Dict[str, str] = {}
    for rel, lines in changes.items():
        if is_protected_review_path(rel):
            skipped.append(f"{rel}: protected test/policy path excluded from auto-fix")
            continue
        if not (rel.lower().endswith(_PY_EXTS) or rel.lower().endswith(_JS_EXTS)):
            if any(_secret_literals(line) for line in lines):
                skipped.append(f"{rel}: unsupported language for mechanical secret fix")
            continue
        resolved = resolve_in_workspace(workspace, rel)
        if not resolved:
            skipped.append(f"{rel}: path escapes workspace")
            continue
        resolved_paths[rel] = resolved

    lock_targets = list(resolved_paths.values())
    if apply and lock_targets:
        dotenv_path = resolve_in_workspace(workspace, ".env.example")
        if dotenv_path:
            lock_targets.append(dotenv_path)

    def _process() -> None:
        for rel, path in resolved_paths.items():
            lines = changes[rel]
            text = _read(path)
            if not text:
                skipped.append(f"{rel}: file missing or unreadable")
                continue
            new_text = text
            changed = False
            file_fixes: List[Dict[str, Any]] = []
            seen: set = set()
            for line in lines:
                for pattern_name, literal in _secret_literals(line):
                    if literal in seen:
                        continue
                    seen.add(literal)
                    count = new_text.count(literal)
                    if count != 1:
                        skipped.append(f"{rel}: secret appears {count} times, ambiguous")
                        continue
                    env_name = SECRET_ENV_NAMES.get(pattern_name) or re.sub(r"[^A-Za-z0-9]+", "_", pattern_name).upper() + "_SECRET"
                    expression = _env_expression(env_name, rel)
                    old_line = next((candidate for candidate in new_text.splitlines() if literal in candidate), "")
                    if not old_line:
                        continue
                    new_line = old_line
                    for q in ('"', "'", "`"):
                        quoted = f"{q}{literal}{q}"
                        if quoted in old_line:
                            new_line = old_line.replace(quoted, expression, 1)
                            break
                    if new_line == old_line:
                        new_line = old_line.replace(literal, expression, 1)
                    new_text = new_text.replace(old_line, new_line, 1)
                    changed = True
                    file_fixes.append(
                        {
                            "kind": "secret_to_env",
                            "file": rel,
                            "env_var": env_name,
                            "pattern": pattern_name,
                            "hunk": {"path": rel, "old": old_line, "new": new_line},
                        }
                    )
            if changed and rel.lower().endswith(_PY_EXTS):
                new_text = _ensure_python_import_os(new_text)
            if changed and apply:
                syn = check_syntax(path, new_text)
                if syn.get("status") == "failed":
                    skipped.append(f"{rel}: auto-fix rolled back (syntax check failed: {syn.get('error', '')})")
                    continue
                write_atomic(path, new_text)
            fixes.extend(file_fixes)
        if apply:
            for fix in fixes:
                dotenv = _dotenv_append(workspace, fix["env_var"])
                if dotenv:
                    fix["dotenv"] = dotenv

    if apply and lock_targets:
        with file_write_locks(lock_targets):
            _process()
    else:
        _process()
    return fixes, skipped


def _secret_fixes(workspace: str, raw_diff: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    return _compute_secret_edits(workspace, raw_diff, apply=True)


def _preview_secret_fixes(workspace: str, raw_diff: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Dry-run variant: report the exact same hunks without writing anything."""
    return _compute_secret_edits(workspace, raw_diff, apply=False)


def _formatter_chain(workspace: str, files: Iterable[str]) -> List[List[str]]:
    paths: List[str] = []
    for f in files:
        if not f.lower().endswith(_FORMATTER_FILES):
            continue
        resolved = resolve_in_workspace(workspace, f)
        if not resolved or not os.path.isfile(resolved):
            continue
        paths.append(os.path.relpath(resolved, os.path.realpath(os.path.abspath(workspace))))
    if not paths:
        return []
    py_files = [f for f in paths if f.lower().endswith(_PY_EXTS)]
    js_files = [f for f in paths if f.lower().endswith(_JS_EXTS)]
    pyproject = _read(os.path.join(workspace, "pyproject.toml")).lower()
    commands: List[List[str]] = []
    ruff = shutil.which("ruff")
    if py_files and "tool.ruff" in pyproject and ruff:
        commands.append([ruff, "format", "--", *py_files])
        commands.append([ruff, "check", "--select", "I", "--fix", "--", *py_files])
    else:
        black = shutil.which("black")
        if py_files and ("tool.black" in pyproject or not pyproject) and black:
            commands.append([black, "--", *py_files])
    package_json = _read(os.path.join(workspace, "package.json"))
    prettier = os.path.join(workspace, "node_modules", ".bin", "prettier")
    if js_files and ("prettier" in package_json) and os.path.isfile(prettier):
        commands.append([prettier, "--write", "--", *js_files])
    return commands


def _run_formatter(workspace: str, commands: List[List[str]], timeout: float = 60.0) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for command in commands:
        try:
            proc = subprocess.run(
                command,
                cwd=workspace,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            results.append(
                {
                    "command": " ".join(os.path.basename(c) if idx == 0 else c for idx, c in enumerate(command)),
                    "status": proc.returncode,
                    "stderr": (proc.stderr or "")[-400:],
                }
            )
        except (OSError, subprocess.SubprocessError) as exc:
            results.append({"command": " ".join(command), "status": -1, "stderr": str(exc)[:400]})
    return results


def plan_fixes(
    workspace: str,
    *,
    raw_diff: str = "",
    report: Any = None,
    apply: bool = False,
    allow_tier2: bool = False,
    run_formatter: bool = True,
    files: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Plan (and optionally apply) mechanical fixes for the current diff."""
    ws = os.path.abspath(workspace or ".")
    if report is None:
        return {
            "apply": bool(apply),
            "tier": "",
            "refused": True,
            "allowed": False,
            "reason": "Review report is required before planning or applying auto-fixes.",
            "fixes": [],
            "skipped": [],
            "formatter": [],
        }
    tier = str(getattr(report, "tier", "") or "")
    result: Dict[str, Any] = {
        "apply": bool(apply),
        "tier": tier,
        "refused": False,
        "reason": "",
        "fixes": [],
        "skipped": [],
        "formatter": [],
        "allowed": True,
    }
    if tier == "tier_2" and not allow_tier2:
        result.update(
            {
                "refused": True,
                "allowed": False,
                "reason": "Tier 2 diffs are never auto-patched; pass --allow-tier2 only for mechanical fixes you reviewed.",
            }
        )
        return result

    changes = added_lines(raw_diff)
    raw_targets = list(files) if files is not None else list(changes)
    target_files = [
        f
        for f in raw_targets
        if not is_protected_review_path(f) and resolve_in_workspace(ws, f) is not None
    ]
    fixes, skipped = _secret_fixes(ws, raw_diff) if apply else _preview_secret_fixes(ws, raw_diff)
    result["fixes"] = fixes
    result["skipped"] = skipped
    if run_formatter:
        commands = _formatter_chain(ws, target_files)
        if not commands:
            result["formatter"] = [{"command": "", "status": 0, "skipped": "no configured formatter"}]
        elif apply:
            result["formatter"] = _run_formatter(ws, commands)
        else:
            result["formatter"] = [{"command": " ".join(command), "status": 0, "dry_run": True} for command in commands]
    if apply and (fixes or result["formatter"]):
        try:
            from tokensafe.review_store import ReviewStore

            store = ReviewStore(os.environ.get("TOKENSAFE_REVIEW_REPO") or os.path.basename(ws) or "repo")
            store.record_pr_event(
                0,
                "fix",
                {
                    "tier": tier,
                    "fixes": [{k: v for k, v in fix.items() if k != "hunk"} for fix in fixes],
                    "formatter": result["formatter"],
                },
            )
        except Exception as _ts_exc:
            _ts_record_swallowed('review_fix', _ts_exc)
    return result
