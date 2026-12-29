"""Out-of-the-box GitHub App client and webhook server for TokenSafe Review Gatekeeper.

Zero external runtime dependencies beyond Python stdlib + `cryptography` (already
required by LicenseManager). No `gh` CLI dependency.

Capabilities:
  1. RS256 JWT generation & GitHub App Installation Access Token exchange.
  2. Constant-time `X-Hub-Signature-256` webhook HMAC verification.
  3. GitHub Check Run (`TokenSafe Review Gate`), sticky PR brief comment upsert,
     tier labels (`tokensafe:tier-0|1|2`), and optional GraphQL auto-merge for Tier 0.
  4. Built-in `ThreadingHTTPServer` (`tokensafe review github-app-serve`) for
     self-hosted or cloud webhook delivery.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tokensafe.review_brief import STICKY_COMMENT_MARKER, extract_verdict_hash, render_markdown
from tokensafe.review_gate import ReviewReport, evaluate_review
from tokensafe.review_policy import check_access, load_config_from_dict
from tokensafe.review_safety import NoRedirectHandler, validate_commit_sha, validate_git_ref

_TIER_LABELS = ("tokensafe:tier-0", "tokensafe:tier-1", "tokensafe:tier-2")
_CHECK_NAME = "TokenSafe Review Gate"
_INSTALL_TOKEN_CACHE: Dict[int, Tuple[str, float]] = {}
_INSTALL_TOKEN_LOCK = threading.Lock()

# Webhook delivery dedupe: GitHub retries a delivery for hours; processing the
# same PR twice burns clones, graph scans and API quota.
_DELIVERY_TTL_SECONDS = 900.0
_DELIVERY_MAX_ENTRIES = 512
_DELIVERIES: "OrderedDict[str, float]" = OrderedDict()
_DELIVERY_LOCK = threading.Lock()
_WEBHOOK_QUEUE: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=64)
_WORKER_COUNT = 2


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _github_api_base() -> str:
    return (os.environ.get("GITHUB_API_URL") or "https://api.github.com").strip().rstrip("/")


def _github_graphql_url() -> str:
    return (os.environ.get("GITHUB_GRAPHQL_URL") or f"{_github_api_base()}/graphql").strip()


def load_private_key_pem() -> str:
    """Load GitHub App PEM strictly from environment variables (no hardcoded fallbacks)."""
    raw = (os.environ.get("GITHUB_APP_PRIVATE_KEY") or "").strip()
    if raw:
        return raw.replace("\\n", "\n")
    path = (os.environ.get("GITHUB_APP_PRIVATE_KEY_PATH") or "").strip()
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    return ""


def create_app_jwt(app_id: str, private_key_pem: str, now: Optional[int] = None) -> str:
    """Sign a short-lived RS256 GitHub App JWT using `cryptography`."""
    if not app_id or not private_key_pem:
        raise ValueError("GITHUB_APP_ID and GitHub App private key are required.")

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    ts = int(now if now is not None else time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64url(
        json.dumps(
            {
                "iat": ts - 60,
                "exp": ts + 540,  # 9 minutes (GitHub max is 10m)
                "iss": str(app_id),
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    private_key = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    sig = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())  # type: ignore[union-attr]
    return f"{header}.{payload}.{_b64url(sig)}"


def verify_webhook_signature(secret: str, raw_body: bytes, signature_header: str) -> bool:
    """Verify GitHub `X-Hub-Signature-256` HMAC-SHA256 in constant time."""
    if not secret or not signature_header:
        return False
    if not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip())


def _gh_request(
    method: str,
    url: str,
    token: str,
    body: Optional[Dict[str, Any]] = None,
    *,
    bearer: bool = False,
    timeout: float = 15.0,
) -> Tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    auth_scheme = "Bearer" if bearer else "token"
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"{auth_scheme} {token}",
        "User-Agent": "TokenSafe-GitHubApp/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        if getattr(urllib.request.urlopen, "__module__", "") == "urllib.request":
            cm = urllib.request.build_opener(NoRedirectHandler()).open(req, timeout=timeout)
        else:
            cm = urllib.request.urlopen(req, timeout=timeout)
        with cm as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace") if err.fp else ""
        try:
            parsed = json.loads(raw) if raw.strip() else {"message": str(err)}
        except json.JSONDecodeError:
            parsed = {"message": raw or str(err)}
        return err.code, parsed
    except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError) as exc:
        return 0, {"message": str(exc)}


def get_installation_token(
    app_id: str,
    private_key_pem: str,
    installation_id: int,
) -> str:
    """Exchange an App JWT for a cached Installation Access Token."""
    now = time.time()
    with _INSTALL_TOKEN_LOCK:
        cached = _INSTALL_TOKEN_CACHE.get(installation_id)
        if cached and cached[1] > now:
            return cached[0]

    jwt_tok = create_app_jwt(app_id, private_key_pem)
    url = f"{_github_api_base()}/app/installations/{int(installation_id)}/access_tokens"
    status, data = _gh_request("POST", url, jwt_tok, body={}, bearer=True)
    if status not in (200, 201) or not isinstance(data, dict) or not data.get("token"):
        raise RuntimeError(f"Failed to obtain GitHub App installation token (HTTP {status}): {data}")

    tok = str(data["token"])
    with _INSTALL_TOKEN_LOCK:
        _INSTALL_TOKEN_CACHE[installation_id] = (tok, now + 3000.0)
    return tok


_MAX_ANNOTATIONS = 50


def build_review_annotations(report: ReviewReport, limit: int = _MAX_ANNOTATIONS) -> List[Dict[str, Any]]:
    """Inline Check Run annotations for findings that land inside diff hunks."""
    ranges: Dict[str, List[Tuple[int, int]]] = {}
    for cf in report.assessment.files:
        for hunk in cf.hunks:
            start = max(1, int(hunk.new_start or 1))
            count = max(1, int(hunk.new_count or 0))
            ranges.setdefault(cf.path, []).append((start, start + count - 1))
    annotations: List[Dict[str, Any]] = []
    for finding in report.findings:
        if len(annotations) >= limit:
            break
        line = int(finding.line or 0)
        if line <= 0:
            continue
        spans = ranges.get(finding.file) or []
        if not any(start <= line <= end for start, end in spans):
            continue
        level = "failure" if str(finding.severity).lower() == "blocker" else "warning"
        annotations.append({
            "path": finding.file,
            "start_line": line,
            "end_line": line,
            "annotation_level": level,
            "title": f"{finding.category}: {finding.severity}"[:255],
            "message": (finding.message + (f" Hint: {finding.fix_hint}" if finding.fix_hint else ""))[:65000],
        })
    return annotations


def build_github_check_payload(report: ReviewReport, head_sha: str) -> Dict[str, Any]:
    """Build GitHub Check Run payload for `TokenSafe Review Gate`."""
    if not report.allowed:
        return {
            "name": "TokenSafe Review Gate",
            "head_sha": head_sha,
            "status": "completed",
            "conclusion": "neutral",
            "output": {
                "title": "Team/Enterprise license required",
                "summary": report.access_error,
            },
        }

    tier_label = report.tier.upper().replace("_", " ")
    if report.mode == "dry_run":
        conclusion = "success"
        title = f"[DRY-RUN] {tier_label} (score {report.assessment.score}/100)"
    elif not report.gate_passed:
        conclusion = "action_required"
        title = f"BLOCKED ({tier_label} · deterministic gate failed)"
    elif report.action == "request_approval":
        conclusion = "neutral"
        title = f"APPROVAL REQUIRED ({tier_label} · CODEOWNER approval before auto-merge)"
    elif report.action == "label":
        conclusion = "success"
        title = f"[REPORT] {tier_label} — gate passed, auto-merge disabled (score {report.assessment.score}/100)"
    elif report.tier == "tier_2":
        conclusion = "neutral"
        title = f"{tier_label} — Deep human review recommended (score {report.assessment.score}/100)"
    else:
        conclusion = "success"
        title = f"{tier_label} — Gate passed (score {report.assessment.score}/100)"

    output: Dict[str, Any] = {
        "title": title[:255],
        "summary": render_markdown(report)[:65000],
    }
    annotations = build_review_annotations(report)
    if annotations:
        output["annotations"] = annotations
    return {
        "name": "TokenSafe Review Gate",
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": conclusion,
        "output": output,
    }


def _comment_author_trusted(comment: Dict[str, Any], bot_login: str = "") -> bool:
    user = comment.get("user")
    if not isinstance(user, dict):
        return False
    login = str(user.get("login") or "").strip().lower()
    user_type = str(user.get("type") or "").strip()
    if bot_login and login:
        return login == bot_login.lower()
    return user_type == "Bot" or login.endswith("[bot]")


def _upsert_sticky_comment(
    owner: str,
    repo: str,
    pr_number: int,
    token: str,
    body_md: str,
    *,
    bot_login: str = "",
) -> Dict[str, Any]:
    base = _github_api_base()
    list_url = f"{base}/repos/{owner}/{repo}/issues/{pr_number}/comments?per_page=100"
    status, comments = _gh_request("GET", list_url, token)
    existing_id = None
    existing_body = ""
    if status == 200 and isinstance(comments, list):
        for c in comments:
            if (
                isinstance(c, dict)
                and STICKY_COMMENT_MARKER in str(c.get("body") or "")
                and _comment_author_trusted(c, bot_login)
            ):
                existing_id = c.get("id")
                existing_body = str(c.get("body") or "")
                break

    if existing_id is not None:
        old_hash = extract_verdict_hash(existing_body)
        new_hash = extract_verdict_hash(body_md)
        if (old_hash and new_hash and old_hash == new_hash) or existing_body.strip() == str(body_md or "").strip():
            return {"action": "unchanged", "status": 200, "id": existing_id}
        patch_url = f"{base}/repos/{owner}/{repo}/issues/comments/{existing_id}"
        c_status, c_data = _gh_request("PATCH", patch_url, token, body={"body": body_md})
        return {"action": "updated", "status": c_status, "id": existing_id, "data": c_data}

    post_url = f"{base}/repos/{owner}/{repo}/issues/{pr_number}/comments"
    c_status, c_data = _gh_request("POST", post_url, token, body={"body": body_md})
    return {"action": "created", "status": c_status, "data": c_data}


def _sync_tier_labels(owner: str, repo: str, pr_number: int, token: str, target_tier: str) -> Dict[str, Any]:
    base = _github_api_base()
    desired = f"tokensafe:{target_tier.replace('_', '-')}"
    if desired not in _TIER_LABELS:
        return {"skipped": True}

    issue_url = f"{base}/repos/{owner}/{repo}/issues/{pr_number}/labels"
    status, existing = _gh_request("GET", issue_url, token)
    current_names = {
        str(lbl.get("name"))
        for lbl in (existing if status == 200 and isinstance(existing, list) else [])
        if isinstance(lbl, dict)
    }

    for stale in current_names:
        if stale in _TIER_LABELS and stale != desired:
            enc = urllib.parse.quote(stale, safe="")
            _gh_request("DELETE", f"{issue_url}/{enc}", token)

    if desired not in current_names:
        add_status, _ = _gh_request("POST", issue_url, token, body={"labels": [desired]})
        return {"label": desired, "status": add_status}
    return {"label": desired, "status": 200, "unchanged": True}


def _split_reviewer_targets(logins: List[str]) -> Tuple[List[str], List[str]]:
    """Separate user logins from `@org/team` mentions (team slug only for the API)."""
    users: List[str] = []
    teams: List[str] = []
    for raw in logins:
        value = str(raw or "").strip()
        if not value:
            continue
        if value.startswith("@"):
            slug = value[1:].split("/")[-1]
            if slug and slug not in teams:
                teams.append(slug)
            continue
        if value not in users:
            users.append(value)
    return users, teams


def _request_reviewers(owner: str, repo: str, pr_number: int, token: str, logins: List[str]) -> Dict[str, Any]:
    """Ask the routed users/teams for review (tier_1/2 only; tier_0 is noise)."""
    users, teams = _split_reviewer_targets(logins)
    if not users and not teams:
        return {"skipped": True, "reason": "no reviewers routed"}
    body: Dict[str, Any] = {}
    if users:
        body["reviewers"] = users
    if teams:
        body["team_reviewers"] = teams
    status, data = _gh_request(
        "POST",
        f"{_github_api_base()}/repos/{owner}/{repo}/pulls/{pr_number}/requested_reviewers",
        token,
        body=body,
    )
    result: Dict[str, Any] = {"status": status, "requested": users}
    if teams:
        result["requested_teams"] = teams
    result["error"] = (data or {}).get("message") if isinstance(data, dict) else None
    return result


def _enable_auto_merge(pr_node_id: str, token: str) -> Dict[str, Any]:
    if not pr_node_id:
        return {"skipped": True, "reason": "missing pull_request.node_id"}
    query = (
        "mutation($prId: ID!) { "
        "enablePullRequestAutoMerge(input: {pullRequestId: $prId, mergeMethod: SQUASH}) "
        "{ pullRequest { number autoMergeRequest { enabledAt } } } }"
    )
    status, data = _gh_request("POST", _github_graphql_url(), token, body={"query": query, "variables": {"prId": pr_node_id}})
    return {"status": status, "data": data}


def _upsert_check_run(
    owner: str, repo: str, token: str, payload: Dict[str, Any]
) -> Tuple[int, Any]:
    """Update the existing TokenSafe check for this SHA instead of stacking runs."""
    base = _github_api_base()
    head_sha = str(payload.get("head_sha") or "")
    if head_sha:
        status, data = _gh_request(
            "GET",
            f"{base}/repos/{owner}/{repo}/commits/{head_sha}/check-runs"
            f"?check_name={urllib.parse.quote(_CHECK_NAME)}&per_page=100",
            token,
        )
        if status == 200 and isinstance(data, dict):
            for run in data.get("check_runs") or []:
                if isinstance(run, dict) and str(run.get("name") or "") == _CHECK_NAME:
                    run_id = run.get("id")
                    if run_id:
                        patch_body = {
                            "status": payload.get("status", "completed"),
                            "conclusion": payload.get("conclusion"),
                            "output": payload.get("output") or {},
                        }
                        return _gh_request(
                            "PATCH",
                            f"{base}/repos/{owner}/{repo}/check-runs/{run_id}",
                            token,
                            body=patch_body,
                        )
    return _gh_request("POST", f"{base}/repos/{owner}/{repo}/check-runs", token, body=payload)


def publish_pr_review(
    *,
    owner: str,
    repo: str,
    pr_number: int,
    head_sha: str,
    token: str,
    report: ReviewReport,
    pr_node_id: str = "",
) -> Dict[str, Any]:
    """Publish Check Run, sticky PR brief comment, tier label, and optional Tier 0 auto-merge."""
    check_payload = build_github_check_payload(report, head_sha)
    chk_status, chk_data = _upsert_check_run(owner, repo, token, check_payload)

    comment_res = _upsert_sticky_comment(owner, repo, pr_number, token, render_markdown(report))
    label_res = _sync_tier_labels(owner, repo, pr_number, token, report.tier) if report.allowed else {"skipped": True}

    auto_merge_res: Dict[str, Any] = {"triggered": False}
    if report.auto_merge_eligible and pr_node_id:
        auto_merge_res = {"triggered": True, **_enable_auto_merge(pr_node_id, token)}

    reviewers_res: Dict[str, Any] = {"skipped": True, "reason": "not routed"}
    routed = list((report.routing or {}).get("reviewers") or [])
    if report.allowed and report.tier in ("tier_1", "tier_2") and routed:
        reviewers_res = _request_reviewers(owner, repo, pr_number, token, routed)

    return {
        "check_run": {"status": chk_status, "id": (chk_data or {}).get("id") if isinstance(chk_data, dict) else None},
        "comment": comment_res,
        "label": label_res,
        "auto_merge": auto_merge_res,
        "reviewers": reviewers_res,
    }


_GH_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _validate_gh_repo_parts(owner: str, repo: str) -> Tuple[str, str]:
    if not _GH_NAME_RE.fullmatch(owner or "") or owner in (".", ".."):
        raise ValueError(f"Invalid GitHub owner: {owner!r}")
    if not _GH_NAME_RE.fullmatch(repo or "") or repo in (".", ".."):
        raise ValueError(f"Invalid GitHub repo: {repo!r}")
    return owner, repo


def _git_auth_env(token: str, clone_url: str = "") -> Dict[str, str]:
    """Pass the installation token through host-scoped git config env, never argv.

    `git -c http.extraheader=...` is visible in `ps`; the env-based config is not.
    Scoping `http.<origin>.extraheader` and disabling redirects keeps the token
    from leaking to third-party hosts.
    """
    auth_b64 = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    env = dict(os.environ)
    origin_key = "http.https://github.com.extraheader"
    if clone_url:
        parsed = urllib.parse.urlsplit(clone_url.strip())
        if parsed.scheme == "https" and parsed.netloc:
            origin_key = f"http.https://{parsed.netloc}.extraheader"
    env["GIT_CONFIG_COUNT"] = "2"
    env["GIT_CONFIG_KEY_0"] = origin_key
    env["GIT_CONFIG_VALUE_0"] = f"Authorization: basic {auth_b64}"
    env["GIT_CONFIG_KEY_1"] = "http.followRedirects"
    env["GIT_CONFIG_VALUE_1"] = "false"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _load_base_policy(workspace: str, base_ref: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Read `.tokensafe/review.json` from the BASE commit, never from the PR head.

    Absent file returns `(None, ...)` (defaults apply). Corrupt/non-object JSON
    or invalid ref fails closed (`corrupt_policy=True`, `mode='enforce'`, `freeze=True`).
    """
    if not base_ref:
        return None, "missing base ref"
    try:
        safe_ref = validate_git_ref(base_ref)
    except ValueError as exc:
        return (
            {
                "mode": "enforce",
                "auto_merge_tier0": False,
                "rollout": {"freeze": True, "freeze_reason": f"invalid base ref: {exc}"},
                "corrupt_policy": True,
                "policy_error": f"invalid base ref: {exc}",
            },
            f"invalid base ref: {exc}",
        )
    try:
        proc = subprocess.run(
            ["git", "-C", workspace, "show", "--end-of-options", f"{safe_ref}:.tokensafe/review.json"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        reason = f"base policy unreadable: {exc}"
        return (
            {
                "mode": "enforce",
                "auto_merge_tier0": False,
                "rollout": {"freeze": True, "freeze_reason": reason},
                "corrupt_policy": True,
                "policy_error": reason,
            },
            reason,
        )
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None, "base policy absent (defaults apply)"
    try:
        raw = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        reason = f"base policy is not valid JSON (failing closed): {exc}"
        return (
            {
                "mode": "enforce",
                "auto_merge_tier0": False,
                "rollout": {"freeze": True, "freeze_reason": reason},
                "corrupt_policy": True,
                "policy_error": reason,
            },
            reason,
        )
    if not isinstance(raw, dict):
        reason = "base policy is not a JSON object (failing closed)"
        return (
            {
                "mode": "enforce",
                "auto_merge_tier0": False,
                "rollout": {"freeze": True, "freeze_reason": reason},
                "corrupt_policy": True,
                "policy_error": reason,
            },
            reason,
        )
    return raw, ""


def _fetch_ci_evidence(owner: str, repo: str, head_sha: str, token: str) -> Dict[str, Any]:
    """Summarise GitHub check-runs + commit statuses for the PR head."""
    base = _github_api_base()
    failing: List[str] = []
    pending = 0
    seen = 0
    if not head_sha:
        return {"status": "skipped", "failing": [], "pending": 0}

    status, data = _gh_request(
        "GET",
        f"{base}/repos/{owner}/{repo}/commits/{head_sha}/check-runs?per_page=100",
        token,
    )
    if status == 200 and isinstance(data, dict):
        for run in data.get("check_runs") or []:
            if not isinstance(run, dict):
                continue
            if str(run.get("name") or "") == _CHECK_NAME:
                continue  # never gate on our own run
            seen += 1
            conclusion = str(run.get("conclusion") or "").lower()
            if conclusion in ("failure", "timed_out", "cancelled", "action_required"):
                failing.append(str(run.get("name") or "check"))
            elif str(run.get("status") or "completed") != "completed":
                pending += 1

    st_status, combined = _gh_request(
        "GET", f"{base}/repos/{owner}/{repo}/commits/{head_sha}/status", token
    )
    combined_state = ""
    if st_status == 200 and isinstance(combined, dict):
        combined_state = str(combined.get("state") or "").lower()
        if combined_state == "failure" or combined_state == "error":
            failing.append("commit-status")
        elif combined_state == "pending":
            pending += 1

    if failing:
        return {"status": "failed", "failing": failing[:5], "pending": pending}
    if pending:
        return {"status": "pending", "failing": [], "pending": pending}
    if seen or combined_state == "success":
        return {"status": "passed", "failing": [], "pending": 0}
    return {"status": "skipped", "failing": [], "pending": 0}


def _clone_pr_workspace(clone_url: str, token: str, base_sha: str, head_sha: str, target_dir: str) -> None:
    """Clone PR head and base into an isolated temporary directory."""
    safe_url = str(clone_url or "").strip()
    parsed_url = urllib.parse.urlsplit(safe_url)
    allowed_host = (os.environ.get("TOKENSAFE_GITHUB_HOST") or "github.com").strip().lower().rstrip(".")
    if (
        not safe_url
        or safe_url.startswith("-")
        or parsed_url.scheme.lower() != "https"
        or (parsed_url.hostname or "").lower().rstrip(".") != allowed_host
        or "ext::" in safe_url.lower()
    ):
        raise ValueError(f"Unsafe GitHub clone URL: {safe_url!r}")
    safe_base = validate_commit_sha(base_sha)
    safe_head = validate_commit_sha(head_sha)
    env = _git_auth_env(token, clone_url=safe_url)
    git_sec = ["git", "-c", "protocol.ext.allow=never", "-c", "protocol.file.allow=never"]
    subprocess.run(
        [*git_sec, "init", "--", target_dir],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
    )
    subprocess.run(
        [*git_sec, "-C", target_dir, "remote", "add", "origin", "--", safe_url],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
    )
    subprocess.run(
        [*git_sec, "-C", target_dir, "fetch", "--depth=50", "origin", "--", safe_base, safe_head],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    subprocess.run(
        [*git_sec, "-C", target_dir, "checkout", "--force", safe_head, "--"],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
    )


def _payload_repo(payload: Dict[str, Any]) -> str:
    return str((payload.get("repository") or {}).get("full_name") or "")


def _payload_pr(payload: Dict[str, Any]) -> Dict[str, Any]:
    pr = payload.get("pull_request")
    return pr if isinstance(pr, dict) else {}


def _iso_ts(value: Any) -> int:
    text = str(value or "").strip()
    if not text:
        return 0
    try:
        from datetime import datetime, timezone

        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError):
        return 0


def _payload_token(payload: Dict[str, Any], token: Optional[str] = None) -> str:
    if token:
        return token
    inst_id = int((payload.get("installation") or {}).get("id") or 0)
    app_id = (os.environ.get("GITHUB_APP_ID") or "").strip()
    pem = load_private_key_pem()
    if inst_id and app_id and pem:
        return get_installation_token(app_id, pem, inst_id)
    return ""


def _store_for(repo_full: str):
    from tokensafe.review_store import ReviewStore

    return ReviewStore(repo_full or "repo")


def _pr_file_names_checked(owner: str, repo: str, pr_number: int, token: str) -> Tuple[List[str], bool]:
    if not token or not pr_number:
        return [], False
    names: List[str] = []
    for page in range(1, 31):
        suffix = f"&page={page}" if page > 1 else ""
        status, data = _gh_request(
            "GET",
            f"{_github_api_base()}/repos/{owner}/{repo}/pulls/{pr_number}/files?per_page=100{suffix}",
            token,
        )
        if status != 200 or not isinstance(data, list):
            return names, False
        for item in data:
            if isinstance(item, dict):
                name = str(item.get("filename") or "")
                if name:
                    names.append(name)
        if len(data) < 100:
            break
    return names, True


def _pr_file_names(owner: str, repo: str, pr_number: int, token: str) -> List[str]:
    names, _ok = _pr_file_names_checked(owner, repo, pr_number, token)
    return names


def _fetch_base_file_status(owner: str, repo: str, ref: str, path: str, token: str) -> Tuple[int, str, str]:
    """Read a base-ref file via contents API.

    Returns (http_status, text, state) where state is 'ok', 'not_found' (404 only),
    or 'error' (403/429/5xx/network/decode error).
    """
    if not (owner and repo and ref and path and token):
        return 0, "", "error"
    status, data = _gh_request(
        "GET",
        f"{_github_api_base()}/repos/{owner}/{repo}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref)}",
        token,
    )
    if status == 404:
        return 404, "", "not_found"
    if status != 200 or not isinstance(data, dict):
        return status, "", "error"
    encoded = str(data.get("content") or "").replace("\n", "")
    if not encoded:
        return status, "", "ok"
    try:
        return status, base64.b64decode(encoded).decode("utf-8", "replace"), "ok"
    except (ValueError, TypeError):
        return status, "", "error"


def _fetch_base_file(owner: str, repo: str, ref: str, path: str, token: str) -> str:
    """Read a file from the base ref via the contents API (CODEOWNERS, policy)."""
    _status, text, state = _fetch_base_file_status(owner, repo, ref, path, token)
    return text if state == "ok" else ""


def handle_pr_closed_event(payload: Dict[str, Any], token: Optional[str] = None) -> Dict[str, Any]:
    """Record the merge outcome that calibration and ROI are computed from."""
    if str(payload.get("action") or "") != "closed":
        return {"ignored": True, "reason": "not a closed action"}
    pr = _payload_pr(payload)
    repo_full = _payload_repo(payload)
    number = int(pr.get("number") or 0)
    if "/" not in repo_full or number <= 0:
        return {"ignored": True, "reason": "missing repository/pull_request"}
    owner, repo = repo_full.split("/", 1)
    head_sha = str((pr.get("head") or {}).get("sha") or "")
    store = _store_for(repo_full)
    decision = store.find_decision(number, head_sha) or store.find_decision(number)
    if not decision:
        return {"ignored": True, "reason": "no decision for PR"}

    from tokensafe.review_outcomes import (
        apply_incident,
        apply_review_event,
        base_outcome,
    )
    from tokensafe.review_policy import load_config_from_dict

    merged = bool(pr.get("merged"))
    merged_at = _iso_ts(pr.get("merged_at")) or int(time.time())
    created_at = _iso_ts(pr.get("created_at")) or merged_at
    labels = [str((l or {}).get("name") or "") for l in (pr.get("labels") or []) if isinstance(l, dict)]
    files = _pr_file_names(owner, repo, number, _payload_token(payload, token)) if merged else []

    outcome = base_outcome(
        decision,
        merged_at=merged_at,
        merge_commit=str(pr.get("merge_commit_sha") or ""),
        pr_title=str(pr.get("title") or ""),
        files=files,
    )
    outcome["state"] = "merged" if merged else "closed_unmerged"
    outcome["time_to_merge_seconds"] = max(0, merged_at - created_at) if merged else 0

    if merged:
        events = store.pr_events(number)
        for event in events:
            if event.get("kind") == "review":
                data = event.get("payload") or {}
                outcome = apply_review_event(
                    outcome,
                    submitted_at=int(event.get("ts") or 0),
                    state=str(data.get("state") or ""),
                    is_bot=bool(data.get("bot")),
                    comment_count=0,
                )
        if labels:
            cfg = load_config_from_dict({})
            outcome = apply_incident(
                outcome,
                labels=labels,
                configured_labels=cfg["outcomes"]["incident_labels"],
                ref=",".join(labels),
            )
        store.record_pr_event(number, "merged", {"merge_commit": outcome.get("merge_commit", ""), "tier": outcome.get("tier")})
    store.upsert_outcome(outcome)
    return {
        "processed": True,
        "repo": repo_full,
        "pr": number,
        "state": outcome.get("state"),
        "tier": outcome.get("tier"),
        "reverted": outcome.get("reverted"),
        "hotfix": outcome.get("hotfix"),
        "incident": outcome.get("incident"),
    }


def handle_review_event(payload: Dict[str, Any], token: Optional[str] = None) -> Dict[str, Any]:
    """Record reviews; in the approval stage, enable auto-merge for a CODEOWNER."""
    if str(payload.get("action") or "") not in ("submitted", ""):
        return {"ignored": True, "reason": "unhandled review action"}
    review = payload.get("review") or {}
    pr = _payload_pr(payload)
    repo_full = _payload_repo(payload)
    number = int(pr.get("number") or 0)
    if "/" not in repo_full or number <= 0:
        return {"ignored": True, "reason": "missing repository/pull_request"}
    owner, repo = repo_full.split("/", 1)
    login = str(((review.get("user") or {})).get("login") or "")
    user_type = str(((review.get("user") or {})).get("type") or "")
    state = str(review.get("state") or "")
    submitted_at = _iso_ts(review.get("submitted_at")) or int(time.time())
    head_sha = str((pr.get("head") or {}).get("sha") or "")
    store = _store_for(repo_full)
    # The latest decision is only used to *compare* revisions: an approval may
    # never authorize a head the evaluator did not see (same guard as the
    # hosted GitHub/GitLab handlers).
    decision = store.find_decision(number)
    binding = {
        "decision_id": str(decision.get("decision_id") or ""),
        "head_sha": str(decision.get("head_sha") or ""),
        "diff_hash": str(decision.get("diff_hash") or ""),
        "tier": str(decision.get("tier") or ""),
    } if decision else {}
    store.record_pr_event(number, "review", {
        "state": state,
        "login": login,
        "bot": user_type == "Bot",
        "review_head_sha": head_sha,
        **binding,
    })
    if not decision:
        return {"ignored": True, "reason": "no decision for PR"}

    from tokensafe.review_outcomes import apply_review_event

    outcome = store.get_outcome(str(decision.get("decision_id") or ""))
    if outcome:
        outcome = apply_review_event(
            outcome,
            submitted_at=submitted_at,
            state=state,
            is_bot=user_type == "Bot",
            comment_count=1,
        )
        store.upsert_outcome(outcome)

    result: Dict[str, Any] = {
        "processed": True,
        "repo": repo_full,
        "pr": number,
        "state": state,
        "approver": login,
        **binding,
    }
    if state.upper() != "APPROVED":
        return result
    if not head_sha or str(decision.get("head_sha") or "") != head_sha:
        result.update({
            "approval_source": "stale_revision",
            "auto_merge": False,
            "review_head_sha": head_sha,
        })
        return result
    if str(decision.get("action") or "") != "request_approval":
        return result

    from tokensafe.review_owners import all_owners, approver_allowed, is_bot, parse_codeowners
    from tokensafe.review_policy import load_config_from_dict

    token = _payload_token(payload, token)
    base_sha = str((pr.get("base") or {}).get("sha") or "")
    files, files_ok = _pr_file_names_checked(owner, repo, number, token)
    if not files_ok:
        result["approval_source"] = "api_error"
        result["auto_merge"] = False
        result["reason"] = "failed to fetch PR changed files"
        return result
    codeowners_text = ""
    codeowners_error = False
    for path in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"):
        _st, text, state = _fetch_base_file_status(owner, repo, base_sha, path, token)
        if state == "error":
            codeowners_error = True
            break
        if state == "ok" and text:
            codeowners_text = text
            break
    if codeowners_error:
        result["approval_source"] = "api_error"
        result["auto_merge"] = False
        result["reason"] = "failed to fetch CODEOWNERS from base ref"
        return result
    owners = all_owners(parse_codeowners(codeowners_text), files) if codeowners_text else set()
    _pst, policy_text, policy_state = _fetch_base_file_status(owner, repo, base_sha, ".tokensafe/review.json", token)
    if policy_state == "error":
        result["approval_source"] = "policy_error"
        result["auto_merge"] = False
        result["reason"] = "failed to fetch .tokensafe/review.json from base ref"
        return result
    if policy_state == "ok" and policy_text.strip():
        try:
            policy = json.loads(policy_text)
        except json.JSONDecodeError:
            result["approval_source"] = "policy_error"
            result["auto_merge"] = False
            result["reason"] = "invalid JSON in base .tokensafe/review.json"
            return result
        if not isinstance(policy, dict):
            result["approval_source"] = "policy_error"
            result["auto_merge"] = False
            result["reason"] = "base .tokensafe/review.json must be a JSON object"
            return result
    else:
        policy = {}
    cfg = load_config_from_dict(policy)
    if (cfg.get("rollout") or {}).get("freeze"):
        result["approval_source"] = "frozen"
        result["auto_merge"] = False
        result["reason"] = "rollout frozen"
        return result
    require_codeowner = bool(cfg["rollout"].get("approval_requires_codeowner", True))
    allowed, source = approver_allowed(
        approver=login,
        author=str(((pr.get("user") or {})).get("login") or ""),
        owners=owners,
        require_codeowner=require_codeowner,
        owners_error=codeowners_error,
    )
    result["approval_source"] = source
    if not allowed or is_bot(login):
        result["auto_merge"] = False
        result["reason"] = "approval rejected by CODEOWNER policy"
        return result
    node_id = str(pr.get("node_id") or "")
    if node_id:
        result["auto_merge"] = _enable_auto_merge(node_id, token)
    return result


def handle_push_event(payload: Dict[str, Any], token: Optional[str] = None) -> Dict[str, Any]:
    """Detect reverts/hotfixes of recently merged review decisions."""
    repo_full = _payload_repo(payload)
    if "/" not in repo_full:
        return {"ignored": True, "reason": "missing repository"}
    store = _store_for(repo_full)
    from tokensafe.review_outcomes import apply_hotfix, apply_revert
    from tokensafe.review_policy import load_config_from_dict

    cfg = load_config_from_dict({})
    outcome_cfg = cfg["outcomes"]
    window_seconds = int(outcome_cfg["hotfix_window_days"]) * 86400
    outcomes = store.recent_outcomes(since=int(time.time()) - window_seconds)
    if not outcomes:
        return {"processed": True, "updated": 0}

    updated = 0
    for commit in payload.get("commits") or []:
        if not isinstance(commit, dict):
            continue
        message = str(commit.get("message") or "")
        commit_id = str(commit.get("id") or "")
        files = (
            list(commit.get("modified") or [])
            + list(commit.get("added") or [])
            + list(commit.get("removed") or [])
        )
        for outcome in outcomes:
            revert_candidate = apply_revert(outcome, message=message, ref=commit_id)
            if revert_candidate.get("reverted") and not outcome.get("reverted"):
                store.upsert_outcome(revert_candidate)
                updated += 1
                continue
            hotfix_candidate = apply_hotfix(
                outcome,
                message=message,
                changed_files=files,
                ref=commit_id,
            )
            if hotfix_candidate.get("hotfix") and not outcome.get("hotfix"):
                store.upsert_outcome(hotfix_candidate)
                updated += 1
    if updated:
        store.record_pr_event(0, "push_outcomes", {"updated": updated, "ref": str(payload.get("ref") or "")})
    return {"processed": True, "updated": updated}


def dispatch_webhook_event(event: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Route a verified GitHub webhook event to its handler."""
    name = str(event or "").strip()
    if name == "pull_request":
        if str(payload.get("action") or "") == "closed":
            return handle_pr_closed_event(payload)
        return handle_pull_request_event(payload)
    if name == "pull_request_review":
        return handle_review_event(payload)
    if name == "push":
        return handle_push_event(payload)
    if name == "installation":
        return {"ignored": True, "event": "installation"}
    return {"ignored": True, "event": name}


def handle_pull_request_event(payload: Dict[str, Any], token: Optional[str] = None) -> Dict[str, Any]:
    """Process a GitHub `pull_request` webhook payload end-to-end."""
    action = str(payload.get("action") or "")
    if action not in ("opened", "synchronize", "reopened", "ready_for_review"):
        return {"ignored": True, "reason": f"unhandled action '{action}'"}

    access = check_access()
    if not access.get("allowed"):
        return {"ignored": False, "allowed": False, "reason": access.get("reason")}

    pr = payload.get("pull_request") or {}
    repo_obj = payload.get("repository") or {}
    full_name = str(repo_obj.get("full_name") or "")
    if "/" not in full_name:
        raise ValueError("Missing repository.full_name in webhook payload.")
    owner, repo = _validate_gh_repo_parts(*full_name.split("/", 1))
    pr_number = int(pr.get("number") or payload.get("number") or 0)
    pr_node_id = str(pr.get("node_id") or "")
    base_sha = str((pr.get("base") or {}).get("sha") or "")
    head_sha = str((pr.get("head") or {}).get("sha") or "")
    clone_url = str(repo_obj.get("clone_url") or f"https://github.com/{owner}/{repo}.git")

    if not token:
        inst_id = int((payload.get("installation") or {}).get("id") or 0)
        app_id = (os.environ.get("GITHUB_APP_ID") or "").strip()
        pem = load_private_key_pem()
        if not (inst_id and app_id and pem):
            raise RuntimeError("Missing GITHUB_APP_ID, private key, or installation.id.")
        token = get_installation_token(app_id, pem, inst_id)

    tmp_dir = tempfile.mkdtemp(prefix="tokensafe_gh_pr_")
    try:
        _clone_pr_workspace(clone_url, token, base_sha, head_sha, tmp_dir)
        # Policy comes from the BASE commit. A pull request must never choose
        # its own mode, thresholds, critical paths or auto-merge flag.
        base_policy, policy_note = _load_base_policy(tmp_dir, base_sha)
        policy_cfg = load_config_from_dict(
            base_policy or {}, source=f"base:{(base_sha or 'unknown')[:12]}"
        )
        ci_evidence = None
        if bool(policy_cfg.get("check_ci", True)):
            ci_evidence = _fetch_ci_evidence(owner, repo, head_sha, token)
        report = evaluate_review(
            tmp_dir,
            base=base_sha,
            head=head_sha,
            run_critic=bool((policy_cfg.get("semantic_critic") or {}).get("enabled", False)),
            source="github_app",
            pr_number=pr_number,
            config_override=base_policy if base_policy is not None else {},
            ci_evidence=ci_evidence,
            repo=full_name,
            author=str((pr.get("user") or {}).get("login") or ""),
        )
        publish_res = publish_pr_review(
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            head_sha=head_sha,
            token=token,
            report=report,
            pr_node_id=pr_node_id,
        )
        return {
            "processed": True,
            "repo": full_name,
            "pr": pr_number,
            "tier": report.tier,
            "mode": report.mode,
            "gate_passed": report.gate_passed,
            "policy": "base" if base_policy is not None else "defaults",
            "policy_note": policy_note,
            "ci": ci_evidence,
            "publish": publish_res,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def post_current_repo_pr(
    workspace: str,
    *,
    repo_full_name: str,
    pr_number: int,
    base: Optional[str] = None,
    head: Optional[str] = None,
    run_critic: Optional[bool] = None,
) -> Dict[str, Any]:
    """Evaluate a local repo and publish Check Run + PR Brief via GitHub App or GITHUB_TOKEN."""
    ws = os.path.abspath(workspace or ".")
    if "/" not in repo_full_name:
        raise ValueError("repo_full_name must be 'owner/repo'.")
    owner, repo = repo_full_name.split("/", 1)

    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if not token:
        app_id = (os.environ.get("GITHUB_APP_ID") or "").strip()
        inst_id = int((os.environ.get("GITHUB_APP_INSTALLATION_ID") or "0").strip() or 0)
        pem = load_private_key_pem()
        if not (app_id and inst_id and pem):
            raise RuntimeError(
                "Provide GITHUB_TOKEN or GITHUB_APP_ID + GITHUB_APP_INSTALLATION_ID + GITHUB_APP_PRIVATE_KEY."
            )
        token = get_installation_token(app_id, pem, inst_id)

    pr_status, pr_data = _gh_request("GET", f"{_github_api_base()}/repos/{owner}/{repo}/pulls/{pr_number}", token)
    if pr_status != 200 or not isinstance(pr_data, dict):
        raise RuntimeError(f"Failed to fetch PR #{pr_number} (HTTP {pr_status}): {pr_data}")

    head_sha = str((pr_data.get("head") or {}).get("sha") or head or "HEAD")
    pr_node_id = str(pr_data.get("node_id") or "")
    base_ref = base or str((pr_data.get("base") or {}).get("ref") or "main")
    # A published PR is gated by the BASE policy, exactly like the webhook path.
    base_policy, _policy_note = _load_base_policy(ws, base_ref)
    policy_cfg = load_config_from_dict(base_policy or {}, source="base:local")
    ci_evidence = None
    if bool(policy_cfg.get("check_ci", True)):
        ci_evidence = _fetch_ci_evidence(owner, repo, head_sha, token)
    report = evaluate_review(
        ws,
        base=base_ref,
        head=head or "HEAD",
        run_critic=run_critic,
        source="github_app_post",
        pr_number=pr_number,
        config_override=base_policy if base_policy is not None else {},
        ci_evidence=ci_evidence,
        repo=repo_full_name,
        author=str((pr_data.get("user") or {}).get("login") or ""),
    )
    publish_res = publish_pr_review(
        owner=owner,
        repo=repo,
        pr_number=pr_number,
        head_sha=head_sha,
        token=token,
        report=report,
        pr_node_id=pr_node_id,
    )
    return {"report": report.to_dict(), "publish": publish_res}

def link_cloud_installation(
    installation_id: int,
    *,
    mode: str = "dry_run",
    auto_merge_tier0: bool = False,
    semantic_critic: bool = False,
    account_login: str = "",
    org_id: str = "",
) -> Dict[str, Any]:
    """Link a GitHub App installation_id to the active Team license on TokenSafe Cloud."""
    from tokensafe.cloud_url import cloud_base_url
    from tokensafe.license_manager import LicenseManager
    from tokensafe.ssl_context import shared_ssl_context

    access = check_access()
    if not access.get("allowed"):
        raise RuntimeError(str(access.get("reason") or "Team or Enterprise license required."))
    lic_key = LicenseManager.get_active_license_key()
    if not lic_key:
        raise RuntimeError("No active license key found. Run 'tokensafe activate <key>' first.")
    endpoint = f"{cloud_base_url()}/api/team/github/link"
    payload = {
        "installation_id": int(installation_id),
        "mode": "enforce" if str(mode).lower() == "enforce" else "dry_run",
        "auto_merge_tier0": bool(auto_merge_tier0),
        "semantic_critic_enabled": bool(semantic_critic),
    }
    if account_login:
        payload["account_login"] = str(account_login).strip()
    if org_id:
        payload["org_id"] = str(org_id).strip()
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {lic_key}",
            "Content-Type": "application/json",
            "User-Agent": "TokenSafe-CLI/1.0",
        },
        method="POST",
    )
    ssl_ctx = shared_ssl_context()
    ctx_mgr = (
        urllib.request.urlopen(req, timeout=15.0, context=ssl_ctx)
        if ssl_ctx is not None
        else urllib.request.urlopen(req, timeout=15.0)
    )
    with ctx_mgr as resp:
        return json.loads(resp.read().decode("utf-8"))

def unlink_cloud_installation(installation_id: int, *, org_id: str = "") -> Dict[str, Any]:
    """Unlink a GitHub App installation_id from the active Team license on TokenSafe Cloud."""
    from tokensafe.cloud_url import cloud_base_url
    from tokensafe.license_manager import LicenseManager
    from tokensafe.ssl_context import shared_ssl_context

    access = check_access()
    if not access.get("allowed"):
        raise RuntimeError(str(access.get("reason") or "Team or Enterprise license required."))
    lic_key = LicenseManager.get_active_license_key()
    if not lic_key:
        raise RuntimeError("No active license key found. Run 'tokensafe activate <key>' first.")
    qs = urllib.parse.urlencode(
        {k: v for k, v in (("installation_id", str(int(installation_id))), ("org_id", org_id.strip())) if v}
    )
    endpoint = f"{cloud_base_url()}/api/team/github/link?{qs}"
    req = urllib.request.Request(
        endpoint,
        headers={
            "Authorization": f"Bearer {lic_key}",
            "User-Agent": "TokenSafe-CLI/1.0",
        },
        method="DELETE",
    )
    ssl_ctx = shared_ssl_context()
    ctx_mgr = (
        urllib.request.urlopen(req, timeout=15.0, context=ssl_ctx)
        if ssl_ctx is not None
        else urllib.request.urlopen(req, timeout=15.0)
    )
    with ctx_mgr as resp:
        return json.loads(resp.read().decode("utf-8"))


def _prune_deliveries(now: float) -> None:
    while _DELIVERIES:
        oldest_id, ts = next(iter(_DELIVERIES.items()))
        if now - ts <= _DELIVERY_TTL_SECONDS:
            break
        _DELIVERIES.popitem(last=False)


def _remember_deliveries(delivery_ids: Sequence[str]) -> bool:
    """Return False when any id was already accepted, otherwise remember them all.

    The whole set is checked and inserted under one lock: a partial insert would
    make the retry that follows look like a duplicate while the first delivery
    still has work to do.
    """
    ids = [item for item in delivery_ids if item]
    if not ids:
        return True
    now = time.time()
    with _DELIVERY_LOCK:
        _prune_deliveries(now)
        if any(item in _DELIVERIES for item in ids):
            return False
        for item in ids:
            _DELIVERIES[item] = now
        while len(_DELIVERIES) > _DELIVERY_MAX_ENTRIES:
            _DELIVERIES.popitem(last=False)
    return True


def _forget_deliveries(delivery_ids: Sequence[str]) -> None:
    ids = [item for item in delivery_ids if item]
    if not ids:
        return
    with _DELIVERY_LOCK:
        for item in ids:
            _DELIVERIES.pop(item, None)


def _remember_delivery(delivery_id: str) -> bool:
    """Return False when this X-GitHub-Delivery id was already accepted."""
    return _remember_deliveries([delivery_id])


def _run_webhook_worker(stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            item = _WEBHOOK_QUEUE.get(timeout=0.5)
        except queue.Empty:
            continue
        try:
            dispatch_webhook_event(str(item.get("event") or ""), item.get("payload") or {})
        except Exception as exc:  # never kill the worker on one bad delivery
            delivery = str(item.get("delivery") or "")
            if delivery:
                _forget_deliveries([delivery])
            print(f"tokensafe github app: delivery failed: {exc}", file=sys.stderr)
        finally:
            _WEBHOOK_QUEUE.task_done()


def _inline_mode() -> bool:
    raw = (os.environ.get("TOKENSAFE_GITHUB_APP_INLINE") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


class _WebhookHandler(BaseHTTPRequestHandler):
    server_version = "TokenSafeGitHubApp/1.0"
    timeout = 30

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/healthz":
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "tokensafe-github-app",
                    "queue_depth": _WEBHOOK_QUEUE.qsize(),
                    "workers": _WORKER_COUNT,
                },
            )
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/webhook/github":
            self._send_json(404, {"error": "not found"})
            return
        secret = (os.environ.get("GITHUB_WEBHOOK_SECRET") or "").strip()
        if not secret:
            self._send_json(500, {"error": "GITHUB_WEBHOOK_SECRET is not configured"})
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            self._send_json(400, {"error": "invalid Content-Length"})
            return
        if length <= 0 or length > 5 * 1024 * 1024:
            self._send_json(413 if length > 5 * 1024 * 1024 else 400, {"error": "invalid payload length"})
            return
        raw_body = self.rfile.read(length)
        sig = self.headers.get("X-Hub-Signature-256", "")
        if not verify_webhook_signature(secret, raw_body, sig):
            self._send_json(401, {"error": "invalid webhook signature"})
            return

        event = (self.headers.get("X-GitHub-Event") or "").strip()
        if event == "ping":
            self._send_json(200, {"ok": True, "pong": True})
            return
        if event not in ("pull_request", "pull_request_review", "push", "installation"):
            self._send_json(200, {"ignored": True, "event": event})
            return

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(400, {"error": "invalid JSON payload"})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "JSON payload must be an object"})
            return

        delivery = (self.headers.get("X-GitHub-Delivery") or "").strip()
        if not delivery:
            self._send_json(400, {"error": "missing X-GitHub-Delivery header"})
            return
        if not _remember_delivery(delivery):
            self._send_json(200, {"duplicate": True, "delivery": delivery})
            return

        if _inline_mode():
            try:
                res = dispatch_webhook_event(event, payload)
            except Exception:
                _forget_deliveries([delivery])
                self._send_json(500, {"error": "internal webhook error"})
                return
            self._send_json(200, res)
            return

        try:
            _WEBHOOK_QUEUE.put_nowait({"event": event, "payload": payload, "delivery": delivery})
        except queue.Full:
            _forget_deliveries([delivery])
            self._send_json(503, {"error": "queue full"})
            return
        self._send_json(202, {"queued": True, "event": event, "delivery": delivery})


def _drain_timeout_seconds() -> float:
    raw = str(os.environ.get("TOKENSAFE_WEBHOOK_DRAIN_SECONDS") or "").strip()
    try:
        return max(0.0, float(raw)) if raw else 10.0
    except ValueError:
        return 10.0


_ORIG_THREADING_HTTP_SERVER = ThreadingHTTPServer


class _BoundedWebhookServer(ThreadingHTTPServer):
    daemon_threads = True
    _MAX_CONCURRENT_REQUESTS = 32
    _req_sem = threading.BoundedSemaphore(_MAX_CONCURRENT_REQUESTS)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._req_sem.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._req_sem.release()


def serve_github_app(host: str = "127.0.0.1", port: int = 8080) -> None:
    """Start the standalone GitHub App webhook HTTP server."""
    server_cls = (
        _BoundedWebhookServer
        if ThreadingHTTPServer is _ORIG_THREADING_HTTP_SERVER
        else ThreadingHTTPServer
    )
    server = server_cls((host, int(port)), _WebhookHandler)
    stop_event = threading.Event()
    workers = [
        threading.Thread(target=_run_webhook_worker, args=(stop_event,), daemon=True)
        for _ in range(_WORKER_COUNT)
    ]
    for worker in workers:
        worker.start()
    prev_sigterm = None
    if threading.current_thread() is threading.main_thread():
        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            threading.Thread(target=server.shutdown, daemon=True).start()
        try:
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
        except (ValueError, OSError):
            prev_sigterm = None
    actual_host, actual_port = server.server_address[:2]
    print(f"TokenSafe GitHub App listening on http://{actual_host}:{actual_port}/webhook/github")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (ValueError, OSError):
                pass
        deadline = time.monotonic() + _drain_timeout_seconds()
        while _WEBHOOK_QUEUE.unfinished_tasks > 0 and time.monotonic() < deadline:
            time.sleep(0.05)
        stop_event.set()
        for worker in workers:
            worker.join(timeout=2.0)
        server.server_close()
