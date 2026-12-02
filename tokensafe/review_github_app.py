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
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.review_brief import STICKY_COMMENT_MARKER, render_markdown
from tokensafe.review_gate import ReviewReport, evaluate_review
from tokensafe.review_policy import check_access, load_config

_TIER_LABELS = ("tokensafe:tier-0", "tokensafe:tier-1", "tokensafe:tier-2")
_INSTALL_TOKEN_CACHE: Dict[int, Tuple[str, float]] = {}
_INSTALL_TOKEN_LOCK = threading.Lock()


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
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace") if err.fp else ""
        try:
            parsed = json.loads(raw) if raw.strip() else {"message": str(err)}
        except json.JSONDecodeError:
            parsed = {"message": raw or str(err)}
        return err.code, parsed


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
    elif report.tier == "tier_2":
        conclusion = "neutral"
        title = f"{tier_label} — Deep human review recommended (score {report.assessment.score}/100)"
    else:
        conclusion = "success"
        title = f"{tier_label} — Gate passed (score {report.assessment.score}/100)"

    return {
        "name": "TokenSafe Review Gate",
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": conclusion,
        "output": {
            "title": title[:255],
            "summary": render_markdown(report)[:65000],
        },
    }


def _upsert_sticky_comment(owner: str, repo: str, pr_number: int, token: str, body_md: str) -> Dict[str, Any]:
    base = _github_api_base()
    list_url = f"{base}/repos/{owner}/{repo}/issues/{pr_number}/comments?per_page=100"
    status, comments = _gh_request("GET", list_url, token)
    existing_id = None
    if status == 200 and isinstance(comments, list):
        for c in comments:
            if isinstance(c, dict) and STICKY_COMMENT_MARKER in str(c.get("body") or ""):
                existing_id = c.get("id")
                break

    if existing_id is not None:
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
    base = _github_api_base()
    check_payload = build_github_check_payload(report, head_sha)
    chk_status, chk_data = _gh_request(
        "POST",
        f"{base}/repos/{owner}/{repo}/check-runs",
        token,
        body=check_payload,
    )

    comment_res = _upsert_sticky_comment(owner, repo, pr_number, token, render_markdown(report))
    label_res = _sync_tier_labels(owner, repo, pr_number, token, report.tier) if report.allowed else {"skipped": True}

    auto_merge_res: Dict[str, Any] = {"triggered": False}
    if report.auto_merge_eligible and pr_node_id:
        auto_merge_res = {"triggered": True, **_enable_auto_merge(pr_node_id, token)}

    return {
        "check_run": {"status": chk_status, "id": (chk_data or {}).get("id") if isinstance(chk_data, dict) else None},
        "comment": comment_res,
        "label": label_res,
        "auto_merge": auto_merge_res,
    }


def _clone_pr_workspace(clone_url: str, token: str, base_sha: str, head_sha: str, target_dir: str) -> None:
    """Clone PR head and base into an isolated temporary directory without leaking token in CLI args."""
    auth_b64 = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    extra_header = f"http.extraheader=Authorization: basic {auth_b64}"
    subprocess.run(
        ["git", "-c", extra_header, "init", target_dir],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )
    subprocess.run(
        ["git", "-C", target_dir, "-c", extra_header, "remote", "add", "origin", clone_url],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )
    subprocess.run(
        ["git", "-C", target_dir, "-c", extra_header, "fetch", "--depth=1", "origin", base_sha, head_sha],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    subprocess.run(
        ["git", "-C", target_dir, "checkout", "--force", head_sha],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )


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
    owner, repo = full_name.split("/", 1)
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
        cfg = load_config(tmp_dir)
        report = evaluate_review(
            tmp_dir,
            base=base_sha,
            head=head_sha,
            run_critic=bool((cfg.get("semantic_critic") or {}).get("enabled", False)),
            source="github_app",
            pr_number=pr_number,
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
    report = evaluate_review(
        ws,
        base=base or str((pr_data.get("base") or {}).get("ref") or "main"),
        head=head or "HEAD",
        run_critic=run_critic,
        source="github_app_post",
        pr_number=pr_number,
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


class _WebhookHandler(BaseHTTPRequestHandler):
    server_version = "TokenSafeGitHubApp/1.0"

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
            self._send_json(200, {"ok": True, "service": "tokensafe-github-app"})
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

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 5 * 1024 * 1024:
            self._send_json(400, {"error": "invalid payload length"})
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
        if event != "pull_request":
            self._send_json(200, {"ignored": True, "event": event})
            return

        try:
            payload = json.loads(raw_body.decode("utf-8"))
            res = handle_pull_request_event(payload)
            self._send_json(200, res)
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})


def serve_github_app(host: str = "127.0.0.1", port: int = 8080) -> None:
    """Start the standalone GitHub App webhook HTTP server."""
    server = ThreadingHTTPServer((host, int(port)), _WebhookHandler)
    actual_host, actual_port = server.server_address[:2]
    print(f"TokenSafe GitHub App listening on http://{actual_host}:{actual_port}/webhook/github")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
