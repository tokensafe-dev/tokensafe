"""Angular CLI injection: point a workspace's `serve` target at the TokenSafe builder.

`ng serve` is the only way into an Angular app that is not on Vite, and it has no
third-party plugin slot. What it does have is a configurable builder per project:
`projects.<name>.architect.serve.builder`. This module rewrites that value to
`tokensafe-ui:dev-server` (the builder registered by `tokensafe-ui/builders.json`)
and records the previous value so
`tokensafe inject --revert` restores byte-for-byte what was there.

Refusals are deliberate:
- no `angular.json` / no `architect.serve` → nothing to point at;
- the builder package is not installed in the workspace → `ng serve` would fail
  while `tokensafe` claimed the app was wired, so the inject reports the install
  command instead of writing a builder it cannot resolve.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
from typing import Any, Dict, Optional

BUILDER_ID = "tokensafe-ui:dev-server"
INSTALL_COMMAND = "npm install --save-dev tokensafe-ui"
STATE_REL_PATH = os.path.join(".tokensafe", "angular-cli.json")


def _angular_json(app_root: str) -> str:
    return os.path.join(app_root, "angular.json")


def _state_path(workspace: str) -> str:
    return os.path.join(workspace, STATE_REL_PATH)


def _load_state(workspace: str) -> Dict[str, Any]:
    try:
        with open(_state_path(workspace), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(workspace: str, state: Dict[str, Any]) -> None:
    from tokensafe.atomic_io import write_text_atomic

    path = _state_path(workspace)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_text_atomic(path, json.dumps(state, indent=2, ensure_ascii=False))


def _read_angular_json(app_root: str) -> Optional[Dict[str, Any]]:
    try:
        with open(_angular_json(app_root), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _ensure_tokensafe_gitignored(app_root: str) -> None:
    try:
        from tokensafe.paths import ensure_tokensafe_gitignore

        ensure_tokensafe_gitignore(app_root)
    except Exception as _ts_exc:
        _ts_record_swallowed('angular_cli', _ts_exc)


def package_installed(app_root: str) -> bool:
    """The builder must be resolvable from the workspace or `ng serve` cannot load it.

    The builder ships as `tokensafe-ui:dev-server` (subpath `tokensafe-ui/angular-builder`),
    so the package itself and its `builders.json` must both be present: an older
    `tokensafe-ui` without the builder must not look installed.
    """
    package_root = os.path.join(app_root, "node_modules", "tokensafe-ui")
    return os.path.isfile(os.path.join(package_root, "package.json")) and os.path.isfile(
        os.path.join(package_root, "builders.json")
    )


def serve_targets(data: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Project name → its `architect.serve` block (Angular keeps it under `architect`)."""
    out: Dict[str, Dict[str, Any]] = {}
    for name, project in (data.get("projects") or {}).items():
        if not isinstance(project, dict):
            continue
        architect = project.get("architect") if isinstance(project.get("architect"), dict) else {}
        serve = architect.get("serve") if isinstance(architect.get("serve"), dict) else {}
        if serve:
            out[name] = serve
    return out


def patch_state(app_root: str) -> Dict[str, Any]:
    """What `apply` would find: is there a target, is it already patched, is the package installed."""
    data = _read_angular_json(app_root)
    if data is None:
        return {"patched": False, "projects": [], "reason": f"no readable angular.json in {app_root}"}
    targets = serve_targets(data)
    if not targets:
        return {"patched": False, "projects": [], "reason": "angular.json has no architect.serve target"}
    already = [name for name, serve in targets.items() if str(serve.get("builder") or "") == BUILDER_ID]
    return {
        "patched": len(already) == len(targets),
        "projects": sorted(targets),
        "patched_projects": sorted(already),
        "installed": package_installed(app_root),
    }


def apply(workspace: str, app_root: str, dry_run: bool = False) -> Dict[str, Any]:
    """Rewrites `architect.serve.builder` for every project in the app."""
    state = patch_state(app_root)
    if state.get("reason"):
        return {"status": "skipped", "kind": "angular_cli_builder", "reason": state["reason"]}
    if not state.get("installed"):
        return {
            "status": "skipped",
            "kind": "angular_cli_builder",
            "reason": "the TokenSafe Angular builder is not installed in this workspace, so ng serve could not load it",
            "install": INSTALL_COMMAND,
        }
    data = _read_angular_json(app_root) or {}
    targets = serve_targets(data)
    previous: Dict[str, str] = {}
    for name, serve in targets.items():
        previous[name] = str(serve.get("builder") or "")
        serve["builder"] = BUILDER_ID

    if not dry_run:
        from tokensafe.atomic_io import write_text_atomic

        write_text_atomic(_angular_json(app_root), json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        recorded = _load_state(workspace)
        apps = recorded.get("apps") if isinstance(recorded.get("apps"), dict) else {}
        apps[os.path.abspath(app_root)] = previous
        recorded["apps"] = apps
        _save_state(workspace, recorded)
        _ensure_tokensafe_gitignored(app_root)

    return {
        "status": "ready",
        "kind": "angular_cli_builder",
        "builder": BUILDER_ID,
        "projects": sorted(previous),
        "previous": previous,
        "dry_run": dry_run,
        "run": "ng serve",
        "note": "the bridge is served by the builder; no source file is touched",
    }


def revert_all(workspace: str) -> Dict[str, Any]:
    """Restores every recorded builder value and removes the state file."""
    recorded = _load_state(workspace)
    apps = recorded.get("apps") if isinstance(recorded.get("apps"), dict) else {}
    restored: Dict[str, Any] = {}
    for app_root, previous in apps.items():
        if not isinstance(previous, dict):
            continue
        data = _read_angular_json(app_root)
        if data is None:
            restored[app_root] = {"status": "skipped", "reason": "angular.json is missing"}
            continue
        targets = serve_targets(data)
        changed = []
        for name, builder in previous.items():
            serve = targets.get(name)
            if not serve:
                continue
            if str(serve.get("builder") or "") != BUILDER_ID:
                # Someone changed it after the inject: leave their value alone.
                continue
            serve["builder"] = builder
            changed.append(name)
        if changed:
            from tokensafe.atomic_io import write_text_atomic

            write_text_atomic(_angular_json(app_root), json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        restored[app_root] = {"status": "reverted", "projects": changed}
    try:
        if os.path.isfile(_state_path(workspace)):
            os.unlink(_state_path(workspace))
    except OSError:
        pass
    if not restored:
        return {"status": "nothing-to-revert"}
    return {"status": "reverted", "apps": restored}
