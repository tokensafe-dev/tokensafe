"""Automatic, reversible OUMV adapter wiring ("works out of the box").

Several injection strategies live here, because the runtimes differ:

* **Frontend (React/Vue + Vite)** — nothing is written into the repository. The
  bridge is served by ``tokensafe dev`` (a zero-footprint Vite server with an
  inline config) and discovered through ``~/.tokensafe/runtimes/<hash>.json``.
* **Python (FastAPI)** — a global ``sitecustomize.py`` in ``~/.tokensafe/pyhooks``
  patches ``uvicorn.importer.import_from_string`` so ``mount_tokensafe(app)`` runs
  as soon as the app object is imported. Zero repository changes; activated only
  by ``TOKENSAFE_OUMV_AUTOMOUNT=1``, which our command wrapper sets.
* **Go (Gin/Chi)** — there is no in-process hook, so one line plus one import is
  inserted between ``// tokensafe:oumv:begin/end`` markers. The original file is
  backed up under ``~/.tokensafe/inject/<hash>/`` and ``revert`` restores it
  byte-for-byte, including ``go.mod``/``go.sum`` when they were not edited after
  inject. The edited file is validated with ``go build`` before we keep it; a
  failed build reverts automatically. ``net/http`` has no anchor line to patch
  (the adapter constructs the mux), so its plan is an explicit manual recipe;
  Echo has no adapter yet and is reported as planned.
* **Spring / PHP (sidecars)** — the sidecar stays a single downloaded file, but the
  dry-run sandbox behind ``verify.sandboxRollback`` has to run inside the
  application: inject writes the pinned middleware (Spring filter plus an
  ``@Configuration`` in the component-scan root, Laravel middleware plus one
  ``->append(...)`` line in ``bootstrap/app.php``) and ``--revert`` removes only
  the files it created.

Every detected app gets its own manifest (``manifests/<kind>--<app>.json``), so a
monorepo is wired app by app and one ``--revert`` undoes all of them.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import glob
import json
import os

from tokensafe import angular_cli
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.retrofit import detect_project_stack, generate_config, get_adapters_catalog
from tokensafe.inject.common import (  # noqa: F401
    _INJECT_DIRNAME,
    _MARK_BEGIN,
    _MARK_END,
    _PYHOOKS_DIRNAME,
    _app_root,
    _backup_path,
    _delete_manifest,
    _inject_dir,
    _manifest_path,
    _read_manifest,
    _sha256_file,
    _tokensafe_home,
    _workspace_id,
    _write_manifest,
    pyhooks_dir,
)
from tokensafe.inject.python import (  # noqa: F401
    _PY_MANUAL_SNIPPETS,
    _SITECUSTOMIZE,
    _config_state_path,
    _write_config_state,
    backend_env,
    ensure_python_autoload,
    python_autoload_present,
    python_run_hint,
    revert_config,
    revert_python_autoload,
)
from tokensafe.inject.go import (  # noqa: F401
    _GO_ADAPTERS,
    _GO_MANUAL_SNIPPET,
    _GO_MODULE,
    _GO_MODULE_VERSION,
    _GO_SERVE_PATTERNS,
    _ensure_go_dependency,
    _ensure_std_import,
    _go_anchor,
    _go_build,
    _go_candidates,
    _go_literal_listen_addr,
    _go_origin_from_addr,
    _go_router_var,
    _go_tidy,
    _version_tuple,
    _wrap_go_serve,
    apply_go_patch,
    find_go_entrypoint,
    go_patch_state,
    revert_go_patch,
)
from tokensafe.inject.node import (  # noqa: F401
    _NODE_PACKAGE,
    _elysia_app_reference,
    _find_node_entrypoint,
    _install_node_package,
    _node_framework_of,
    _node_install_command,
    _node_package_dir,
    _node_package_installed,
    apply_elysia_patch,
    apply_node_patch,
    elysia_patch_state,
    node_patch_state,
    revert_elysia_patch,
    revert_node_patch,
)
from tokensafe.inject.next import (  # noqa: F401
    _NEXT_BRIDGE_REL,
    _NEXT_BRIDGE_SOURCE,
    _NEXT_INSTRUMENTATION,
    _NEXT_INSTRUMENTATION_MIN,
    _NEXT_INSTRUMENTATION_SOURCE,
    _NEXT_LEGACY_ROUTE_SOURCE,
    _NEXT_RPC_REL,
    _NEXT_RPC_SOURCE,
    _file_mentions,
    _next_app_dir,
    _next_existing_instrumentation,
    _next_files,
    _next_instrumentation_candidates,
    _next_instrumentation_installed,
    _next_instrumentation_path,
    _next_manual_note,
    _next_route_has_bridge,
    _parse_next_version,
    _remove_empty_dirs,
    _revert_legacy_next_patch,
    apply_next_patch,
    next_bridge_mode,
    next_patch_state,
    next_route_path,
    revert_next_patch,
)
from tokensafe.inject.dotnet import (  # noqa: F401
    _DOTNET_MARK_BEGIN,
    _DOTNET_MARK_END,
    _DOTNET_PACKAGE,
    _DOTNET_PACKAGE_VERSION,
    _dotnet_build,
    _dotnet_cli,
    _dotnet_web_project,
    _ensure_dotnet_dependency,
    _find_dotnet_entrypoint,
    apply_dotnet_patch,
    dotnet_patch_state,
    revert_dotnet_patch,
)
from tokensafe.inject.sidecars import (  # noqa: F401
    _MIDDLEWARE,
    _SIDECARS,
    _SIDECAR_RELEASE_TAG,
    _ensure_pinned,
    _sidecar_cache_dir,
    ensure_middleware,
    ensure_sidecar,
    sidecar_cached,
    sidecar_run_command,
)
from tokensafe.inject.middleware import (  # noqa: F401
    _PHP_BOOTSTRAP_REL,
    _PHP_KERNEL_REL,
    _PHP_MIDDLEWARE_FQCN,
    _PHP_MIDDLEWARE_REL,
    _SPRING_CONFIG_CLASS,
    _SPRING_CONFIG_TEMPLATE,
    _SPRING_FILTER_CLASS,
    _already_present,
    _apply_php_middleware,
    _apply_spring_middleware,
    _existing_bytes,
    _missing_dirs,
    _php_register_in_bootstrap,
    _remove_created,
    _spring_entry_package,
    _spring_jakarta,
    _spring_targets,
    _write_bytes,
    apply_middleware,
    plan_middleware,
    revert_php_middleware,
    revert_spring_middleware,
)


def detect_orm(workspace: str) -> Dict[str, Any]:
    """Static ORM hint for the inject plan (the .NET AddDbContext scan is the model).

    It reads manifests and imports, never runs the app: `sandbox` says whether the
    adapter can adopt the engine on its own (`auto`), needs an explicit argument
    (`manual`), or has no engine to sandbox (`none`).
    """
    deps: Dict[str, str] = {}
    sources: List[str] = []
    package_json = os.path.join(workspace, "package.json")
    if os.path.isfile(package_json):
        try:
            with open(package_json, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            for key in ("dependencies", "devDependencies"):
                deps.update({str(k): str(v) for k, v in (data.get(key) or {}).items()})
        except Exception as _ts_exc:
            _ts_record_swallowed('auto_inject', _ts_exc)
    for name in ("pyproject.toml", "requirements.txt", "go.mod"):
        candidate = os.path.join(workspace, name)
        if os.path.isfile(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as handle:
                    sources.append(handle.read().lower())
            except Exception as _ts_exc:
                _ts_record_swallowed('auto_inject', _ts_exc)
    python_text = " ".join(sources)

    if "@prisma/client" in deps or "prisma" in deps:
        return {"orm": "prisma", "sandbox": "auto", "how": "Prisma $transaction detected from the app's prisma client (app.locals.prisma / fastify decorator)"}
    if "knex" in deps:
        return {"orm": "knex", "sandbox": "manual", "how": "pass sandbox.db.run: knex.transaction + rollback"}
    if "drizzle-orm" in deps:
        return {"orm": "drizzle", "sandbox": "manual", "how": "pass sandbox.db.run: db.transaction + rollback"}
    if "pg" in deps or "mysql2" in deps or "better-sqlite3" in deps:
        return {"orm": "database/sql", "sandbox": "manual", "how": "pass sandbox.db.run around a transaction"}
    if "sqlalchemy" in python_text:
        return {"orm": "sqlalchemy", "sandbox": "auto", "how": "Engine on app.state (or dependency override) is adopted by mount_tokensafe"}
    if "django" in python_text:
        return {"orm": "django-orm", "sandbox": "manual", "how": "atomic block + forced rollback; not auto-detected"}
    if "gorm.io/gorm" in python_text:
        return {"orm": "gorm", "sandbox": "manual", "how": "rt.SetDBSandbox(db.NewSandbox(sqlDB))"}
    if "database/sql" in python_text:
        return {"orm": "database/sql", "sandbox": "manual", "how": "rt.SetDBSandbox(db.NewSandbox(sqlDB)) or gin/chi Options{DB}"}
    if "microsoft.entityframeworkcore" in python_text or "@prisma" in deps:
        return {"orm": "ef-core", "sandbox": "auto", "how": "AddDbContext is discovered by AddTokensafe()"}
    if "entityframework" in python_text:
        return {"orm": "ef-core", "sandbox": "auto", "how": "AddDbContext is discovered by AddTokensafe()"}
    return {"orm": None, "sandbox": "none", "how": "no ORM detected"}


# --- ASP.NET Core -----------------------------------------------------------------
#
# The .NET adapter is a NuGet package with a middleware mount, so injection is the
# same shape as Go/Node: one visible, reversible block in Program.cs. The builder
# line is required only because ASP.NET Core does not expose the service collection
# after Build(), and EF Core DbContext discovery needs it.


#
# Both runtimes dispatch `verify` over HTTP, so a rollback on the sidecar's own
# connection proves nothing: the write happens in the application's transaction.
# The middleware is the side that can observe it. Java is dropped where Spring
# Boot's component scan already looks (the entry class's package) as a filter plus
# an `@Configuration` that registers it; PHP is written into the Laravel skeleton
# and appended to the global middleware stack in `bootstrap/app.php`.


def _injectable_apps(stack: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every detected app that can be planned/injected, root first.

    `packages` already holds one row per manifest (role, path, framework), so a
    monorepo must not collapse to stack["frontend"]/stack["backend"].
    """
    apps: List[Dict[str, Any]] = []
    seen = set()

    def add(role, app, framework, provider, supported, status, reason=None, info=None):
        key = (role, app or ".", framework)
        if key in seen:
            return
        seen.add(key)
        apps.append({
            "role": role,
            "app": app or ".",
            "framework": framework,
            "provider": provider,
            "supported": bool(supported),
            "status": status or "ready",
            "reason": reason,
            "info": info or {},
        })

    for pkg in stack.get("packages") or []:
        role = pkg.get("role")
        if role not in ("frontend", "backend"):
            continue
        add(role, pkg.get("path") or ".", pkg.get("framework"), pkg.get("provider"),
            pkg.get("oumvSupported"), pkg.get("status"), pkg.get("reason"), pkg)

    # Defensive: a detector row missing from `packages` still gets an action.
    for role in ("frontend", "backend"):
        info = stack.get(role) or {}
        if not info:
            continue
        add(role, info.get("root") or ".", info.get("framework"), info.get("provider"),
            info.get("oumv_supported", True), info.get("status"), info.get("note"), info)
    return apps


