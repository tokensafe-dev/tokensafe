"""OUMV control actions for the panel.

Three distinct things the UI must not conflate:

* **wiring** — ``auto_inject.plan/apply/revert`` (adapter manifests, reversible)
* **permissions** — ``observe``/``mutate`` read from ``.tokensafe/oumv.json``
  and the out-of-repo authoritative policy; a ``false`` in either denies and
  the out-of-repo copy fails closed, so "off" is written there (deny wins) and
  "on" clears the deny
* **runtime** — a detached ``tokensafe dev`` process, supervised by ``jobs``

``oumv.enabled`` is advisory (doctor-only) and labelled as such in the payload.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional

from tokensafe import oumv_home
from tokensafe.atomic_io import write_atomic

from . import data, discovery, jobs

_CACHE: Dict[str, tuple] = {}
_CACHE_LOCK = threading.Lock()
_LOCKS: Dict[str, threading.Lock] = {}
_LOCKS_LOCK = threading.Lock()
_TTL = 30.0
_PERMISSIONS = ("observe", "mutate")


def _cache_get(path: str) -> Optional[Dict[str, Any]]:
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(path)
        if hit and now - hit[0] < _TTL:
            return hit[1]
    return None


def _cache_put(path: str, value: Dict[str, Any]) -> None:
    with _CACHE_LOCK:
        _CACHE[path] = (time.time(), value)


def invalidate(path: Optional[str] = None) -> None:
    with _CACHE_LOCK:
        if path:
            _CACHE.pop(os.path.realpath(os.path.abspath(path)), None)
        else:
            _CACHE.clear()
    data.invalidate()


def _project_lock(path: str) -> threading.Lock:
    with _LOCKS_LOCK:
        return _LOCKS.setdefault(path, threading.Lock())


def _repo_config_file(path: str) -> str:
    return os.path.join(path, ".tokensafe", "oumv.json")


def _read_json(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def _trim_stack(stack: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for slot in ("frontend", "backend"):
        entry = (stack or {}).get(slot)
        if isinstance(entry, dict):
            out[slot] = {
                "provider": entry.get("provider"),
                "framework": entry.get("framework"),
                "profile": entry.get("profile"),
                "supported": entry.get("oumv_supported", True),
            }
        else:
            out[slot] = None
    return out


def _trim_doctor(doctor: Dict[str, Any], stack: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "workspace": doctor.get("workspace"),
        "config_present": doctor.get("config_present"),
        "config": doctor.get("config") or {},
        "runtimes": doctor.get("runtimes") or {},
        "stale_runtimes": doctor.get("stale_runtimes") or {},
        "permissions": doctor.get("permissions") or {},
        "policy_denials": doctor.get("policy_denials") or {},
        "adapter_readiness": doctor.get("adapter_readiness") or {},
        "ready_for_agent": bool(doctor.get("ready_for_agent")),
        "blocking": doctor.get("blocking") or [],
        "detected_stack": stack,
    }


def policy_refs(path: str) -> Dict[str, Any]:
    repo = _repo_config_file(path)
    external = oumv_home.policy_file(path)
    repo_data = _read_json(repo) if os.path.isfile(repo) else None
    ext_data = _read_json(external) if os.path.isfile(external) else None
    return {
        "repo": {
            "path": repo,
            "present": os.path.isfile(repo),
            "permissions": ((repo_data or {}).get("permissions") or {}),
            "enabled": bool(((repo_data or {}).get("oumv") or {}).get("enabled", True)),
        },
        "authoritative": {
            "path": external,
            "present": os.path.isfile(external),
            "permissions": ((ext_data or {}).get("permissions") or {}),
            "readable": (ext_data is not None) if os.path.isfile(external) else None,
        },
    }


def effective_permissions(path: str) -> Dict[str, Any]:
    refs = policy_refs(path)
    repo_perms = refs["repo"]["permissions"]
    ext_perms = refs["authoritative"]["permissions"]
    out: Dict[str, Any] = {}
    for key in _PERMISSIONS:
        denial = oumv_home.permission_denial(path, key)
        out[key] = {
            "enabled": denial is None and bool(repo_perms.get(key, True)),
            "repo": repo_perms.get(key),
            "authoritative": ext_perms.get(key),
            "denial": denial,
            "advisory": key == "observe",
        }
    return out


def _inject_facts(path: str) -> Dict[str, Any]:
    inject_root = os.path.join(oumv_home.tokensafe_home(), "inject", oumv_home.ws_id(path))
    manifests_dir = os.path.join(inject_root, "manifests")
    manifests = []
    try:
        manifests = sorted(name for name in os.listdir(manifests_dir) if name.endswith(".json"))
    except OSError:
        manifests = []
    return {
        "wired": bool(os.path.isfile(os.path.join(inject_root, "config.json"))) or bool(manifests),
        "manifests": len(manifests),
        "dir": inject_root,
    }


def _review_facts(path: str) -> Dict[str, Any]:
    try:
        from tokensafe import review_outcomes, review_policy, review_store, review_waivers
        access = review_policy.check_access()
        cfg = review_policy.load_config(path)
        roi = review_policy.summarize_roi(path, limit=50)
        latest = roi.get("latest") or {}
        stats = None
        chain_ok = True
        chain_head = ""
        waivers = 0
        try:
            store = review_store.ReviewStore(
                os.environ.get("TOKENSAFE_REVIEW_REPO") or os.path.basename(os.path.abspath(path))
            )
            stats = review_outcomes.compute_stats(
                store.decisions(500),
                store.outcomes(500),
                min_sample=int((cfg.get("roi") or {}).get("min_sample") or 30),
            )
            chain_ok = not store.verify()
            chain_head = store.chain_head()
        except Exception:
            stats = None
        try:
            waivers = len(review_waivers.load_waivers(path))
        except Exception:
            waivers = 0
        return {
            "allowed": bool(access.get("allowed")),
            "tier": str(access.get("tier") or "guest"),
            "mode": str(cfg.get("mode") or "dry_run"),
            "stage": str((cfg.get("rollout") or {}).get("stage") or "report"),
            "freeze": bool((cfg.get("rollout") or {}).get("freeze")),
            "freeze_reason": str((cfg.get("rollout") or {}).get("freeze_reason") or ""),
            "auto_merge_tier0": bool(cfg.get("auto_merge_tier0", False)),
            "critic_enabled": bool((cfg.get("semantic_critic") or {}).get("enabled", False)),
            "test_command": str(cfg.get("test_command") or ""),
            "policy_hash": str(cfg.get("policy_hash") or ""),
            "runs": int(roi.get("total_runs") or 0),
            "tier0_pct": float(roi.get("tier0_pct") or 0.0),
            "saved_hours": float(roi.get("estimated_hours_saved") or 0.0),
            "latest_tier": str(latest.get("tier") or ""),
            "stats": stats,
            "chain_ok": chain_ok,
            "chain_head": chain_head,
            "waivers": waivers,
            "roi": roi,
            "platforms": _platform_facts(path, cfg),
        }
    except Exception:
        return {"allowed": False, "tier": "guest", "mode": "dry_run", "stage": "report", "auto_merge_tier0": False, "roi": {}}

def project_facts(path: str) -> Dict[str, Any]:
    """Cheap card facts: no handshakes, no subprocesses."""
    from tokensafe.retrofit import detect_project_stack_cached

    stack = {}
    try:
        stack = detect_project_stack_cached(path)
    except Exception:
        stack = {}
    trimmed = _trim_stack(stack)
    frontend = trimmed.get("frontend") or {}
    framework = str(frontend.get("framework") or "").lower()
    refs = policy_refs(path)
    return {
        "config_present": refs["repo"]["present"],
        "config": {
            "enabled": refs["repo"]["enabled"],
            "permissions": refs["repo"]["permissions"],
        },
        "permissions": effective_permissions(path),
        "policy": refs,
        "stack": trimmed,
        "inject": _inject_facts(path),
        "dev": jobs.dev_status(path),
        "review": _review_facts(path),
        "dev_available": bool(frontend) and framework not in ("nextjs", "next"),
    }


def project_oumv(path: str) -> Dict[str, Any]:
    path = os.path.realpath(os.path.abspath(path))
    hit = _cache_get(path)
    if hit is not None:
        return hit
    from tokensafe import auto_inject
    from tokensafe.oumv_gateway import OUMVGateway
    from tokensafe.retrofit import detect_project_stack_cached, run_doctor

    stack = {}
    try:
        stack = detect_project_stack_cached(path)
    except Exception:
        stack = {}
    doctor = run_doctor(path)
    plan = auto_inject.plan(path)
    gateway: Dict[str, Any] = {}
    try:
        status = OUMVGateway.status(workspace_dir=path)
        gateway = {
            "mode": status.get("mode"),
            "frontend": status.get("frontend"),
            "backend": status.get("backend"),
            "staleRuntimes": status.get("staleRuntimes") or {},
        }
    except Exception:
        gateway = {}
    payload = {
        "project": discovery.project_ref(path),
        "doctor": _trim_doctor(doctor, _trim_stack(stack)),
        "plan": {
            "profiles": plan.get("profiles") or [],
            "actions": plan.get("actions") or [],
            "python_autoload_present": bool(plan.get("python_autoload_present")),
            "revertable": bool(plan.get("revertable")),
        },
        "gateway": gateway,
        "permissions": effective_permissions(path),
        "policy": policy_refs(path),
        "inject": _inject_facts(path),
        "dev": jobs.dev_status(path),
        "review": _review_facts(path),
        "dev_available": bool((stack or {}).get("frontend"))
        and str((((stack or {}).get("frontend") or {}).get("framework") or "")).lower() not in ("nextjs", "next"),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _cache_put(path, payload)
    return payload


def _guarded_write(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with oumv_home.file_write_lock(path):
        # No explicit mode: an existing file keeps its bits, a new one is 0600.
        write_atomic(path, json.dumps(data, indent=2))


def _ensure_repo_config(path: str) -> Dict[str, Any]:
    from tokensafe.retrofit import generate_config

    config, target, created = generate_config(path)
    if not target:
        raise ValueError("no OUMV profile detected; run `tokensafe integrate` first")
    if created and not config:
        config = _read_json(target) or {}
    return config


def disable_mcp(name: str, host: str) -> Dict[str, Any]:
    """Disables one MCP server in exactly one host config.

    The host is mandatory here even though the auditor defaults it to "all":
    a panel button is a one-click mutation, and a stale row must not silently
    rewrite every host that happens to declare the same server name."""
    name = str(name or "").strip()
    host = str(host or "").strip()
    if not name:
        raise ValueError("name is required")
    if not host:
        raise ValueError("host is required")

    from tokensafe.environment_auditor import EnvironmentAuditor

    result = EnvironmentAuditor.disable_mcp(name, host=host)
    data.invalidate()
    return {
        "ok": bool(result.get("success")),
        "host": result.get("host") or host,
        "backup_path": result.get("backup_path") or "",
        "before": int(result.get("before") or 0),
        "after": int(result.get("after") or 0),
    }


def set_permission(path: str, permission: str, enabled: bool) -> Dict[str, Any]:
    if permission not in _PERMISSIONS:
        raise ValueError(f"unknown permission: {permission}")
    path = os.path.realpath(os.path.abspath(path))
    enabled = bool(enabled)
    with _project_lock(path):
        writes = []
        if enabled:
            config = _read_json(_repo_config_file(path)) or _ensure_repo_config(path)
            config.setdefault("permissions", {})[permission] = True
            _guarded_write(_repo_config_file(path), config)
            writes.append(_repo_config_file(path))

            external = oumv_home.policy_file(path)
            ext_data = _read_json(external) if os.path.isfile(external) else None
            if isinstance(ext_data, dict):
                perms = ext_data.get("permissions")
                if isinstance(perms, dict) and perms.get(permission) is False:
                    perms[permission] = True
                    _guarded_write(external, ext_data)
                    writes.append(external)
        else:
            external = oumv_home.policy_file(path)
            ext_data = _read_json(external) if os.path.isfile(external) else None
            if not isinstance(ext_data, dict):
                ext_data = {"version": 1}
            ext_data.setdefault("permissions", {})[permission] = False
            _guarded_write(external, ext_data)
            writes.append(external)
        invalidate(path)
        return {
            "permission": permission,
            "enabled": enabled,
            "writes": writes,
            "effective": effective_permissions(path),
            "note": (
                "deny stored in the out-of-repo policy; the project files stay untouched"
                if not enabled else "repo config updated; out-of-repo deny cleared"
            ),
        }


def set_oumv_enabled(path: str, enabled: bool) -> Dict[str, Any]:
    path = os.path.realpath(os.path.abspath(path))
    with _project_lock(path):
        config = _read_json(_repo_config_file(path)) or _ensure_repo_config(path)
        config.setdefault("oumv", {})
        config["oumv"]["enabled"] = bool(enabled)
        _guarded_write(_repo_config_file(path), config)
        invalidate(path)
        return {
            "enabled": bool(enabled),
            "path": _repo_config_file(path),
            "note": "oumv.enabled is advisory: it feeds doctor readiness, not the runtime gate",
        }


def inject_apply(path: str) -> Dict[str, Any]:
    path = os.path.realpath(os.path.abspath(path))
    from tokensafe import auto_inject

    with _project_lock(path):
        result = auto_inject.apply(path)
        invalidate(path)
        actions = []
        for action in result.get("actions") or []:
            actions.append({
                "kind": action.get("kind"),
                "app": action.get("app"),
                "status": action.get("status"),
                "writes_repo": action.get("writes_repo"),
                "reason": action.get("reason"),
            })
        config = result.get("config") or {}
        return {
            "ok": True,
            "actions": actions,
            "config": {
                "path": config.get("path"),
                "created": config.get("created"),
                "skipped": config.get("skipped"),
            },
        }


def inject_revert(path: str) -> Dict[str, Any]:
    path = os.path.realpath(os.path.abspath(path))
    from tokensafe import auto_inject

    with _project_lock(path):
        result = auto_inject.revert(path)
        invalidate(path)
        rows = []
        for key, value in result.items():
            if key == "workspace" or not isinstance(value, dict):
                continue
            rows.append({
                "kind": key,
                "status": value.get("status"),
                "entrypoint": value.get("entrypoint"),
                "reason": value.get("reason"),
            })
        return {"ok": True, "actions": rows}


def prune_stale(path: str) -> Dict[str, Any]:
    path = os.path.realpath(os.path.abspath(path))
    from tokensafe.oumv_gateway import OUMVGateway

    removed = OUMVGateway.prune_stale_descriptors(path)
    invalidate(path)
    return {"ok": True, "removed": removed}


# ---------------------------------------------------------- review repositories

# A project is gated through exactly one repository. The binding lives in
# .tokensafe/review.json under "platforms" — the same block review_gitlab reads
# for its base URL and token variable, so the panel writes real configuration
# instead of a second, decorative copy.
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_REMOTE_URL_RE = re.compile(
    r"^(?P<scheme>https?|ssh)://(?:[^@/]+@)?(?P<host>[^/:]+)(?::\d+)?/(?P<path>.+)$"
)
_SCP_REMOTE_RE = re.compile(r"^(?:[^@]+@)?(?P<host>[^:]+):(?P<path>.+)$")
_REMOTE_CACHE: Dict[str, tuple] = {}
_REMOTE_TTL = 60.0


def _parse_git_remote(url: str) -> Dict[str, Any]:
    """Turn a git remote URL into {host, platform, project}; never raises."""
    raw = (url or "").strip()
    if not raw:
        return {}
    match = _REMOTE_URL_RE.match(raw) or _SCP_REMOTE_RE.match(raw)
    if not match:
        return {"url": raw}
    host = match.group("host").lower()
    project = re.sub(r"\.git$", "", match.group("path").strip("/"))
    if host == "github.com":
        platform = "github"
    elif "gitlab" in host:
        platform = "gitlab"
    else:
        platform = ""
    return {"url": raw, "host": host, "platform": platform, "project": project}


def _git_remote(path: str) -> Dict[str, Any]:
    # Card facts must stay subprocess-free on every poll: one `git remote` per
    # project per minute is enough, the binding rarely changes.
    now = time.time()
    cached = _REMOTE_CACHE.get(path)
    if cached and now - cached[0] < _REMOTE_TTL:
        return cached[1]
    try:
        proc = subprocess.run(
            ["git", "-C", path, "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=4,
        )
    except (OSError, subprocess.SubprocessError):
        _REMOTE_CACHE[path] = (now, {})
        return {}
    if proc.returncode != 0:
        _REMOTE_CACHE[path] = (now, {})
        return {}
    result = _parse_git_remote(proc.stdout)
    _REMOTE_CACHE[path] = (now, result)
    return result


def _env_present(name: str) -> bool:
    return bool(os.environ.get(name or "", "").strip())


def _platform_facts(path: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    platforms = cfg.get("platforms") or {}
    github = platforms.get("github") or {}
    gitlab = platforms.get("gitlab") or {}
    gh_env = str(github.get("token_env") or "GITHUB_TOKEN").strip() or "GITHUB_TOKEN"
    gl_env = str(gitlab.get("token_env") or "GITLAB_TOKEN").strip() or "GITLAB_TOKEN"
    return {
        "remote": _git_remote(path),
        "github": {
            "repo": str(github.get("repo") or ""),
            "installation_id": str(github.get("installation_id") or ""),
            "token_env": gh_env,
            "token_present": _env_present(gh_env),
        },
        "gitlab": {
            "base_url": str(gitlab.get("base_url") or "https://gitlab.com").rstrip("/"),
            "project": str(gitlab.get("project") or ""),
            "project_id": str(gitlab.get("project_id") or ""),
            "token_env": gl_env,
            "token_present": _env_present(gl_env),
        },
    }


def _require_review_access() -> None:
    from tokensafe import review_policy

    access = review_policy.check_access()
    if not access.get("allowed"):
        raise ValueError(str(access.get("reason") or "Team or Enterprise license required."))


def set_platform(path: str, platform: str, values: Dict[str, Any]) -> Dict[str, Any]:
    from tokensafe import review_policy

    _require_review_access()
    cfg = review_policy.load_config(path)
    platforms = dict(cfg.get("platforms") or {})
    env = str(values.get("token_env") or "").strip()
    if env and not review_policy.is_safe_token_env(env):
        raise ValueError(f"Refusing unsafe or non-platform token_env '{env}'")
    if platform == "github":
        repo = str(values.get("repo") or "").strip()
        if not _GITHUB_REPO_RE.match(repo):
            raise ValueError("GitHub repository must look like owner/name")
        entry: Dict[str, Any] = {"repo": repo}
        install = str(values.get("installation_id") or "").strip()
        if install:
            if not install.isdigit():
                raise ValueError("installation id must be numeric")
            entry["installation_id"] = int(install)
        if env:
            entry["token_env"] = env
        platforms["github"] = entry
        trusted_base, trusted_env = "https://api.github.com", (env or "GITHUB_TOKEN")
    elif platform == "gitlab":
        base = str(values.get("base_url") or "https://gitlab.com").strip().rstrip("/")
        ok_url, url_err = review_policy.validate_outbound_url(base, allow_http_loopback=False)
        if not ok_url:
            raise ValueError(f"Invalid GitLab base URL: {url_err}")
        project = str(values.get("project") or "").strip().strip("/")
        project_id = str(values.get("project_id") or "").strip()
        if not project and not project_id:
            raise ValueError("Give the GitLab project path (group/project) or its numeric id")
        if project_id and not project_id.isdigit():
            raise ValueError("GitLab project id must be numeric")
        entry = {"base_url": base}
        if project:
            entry["project"] = project
        if project_id:
            entry["project_id"] = int(project_id)
        if env:
            entry["token_env"] = env
        platforms["gitlab"] = entry
        trusted_base, trusted_env = base, (env or "GITLAB_TOKEN")
    else:
        raise ValueError("platform must be github or gitlab")
    cfg["platforms"] = platforms
    review_policy.save_config(path, cfg)
    review_policy.record_trusted_platform(path, platform, trusted_base, trusted_env)
    invalidate(path)
    _REMOTE_CACHE.pop(path, None)
    return {"ok": True, "platforms": _platform_facts(path, review_policy.load_config(path))}


def clear_platform(path: str, platform: str) -> Dict[str, Any]:
    from tokensafe import review_policy

    _require_review_access()
    if platform not in ("github", "gitlab"):
        raise ValueError("platform must be github or gitlab")
    cfg = review_policy.load_config(path)
    platforms = dict(cfg.get("platforms") or {})
    platforms.pop(platform, None)
    cfg["platforms"] = platforms
    review_policy.save_config(path, cfg)
    review_policy.clear_trusted_platform(path, platform)
    invalidate(path)
    _REMOTE_CACHE.pop(path, None)
    return {"ok": True, "platforms": _platform_facts(path, review_policy.load_config(path))}


def test_platform(path: str, platform: str) -> Dict[str, Any]:
    """Read-only reachability check with the configured token (never logged)."""
    from tokensafe import review_policy

    cfg = review_policy.load_config(path)
    facts = _platform_facts(path, cfg)
    remote = facts.get("remote") or {}
    from_repo = cfg.get("policy_source") == "repo"
    headers = {"User-Agent": "TokenSafe-Panel", "Accept": "application/json"}
    if platform == "github":
        repo = facts["github"]["repo"] or (
            remote.get("project") if remote.get("platform") == "github" else "")
        if not repo:
            return {"ok": False, "status": 0, "message": "No GitHub repository configured or detected."}
        token_env = facts["github"]["token_env"]
        if not review_policy.is_safe_token_env(token_env):
            return {"ok": False, "status": 0, "message": f"Refused unsafe token_env '{token_env}'."}
        if (
            from_repo
            and token_env != "GITHUB_TOKEN"
            and not review_policy.is_trusted_platform(path, "github", "https://api.github.com", token_env)
            and not review_policy.allow_repo_external_sinks()
        ):
            return {
                "ok": False,
                "status": 0,
                "message": (
                    f"Refused untrusted token_env '{token_env}' from .tokensafe/review.json; "
                    "save it via Panel or set TOKENSAFE_REVIEW_ALLOW_REPO_EXTERNAL_SINKS=1."
                ),
            }
        token = os.environ.get(token_env, "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        url = f"https://api.github.com/repos/{repo}"
    elif platform == "gitlab":
        base = facts["gitlab"]["base_url"]
        token_env = facts["gitlab"]["token_env"]
        if not review_policy.is_safe_token_env(token_env):
            return {"ok": False, "status": 0, "message": f"Refused unsafe token_env '{token_env}'."}
        if (
            from_repo
            and (base != "https://gitlab.com" or token_env != "GITLAB_TOKEN")
            and not review_policy.is_trusted_platform(path, "gitlab", base, token_env)
            and not review_policy.allow_repo_external_sinks()
        ):
            return {
                "ok": False,
                "status": 0,
                "message": (
                    "Refused untrusted GitLab base_url/token_env from .tokensafe/review.json; "
                    "save it via Panel or set TOKENSAFE_REVIEW_ALLOW_REPO_EXTERNAL_SINKS=1."
                ),
            }
        ok_url, url_err = review_policy.validate_outbound_url(base)
        if not ok_url:
            return {"ok": False, "status": 0, "message": f"Refused unsafe GitLab base URL: {url_err}"}
        project = (
            facts["gitlab"]["project"]
            or facts["gitlab"]["project_id"]
            or (remote.get("project") if remote.get("platform") == "gitlab" else "")
        )
        if not project:
            return {"ok": False, "status": 0, "message": "No GitLab project configured or detected."}
        token = os.environ.get(token_env, "").strip()
        if token:
            headers["PRIVATE-TOKEN"] = token
        url = f"{base}/api/v4/projects/{urllib.parse.quote(str(project), safe='')}"
    else:
        raise ValueError("platform must be github or gitlab")
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        # Enforce connect-time DNS/IP SSRF protection when using the real stdlib opener.
        use_safe_opener = getattr(urllib.request.urlopen, "__module__", "") == "urllib.request"
        allow_private = (os.environ.get("TOKENSAFE_REVIEW_ALLOW_PRIVATE_URLS") or "").strip().lower() in ("1", "true", "yes", "on")
        if use_safe_opener and not allow_private:
            from tokensafe.web_reader import WebReader, _safe_opener

            if not WebReader.is_safe_url(url):
                return {"ok": False, "status": 0, "message": "Refused non-public or unresolvable target URL."}
            cm = _safe_opener().open(request, timeout=6)
        else:
            cm = urllib.request.urlopen(request, timeout=6)
        with cm as response:
            body = json.loads(response.read().decode("utf-8") or "{}")
        return {"ok": True, "status": 200, "message": _describe_platform(platform, body)}
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = str((json.loads(exc.read().decode("utf-8") or "{}") or {}).get("message") or "")
        except Exception:
            detail = ""
        return {"ok": False, "status": exc.code, "message": detail or f"HTTP {exc.code}"}
    except Exception as exc:
        return {"ok": False, "status": 0, "message": str(exc)}


def _describe_platform(platform: str, body: Dict[str, Any]) -> str:
    if platform == "github":
        visibility = "private" if body.get("private") else "public"
        branch = body.get("default_branch") or "?"
        return f"{body.get('full_name') or '?'} · {visibility} · default {branch}"
    return f"{body.get('path_with_namespace') or '?'} · id {body.get('id') or '?'}"


def run(path: str, action: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    params = params or {}
    if action == "permissions_set":
        return set_permission(path, str(params.get("permission") or ""), bool(params.get("enabled")))
    if action == "oumv_enabled_set":
        return set_oumv_enabled(path, bool(params.get("enabled")))
    if action == "inject_apply":
        return inject_apply(path)
    if action == "inject_revert":
        return inject_revert(path)
    if action == "dev_start":
        port = params.get("port")
        return jobs.dev_start(path, int(port) if port else None)
    if action == "dev_stop":
        return jobs.dev_stop(path)
    if action == "dev_prune":
        return prune_stale(path)
    if action == "review_mode_set":
        from tokensafe import review_policy
        access = review_policy.check_access()
        if not access.get("allowed"):
            raise ValueError(str(access.get("reason") or "Team or Enterprise license required."))
        mode = str(params.get("mode") or "dry_run")
        auto_m = params.get("auto_merge_tier0")
        cfg = review_policy.set_mode(path, mode, auto_merge_tier0=auto_m)
        invalidate(path)
        return {"ok": True, "mode": cfg["mode"], "auto_merge_tier0": cfg["auto_merge_tier0"]}
    if action in ("review_stage_cycle", "review_freeze_toggle", "review_waive_revoke"):
        from tokensafe import review_contracts, review_policy, review_waivers
        access = review_policy.check_access()
        if not access.get("allowed"):
            raise ValueError(str(access.get("reason") or "Team or Enterprise license required."))
        cfg = review_policy.load_config(path)
        if action == "review_stage_cycle":
            order = list(review_contracts.STAGES)
            current = str((cfg.get("rollout") or {}).get("stage") or "report")
            idx = order.index(current) if current in order else 0
            cfg = review_policy.set_stage(path, order[min(idx + 1, len(order) - 1)])
            invalidate(path)
            return {"ok": True, "stage": cfg["rollout"]["stage"]}
        if action == "review_freeze_toggle":
            frozen = not bool((cfg.get("rollout") or {}).get("freeze"))
            cfg = review_policy.set_freeze(path, frozen, str(params.get("reason") or ""))
            invalidate(path)
            return {"ok": True, "freeze": cfg["rollout"]["freeze"], "reason": cfg["rollout"]["freeze_reason"]}
        waiver_id = str(params.get("id") or "")
        ok = review_waivers.revoke_waiver(path, waiver_id) if waiver_id else False
        invalidate(path)
        return {"ok": ok, "id": waiver_id}
    if action in ("review_platform_set", "review_platform_clear", "review_platform_test"):
        platform = str(params.get("platform") or "").strip().lower()
        if action == "review_platform_set":
            return set_platform(path, platform, params)
        if action == "review_platform_clear":
            return clear_platform(path, platform)
        return test_platform(path, platform)
    if action == "export_trajectory":
        from tokensafe.paths import resolve_data_dir
        from tokensafe.trajectory import record_trajectory

        out_dir = os.path.join(resolve_data_dir(), "trajectories")
        os.makedirs(out_dir, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", os.path.basename(path) or "project")
        json_out = os.path.join(out_dir, f"{slug}-{stamp}.json")
        html_out = os.path.join(out_dir, f"{slug}-{stamp}.html")
        doc = record_trajectory(
            transcript_path=params.get("transcript") or None,
            session_id=params.get("session_id") or None,
            study_dir=params.get("study_dir") or None,
            project=os.path.basename(path) or path,
            label=str(params.get("label") or ""),
            output_path=json_out,
            site_path=html_out,
        )
        return {"ok": True, "json": json_out, "html": html_out, "run_id": doc["run_id"], "steps": len(doc["steps"])}
    raise ValueError(f"unknown action: {action}")
