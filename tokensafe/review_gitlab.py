"""Self-hosted GitLab support for the Review Gatekeeper.

Design constraints (deliberate):

* the webhook secret is compared in constant time from ``GITLAB_WEBHOOK_SECRET``;
* the API token comes from the environment only (``GITLAB_TOKEN`` or the policy's
  ``platforms.gitlab.token_env``) and never appears in argv or logs;
* the policy is read from the merge request's TARGET branch, never from the
  source branch that the MR is trying to change;
* there is no TokenSafe merge queue: a clean tier_0 arms GitLab's own
  "merge when pipeline succeeds", everything else waits for a human.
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
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.review_gate import evaluate_review
from tokensafe.review_owners import all_owners, approver_allowed, is_bot, parse_codeowners
from tokensafe.review_platform import ReviewPlatform
from tokensafe.review_policy import load_config_from_dict, validate_outbound_url

STATUS_NAME = "tokensafe/review-gate"
_NOTE_MARKER = "<!-- tokensafe-review-brief -->"
_MERGE_ACTIONS = ("open", "reopen", "update")
_RELEVANT_EVENTS = ("merge_request", "push", "pipeline")


def _base_url(cfg: Optional[Dict[str, Any]] = None) -> str:
    from tokensafe import review_policy

    platforms = (cfg or {}).get("platforms") or {}
    gitlab = platforms.get("gitlab") or {}
    configured = str(gitlab.get("base_url") or "").strip().rstrip("/")
    if configured:
        ok_url, url_err = review_policy.validate_outbound_url(configured)
        if not ok_url:
            raise ValueError(f"Unsafe GitLab base_url: {url_err}")
        return configured
    return str(os.environ.get("GITLAB_URL") or "https://gitlab.com").rstrip("/")


def _token(cfg: Optional[Dict[str, Any]] = None) -> str:
    from tokensafe import review_policy

    platforms = (cfg or {}).get("platforms") or {}
    gitlab = platforms.get("gitlab") or {}
    env_name = str(gitlab.get("token_env") or "GITLAB_TOKEN").strip() or "GITLAB_TOKEN"
    if not review_policy.is_safe_token_env(env_name):
        raise ValueError(f"Unsafe GitLab token_env: {env_name}")
    return str(os.environ.get(env_name) or "").strip()


def verify_webhook_token(secret: str, header: str) -> bool:
    expected = str(secret or "").strip()
    provided = str(header or "").strip()
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.URLError("HTTP redirects are blocked on outbound GitLab API requests")


def _gl_request(
    method: str,
    path: str,
    token: str,
    body: Optional[Dict[str, Any]] = None,
    *,
    base_url: str = "",
    timeout: float = 20.0,
) -> Tuple[int, Any]:
    base = (base_url or _base_url()).rstrip("/")
    url = f"{base}/api/v4{path}"
    ok_url, url_err = validate_outbound_url(url, allow_http_loopback=True)
    if not ok_url:
        raise ValueError(f"Unsafe GitLab API URL: {url_err}")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("PRIVATE-TOKEN", token)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        if getattr(urllib.request.urlopen, "__module__", "") == "urllib.request":
            resp_ctx = urllib.request.build_opener(_NoRedirectHandler()).open(req, timeout=timeout)
        else:
            resp_ctx = urllib.request.urlopen(req, timeout=timeout)
        with resp_ctx as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            payload = {"error": raw.decode("utf-8", "replace")}
        return exc.code, payload
    except (urllib.error.URLError, TimeoutError) as exc:
        return 0, {"error": str(exc)}


def fetch_target_policy(project_id: int, ref: str, token: str, *, base_url: str = "") -> Optional[Dict[str, Any]]:
    encoded = urllib.parse.quote(".tokensafe/review.json", safe="")
    query = urllib.parse.urlencode({"ref": ref or "main"})
    status, data = _gl_request(
        "GET", f"/projects/{project_id}/repository/files/{encoded}/raw?{query}", token, base_url=base_url
    )
    if status != 200:
        return None
    if isinstance(data, dict) and "error" in data:
        return None
    raw = data if isinstance(data, str) else ""
    # /raw returns text, but a mocked/known-json endpoint may return an object.
    if not raw and isinstance(data, dict):
        return data
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def fetch_target_file(project_id: int, ref: str, path: str, token: str, *, base_url: str = "") -> str:
    encoded = urllib.parse.quote(path, safe="")
    query = urllib.parse.urlencode({"ref": ref or "main"})
    status, data = _gl_request(
        "GET", f"/projects/{project_id}/repository/files/{encoded}/raw?{query}", token, base_url=base_url
    )
    if status != 200 or not isinstance(data, str):
        return ""
    return data


def fetch_commit_status(project_id: int, sha: str, token: str, *, base_url: str = "") -> Dict[str, Any]:
    """Fold GitLab commit statuses into the shared CI evidence shape."""
    status, data = _gl_request(
        "GET", f"/projects/{project_id}/repository/commits/{sha}/statuses", token, base_url=base_url
    )
    if status != 200 or not isinstance(data, list):
        return {"status": "skipped", "failing": [], "pending": 0, "provider": "gitlab"}
    latest: Dict[str, str] = {}
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("id") or "")
        latest[name] = str(item.get("status") or "").lower()
    failing = sorted(name for name, state in latest.items() if state in ("failed", "canceled"))
    pending = sum(1 for state in latest.values() if state in ("pending", "running", "created", "manual"))
    if failing:
        return {"status": "failed", "failing": failing[:5], "pending": pending, "provider": "gitlab"}
    if pending:
        return {"status": "pending", "failing": [], "pending": pending, "provider": "gitlab"}
    if latest:
        return {"status": "passed", "failing": [], "pending": 0, "provider": "gitlab"}
    return {"status": "skipped", "failing": [], "pending": 0, "provider": "gitlab"}


def _status_state(report: Any) -> Tuple[str, str]:
    if not getattr(report, "allowed", False):
        return "failed", "TokenSafe: license or access check failed"
    if not getattr(report, "gate_passed", False):
        return "failed", f"TokenSafe: {report.tier} blocked by a security/CI gate"
    if getattr(report, "action", "none") == "request_approval":
        return "pending", f"TokenSafe: approval required ({report.tier})"
    if getattr(report, "action", "none") == "enable_auto_merge":
        return "success", f"TokenSafe: {report.tier} auto-merge armed"
    return "success", f"TokenSafe: {report.tier} ({report.mode})"


def publish_status(project_id: int, sha: str, token: str, report: Any, *, base_url: str = "", target_url: str = "") -> Dict[str, Any]:
    state, description = _status_state(report)
    body: Dict[str, Any] = {"state": state, "name": STATUS_NAME, "description": description[:255]}
    if target_url:
        body["target_url"] = target_url
    status, data = _gl_request(
        "POST", f"/projects/{project_id}/statuses/{sha}", token, body, base_url=base_url
    )
    return {"status": status, "state": state, "name": STATUS_NAME, "response": data}


def fetch_mr_diffs(
    project_id: int,
    iid: int,
    token: str,
    *,
    base_url: str = "",
    max_pages: int = 10,
) -> Dict[str, Any]:
    """Fetch paginated MR diffs via /diffs with fail-closed overflow detection."""
    diffs: List[Dict[str, Any]] = []
    truncated = False
    for page in range(1, max_pages + 1):
        path = f"/projects/{project_id}/merge_requests/{iid}/diffs?per_page=100&page={page}"
        status, data = _gl_request("GET", path, token, base_url=base_url)
        if status != 200 or not isinstance(data, list):
            return {"status": status, "files": diffs, "truncated": truncated or status != 200}
        for item in data:
            if not isinstance(item, dict):
                continue
            if item.get("too_large") or (item.get("collapsed") and not item.get("diff")):
                truncated = True
            diffs.append(item)
        if len(data) < 100:
            break
        if page == max_pages:
            truncated = True
    return {"status": 200, "files": diffs, "truncated": truncated}


def publish_note(project_id: int, iid: int, token: str, body_md: str, *, base_url: str = "") -> Dict[str, Any]:
    from tokensafe.review_brief import extract_verdict_hash

    notes_path = f"/projects/{project_id}/merge_requests/{iid}/notes"
    status, notes = _gl_request("GET", f"{notes_path}?per_page=100", token, base_url=base_url)
    existing = ""
    existing_body = ""
    if status == 200 and isinstance(notes, list):
        for note in notes:
            if isinstance(note, dict) and _NOTE_MARKER in str(note.get("body") or ""):
                existing = str(note.get("id") or "")
                existing_body = str(note.get("body") or "")
                break
    text = body_md if _NOTE_MARKER in body_md else f"{_NOTE_MARKER}\n{body_md}"
    if existing:
        old_hash = extract_verdict_hash(existing_body)
        new_hash = extract_verdict_hash(text)
        if (old_hash and new_hash and old_hash == new_hash) or existing_body.strip() == text.strip():
            return {"status": 200, "updated": False, "unchanged": True, "id": existing}
        status, data = _gl_request("PUT", f"{notes_path}/{existing}", token, {"body": text}, base_url=base_url)
        return {"status": status, "updated": True, "response": data}
    status, data = _gl_request("POST", notes_path, token, {"body": text}, base_url=base_url)
    return {"status": status, "updated": False, "response": data}


def label_mr(project_id: int, iid: int, token: str, tier: str, *, base_url: str = "") -> Dict[str, Any]:
    desired = f"tokensafe:{tier.replace('_', '-')}"
    status, data = _gl_request(
        "PUT", f"/projects/{project_id}/merge_requests/{iid}", token, {"add_labels": desired}, base_url=base_url
    )
    return {"status": status, "label": desired, "response": data}


def request_reviewers(project_id: int, iid: int, token: str, usernames: List[str], *, base_url: str = "") -> Dict[str, Any]:
    ids: List[int] = []
    for name in usernames:
        if not name or is_bot(name):
            continue
        status, users = _gl_request(
            "GET", f"/users?username={urllib.parse.quote(name)}", token, base_url=base_url
        )
        if status == 200 and isinstance(users, list) and users:
            user_id = users[0].get("id")
            if isinstance(user_id, int):
                ids.append(user_id)
    if not ids:
        return {"skipped": True, "reason": "no reviewer ids resolved", "requested": usernames}
    status, data = _gl_request(
        "PUT", f"/projects/{project_id}/merge_requests/{iid}", token, {"reviewer_ids": ids}, base_url=base_url
    )
    return {"status": status, "requested": usernames, "response": data}


def merge_when_pipeline_succeeds(project_id: int, iid: int, token: str, sha: str, *, base_url: str = "") -> Dict[str, Any]:
    body = {"merge_when_pipeline_succeeds": True}
    if sha:
        body["sha"] = sha
    status, data = _gl_request(
        "PUT", f"/projects/{project_id}/merge_requests/{iid}/merge", token, body, base_url=base_url
    )
    return {"status": status, "armed": status in (200, 201), "response": data}


def _git_env(token: str) -> Dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if token:
        header = base64.b64encode(f"oauth2:{token}".encode("utf-8")).decode("ascii")
        env.update(
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraheader",
                "GIT_CONFIG_VALUE_0": f"Authorization: basic {header}",
            }
        )
    return env


def clone_merge_request(
    project: Dict[str, Any], iid: int, target_branch: str, token: str, target_dir: str
) -> str:
    """Clone MR head + target branch, return the merge-base SHA."""
    git_url = str(project.get("git_http_url") or project.get("http_url_to_repo") or "").strip()
    if not git_url:
        raise ValueError("GitLab project payload has no git_http_url")
    if git_url.startswith("-") or "ext::" in git_url.lower():
        raise ValueError(f"Unsafe GitLab clone URL: {git_url}")
    if not git_url.startswith("file://"):
        ok_url, url_err = validate_outbound_url(git_url, allow_http_loopback=True)
        if not ok_url:
            raise ValueError(f"Unsafe GitLab clone URL: {url_err}")
    env = _git_env(token)

    def _git(args: List[str], timeout: float = 90.0) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-c", "protocol.ext.allow=never", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=True,
        )

    _git(["init", target_dir])
    _git(["-C", target_dir, "remote", "add", "origin", "--", git_url])
    _git(["-C", target_dir, "fetch", "--depth=100", "origin", f"refs/merge-requests/{iid}/head:refs/remotes/origin/mr"])
    _git(["-C", target_dir, "fetch", "--depth=100", "origin", f"{target_branch}:refs/remotes/origin/target"])
    base = _git(["-C", target_dir, "merge-base", "refs/remotes/origin/target", "refs/remotes/origin/mr"]).stdout.strip()
    _git(["-C", target_dir, "checkout", "-q", "-f", "refs/remotes/origin/mr"])
    return base


def translate_closed(payload: Dict[str, Any]) -> Dict[str, Any]:
    """GitLab merge/close webhook -> the shared GitHub-shaped outcome payload."""
    attrs = payload.get("object_attributes") or {}
    labels = [{"name": str(item.get("title") or "")} for item in payload.get("labels") or [] if isinstance(item, dict)]
    return {
        "action": "closed",
        "repository": {"full_name": str((payload.get("project") or {}).get("path_with_namespace") or "")},
        "pull_request": {
            "number": int(attrs.get("iid") or 0),
            "title": str(attrs.get("title") or ""),
            "merged": str(attrs.get("state") or "") == "merged" or bool(attrs.get("merge_commit_sha")),
            "merge_commit_sha": str(attrs.get("merge_commit_sha") or ""),
            "created_at": str(attrs.get("created_at") or ""),
            "merged_at": str(attrs.get("merged_at") or ""),
            "head": {"sha": str((attrs.get("last_commit") or {}).get("id") or "")},
            "base": {"sha": str((attrs.get("diff_refs") or {}).get("base_sha") or "")},
            "labels": labels,
            "user": {"login": str((attrs.get("author") or {}).get("username") or "")},
        },
    }


def translate_push(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "repository": {"full_name": str((payload.get("project") or {}).get("path_with_namespace") or "")},
        "ref": str(payload.get("ref") or ""),
        "commits": [
            {
                "id": str(commit.get("id") or ""),
                "message": str(commit.get("message") or ""),
                "modified": list(commit.get("modified") or []),
                "added": list(commit.get("added") or []),
                "removed": list(commit.get("removed") or []),
            }
            for commit in payload.get("commits") or []
            if isinstance(commit, dict)
        ],
    }


def handle_merge_request_event(payload: Dict[str, Any], token: Optional[str] = None) -> Dict[str, Any]:
    attrs = payload.get("object_attributes") or {}
    action = str(attrs.get("action") or payload.get("action") or "").strip()
    project = payload.get("project") or {}
    project_id = int(project.get("id") or 0)
    iid = int(attrs.get("iid") or 0)
    repo_full = str(project.get("path_with_namespace") or "")
    if not project_id or not iid or not repo_full:
        return {"ignored": True, "reason": "missing project/iid"}
    if action in ("merge", "close"):
        from tokensafe.review_github_app import handle_pr_closed_event

        return handle_pr_closed_event(translate_closed(payload))
    if action == "approved":
        return handle_approval(payload, token)
    if action == "update" and not str(attrs.get("oldrev") or "").strip():
        # Label/assignee/milestone edits also arrive as "update"; only a new
        # commit (oldrev present) needs a fresh evaluation.
        return {"ignored": True, "reason": "update without a new commit"}
    if action not in _MERGE_ACTIONS:
        return {"ignored": True, "reason": f"unhandled action '{action}'"}

    token = token or _token()
    if not token:
        raise RuntimeError("GITLAB_TOKEN is required to evaluate merge requests")
    target_branch = str(attrs.get("target_branch") or "main")
    head_sha = str((attrs.get("last_commit") or {}).get("id") or "")
    author = str((attrs.get("author") or {}).get("username") or "")

    tmp_dir = tempfile.mkdtemp(prefix="tokensafe_gl_mr_")
    try:
        base_sha = clone_merge_request(project, iid, target_branch, token, tmp_dir)
        from tokensafe.review_github_app import _load_base_policy

        base_policy, _policy_note = _load_base_policy(tmp_dir, base_sha)
        policy_cfg = load_config_from_dict(base_policy or {}, source=f"gitlab:{target_branch}")
        base_url = _base_url(policy_cfg)
        ci_evidence = None
        if bool(policy_cfg.get("check_ci", True)) and head_sha:
            ci_evidence = fetch_commit_status(project_id, head_sha, token, base_url=base_url)
        report = evaluate_review(
            tmp_dir,
            base=base_sha,
            head="HEAD",
            run_critic=bool((policy_cfg.get("semantic_critic") or {}).get("enabled", False)),
            source="gitlab",
            pr_number=iid,
            config_override=base_policy if base_policy is not None else {},
            ci_evidence=ci_evidence,
            repo=repo_full,
            author=author,
        )
        publish: Dict[str, Any] = {}
        if head_sha:
            publish["status"] = publish_status(project_id, head_sha, token, report, base_url=base_url)
        from tokensafe.review_brief import render_markdown

        publish["note"] = publish_note(project_id, iid, token, render_markdown(report), base_url=base_url)
        publish["label"] = label_mr(project_id, iid, token, report.tier, base_url=base_url)
        if report.routing.get("reviewers"):
            publish["reviewers"] = request_reviewers(
                project_id, iid, token, list(report.routing["reviewers"]), base_url=base_url
            )
        if report.action == "enable_auto_merge" and head_sha:
            publish["merge"] = merge_when_pipeline_succeeds(project_id, iid, token, head_sha, base_url=base_url)
        return {
            "processed": True,
            "platform": "gitlab",
            "repo": repo_full,
            "mr": iid,
            "tier": report.tier,
            "action": report.action,
            "gate_passed": report.gate_passed,
            "publish": publish,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def handle_approval(payload: Dict[str, Any], token: Optional[str] = None) -> Dict[str, Any]:
    attrs = payload.get("object_attributes") or {}
    project = payload.get("project") or {}
    project_id = int(project.get("id") or 0)
    iid = int(attrs.get("iid") or 0)
    repo_full = str(project.get("path_with_namespace") or "")
    approver = str((payload.get("user") or {}).get("username") or "")
    if not project_id or not iid or not repo_full:
        return {"ignored": True, "reason": "missing project/iid"}
    token = token or _token()
    from tokensafe.review_github_app import _store_for

    store = _store_for(repo_full)
    decision = store.find_decision(iid)
    if not decision or decision.get("action") != "request_approval":
        return {"ignored": True, "reason": "no approval-pending decision"}
    head_sha = str((attrs.get("last_commit") or {}).get("id") or "").strip()
    if not head_sha:
        return {"auto_merge": False, "approver": approver, "approval_source": "rejected", "reason": "missing head_sha"}
    status, mr = _gl_request("GET", f"/projects/{project_id}/merge_requests/{iid}", token)
    author = str(((mr or {}).get("author") or {}).get("username") or "") if status == 200 else ""
    target_branch = str((attrs.get("target_branch") or (mr or {}).get("target_branch") or "main"))
    base_policy = fetch_target_policy(project_id, target_branch, token)
    policy_cfg = load_config_from_dict(base_policy or {}, source=f"gitlab:{target_branch}")
    if bool((policy_cfg.get("rollout") or {}).get("freeze")):
        return {"auto_merge": False, "approver": approver, "approval_source": "rejected", "reason": "rollout frozen"}
    owners_text = fetch_target_file(project_id, target_branch, "CODEOWNERS", token) or fetch_target_file(
        project_id, target_branch, ".github/CODEOWNERS", token
    )
    entries = parse_codeowners(owners_text)
    changed_files = [str(f) for f in (decision.get("files") or []) if str(f)]
    if changed_files:
        owners = all_owners(entries, changed_files)
    else:
        owners = {owner for _pattern, line_owners in entries for owner in line_owners}
    allowed, source = approver_allowed(
        approver=approver,
        author=author,
        owners=owners,
        require_codeowner=bool(policy_cfg.get("approval_requires_codeowner", True)),
    )
    result: Dict[str, Any] = {"approval_source": source, "approver": approver}
    if not allowed:
        result.update({"auto_merge": False, "reason": "approval rejected by CODEOWNER policy"})
        return result
    result["merge"] = merge_when_pipeline_succeeds(project_id, iid, token, head_sha)
    store.record_pr_event(iid, "approval", {"approver": approver, "source": source})
    result["auto_merge"] = bool(result.get("merge", {}).get("armed"))
    return result


def post_current_repo_mr(
    workspace: str,
    *,
    project_id: int,
    mr_iid: int,
    repo_full_name: str,
    target_branch: Optional[str] = None,
    author: str = "",
    token: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate the local checkout and publish to an existing GitLab MR."""
    token = token or _token()
    if not token:
        raise RuntimeError("GITLAB_TOKEN is required to publish GitLab statuses")
    ws = os.path.abspath(workspace or ".")
    if "/" not in repo_full_name:
        raise ValueError("repo_full_name must be 'group/project'")
    base_ref = str(target_branch or "main")
    from tokensafe.review_github_app import _load_base_policy

    base_policy, policy_note = _load_base_policy(ws, base_ref)
    policy_cfg = load_config_from_dict(base_policy or {}, source=f"gitlab:{base_ref}")
    base_url = _base_url(policy_cfg)
    try:
        head_sha = subprocess.run(
            ["git", "-C", ws, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        head_sha = ""
    ci_evidence = None
    if bool(policy_cfg.get("check_ci", True)) and head_sha:
        ci_evidence = fetch_commit_status(project_id, head_sha, token, base_url=base_url)
    report = evaluate_review(
        ws,
        base=base_ref,
        head="HEAD",
        run_critic=bool((policy_cfg.get("semantic_critic") or {}).get("enabled", False)),
        source="gitlab_post",
        pr_number=mr_iid,
        config_override=base_policy if base_policy is not None else {},
        ci_evidence=ci_evidence,
        repo=repo_full_name,
        author=author,
    )
    publish: Dict[str, Any] = {}
    if head_sha:
        publish["status"] = publish_status(project_id, head_sha, token, report, base_url=base_url)
    from tokensafe.review_brief import render_markdown

    publish["note"] = publish_note(project_id, mr_iid, token, render_markdown(report), base_url=base_url)
    publish["label"] = label_mr(project_id, mr_iid, token, report.tier, base_url=base_url)
    if report.routing.get("reviewers"):
        publish["reviewers"] = request_reviewers(
            project_id, mr_iid, token, list(report.routing["reviewers"]), base_url=base_url
        )
    if report.action == "enable_auto_merge" and head_sha:
        publish["merge"] = merge_when_pipeline_succeeds(project_id, mr_iid, token, head_sha, base_url=base_url)
    return {
        "platform": "gitlab",
        "repo": repo_full_name,
        "mr": mr_iid,
        "policy": "base" if base_policy is not None else "defaults",
        "policy_note": policy_note,
        "report": report.to_dict(),
        "publish": publish,
    }


def handle_pipeline_event(payload: Dict[str, Any], token: Optional[str] = None) -> Dict[str, Any]:
    attrs = payload.get("object_attributes") or {}
    project = payload.get("project") or {}
    repo_full = str((payload.get("project") or {}).get("path_with_namespace") or "")
    merge_request = payload.get("merge_request") or {}
    iid = int(merge_request.get("iid") or 0)
    status = str(attrs.get("status") or "").lower()
    if not repo_full or not iid:
        return {"ignored": True, "reason": "pipeline without merge request"}
    try:
        from tokensafe.review_github_app import _store_for

        _store_for(repo_full).record_pr_event(
            iid, "pipeline", {"status": status, "sha": str(attrs.get("sha") or ""), "id": attrs.get("id")}
        )
    except Exception:
        pass
    return {"processed": True, "repo": repo_full, "mr": iid, "status": status}


class GitLabPlatform(ReviewPlatform):
    """Thin ReviewPlatform adapter over one merge request."""

    name = "gitlab"

    def __init__(
        self,
        project_id: int,
        iid: int,
        token: Optional[str] = None,
        head_sha: str = "",
        base_url: str = "",
    ):
        self.project_id = int(project_id)
        self.iid = int(iid)
        self.token = token or _token()
        self.head_sha = str(head_sha or "")
        self.base_url = base_url

    def publish(self, verdict: Dict[str, Any]) -> Dict[str, Any]:
        report = verdict["report"]
        body = verdict.get("markdown") or ""
        out: Dict[str, Any] = {}
        sha = str(verdict.get("head_sha") or self.head_sha)
        if sha:
            out["status"] = publish_status(self.project_id, sha, self.token, report, base_url=self.base_url)
        if body:
            out["note"] = publish_note(self.project_id, self.iid, self.token, body, base_url=self.base_url)
        out["label"] = label_mr(self.project_id, self.iid, self.token, report.tier, base_url=self.base_url)
        return out

    def request_reviewers(self, logins: List[str]) -> Dict[str, Any]:
        return request_reviewers(self.project_id, self.iid, self.token, list(logins or []), base_url=self.base_url)

    def enable_merge(self, verdict: Dict[str, Any]) -> Dict[str, Any]:
        sha = str(verdict.get("head_sha") or self.head_sha)
        return merge_when_pipeline_succeeds(self.project_id, self.iid, self.token, sha, base_url=self.base_url)

    def fetch_outcomes(self, since: int = 0) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"state": "merged", "per_page": 100}
        if since and int(since) > 0:
            params["updated_after"] = datetime.fromtimestamp(int(since), tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        query = urllib.parse.urlencode(params)
        status, data = _gl_request(
            "GET", f"/projects/{self.project_id}/merge_requests?{query}", self.token, base_url=self.base_url
        )
        if status != 200 or not isinstance(data, list):
            return []
        return [
            {
                "mr": int(item.get("iid") or 0),
                "title": str(item.get("title") or ""),
                "merged_at": str(item.get("merged_at") or ""),
                "merge_commit": str(item.get("merge_commit_sha") or item.get("squash_commit_sha") or ""),
                "labels": [str(label.get("title") or "") for label in item.get("labels") or [] if isinstance(label, dict)],
            }
            for item in data
            if isinstance(item, dict)
        ]


def dispatch_gitlab_event(event: str, payload: Dict[str, Any], token: Optional[str] = None) -> Dict[str, Any]:
    name = str(event or "").strip().lower()
    if name == "merge_request":
        return handle_merge_request_event(payload, token)
    if name == "push":
        from tokensafe.review_github_app import handle_push_event

        return handle_push_event(translate_push(payload), token)
    if name == "pipeline":
        return handle_pipeline_event(payload, token)
    return {"ignored": True, "reason": f"unhandled GitLab event '{event}'"}


def delivery_keys(headers: Any, raw: bytes) -> List[str]:
    """Return the dedupe keys for one GitLab webhook delivery.

    ``webhook-id`` (19.0+) and its alias ``Idempotency-Key`` (17.4+) are the
    retry-stable ids: they survive timeouts and "Resend Request", so a delivery
    that GitLab replays after a slow response is processed once. Older GitLab
    sends neither header, and a retry repeats the payload byte for byte, so the
    body hash is the fallback.

    ``X-Gitlab-Event-UUID`` is a second layer, not a retry id: it is shared by
    webhooks caused by another webhook. It suppresses the events our own label
    and status writes bounce back without swallowing a real retry.
    """
    lowered = {str(key).lower(): str(value) for key, value in headers.items()}
    retry_id = (lowered.get("webhook-id") or lowered.get("idempotency-key") or "").strip()
    if retry_id:
        keys = ["gitlab:retry:" + retry_id]
    else:
        keys = ["gitlab:body:" + hashlib.sha256(raw).hexdigest()]
    event_uuid = (lowered.get("x-gitlab-event-uuid") or "").strip()
    if event_uuid:
        keys.append("gitlab:uuid:" + event_uuid)
    return keys


def _make_gitlab_handler(webhook_secret: str) -> type:
    from http.server import BaseHTTPRequestHandler

    class _Handler(BaseHTTPRequestHandler):
        server_version = "TokenSafeGitLab/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401 - quiet server
            return

        def do_POST(self) -> None:  # noqa: N802 - stdlib naming
            if not self.path.startswith("/webhook/gitlab"):
                self.send_response(404)
                self.end_headers()
                return
            if not verify_webhook_token(webhook_secret, self.headers.get("X-Gitlab-Token", "")):
                try:
                    pending = int(self.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    pending = 0
                if 0 < pending <= 65536:
                    self.rfile.read(pending)
                err = b'{"error":"invalid token"}'
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(err)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                err = b'{"error":"invalid Content-Length"}'
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(err)
                return
            if length < 0 or length > 5 * 1024 * 1024:
                err = b'{"error":"invalid payload length"}'
                self.send_response(413 if length > 5 * 1024 * 1024 else 400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(err)
                return
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
                if not isinstance(payload, dict):
                    raise ValueError("JSON payload must be an object")
                event = self.headers.get("X-Gitlab-Event", "")
                from tokensafe.review_github_app import _remember_deliveries

                if not _remember_deliveries(delivery_keys(self.headers, raw)):
                    body = json.dumps({"received": True, "duplicate": True}).encode("utf-8")
                    self.send_response(200)
                else:
                    result = dispatch_gitlab_event(event, payload)
                    body = json.dumps(result, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                body = b'{"error":"invalid JSON payload"}'
                self.send_response(400)
            except Exception:  # keep the webhook alive without leaking internals
                body = b'{"error":"internal webhook error"}'
                self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return _Handler


def serve_gitlab_webhook(host: str = "127.0.0.1", port: int = 8081, secret: Optional[str] = None) -> None:
    """Minimal webhook server; the secret comes from env, never from argv."""
    from http.server import ThreadingHTTPServer
    import signal
    import threading

    webhook_secret = (secret if secret is not None else os.environ.get("GITLAB_WEBHOOK_SECRET", "")).strip()
    if not webhook_secret:
        raise RuntimeError("GITLAB_WEBHOOK_SECRET must be set to serve the GitLab webhook")

    server = ThreadingHTTPServer((host, port), _make_gitlab_handler(webhook_secret))
    prev_sigterm = None
    if threading.current_thread() is threading.main_thread():
        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            threading.Thread(target=server.shutdown, daemon=True).start()
        try:
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
        except (ValueError, OSError):
            prev_sigterm = None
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
        server.server_close()