def _frontend_run(app: str, framework: Optional[str]) -> str:
    run = "tokensafe dev" if app in (".", "") else f"tokensafe dev {app}"
    if framework and framework != "react":
        run += f" --framework {framework}"
    return run


def _backend_install(catalog: Dict[str, Any], provider: str) -> Optional[str]:
    entry_id = {
        "fastapi": "backend/fastapi",
        "python": "backend/starlette",
        "go": "backend/go",
        "node": "backend/node",
        "elysia": "backend/elysia",
        "spring": "backend/spring",
        "php": "backend/php",
        "dotnet": "backend/aspnetcore",
    }.get(provider, "backend/go")
    return catalog.get(entry_id, {}).get("technology", {}).get("package", {}).get("install")


def plan(workspace: str) -> Dict[str, Any]:
    """Describes what apply would do, without touching anything (or the network)."""
    stack = detect_project_stack(workspace)
    catalog = {entry["id"]: entry for entry in get_adapters_catalog()}
    apps = _injectable_apps(stack)
    actions: List[Dict[str, Any]] = []

    for app in apps:
        root = app["app"]
        role = app["role"]
        framework = app["framework"] or ""
        provider = app["provider"] or ""
        info = app["info"]
        if role == "frontend":
            if framework == "nextjs":
                root_dir = _app_root(workspace, root)
                next_state = next_patch_state(workspace, root)
                action = {
                    "kind": "next_route_handler",
                    "profile": "backend",
                    "app": root,
                    "framework": "nextjs",
                    "writes_repo": True,
                    "already_patched": next_state["patched"],
                    "entrypoint": next_state["entrypoint"]
                    or os.path.relpath(next_route_path(root_dir), workspace),
                    "files": next_state["files"],
                    "missing": next_state["missing"],
                    "bridge": next_state["bridge"],
                    "description": (
                        "three App Router files: api/tokensafe/route.ts (createNextRouteHandlers with bridge: true), "
                        "api/tokensafe/bridge/route.ts (the browser bridge) and instrumentation-client.ts "
                        "(installNextBridge). Server profile plus client components; delete them or --revert to unmount"
                    ),
                    "install": "npm install --save-dev tokensafe-backend-node",
                    "run": "next dev",
                }
                if next_state["bridge"] == "manual":
                    action["bridge_manual"] = {
                        "reason": "instrumentation-client requires Next >= 15.3; the route files are written, the client loader is not",
                        "snippet": "import { installNextBridge } from 'tokensafe-backend-node/next-bridge';\ninstallNextBridge();",
                    }
                actions.append(action)
                continue
            if framework in ("angular", "angular-cli"):
                app_root = _app_root(workspace, root)
                angular_state = angular_cli.patch_state(app_root)
                if angular_state.get("projects"):
                    actions.append({
                        "kind": "angular_cli_builder",
                        "profile": "frontend",
                        "app": root,
                        "framework": "angular",
                        "writes_repo": True,
                        "already_patched": angular_state["patched"],
                        "projects": angular_state["projects"],
                        "installed": angular_state.get("installed"),
                        "install": angular_cli.INSTALL_COMMAND,
                        "run": "ng serve",
                        "description": (
                            "points projects.*.architect.serve.builder at "
                            f"{angular_cli.BUILDER_ID}; no source file is touched and --revert restores the previous builder"
                        ),
                    })
                    continue
            if not app["supported"]:
                reason = app["reason"] or f"no OUMV adapter for {framework} yet"
                actions.append({
                    "kind": "frontend_unsupported",
                    "profile": "frontend",
                    "app": root,
                    "framework": framework,
                    "status": "planned",
                    "writes_repo": False,
                    "reason": reason,
                    "description": reason,
                })
                continue
            frontend_entry = catalog.get(f"frontend/{provider}") or {}
            actions.append({
                "kind": "frontend_zero_footprint",
                "profile": "frontend",
                "app": root,
                "framework": f"{provider}/{framework}",
                "writes_repo": False,
                "description": "served by `tokensafe dev` (inline Vite config, descriptor in ~/.tokensafe/runtimes)",
                "run": _frontend_run(root, framework),
                "install": frontend_entry.get("technology", {}).get("package", {}).get("install"),
            })
            continue

        if not app["supported"]:
            reason = app["reason"] or f"no OUMV adapter for {framework} yet"
            actions.append({
                "kind": "backend_unsupported",
                "profile": "backend",
                "app": root,
                "framework": framework,
                "status": "planned",
                "writes_repo": False,
                "reason": reason,
                "description": reason,
            })
            continue

        install = _backend_install(catalog, provider)
        if provider in ("fastapi", "python") and framework in ("flask", "django"):
            actions.append({
                "kind": "python_manual_mount",
                "profile": "backend",
                "app": root,
                "framework": framework,
                "writes_repo": False,
                "status": "manual",
                "snippet": _PY_MANUAL_SNIPPETS[framework],
                "reason": info.get("note") or (
                    "WSGI host: the adapter wraps the WSGI application, so inject cannot patch it"
                ),
                "install": install,
            })
        elif provider in ("fastapi", "python") and framework in ("fastapi", "starlette"):
            actions.append({
                "kind": "python_autoload",
                "profile": "backend",
                "app": root,
                "framework": framework,
                "writes_repo": False,
                "description": (
                    "sitecustomize patches uvicorn; mount_tokensafe(app) runs on import and detects "
                    "the ASGI host (FastAPI or plain Starlette)"
                ),
                "install": install or 'pip install "tokensafe-backend-python @ git+https://github.com/tokensafe-dev/tokensafe-backend.git#subdirectory=python"',
                "run": python_run_hint(workspace),
            })
        elif provider == "go":
            state = go_patch_state(workspace, root, framework=framework)
            is_manual_nethttp = (
                framework == "net/http"
                or (framework not in ("chi", "gin", "echo", "fiber") and state.get("framework") in ("nethttp", "stdhttp"))
            )
            if is_manual_nethttp:
                actions.append({
                    "kind": "go_manual_recipe",
                    "profile": "backend",
                    "app": root,
                    "framework": "net/http",
                    "writes_repo": True,
                    "entrypoint": state.get("entrypoint"),
                    "status": "manual",
                    "snippet": _GO_MANUAL_SNIPPET,
                    "reason": info.get("note") or "net/http needs the stdhttp adapter's mux",
                    "install": install,
                })
            else:
                actions.append({
                    "kind": "go_one_line_patch",
                    "profile": "backend",
                    "app": root,
                    "framework": framework or "go",
                    "writes_repo": True,
                    "already_patched": state["patched"],
                    "entrypoint": state["entrypoint"],
                    "description": "one AutoMount() line between tokensafe markers; byte-exact backup + --revert",
                    "install": install,
                })
        elif provider == "elysia":
            state = elysia_patch_state(workspace, root)
            actions.append({
                "kind": "elysia_plugin_patch",
                "profile": "backend",
                "app": root,
                "framework": "elysia",
                "writes_repo": True,
                "already_patched": state["patched"],
                "entrypoint": state["entrypoint"],
                "description": "one app.use(oumv()) line before app.listen() between tokensafe markers; byte-exact backup + --revert",
                "install": install or "bun add tokensafe-backend-node",
            })
        elif provider == "node":
            state = node_patch_state(workspace, root)
            actions.append({
                "kind": "node_one_line_patch",
                "profile": "backend",
                "app": root,
                "framework": state.get("framework") or framework,
                "writes_repo": True,
                "already_patched": state["patched"],
                "entrypoint": state["entrypoint"],
                "description": "one mountTokensafe(app)/registerTokensafe(app) line between tokensafe markers; byte-exact backup + --revert",
                "install": install or "npm install tokensafe-backend-node",
            })
        elif provider == "dotnet":
            state = dotnet_patch_state(workspace, root)
            actions.append({
                "kind": "dotnet_one_line_patch",
                "profile": "backend",
                "app": root,
                "framework": "aspnetcore",
                "writes_repo": True,
                "already_patched": state["patched"],
                "entrypoint": state["entrypoint"],
                "project": state.get("project"),
                "description": "one AddTokensafe()/UseTokensafe() pair between tokensafe markers; byte-exact backup + --revert",
                "install": install or f"dotnet add package {_DOTNET_PACKAGE}",
                "run": "dotnet run",
            })
        elif provider in ("spring", "php"):
            sidecar_path, note = sidecar_cached(provider)
            middleware = plan_middleware(workspace, provider, _app_root(workspace, root))
            action = {
                "kind": "sidecar",
                "profile": "backend",
                "app": root,
                "framework": framework or provider,
                "writes_repo": bool(middleware.get("writes_repo")),
                "sidecar": sidecar_path,
                "install": note,
                "run": sidecar_run_command(provider, sidecar_path or "", workspace),
                "middleware": middleware,
                "description": (
                    "static route scan + OCC edits + verify through the single-file sidecar; "
                    "the sandbox middleware is written into the project so verify.sandboxRollback "
                    "rolls the request back on the application's own connection"
                ),
            }
            if middleware.get("reason"):
                action["reason"] = middleware["reason"]
            actions.append(action)

    db = detect_orm(workspace)
    for action in actions:
        action.setdefault("db", db)

    return {
        "workspace": workspace,
        "profiles": [p for p in ("frontend", "backend") if any(a["role"] == p for a in apps)],
        "actions": actions,
        "python_autoload_present": python_autoload_present(),
        "revertable": bool(glob.glob(os.path.join(_inject_dir(workspace), "manifests", "*.json")))
        or os.path.isfile(os.path.join(_inject_dir(workspace), "manifest.json")),
    }


