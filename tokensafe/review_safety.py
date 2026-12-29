"""Shared security, validation, and file-hygiene helpers for Review Gatekeeper.

Pure Python standard library only. Keeps git ref validation, workspace path
jails, subprocess secret scrubbing, secure JSONL rotation, and redirect-blocking
handlers consistent across all review modules.
"""

from __future__ import annotations

import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_CONTROL_OR_SPACE_RE = re.compile(r"[\s\x00-\x1f\x7f]")

_SCRUB_ENV_EXACT = frozenset(
    {
        "GITHUB_APP_PRIVATE_KEY",
        "GITHUB_APP_PRIVATE_KEY_PATH",
        "GITHUB_WEBHOOK_SECRET",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITLAB_TOKEN",
        "GITLAB_WEBHOOK_SECRET",
        "TOKENSAFE_LICENSE_KEY",
        "TOKENSAFE_AUDIT_TOKEN",
        "TOKENSAFE_PROXY_TOKEN",
        "TOKENSAFE_AUTH_TOKEN",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "DATABASE_URL",
        "REDIS_URL",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "DEEPSEEK_API_KEY",
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "CLERK_SECRET_KEY",
        "NPM_TOKEN",
        "PYPI_TOKEN",
        "SLACK_WEBHOOK_URL",
        "DISCORD_WEBHOOK_URL",
        "SENDGRID_API_KEY",
        "AZURE_CLIENT_SECRET",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "DATABASE_PASSWORD",
        "PGPASSWORD",
        "MYSQL_PWD",
        "REDIS_PASSWORD",
        "JWT_SECRET",
        "SESSION_SECRET",
    }
)
_SCRUB_ENV_RE = re.compile(
    r"(?:^|_)(?:PRIVATE_KEY|WEBHOOK_SECRET|SECRET_KEY|ACCESS_KEY|SIGNING_KEY|ENCRYPTION_KEY|"
    r"MASTER_KEY|LICENSE_KEY|AUTH_TOKEN|API_KEY|CLIENT_SECRET|TOKEN|PASSWORD|PASSWD|PWD|SECRET|CREDENTIAL|CREDENTIALS)(?:$|_)",
    re.IGNORECASE,
)


def validate_commit_sha(sha: str, *, allow_empty: bool = False) -> str:
    """Validate a git commit SHA (7..64 hex chars); raises ValueError otherwise."""
    text = str(sha or "").strip()
    if not text:
        if allow_empty:
            return ""
        raise ValueError("git commit SHA is required")
    if not _COMMIT_SHA_RE.fullmatch(text):
        raise ValueError(f"invalid git commit SHA: {text!r}")
    return text


def validate_git_ref(ref: str, *, allow_empty: bool = False) -> str:
    """Reject empty, option-like (leading '-'), whitespace, or control-char git refs."""
    text = str(ref or "").strip()
    if not text:
        if allow_empty:
            return ""
        raise ValueError("git ref is required")
    if text.startswith("-"):
        raise ValueError(f"git ref must not start with '-': {text!r}")
    if _CONTROL_OR_SPACE_RE.search(text):
        raise ValueError(f"git ref contains invalid whitespace or control character: {text!r}")
    if ".." in text:
        raise ValueError(f"git ref must not contain '..': {text!r}")
    if ":" in text:
        raise ValueError(f"git ref must not contain ':': {text!r}")
    return text


def resolve_in_workspace(workspace: str, target_path: str) -> Optional[str]:
    """Return realpath(target) only if it stays strictly inside realpath(workspace)."""
    raw = str(target_path or "")
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        return None
    ws_real = os.path.realpath(os.path.abspath(workspace or "."))
    cand = raw if os.path.isabs(raw) else os.path.join(ws_real, raw)
    cand_real = os.path.realpath(os.path.abspath(cand))
    if cand_real == ws_real or not cand_real.startswith(ws_real + os.sep):
        return None
    return cand_real


def scrub_subprocess_env(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Return a copy of env with webhook, cloud, and API secrets removed."""
    source = os.environ if env is None else env
    cleaned: Dict[str, str] = {}
    for key, value in source.items():
        if key in _SCRUB_ENV_EXACT or _SCRUB_ENV_RE.search(key):
            continue
        cleaned[key] = value
    return cleaned


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP redirects on authenticated outbound requests (prevents token leaks/SSRF)."""

    def redirect_request(self, req: Any, fp: Any, code: Any, msg: Any, headers: Any, newurl: Any):  # type: ignore[override]
        raise urllib.error.URLError(f"HTTP redirect ({code}) blocked on authenticated outbound request")


def append_jsonl_secure(
    path: str,
    line: str,
    *,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 1,
    fsync: bool = True,
) -> None:
    """Append one JSONL line with 0o600 permissions, optional fsync, and size rotation."""
    from tokensafe.bounded_flock import lock_file, unlock_file
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    lock_fh = None
    lock_kind = ""
    try:
        try:
            lock_fh = open(path + ".lock", "a+b")
            lock_kind = lock_file(lock_fh, 1.0)
        except OSError:
            lock_fh = None
            lock_kind = ""
        if lock_kind and max_bytes > 0 and backup_count > 0:
            try:
                if os.path.isfile(path) and os.path.getsize(path) >= max_bytes:
                    for idx in range(backup_count, 0, -1):
                        src = path if idx == 1 else f"{path}.{idx - 1}"
                        dst = f"{path}.{idx}"
                        if os.path.exists(src):
                            os.replace(src, dst)
            except OSError:
                pass
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
        fd = os.open(path, flags, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
            except (AttributeError, OSError):
                pass
            payload = (line if line.endswith("\n") else line + "\n").encode("utf-8")
            with os.fdopen(fd, "ab") as fh:
                fd = -1
                fh.write(payload)
                fh.flush()
                if fsync:
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
    finally:
        if lock_fh is not None:
            if lock_kind:
                unlock_file(lock_fh, lock_kind)
            try:
                lock_fh.close()
            except OSError:
                pass
