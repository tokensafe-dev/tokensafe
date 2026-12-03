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
import threading
import time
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
    raise ValueError(f"unknown action: {action}")