def apply(workspace: str, dry_run: bool = False, include_go: bool = True) -> Dict[str, Any]:
    """Wires every detected supported app; a monorepo is not truncated to the first."""
    results: Dict[str, Any] = {"workspace": workspace, "actions": []}
    stack = detect_project_stack(workspace)

    config, conf_path, created = generate_config(workspace, stack=stack, dry_run=dry_run)
    results["config"] = {
        "path": conf_path,
        "created": created,
        "mutate": config.get("permissions", {}).get("mutate", True),
        "skipped": config.get("_skipped_reason"),
    }
    if not dry_run and conf_path:
        _write_config_state(workspace, conf_path, created)

    python_written: Optional[Dict[str, Any]] = None
    sidecars: Dict[str, Tuple[Optional[str], str]] = {}
    for app in _injectable_apps(stack):
        root = app["app"]
        role = app["role"]
        framework = app["framework"] or ""
        provider = app["provider"] or ""
        if role == "frontend":
            if framework == "nextjs":
                results["actions"].append({
                    "kind": "next_route_handler",
                    "profile": "backend",
                    "app": root,
                    **apply_next_patch(workspace, dry_run=dry_run, root=root),
                })
            elif framework in ("angular", "angular-cli"):
                app_root = _app_root(workspace, root)
                if angular_cli.patch_state(app_root).get("projects"):
                    results["actions"].append({
                        "kind": "angular_cli_builder",
                        "profile": "frontend",
                        "app": root,
                        **angular_cli.apply(workspace, app_root, dry_run=dry_run),
                    })
                    continue
            elif not app["supported"]:
                results["actions"].append({
                    "kind": "frontend_unsupported",
                    "profile": "frontend",
                    "app": root,
                    "status": "planned",
                    "framework": framework,
                    "reason": app["reason"] or f"no OUMV adapter for {framework} yet",
                })
            else:
                results["actions"].append({
                    "kind": "frontend_zero_footprint",
                    "profile": "frontend",
                    "app": root,
                    "status": "ready",
                    "run": _frontend_run(root, framework),
                    "note": "no repository files are written; the bridge lives in the dev-server wrapper",
                })
            continue

        if not app["supported"]:
            results["actions"].append({
                "kind": "backend_unsupported",
                "profile": "backend",
                "app": root,
                "status": "skipped",
                "framework": framework,
                "reason": app["reason"] or f"no OUMV adapter for {framework} yet",
            })
            continue

        if provider in ("fastapi", "python") and framework in ("flask", "django"):
            results["actions"].append({
                "kind": "python_manual_mount",
                "profile": "backend",
                "app": root,
                "status": "manual",
                "framework": framework,
                "writes_repo": False,
                "snippet": _PY_MANUAL_SNIPPETS[framework],
                "reason": "WSGI host: mount_tokensafe() wraps the WSGI application; inject writes nothing",
            })
            continue

        if provider in ("fastapi", "python") and framework in ("fastapi", "starlette"):
            if dry_run:
                action = {
                    "kind": "python_autoload",
                    "status": "would-write",
                    "path": os.path.join(pyhooks_dir(), "sitecustomize.py"),
                }
            else:
                if python_written is None:
                    python_written = ensure_python_autoload()
                    _write_manifest(workspace, "python", {
                        "kind": "python",
                        "app": ".",
                        "path": python_written.get("path"),
                    })
                action = {"kind": "python_autoload", **python_written, "run": python_run_hint(workspace)}
            results["actions"].append({"kind": "python_autoload", "profile": "backend", "app": root, **action})
        elif provider == "go" and include_go:
            results["actions"].append({
                "kind": "go_one_line_patch",
                "profile": "backend",
                "app": root,
                **apply_go_patch(workspace, dry_run=dry_run, root=root),
            })
        elif provider == "elysia":
            results["actions"].append({
                "kind": "elysia_plugin_patch",
                "profile": "backend",
                "app": root,
                **apply_elysia_patch(workspace, dry_run=dry_run, root=root),
            })
        elif provider == "node":
            results["actions"].append({
                "kind": "node_one_line_patch",
                "profile": "backend",
                "app": root,
                **apply_node_patch(workspace, dry_run=dry_run, root=root),
            })
        elif provider == "dotnet":
            results["actions"].append({
                "kind": "dotnet_one_line_patch",
                "profile": "backend",
                "app": root,
                **apply_dotnet_patch(workspace, dry_run=dry_run, root=root),
            })
        elif provider in ("spring", "php"):
            if provider not in sidecars:
                sidecars[provider] = (
                    sidecar_cached(provider) if dry_run else ensure_sidecar(provider)
                )
            sidecar_path, note = sidecars[provider]
            middleware = apply_middleware(
                workspace, _app_root(workspace, root), provider, dry_run=dry_run
            )
            results["actions"].append({
                "kind": "sidecar",
                "profile": "backend",
                "app": root,
                "status": "ready" if sidecar_path else "needs-source",
                "sidecar": sidecar_path,
                "note": note,
                "run": sidecar_run_command(provider, sidecar_path or "", workspace),
                "middleware": middleware,
            })

    return results


def _revert_manifest(workspace: str, kind: str, manifest: Dict[str, Any]) -> Dict[str, Any]:
    app = manifest.get("app") or "."
    if kind == "go":
        return revert_go_patch(workspace, app, manifest)
    if kind == "node":
        return revert_node_patch(workspace, app, manifest)
    if kind == "elysia":
        return revert_elysia_patch(workspace, app, manifest)
    if kind == "dotnet":
        return revert_dotnet_patch(workspace, app, manifest)
    if kind == "next":
        return revert_next_patch(workspace, app, manifest)
    if kind == "python":
        return revert_python_autoload(workspace, manifest)
    if kind == "spring_middleware":
        return revert_spring_middleware(workspace, manifest)
    if kind == "php_middleware":
        return revert_php_middleware(workspace, manifest)
    return {"status": "error", "reason": f"unknown manifest kind {kind!r}"}


def revert(workspace: str) -> Dict[str, Any]:
    """Reverts every per-app manifest, then the config state."""
    results: Dict[str, Any] = {"workspace": workspace}
    for kind in ("go", "node", "elysia", "dotnet", "next", "python", "spring_middleware", "php_middleware"):
        results[kind] = {"status": "nothing-to-revert"}

    base = os.path.join(_inject_dir(workspace), "manifests")
    for path in sorted(glob.glob(os.path.join(base, "*.json"))):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
        except Exception as _ts_exc:
            _ts_record_swallowed('auto_inject', _ts_exc)
            continue
        manifest["_manifest"] = path
        _base = os.path.basename(path)
        kind = manifest.get("kind") or (_base.split("--", 1)[0] if "--" in _base else _base.removesuffix(".json"))
        app = manifest.get("app") or "."
        key = kind if app in (".", "") else f"{kind}@{app}"
        results[key] = _revert_manifest(workspace, kind, manifest)

    legacy = os.path.join(_inject_dir(workspace), "manifest.json")
    if os.path.isfile(legacy):
        try:
            with open(legacy, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
        except Exception:
            manifest = {}
        if manifest:
            manifest["_manifest"] = legacy
            kind = {
                "serve": "go",
                "mount": "go",
                "go_patch": "go",
                "node_mount": "node",
                "elysia_plugin": "elysia",
                "dotnet_mount": "dotnet",
                "next_route": "next",
                "next_route_v2": "next",
            }.get(manifest.get("mode"), "")
            if kind:
                results[kind] = _revert_manifest(workspace, kind, manifest)

    results["config"] = revert_config(workspace)
    results["angular_cli_builder"] = angular_cli.revert_all(workspace)
    return results
