"""
TokenSafe OUMV Retrofit Engine.
Enables existing frontend and backend projects to adopt the OUMV protocol
incrementally without migrating frameworks or restructuring codebases.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import glob
import os
import json
import re
import time
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from tokensafe.backend_release import BACKEND_NPM_VERSION, BACKEND_WIRE_VERSION

# Top-level directories that hold frontend source in a repo-root app (as opposed to
# scripts/, tooling/ and configs, which are .ts/.js but not OUMV-observable).
_FRONTEND_SOURCE_DIRS = frozenset({
    "src", "app", "pages", "components", "hooks", "lib", "features",
    "views", "stores", "store", "utils", "layouts", "router", "routes", "api",
})

# Manifest fields that make a package a publishable library (an import target),
# not an app with a page to observe. `main` alone is not one: Electron and Expo
# apps declare it too.
_LIBRARY_ENTRY_FIELDS = ("exports", "module", "types", "typings", "bin")
# Files that mark a directory as a runnable UI app (a page a dev server serves).
_APP_ENTRY_FILES = (
    "index.html", "public/index.html", "src/index.html", "angular.json",
    "vite.config.ts", "vite.config.js", "vite.config.mts", "vite.config.mjs", "vite.config.cjs",
    "next.config.js", "next.config.mjs", "next.config.ts",
    "nuxt.config.ts", "nuxt.config.js", "svelte.config.js", "astro.config.mjs",
    "app.config.ts", "app.config.js",
)


def _is_library_package(pkg_data: Dict[str, Any], pkg_dir: str) -> bool:
    """True for a package that ships code to import (exports/types/bin) and has
    no app entry of its own. A UI framework in its deps is then what it builds
    against (tests, peer typing), not a page OUMV can attach to."""
    if not any(pkg_data.get(field) for field in _LIBRARY_ENTRY_FIELDS):
        return False
    return not any(os.path.isfile(os.path.join(pkg_dir, rel)) for rel in _APP_ENTRY_FILES)


def _detect_package_json_entry(pkg_json_path: str, rel_dir: str = ".") -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], List[str]]:
    """Inspects a single package.json for frontend or Node.js backend stack."""
    fe_out: Optional[Dict[str, Any]] = None
    be_out: Optional[Dict[str, Any]] = None
    managers: List[str] = []
    try:
        with open(pkg_json_path, "r", encoding="utf-8") as f:
            pkg_data = json.load(f)
        # Only this package's own manifest decides its stack: nothing is
        # inherited from the workspace root or guessed from internal packages.
        deps = {
            **(pkg_data.get("peerDependencies") or {}),
            **(pkg_data.get("devDependencies") or {}),
            **(pkg_data.get("dependencies") or {}),
        }

        state_managers = []
        if "zustand" in deps:
            state_managers.append("zustand")
        if "redux" in deps or "@reduxjs/toolkit" in deps:
            state_managers.append("redux")
        if "pinia" in deps:
            state_managers.append("pinia")
        if "jotai" in deps:
            state_managers.append("jotai")

        fe_info: Dict[str, Any] = {
            "state_managers": state_managers,
            "orm": "prisma" if "@prisma/client" in deps or "prisma" in deps else ("drizzle" if "drizzle-orm" in deps else None),
            "vite": "vite" in deps,
            "root": rel_dir,
        }

        has_vite = "vite" in deps
        if "next" in deps:
            # The App Router is served by the Node runtime as a Route Handler; with
            # the browser bridge (spec §7.4) the same adapter also covers client
            # components through instrumentation-client.
            fe_info.update({
                "framework": "nextjs",
                "provider": "node",
                "profile": "backend",
                "adapter": "tokensafe-backend-node/next",
                "version": deps.get("next"),
                "oumv_supported": True,
                "status": "ready",
                "note": "App Router Route Handler plus the client-component browser bridge (instrumentation-client on Next >= 15.3); without a page, DOM targets answer -32008",
            })
        elif "react" in deps:
            fe_info.update({"framework": "react", "provider": "react", "adapter": "tokensafe-ui/oumv/react", "version": deps.get("react"), "oumv_supported": has_vite, "status": "ready" if has_vite else "needs-vite"})
        elif "vue" in deps:
            fe_info.update({"framework": "vue", "provider": "vue", "adapter": "tokensafe-ui/oumv/vue", "version": deps.get("vue"), "oumv_supported": has_vite, "status": "ready" if has_vite else "needs-vite"})
        elif "solid-js" in deps:
            # `@tokensafe-ui/core` is NOT a Solid marker: the monorepo's MCP,
            # observer and oumv packages depend on it and have no UI at all.
            # Solid has no DOM-attached component registry: the bridge reads the dev
            # build's owner tree (DEV.hooks.afterCreateOwner), so it needs a Vite dev
            # server like React/Vue do.
            fe_info.update({
                "framework": "solid",
                "provider": "solid",
                "adapter": "tokensafe-ui/solid",
                "version": deps.get("solid-js"),
                "oumv_supported": has_vite,
                "status": "ready" if has_vite else "needs-vite",
                "note": "component discovery uses the Solid dev build's owner tree; the in-page bridge is the shared bridge-core generator",
            })
        elif "svelte" in deps:
            fe_info.update({"framework": "svelte", "provider": "svelte", "adapter": "tokensafe-ui/core", "version": deps.get("svelte"), "oumv_supported": False, "status": "planned"})
        elif "@angular/core" in deps:
            # Angular has no JSX and no __file marker: components are decorated
            # classes, discovery reads the dev build's window.ng, and the app must
            # be served by a Vite dev server that also runs the Angular compiler.
            # The Angular CLI dev server exposes no third-party Vite plugin hook.
            has_analog = "@analogjs/vite-plugin-angular" in deps
            fe_info.update({
                "framework": "angular",
                "provider": "angular",
                "adapter": "tokensafe-ui/vite",
                "version": deps.get("@angular/core"),
                "oumv_supported": has_vite and has_analog,
                "status": "ready" if has_vite and has_analog else "needs-vite",
                "note": "requires the Vite dev server with @analogjs/vite-plugin-angular 3.x (Angular 20+); discovery reads the Angular dev build's window.ng, and the Angular CLI dev server (ng serve / @angular/build) is out of scope",
            })

        pkg_dir = os.path.dirname(pkg_json_path)
        if "framework" in fe_info and fe_info.get("provider") != "node" and _is_library_package(pkg_data, pkg_dir):
            # A component/tooling library: React/Solid in its deps is what it
            # builds or tests against, not a page a dev server serves.
            fe_info.update({"role": "library", "oumv_supported": False, "status": "library"})
        if "framework" in fe_info:
            fe_out = fe_info

        # Node.js backend frameworks (adapter status: planned / unsupported yet)
        node_fw = None
        if "@nestjs/core" in deps:
            node_fw = "nestjs"
        elif "fastify" in deps:
            node_fw = "fastify"
        elif "express" in deps:
            node_fw = "express"
        elif "hono" in deps:
            node_fw = "hono"
        elif "koa" in deps:
            node_fw = "koa"
        elif "elysia" in deps:
            node_fw = "elysia"

        # Bun-only services (queue workers, cron jobs) declare no HTTP framework at
        # all. They used to vanish from `packages` even though their manifest was
        # listed in `detected_files`, so a monorepo looked fully covered when 4 of
        # its 6 packages had no OUMV adapter.
        bun_marker = (
            any(key in deps for key in ("@types/bun", "bun-types", "elysia"))
            or os.path.isfile(os.path.join(pkg_dir, "bun.lockb"))
            or os.path.isfile(os.path.join(pkg_dir, "bun.lock"))
        )
        if bun_marker:
            managers.append("bun")

        if node_fw:
            is_elysia = node_fw == "elysia"
            supported_fw = node_fw in ("express", "fastify", "elysia")
            be_out = {
                "framework": node_fw,
                "provider": "elysia" if is_elysia else "node",
                "adapter": "tokensafe-backend/elysia" if is_elysia else "tokensafe-backend/node",
                "language": "bun" if is_elysia else "node",
                "root": rel_dir,
                # Express/Fastify ship the certified Node adapter; Elysia ships on the
                # `tokensafe-backend-node/elysia` subpath and is certified L3 on Bun.
                # Nest/Hono/Koa do not yet.
                "oumv_supported": supported_fw,
                "status": "ready" if supported_fw else "planned",
            }
        elif bun_marker and not fe_out:
            # Bun runtime without a web framework: a worker/queue service, not a
            # backend. A frontend package that merely uses Bun as its package
            # manager is not a worker, so `fe_out` wins.
            be_out = {
                "framework": "bun",
                "provider": "bun",
                "adapter": None,
                "language": "bun",
                "root": rel_dir,
                "role": "worker",
                "oumv_supported": False,
                "status": "planned",
            }

        if isinstance(pkg_data.get("workspaces"), (list, dict)):
            managers.append("workspaces")
    except Exception as _ts_exc:
        _ts_record_swallowed('retrofit', _ts_exc)
    return fe_out, be_out, managers


def _iter_monorepo_package_dirs(workspace_dir: str) -> List[str]:
    """Returns shallow package subdirectories (depth <= 2) for monorepo stack discovery."""
    from tokensafe.repo_layout import DEFAULT_IGNORED_DIRS

    skip = DEFAULT_IGNORED_DIRS | frozenset({".tokensafe"})
    candidates: List[str] = []
    container_names = {"apps", "packages", "services", "frontend", "web", "client", "ui", "backend", "api", "server", "go", "python"}
    try:
        for entry in sorted(os.listdir(workspace_dir)):
            if entry in skip or entry.startswith("."):
                continue
            full = os.path.join(workspace_dir, entry)
            if not os.path.isdir(full):
                continue
            if entry in container_names or os.path.isfile(os.path.join(full, "package.json")) or os.path.isfile(os.path.join(full, "go.mod")) or os.path.isfile(os.path.join(full, "pyproject.toml")):
                candidates.append(full)
                if entry in ("apps", "packages", "services"):
                    try:
                        for sub in sorted(os.listdir(full)):
                            if sub in skip or sub.startswith("."):
                                continue
                            sub_full = os.path.join(full, sub)
                            if os.path.isdir(sub_full):
                                candidates.append(sub_full)
                    except OSError:
                        pass
    except OSError:
        pass
    return candidates


_CSPROJ_SKIP_DIRS = frozenset({
    "node_modules", ".git", "bin", "obj", "dist", "build", "target", "vendor",
    "venv", "env", "__pycache__", "coverage", ".next", ".nuxt", ".svelte-kit",
    ".turbo", ".gradle", "Pods", "DerivedData", "TestResults",
})


def _iter_csproj(root: str, max_depth: int = 6):
    """Finds .csproj files without descending into package/build trees.

    The previous ``glob(..., recursive=True)`` walked ``node_modules`` and
    ``.git`` inside every monorepo subdirectory; on a large checkout that alone
    cost seconds of CPU per stack detection.
    """
    root = os.path.abspath(root)
    for current, dirs, files in os.walk(root, topdown=True):
        rel = os.path.relpath(current, root)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth >= max_depth:
            dirs[:] = []
        else:
            dirs[:] = [name for name in dirs
                       if name not in _CSPROJ_SKIP_DIRS and not name.startswith(".")]
        for name in files:
            if name.endswith(".csproj"):
                yield os.path.join(current, name)


def detect_project_stack(workspace_dir: str) -> Dict[str, Any]:
    """Inspects workspace and monorepo manifests to detect frontend and backend frameworks."""
    stack: Dict[str, Any] = {
        "workspace": workspace_dir,
        "frontend": None,
        "backend": None,
        "package_managers": [],
        "detected_files": [],
        "packages": [],
    }

    def _add_detected(rel_path: str) -> None:
        if rel_path not in stack["detected_files"]:
            stack["detected_files"].append(rel_path)

    def _add_package(entry: Dict[str, Any]) -> None:
        """Adds a package once: the same manifest is reachable from the root scan
        (e.g. python/pyproject.toml) and from monorepo discovery."""
        key = (entry.get("role"), entry.get("path"), entry.get("framework"))
        for existing in stack["packages"]:
            if (existing.get("role"), existing.get("path"), existing.get("framework")) == key:
                return
        stack["packages"].append(entry)

    def _scan_dir(target_dir: str):
        rel = os.path.relpath(target_dir, workspace_dir) or "."
        pkg_json_path = os.path.join(target_dir, "package.json")
        if os.path.isfile(pkg_json_path):
            _add_detected(os.path.relpath(pkg_json_path, workspace_dir))
            fe_info, be_info, pkg_managers = _detect_package_json_entry(pkg_json_path, rel_dir=rel)
            for manager in pkg_managers:
                if manager not in stack["package_managers"]:
                    stack["package_managers"].append(manager)
            if fe_info and fe_info.get("role") == "library":
                _add_package({
                    "role": "library",
                    "path": rel,
                    "framework": fe_info["framework"],
                    "provider": fe_info["provider"],
                    "adapter": None,
                    "oumvSupported": False,
                    "status": "library",
                    "reason": "publishable library (exports/types/bin, no app entry): no page to observe",
                })
            elif fe_info:
                if not stack["frontend"]:
                    stack["frontend"] = fe_info
                _add_package({
                    "role": "frontend",
                    "path": rel,
                    "framework": fe_info["framework"],
                    "provider": fe_info["provider"],
                    "adapter": fe_info["adapter"],
                    "vite": fe_info.get("vite", False),
                    "oumvSupported": bool(fe_info.get("oumv_supported", True)),
                    "status": fe_info.get("status", "ready"),
                })
            if be_info:
                role = be_info.get("role") or "backend"
                if role == "backend" and not stack["backend"]:
                    stack["backend"] = be_info
                entry = {
                    "role": role,
                    "path": rel,
                    "framework": be_info["framework"],
                    "provider": be_info["provider"],
                    "adapter": be_info["adapter"],
                    "oumvSupported": bool(be_info.get("oumv_supported", False)),
                    "status": be_info.get("status", "planned"),
                }
                if not entry["oumvSupported"]:
                    entry["reason"] = f"no OUMV adapter for {be_info['framework']} yet"
                _add_package(entry)
            if not fe_info and not be_info:
                # Every manifest that was detected must also be accounted for: a
                # package missing from `packages` reads as "not there", not "unsupported".
                _add_package({
                    "role": "package",
                    "path": rel,
                    "framework": "node",
                    "provider": "node",
                    "adapter": None,
                    "oumvSupported": False,
                    "status": "unsupported",
                    "reason": "manifest present, but no supported frontend/backend framework was detected",
                })

        # Go Backend detection
        go_mod_path = os.path.join(target_dir, "go.mod")
        if rel == "." and not os.path.isfile(go_mod_path) and os.path.isfile(os.path.join(target_dir, "go", "go.mod")):
            go_mod_path = os.path.join(target_dir, "go", "go.mod")
        if os.path.isfile(go_mod_path):
            rel_mod = os.path.relpath(go_mod_path, workspace_dir)
            _add_detected(rel_mod)
            if "go" not in stack["package_managers"]:
                stack["package_managers"].append("go")
            framework = "net/http"
            supported = True
            status = "manual"
            note = (
                "net/http needs the stdhttp adapter's mux: replace http.NewServeMux() "
                "with oumvstdhttp.NewServeMux(rt) and mount the RPC path; "
                "`tokensafe inject --status` prints the recipe"
            )
            try:
                with open(go_mod_path, "r", encoding="utf-8") as f:
                    content = f.read()
                if "github.com/gin-gonic/gin" in content:
                    framework, status, note = "gin", "ready", None
                elif "github.com/go-chi/chi" in content:
                    framework, status, note = "chi", "ready", None
                elif "github.com/labstack/echo" in content:
                    framework, supported, status = "echo", False, "planned"
                    note = "no Echo adapter yet"
            except Exception as _ts_exc:
                _ts_record_swallowed('retrofit', _ts_exc)
            go_entry = {
                "framework": framework,
                "provider": "go",
                "adapter": "tokensafe-backend/go",
                "language": "go",
                "root": os.path.dirname(rel_mod) or ".",
                "oumv_supported": supported,
                "status": status,
            }
            if note:
                go_entry["note"] = note
            if not stack["backend"] or not stack["backend"].get("oumv_supported", False):
                stack["backend"] = go_entry
            package_entry = {
                "role": "backend",
                "path": go_entry["root"],
                "framework": framework,
                "provider": "go",
                "adapter": "tokensafe-backend/go",
                "oumvSupported": supported,
                "status": status,
            }
            if note:
                package_entry["reason"] = note
            _add_package(package_entry)

        # Python Backend detection
        py_files = [
            os.path.join(target_dir, "pyproject.toml"),
            os.path.join(target_dir, "requirements.txt"),
        ]
        if rel == ".":
            py_files.insert(1, os.path.join(target_dir, "python", "pyproject.toml"))
        for pf in py_files:
            if os.path.isfile(pf):
                rel_pf = os.path.relpath(pf, workspace_dir)
                _add_detected(rel_pf)
                if "pip/python" not in stack["package_managers"]:
                    stack["package_managers"].append("pip/python")
                try:
                    with open(pf, "r", encoding="utf-8") as f:
                        c = f.read().lower()
                    framework = "python"
                    if "fastapi" in c:
                        framework = "fastapi"
                    elif "django" in c:
                        framework = "django"
                    elif "flask" in c:
                        framework = "flask"
                    elif "starlette" in c:
                        framework = "starlette"
                    # Flask/Django are certified WSGI adapters (65/65, L3 in
                    # tokensafe-backend), but they mount explicitly — `tokensafe
                    # inject` cannot patch a WSGI host, so their status is manual.
                    supported = framework in ("fastapi", "starlette", "flask", "django")
                    py_entry = {
                        "framework": framework,
                        "provider": "fastapi" if framework == "fastapi" else "python",
                        "adapter": ("tokensafe-backend/starlette" if framework == "starlette"
                                    else "tokensafe-backend/python"),
                        "language": "python",
                        "root": os.path.dirname(rel_pf) or ".",
                        "oumv_supported": supported,
                        "status": ("ready" if framework in ("fastapi", "starlette")
                                   else ("manual" if supported else "planned")),
                    }
                    # A supported Python backend outranks an unsupported Node one,
                    # mirroring the Go precedence rule above.
                    if not stack["backend"] or not stack["backend"].get("oumv_supported", False):
                        stack["backend"] = py_entry
                    _add_package({
                        "role": "backend",
                        "path": py_entry["root"],
                        "framework": framework,
                        "provider": py_entry["provider"],
                        "adapter": py_entry["adapter"],
                        "oumvSupported": supported,
                        "status": py_entry["status"],
                    })
                except Exception as _ts_exc:
                    _ts_record_swallowed('retrofit', _ts_exc)
                break

        # Spring (JDK-only sidecar) and PHP (Laravel/Symfony sidecar) detection.
        # Both are source-level adapters: nothing is written into the project.
        for java_manifest in ("pom.xml", "build.gradle", "build.gradle.kts"):
            java_path = os.path.join(target_dir, java_manifest)
            if not os.path.isfile(java_path):
                continue
            try:
                with open(java_path, "r", encoding="utf-8", errors="replace") as f:
                    java_content = f.read().lower()
            except Exception as _ts_exc:
                _ts_record_swallowed('retrofit', _ts_exc)
                continue
            if "spring-boot" in java_content or "org.springframework" in java_content:
                _add_detected(os.path.relpath(java_path, workspace_dir))
                sidecar = {
                    "framework": "spring",
                    "provider": "spring",
                    "adapter": "tokensafe-backend/java",
                    "language": "java",
                    "root": os.path.dirname(os.path.relpath(java_path, workspace_dir)) or ".",
                    "oumv_supported": True,
                    "status": "ready",
                }
                if not stack["backend"] or not stack["backend"].get("oumv_supported", False):
                    stack["backend"] = sidecar
                _add_package({
                    "role": "backend",
                    "path": sidecar["root"],
                    "framework": "spring",
                    "provider": "spring",
                    "adapter": "tokensafe-backend/java",
                    "oumvSupported": True,
                    "status": "ready",
                })
                break

        # ASP.NET Core detection: Microsoft.NET.Sdk.Web or the ASP.NET Core
        # framework reference in a csproj.
        for csproj in _iter_csproj(target_dir):
            if any(part in ("bin", "obj", "node_modules") for part in Path(csproj).parts):
                continue
            try:
                with open(csproj, "r", encoding="utf-8", errors="replace") as f:
                    csproj_content = f.read()
            except Exception as _ts_exc:
                _ts_record_swallowed('retrofit', _ts_exc)
                continue
            if "Microsoft.NET.Sdk.Web" not in csproj_content and "Microsoft.AspNetCore.App" not in csproj_content:
                continue
            rel_csproj = os.path.relpath(csproj, workspace_dir)
            _add_detected(rel_csproj)
            if "nuget/dotnet" not in stack["package_managers"]:
                stack["package_managers"].append("nuget/dotnet")
            dotnet_entry = {
                "framework": "aspnetcore",
                "provider": "dotnet",
                "adapter": "tokensafe-backend/dotnet",
                "language": "csharp",
                "root": os.path.dirname(rel_csproj) or ".",
                "oumv_supported": True,
                "status": "ready",
            }
            if not stack["backend"] or not stack["backend"].get("oumv_supported", False):
                stack["backend"] = dotnet_entry
            _add_package({
                "role": "backend",
                "path": dotnet_entry["root"],
                "framework": "aspnetcore",
                "provider": "dotnet",
                "adapter": "tokensafe-backend/dotnet",
                "oumvSupported": True,
                "status": "ready",
            })
            break

        composer_path = os.path.join(target_dir, "composer.json")
        if os.path.isfile(composer_path):
            try:
                with open(composer_path, "r", encoding="utf-8") as f:
                    composer = json.load(f)
                requires = {**(composer.get("require") or {}), **(composer.get("require-dev") or {})}
            except Exception:
                requires = {}
            php_framework = (
                "laravel"
                if any(str(name).startswith("laravel/") for name in requires)
                else ("symfony" if any(str(name).startswith("symfony/") for name in requires) else None)
            )
            if php_framework:
                _add_detected("composer.json")
                sidecar = {
                    "framework": php_framework,
                    "provider": "php",
                    "adapter": "tokensafe-backend/php",
                    "language": "php",
                    "root": ".",
                    "oumv_supported": True,
                    "status": "ready",
                }
                if not stack["backend"] or not stack["backend"].get("oumv_supported", False):
                    stack["backend"] = sidecar
                _add_package({
                    "role": "backend",
                    "path": ".",
                    "framework": php_framework,
                    "provider": "php",
                    "adapter": "tokensafe-backend/php",
                    "oumvSupported": True,
                    "status": "ready",
                })

    _scan_dir(workspace_dir)
    if os.path.isfile(os.path.join(workspace_dir, "pnpm-workspace.yaml")):
        _add_detected("pnpm-workspace.yaml")

    for lock, pm in [("pnpm-lock.yaml", "pnpm"), ("bun.lockb", "bun"), ("bun.lock", "bun"), ("yarn.lock", "yarn"), ("package-lock.json", "npm")]:
        if os.path.isfile(os.path.join(workspace_dir, lock)):
            if pm not in stack["package_managers"]:
                stack["package_managers"].append(pm)
            if lock not in stack["detected_files"]:
                stack["detected_files"].append(lock)

    for sub_dir in _iter_monorepo_package_dirs(workspace_dir):
        _scan_dir(sub_dir)

    # Nested monorepo wrapper (e.g. workspace/monorepo/apps/*):
    if not stack.get("frontend") and not stack.get("backend"):
        try:
            child_dirs = sorted(
                os.path.join(workspace_dir, name)
                for name in os.listdir(workspace_dir)
                if not name.startswith(".")
                and name not in ("node_modules", "dist", "build", "graphify-out", "backups")
                and os.path.isdir(os.path.join(workspace_dir, name))
            )
        except OSError:
            child_dirs = []
        for child in child_dirs:
            has_nested_layout = any(
                os.path.isdir(os.path.join(child, d)) for d in ("apps", "packages", "services")
            )
            if has_nested_layout:
                for sub_dir in _iter_monorepo_package_dirs(child):
                    _scan_dir(sub_dir)

    return stack


def generate_config(
    workspace_dir: str,
    stack: Optional[Dict[str, Any]] = None,
    dry_run: bool = False,
    force: bool = False,
) -> Tuple[Dict[str, Any], str, bool]:
    """
    Generates non-destructive, idempotent .tokensafe/oumv.json manifest.
    Default mutation policy is enabled out-of-the-box (mutate: true).
    """
    detected = stack or detect_project_stack(workspace_dir)
    target_dir = os.path.join(workspace_dir, ".tokensafe")
    target_file = os.path.join(target_dir, "oumv.json")

    profiles = []
    adapters: Dict[str, Any] = {}

    if detected.get("frontend"):
        fe = detected["frontend"]
        profiles.append("frontend")
        adapters["frontend"] = {
            "provider": fe.get("provider", "react"),
            "framework": fe.get("framework", "react"),
            "mode": "hybrid",
        }

    if detected.get("backend"):
        be = detected["backend"]
        profiles.append("backend")
        adapters["backend"] = {
            "provider": be.get("provider", "go"),
            "framework": be.get("framework", "go"),
            "mode": "hybrid",
        }

    project_name = os.path.basename(os.path.abspath(workspace_dir))
    config: Dict[str, Any] = {
        "version": 1,
        "project": {
            "name": project_name,
        },
        "oumv": {
            "enabled": True,
            "profiles": profiles,
        },
        "adapters": adapters,
        "permissions": {
            "observe": True,
            "mutate": True,
            "productionRuntime": False,
        },
    }

    # Seed the project's own build/test commands once, so every adapter runs
    # what the project declared instead of a language-default tool. Only
    # resolved (declared) commands are written; nothing is invented.
    try:
        from tokensafe.project_commands import BUILD, TEST, resolve as resolve_project_command

        commands = {}
        for kind in (BUILD, TEST):
            resolved = resolve_project_command(workspace_dir, kind)
            if resolved.argv:
                commands[kind] = resolved.argv
        if commands:
            config["commands"] = commands
    except Exception as _ts_exc:
        _ts_record_swallowed('retrofit', _ts_exc)

    if os.path.isfile(target_file) and not force:
        try:
            with open(target_file, "r", encoding="utf-8") as f:
                existing = json.load(f)
            return existing, target_file, False
        except ValueError as exc:
            # This is the user's policy file (`permissions`): replacing it with the
            # defaults would switch on what it may have denied.
            config["_skipped_reason"] = f".tokensafe/oumv.json is not valid JSON ({exc}); fix it or pass force"
            return config, "", False
        except OSError as _ts_exc:
            _ts_record_swallowed('retrofit', _ts_exc)

    # An unknown stack must not get a manifest claiming two profiles it does
    # not have: `.tokensafe/oumv.json` is a fact about detected adapters.
    if not profiles:
        config["_skipped_reason"] = "no OUMV profile detected"
        return config, "", False

    if not dry_run:
        os.makedirs(target_dir, exist_ok=True)
        with open(target_file, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
        # The manifest must never show up as an untracked change: ignore it via
        # .git/info/exclude (local-only) instead of editing the tracked .gitignore.
        try:
            from tokensafe.paths import ensure_local_git_exclude
            ensure_local_git_exclude(workspace_dir)
        except Exception as _ts_exc:
            _ts_record_swallowed('retrofit', _ts_exc)

    return config, target_file, True


def get_adapters_catalog() -> List[Dict[str, Any]]:
    """Lists available OUMV adapters in the consolidated architecture.

    Each entry follows the language-neutral OUMV Adapter Contract
    (agent-oumv/schemas/adapter.json): identity, technology/package,
    profiles, and baseline capabilities with constraints.
    """
    return [
        {
            "id": "frontend/react",
            "name": "React Adapter (Zustand, Redux, Context, useReducer)",
            "profile": "frontend",
            "profiles": ["frontend"],
            "repo": "tokensafe-ui",
            "mode": "hybrid",
            "status": "ready",
            "description": "Progressive AST component discovery + runtime action/state inspection",
            "technology": {
                "language": "typescript",
                "framework": "react",
                "package": {"manager": "npm", "name": "tokensafe-ui", "install": "npm install tokensafe-ui"},
            },
            "capabilities": [
                {"name": "observe.resources", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "observe.runtime_state", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "understand.impact", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": False, "requiresPermission": "permissions.mutate != false"}},
                {"name": "verify.runtime_behavior", "constraints": {"readOnly": True, "developmentOnly": True}},
            ],
        },
        {
            "id": "frontend/solid",
            "name": "Solid + Vite Adapter (signals, owner-tree discovery)",
            "profile": "frontend",
            "profiles": ["frontend"],
            "repo": "tokensafe-ui",
            "mode": "hybrid",
            "status": "ready",
            "description": "Solid has no DOM-attached component registry, so the bridge reads the dev build's owner tree (DEV.hooks.afterCreateOwner) and strips vite-plugin-solid's [solid-refresh] prefix; the in-page bridge is generated by the shared bridge-core module. Browser-certified 50/50 Level 3 on fixtures v19, including the three browserCases (agent-dom/certification/solid-vite-browser.json).",
            "technology": {
                "language": "typescript",
                "framework": "solidjs",
                "package": {"manager": "npm", "name": "tokensafe-ui", "install": "npm install -D tokensafe-ui @tokensafe-ui/vite"},
            },
            "capabilities": [
                {"name": "observe.resources", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "understand.causality", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "mutate.multiFile", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "mutate.preview", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "verify.runtime_behavior", "constraints": {"readOnly": True, "developmentOnly": True}},
            ],
        },
        {
            "id": "frontend/angular",
            "name": "Angular + Vite Adapter (window.ng discovery, @Component scanner)",
            "profile": "frontend",
            "profiles": ["frontend"],
            "repo": "tokensafe-ui",
            "mode": "hybrid",
            "status": "ready",
            "description": "Angular components are decorated classes: the bridge walks the DOM and asks the dev build's window.ng for the owning component (getComponent/getOwningComponent, inputs from getDirectiveMetadata), and a static @Component scanner supplies file and class ranges. Served by the Vite dev server with @analogjs/vite-plugin-angular 3.x; the Angular CLI dev server is out of scope. Browser-certified 50/50 Level 3 on fixtures v19, read-only 27/27 (agent-dom/certification/angular-vite-browser.json).",
            "technology": {
                "language": "typescript",
                "framework": "angular",
                "package": {"manager": "npm", "name": "tokensafe-ui", "install": "npm install -D tokensafe-ui"},
            },
            "capabilities": [
                {"name": "observe.resources", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "understand.causality", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "mutate.multiFile", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "mutate.preview", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "verify.runtime_behavior", "constraints": {"readOnly": True, "developmentOnly": True}},
            ],
        },
        {
            "id": "frontend/vue",
            "name": "Vue 3 Adapter (Composition API, Pinia)",
            "profile": "frontend",
            "profiles": ["frontend"],
            "repo": "tokensafe-ui",
            "mode": "hybrid",
            "status": "ready",
            "description": "Vue 3 runtime adapter: tokensafe-ui() mounts /__oumv/rpc in the Vite dev server without touching the repo, reads the app instance through the bridge and is certified Level 3 in a real browser (agent-dom/certification/vue-vite-browser.json)",
            "technology": {
                "language": "typescript",
                "framework": "vue",
                "package": {"manager": "npm", "name": "tokensafe-ui", "install": "npm install -D tokensafe-ui"},
            },
            "capabilities": [
                {"name": "observe.resources", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "observe.runtime_state", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": False, "requiresPermission": "permissions.mutate != false"}},
            ],
        },
        {
            "id": "backend/go",
            "name": "Go Backend Adapter (Gin, Chi, net/http)",
            "profile": "backend",
            "profiles": ["backend"],
            "repo": "tokensafe-backend/go",
            "mode": "hybrid",
            "status": "ready",
            "description": "Go AST pre-flight compiler guard + optional database/sql sandbox: verify.sandboxRollback runs the request in one transaction and rolls it back (opt-in via SetDBSandbox)",
            "technology": {
                "language": "go",
                "framework": "gin/chi/net-http",
                "package": {
                    "manager": "go",
                    "name": "github.com/tokensafe-dev/tokensafe-backend/go",
                    "install": "go get github.com/tokensafe-dev/tokensafe-backend/go",
                },
            },
            "capabilities": [
                {"name": "observe.resources", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "observe.runtime_state", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "understand.causality", "constraints": {"readOnly": True, "developmentOnly": False, "limitations": ["requires observed request traces (TraceHandler or oumv/verify)"]}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": False, "requiresPermission": "permissions.mutate != false"}},
                {"name": "verify.runtime_behavior", "constraints": {"readOnly": True, "developmentOnly": False}},
            ],
        },
        {
            "id": "backend/fastapi",
            "name": "Python FastAPI Adapter (Starlette, Pydantic)",
            "profile": "backend",
            "profiles": ["backend"],
            "repo": "tokensafe-backend/python",
            "mode": "hybrid",
            "status": "ready",
            "description": "FastAPI automatic route & schema introspection + SQLAlchemy sandbox: verify.sandboxRollback needs a SQLAlchemy engine and an app that honours X-TokenSafe-Dry-Run; otherwise the result says not_applicable/unverified",
            "technology": {
                "language": "python",
                "framework": "fastapi",
                "package": {"manager": "pip", "name": "tokensafe-backend-python", "install": 'pip install "tokensafe-backend-python @ git+https://github.com/tokensafe-dev/tokensafe-backend.git#subdirectory=python"'},
            },
            "capabilities": [
                {"name": "observe.resources", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "understand.causality", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": False, "requiresPermission": "permissions.mutate != false"}},
                {"name": "verify.runtime_behavior", "constraints": {"readOnly": True, "developmentOnly": False}},
            ],
        },
        {
            "id": "backend/starlette",
            "name": "Python Starlette Adapter (plain ASGI)",
            "profile": "backend",
            "profiles": ["backend"],
            "repo": "tokensafe-backend/python",
            "mode": "hybrid",
            "status": "ready",
            "description": "Duck-typed Starlette binding: introspects Route/WebSocketRoute, serves HTTP/SSE/WebSocket from the same runtime as the FastAPI adapter, discovers a DB engine from app.state. Certified Level 3 50/50 over HTTP, 51/51 over WS and 54/54 over SSE on fixtures v19; the read-only profile certifies 29/29.",
            "technology": {
                "language": "python",
                "framework": "starlette",
                "package": {"manager": "pip", "name": "tokensafe-backend-python", "install": 'pip install "tokensafe-backend-python @ git+https://github.com/tokensafe-dev/tokensafe-backend.git#subdirectory=python"'},
            },
            "capabilities": [
                {"name": "observe.resources", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "understand.causality", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": False, "requiresPermission": "permissions.mutate != false"}},
                {"name": "verify.runtime_behavior", "constraints": {"readOnly": True, "developmentOnly": False}},
            ],
        },
        {
            "id": "backend/flask",
            "name": "Python Flask Adapter (WSGI)",
            "profile": "backend",
            "profiles": ["backend"],
            "repo": "tokensafe-backend/python",
            "mode": "hybrid",
            "status": "ready",
            "description": "WSGI binding: wraps app.wsgi_app with POST /__oumv/rpc, discovers app.url_map routes, dispatches verify through the Flask test client and adopts a Flask-SQLAlchemy engine. HTTP only (no server-push channel). Certified Level 3 50/50 on fixtures v19; the read-only profile certifies 29/29 and the query policy 50/50.",
            "technology": {
                "language": "python",
                "framework": "flask",
                "package": {"manager": "pip", "name": "tokensafe-backend-python", "install": 'pip install "tokensafe-backend-python[flask] @ git+https://github.com/tokensafe-dev/tokensafe-backend.git#subdirectory=python"'},
            },
            "capabilities": [
                {"name": "observe.resources", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": False, "requiresPermission": "permissions.mutate != false"}},
                {"name": "verify.runtime_behavior", "constraints": {"readOnly": True, "developmentOnly": False}},
            ],
        },
        {
            "id": "backend/django",
            "name": "Python Django Adapter (WSGI)",
            "profile": "backend",
            "profiles": ["backend"],
            "repo": "tokensafe-backend/python",
            "mode": "hybrid",
            "status": "ready",
            "description": "WSGI binding: wraps the Django WSGI application, walks get_resolver() for routes (GET/POST unless the view restricts them), dispatches verify through django.test.Client, and takes an explicitly passed SQLAlchemy engine. HTTP only (no server-push channel). Certified Level 3 50/50 on fixtures v19; the read-only profile certifies 29/29 and the query policy 50/50.",
            "technology": {
                "language": "python",
                "framework": "django",
                "package": {"manager": "pip", "name": "tokensafe-backend-python", "install": 'pip install "tokensafe-backend-python[django] @ git+https://github.com/tokensafe-dev/tokensafe-backend.git#subdirectory=python"'},
            },
            "capabilities": [
                {"name": "observe.resources", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": False, "requiresPermission": "permissions.mutate != false"}},
                {"name": "verify.runtime_behavior", "constraints": {"readOnly": True, "developmentOnly": False}},
            ],
        },
        {
            "id": "backend/node",
            "name": "Node.js Backend Adapter (Express, Fastify)",
            "profile": "backend",
            "profiles": ["backend"],
            "repo": "tokensafe-backend/node",
            "mode": "hybrid",
            "status": "ready",
            "description": "Express/Fastify runtime: route reflection, OCC source edits, loopback verify, SSE/WS (certified Level 3)",
            "technology": {
                "language": "typescript",
                "framework": "express | fastify",
                "package": {"manager": "npm", "name": "tokensafe-backend-node", "install": f"npm install tokensafe-backend-node@{BACKEND_NPM_VERSION}"},
            },
            "capabilities": [
                {"name": "observe.pulse", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "observe.surface", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "observe.contract", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "observe.source", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "observe.traces", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "understand.impact", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "understand.causality", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "verify.behavior", "constraints": {"readOnly": True, "developmentOnly": True}},
            ],
        },
        {
            "id": "backend/elysia",
            "name": "Elysia Adapter for Bun (HTTP + SSE + WebSocket)",
            "profile": "backend",
            "profiles": ["backend"],
            "repo": "tokensafe-backend/node",
            "mode": "hybrid",
            "status": "ready",
            "description": "Elysia plugin on Bun: the runtime mounts as a Web Request/Response binding, the route table is read from the composed app, verify dispatches through app.handle, and read-only mode registers no mutating method (certified Level 3: HTTP 51/51, SSE 52/52, WS 49/49)",
            "technology": {
                "language": "typescript",
                "framework": "elysia (bun)",
                "package": {"manager": "bun", "name": "tokensafe-backend-node", "install": f"bun add tokensafe-backend-node@{BACKEND_NPM_VERSION}"},
            },
            "capabilities": [
                {"name": "observe.pulse", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "observe.surface", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "observe.contract", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "observe.source", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "observe.traces", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "understand.impact", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "understand.causality", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "verify.behavior", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "verify.sandboxRollback", "constraints": {"readOnly": True, "developmentOnly": True, "limitations": ["the adopter supplies sandbox.db.run (e.g. bun:sqlite)"]}},
                {"name": "index.symbols", "constraints": {"readOnly": True, "developmentOnly": True}},
            ],
        },
        {
            "id": "backend/next",
            "name": "Next.js App Router Adapter (Route Handler + browser bridge)",
            "profile": "backend",
            "profiles": ["backend"],
            "repo": "tokensafe-backend/node",
            "mode": "hybrid",
            "status": "ready",
            "description": "App Router Route Handler (app/api/tokensafe/route.ts) serving JSON-RPC + SSE over the Node runtime, plus the spec §7.4 browser bridge: api/tokensafe/bridge/route.ts and instrumentation-client.ts register the live page, so observe L0-L2/L4 read client components and verify dispatches DOM actions with surfaceDiff. Route surface read from app/**/route.{ts,tsx,js,jsx}; server verify dispatched through an adopter-supplied Web handler (certified Level 3, fixtures v15)",
            "technology": {
                "language": "typescript",
                "framework": "next (app router)",
                "package": {"manager": "npm", "name": "tokensafe-backend-node", "install": f"npm install --save-dev tokensafe-backend-node@{BACKEND_NPM_VERSION}"},
            },
            "capabilities": [
                {"name": "observe.pulse", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "observe.surface", "constraints": {"readOnly": True, "developmentOnly": True, "note": "app/**/route.* scan; with a page attached L1 also lists the interactive surface"}},
                {"name": "observe.contract", "constraints": {"readOnly": True, "developmentOnly": True, "note": "L2 components come from the attached page's snapshot"}},
                {"name": "observe.source", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "observe.traces", "constraints": {"readOnly": True, "developmentOnly": True, "note": "server traces require verifyFetch wiring; with the bridge, L4 also carries browser traces"}},
                {"name": "understand.impact", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "understand.causality", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "verify.behavior", "constraints": {"readOnly": True, "developmentOnly": True, "note": "requires verifyFetch wiring for request targets"}},
                {"name": "verify.surfaceDiff", "constraints": {"readOnly": True, "developmentOnly": True, "limitations": ["emitted only when the verify ran against the attached page"]}},
                {"name": "mutate.ephemeralDispatch", "constraints": {"readOnly": True, "developmentOnly": True, "limitations": ["requires the bridge route + instrumentation-client (Next >= 15.3)", "dispatch writes no files and consumes no OCC token"]}},
            ],
        },
        {
            "id": "backend/aspnetcore",
            "name": "ASP.NET Core Adapter (minimal APIs, MVC controllers, EF Core)",
            "profile": "backend",
            "profiles": ["backend"],
            "repo": "tokensafe-backend/dotnet",
            "mode": "hybrid",
            "status": "ready",
            "description": f"In-process endpoint dispatch for minimal APIs and controllers, Roslyn syntax pre-flight, the full wire {BACKEND_WIRE_VERSION} surface (previewEdit, index, query, build, cancel), and verify.sandboxRollback that rolls every auto-discovered EF Core DbContext back",
            "technology": {
                "language": "csharp",
                "framework": "aspnetcore",
                "package": {
                    "manager": "nuget",
                    "name": "TokenSafe.Oumv.AspNetCore",
                    "install": "dotnet add package TokenSafe.Oumv.AspNetCore",
                },
            },
            "capabilities": [
                {"name": "observe.resources", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "observe.runtime_state", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "understand.causality", "constraints": {"readOnly": True, "developmentOnly": False, "limitations": ["requires observed request traces (UseTokensafe middleware or oumv/verify)"]}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": False, "requiresPermission": "permissions.mutate != false"}},
                {"name": "mutate.preview", "constraints": {"readOnly": True, "developmentOnly": True, "requiresPermission": "permissions.mutate != false", "limitations": ["dry run of applyEdit's guard chain; nothing is written"]}},
                {"name": "index.symbols", "constraints": {"readOnly": True, "developmentOnly": True}},
                {"name": "observe.query", "constraints": {"readOnly": True, "developmentOnly": True, "limitations": ["read-only SQL over the discovered DbContext; writes answer -32003"]}},
                {"name": "verify.build", "constraints": {"readOnly": True, "developmentOnly": True, "limitations": ["OumvOptions.BuildCommand or params.command; honest skipped without one"]}},
                {"name": "sessions.cancel", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "verify.runtime_behavior", "constraints": {"readOnly": True, "developmentOnly": False}},
            ],
        },
        {
            "id": "backend/spring",
            "name": "Spring Boot Adapter (JDK-only sidecar)",
            "profile": "backend",
            "profiles": ["backend"],
            "repo": "tokensafe-backend/java",
            "mode": "sidecar",
            "status": "ready",
            "description": "Single-file JDK sidecar: scans @RestController mappings statically, serves HTTP and stdio, applies OCC edits (single or 1..16-file atomic batch), previews without writing, searches symbols, runs a real build/verify command and negotiates session TTL/cancel/idempotency. Wire 1.6.0. Certified Level 3 45/45 with --app-url: verify dispatches to the running Spring app and the real responses become L4 traces (without --app-url it answers L4 with -32006 and attains Level 2); the read-only profile certifies 26/26.",
            "technology": {
                "language": "java",
                "framework": "spring",
                "package": {
                    "manager": "binary",
                    "name": "OumvSpring.java",
                    "install": "tokensafe inject apply (caches the sidecar in ~/.tokensafe/sidecars)",
                },
            },
            "capabilities": [
                {"name": "observe.resources", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "observe.runtime_state", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "observe.traces", "constraints": {"readOnly": True, "developmentOnly": False, "requiresConfig": "TOKENSAFE_OUMV_APP_URL (verify dispatches to the running app; without it L4 is -32006)"}},
                {"name": "understand.impact", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "understand.causality", "constraints": {"readOnly": True, "developmentOnly": False, "requiresConfig": "TOKENSAFE_OUMV_APP_URL"}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": False, "requiresPermission": "permissions.mutate != false"}},
                {"name": "mutate.multiFile", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "mutate.preview", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "index.symbols", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "sessions.ttlSeconds", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "sessions.cancel", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "sessions.idempotency", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "verify.behavior", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "verify.build", "constraints": {"readOnly": False, "developmentOnly": True}},
            ],
        },
        {
            "id": "backend/php",
            "name": "Laravel / Symfony Adapter (PHP sidecar)",
            "profile": "backend",
            "profiles": ["backend"],
            "repo": "tokensafe-backend/php",
            "mode": "sidecar",
            "status": "ready",
            "description": "Dependency-free PHP sidecar: Laravel Route:: and Symfony #[Route] discovery, token_get_all handler ranges, php -l pre-flight, OCC edits (single or 1..16-file atomic batch), preview, symbol index, build command and session TTL/cancel/idempotency. Wire 1.6.0. Certified Level 3 45/45 with --app-url: verify dispatches to the running Laravel app and the real responses become L4 traces (without --app-url it answers L4 with -32006); the read-only profile certifies 26/26.",
            "technology": {
                "language": "php",
                "framework": "laravel | symfony",
                "package": {
                    "manager": "binary",
                    "name": "oumv-php",
                    "install": "tokensafe inject apply (caches the sidecar in ~/.tokensafe/sidecars)",
                },
            },
            "capabilities": [
                {"name": "observe.resources", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "observe.runtime_state", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "observe.traces", "constraints": {"readOnly": True, "developmentOnly": False, "requiresConfig": "TOKENSAFE_OUMV_APP_URL (verify dispatches to the running app; without it L4 is -32006)"}},
                {"name": "understand.impact", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "understand.causality", "constraints": {"readOnly": True, "developmentOnly": False, "requiresConfig": "TOKENSAFE_OUMV_APP_URL"}},
                {"name": "mutate.source", "constraints": {"readOnly": False, "developmentOnly": False, "requiresPermission": "permissions.mutate != false"}},
                {"name": "mutate.multiFile", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "mutate.preview", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "index.symbols", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "sessions.ttlSeconds", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "sessions.cancel", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "sessions.idempotency", "constraints": {"readOnly": False, "developmentOnly": True, "requiresPermission": "permissions.mutate != false"}},
                {"name": "verify.behavior", "constraints": {"readOnly": True, "developmentOnly": False}},
                {"name": "verify.build", "constraints": {"readOnly": False, "developmentOnly": True}},
            ],
        },
    ]


_NODE_ADAPTER_PACKAGE = "tokensafe-backend-node"
_UI_ADAPTER_PACKAGE = "tokensafe-ui"
_PYTHON_ADAPTER_DIST = "tokensafe-backend-python"
_PYTHON_ADAPTER_MODULE = "tokensafe_python"
_PYTHON_INSTALL_HINT = (
    'pip install "tokensafe-backend-python @ '
    'git+https://github.com/tokensafe-dev/tokensafe-backend.git#subdirectory=python"'
)
_NODE_PROVIDERS = ("node", "elysia", "bun")
_PYTHON_PROVIDERS = ("fastapi", "python")
_SIDECAR_PROVIDERS = ("spring", "php")


def _entry_dir(workspace_dir: str, entry: Dict[str, Any]) -> str:
    root = entry.get("root") or "."
    return os.path.normpath(os.path.join(os.path.abspath(workspace_dir), root))


def _rel_to(workspace_dir: str, path: str) -> str:
    try:
        return os.path.relpath(path, os.path.abspath(workspace_dir)).replace("\\", "/")
    except ValueError:
        return path


def _display_path(workspace_dir: str, path: str) -> str:
    """Workspace-relative when inside the workspace, absolute otherwise."""
    rel = _rel_to(workspace_dir, path)
    return path if rel.startswith("..") else rel


def _npm_presence(workspace_dir: str, pkg_dir: str, package: str, install_hint: str) -> Dict[str, Any]:
    """`node_modules/<package>` resolved the way Node does (walking up, so a
    hoisted monorepo install counts), else a declaration in the package.json."""
    curr = os.path.abspath(pkg_dir)
    while True:
        candidate = os.path.join(curr, "node_modules", package, "package.json")
        if os.path.isfile(candidate):
            return {"installed": True, "evidence": f"{_rel_to(workspace_dir, os.path.dirname(candidate))} installed"}
        parent = os.path.dirname(curr)
        if parent == curr:
            break
        curr = parent
    manifest = os.path.join(pkg_dir, "package.json")
    try:
        with open(manifest, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        for field in ("dependencies", "devDependencies"):
            if isinstance(data.get(field), dict) and package in data[field]:
                return {
                    "installed": True,
                    "evidence": f"{_rel_to(workspace_dir, manifest)} declares {package} in {field} "
                                f"(node_modules/{package} not found yet: run the package manager's install)",
                }
    except Exception as _ts_exc:
        _ts_record_swallowed('retrofit', _ts_exc)
    return {"installed": False, "evidence": f"node_modules/{package} missing (run: {install_hint})"}


def _normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _is_python_adapter_requirement(spec: str) -> bool:
    """A PEP 508 / pip requirement naming the TokenSafe Python adapter."""
    text = spec.strip()
    if not text or text.startswith("#"):
        return False
    if " #" in text:
        text = text.split(" #", 1)[0].strip()
    lowered = text.lower()
    if "tokensafe-backend" in lowered and "subdirectory=python" in lowered and (
        "git+" in lowered or "://" in lowered
    ):
        return True
    match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", text)
    return bool(match and _normalize_dist_name(match.group(1)) == _PYTHON_ADAPTER_DIST)


def _pyproject_requirements(path: str) -> List[str]:
    """Dependency strings of a pyproject (PEP 621, dependency groups, Poetry)."""
    with open(path, "rb") as fh:
        raw = fh.read()
    try:
        from tokensafe import toml_compat
        data = toml_compat.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        # No TOML parser (or a broken file): every quoted string is a candidate.
        found = re.findall(r"\"([^\"\n]+)\"|'([^'\n]+)'", raw.decode("utf-8", errors="replace"))
        return [a or b for a, b in found]
    out: List[str] = []
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    out.extend(str(d) for d in project.get("dependencies") or [] if isinstance(d, str))
    for group in (project.get("optional-dependencies") or {}).values():
        out.extend(str(d) for d in group or [] if isinstance(d, str))
    for group in (data.get("dependency-groups") or {}).values():
        out.extend(str(d) for d in group or [] if isinstance(d, str))
    poetry = ((data.get("tool") or {}).get("poetry") or {})
    poetry_tables = [poetry.get("dependencies"), poetry.get("dev-dependencies")]
    poetry_tables.extend((g or {}).get("dependencies") for g in (poetry.get("group") or {}).values() if isinstance(g, dict))
    for table in poetry_tables:
        if not isinstance(table, dict):
            continue
        for name, value in table.items():
            if isinstance(value, dict) and value.get("git"):
                out.append(f"{name} @ git+{value['git']}#subdirectory={value.get('subdirectory', '')}")
            else:
                out.append(str(name))
    return out


def _python_declared(workspace_dir: str, pkg_dir: str) -> Optional[str]:
    for name in ("requirements.txt", "requirements-dev.txt", "pyproject.toml"):
        path = os.path.join(pkg_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            if name.endswith(".toml"):
                specs = _pyproject_requirements(path)
            else:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    specs = fh.read().splitlines()
        except Exception as _ts_exc:
            _ts_record_swallowed('retrofit', _ts_exc)
            continue
        if any(_is_python_adapter_requirement(spec) for spec in specs):
            return f"{_rel_to(workspace_dir, path)} declares {_PYTHON_ADAPTER_DIST}"
    return None


def _project_interpreter(workspace_dir: str, pkg_dir: str) -> Optional[str]:
    """The project's own Python: a local venv first, then $VIRTUAL_ENV."""
    bins = (os.path.join("bin", "python"), os.path.join("Scripts", "python.exe"))
    roots: List[str] = []
    for base in (pkg_dir, os.path.abspath(workspace_dir)):
        for venv in (".venv", "venv"):
            roots.append(os.path.join(base, venv))
    if os.environ.get("VIRTUAL_ENV"):
        roots.append(os.environ["VIRTUAL_ENV"])
    for root in roots:
        for rel in bins:
            candidate = os.path.join(root, rel)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def _interpreter_can_import(python: str, module: str, timeout: float = 10.0) -> Optional[bool]:
    """True/False from a `find_spec` probe in `python`; None if the probe failed.

    10 s rather than 3: this spawns a real interpreter, and on a busy machine
    (several agents, cold filesystem, a venv that must build `site` on first
    run) the spawn alone can exceed a tight budget. A timeout was also
    indistinguishable from "the adapter is missing" further down, which turned a
    slow probe into a false "not installed" — and made the suite fail only when
    the machine happened to be loaded.
    """
    import subprocess
    code = (
        "import importlib.util, sys; "
        f"sys.exit(0 if importlib.util.find_spec({module!r}) else 3)"
    )
    try:
        proc = subprocess.run(
            [python, "-c", code],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=timeout, check=False,
        )
    except Exception:
        return None
    if proc.returncode == 0:
        return True
    if proc.returncode == 3:
        return False
    return None


def _tokensafe_interpreter_can_import(module: str) -> bool:
    try:
        import importlib.util
        return importlib.util.find_spec(module) is not None
    except Exception:
        return False


def _python_presence(workspace_dir: str, pkg_dir: str) -> Dict[str, Any]:
    declared = _python_declared(workspace_dir, pkg_dir)
    if declared:
        return {"installed": True, "evidence": declared}
    # Set when the project interpreter exists but the probe could not run: the
    # fallback answers about TokenSafe's own interpreter, so the evidence must
    # not imply it answered for the project's.
    unprobed = ""
    python = _project_interpreter(workspace_dir, pkg_dir)
    if python:
        found = _interpreter_can_import(python, _PYTHON_ADAPTER_MODULE)
        shown = _display_path(workspace_dir, python)
        if found:
            return {"installed": True, "evidence": f"{_PYTHON_ADAPTER_MODULE} importable in the project interpreter {shown}"}
        if found is False:
            return {
                "installed": False,
                "evidence": f"{_PYTHON_ADAPTER_MODULE} not importable in the project interpreter {shown} "
                            f"and not declared (run: {_PYTHON_INSTALL_HINT})",
            }
        unprobed = f"the project interpreter {shown} could not be probed (timed out); "
    if _tokensafe_interpreter_can_import(_PYTHON_ADAPTER_MODULE):
        return {
            "installed": True,
            "evidence": f"{unprobed}{_PYTHON_ADAPTER_MODULE} importable in TokenSafe's own interpreter only "
                        "(fallback: no project interpreter found; the app's may differ)",
        }
    return {
        "installed": False,
        "evidence": f"{unprobed}{_PYTHON_ADAPTER_DIST} not declared and no project interpreter can import "
                    f"{_PYTHON_ADAPTER_MODULE} (run: {_PYTHON_INSTALL_HINT})",
    }


def _go_presence(workspace_dir: str, pkg_dir: str) -> Dict[str, Any]:
    ws = os.path.abspath(workspace_dir)
    candidates = [os.path.join(pkg_dir, "go.mod"), os.path.join(ws, "go.mod"), os.path.join(ws, "go", "go.mod")]
    seen = set()
    for path in candidates:
        if path in seen:
            continue
        seen.add(path)
        try:
            if os.path.isfile(path):
                with open(path, encoding="utf-8", errors="replace") as fh:
                    if "tokensafe-backend/go" in fh.read():
                        return {"installed": True, "evidence": f"{_rel_to(ws, path)} requires tokensafe-backend/go"}
        except Exception as _ts_exc:
            _ts_record_swallowed('retrofit', _ts_exc)
    return {"installed": False, "evidence": "tokensafe-backend/go not in go.mod (run: go get github.com/tokensafe-dev/tokensafe-backend/go@vX.Y.Z)"}


def _sidecar_presence(workspace_dir: str, provider: str) -> Dict[str, Any]:
    """Spring/PHP adapters are sidecars: nothing is installed into the project."""
    kind = "java" if provider == "spring" else "php"
    run = None
    try:
        from tokensafe import auto_inject
        path, _note = auto_inject.sidecar_cached(provider)
        if path:
            run = auto_inject.sidecar_run_command(provider, path, os.path.abspath(workspace_dir))
    except Exception:
        run = None
    if run:
        how = f"start it with `{run}`"
    else:
        how = f"`tokensafe inject` caches it, then start it with `tokensafe run-backend {kind} …`"
    return {
        "installed": True,
        "mode": "sidecar",
        "evidence": f"sidecar adapter: no project install needed; {how} (not checked whether it is running)",
    }


def _dotnet_presence(workspace_dir: str, pkg_dir: str) -> Dict[str, Any]:
    pattern = re.compile(r"<(?:PackageReference|ProjectReference)\b[^>]*Include\s*=\s*\"[^\"]*TokenSafe\.Oumv", re.I)
    for csproj in _iter_csproj(pkg_dir):
        if any(part in ("bin", "obj", "node_modules") for part in Path(csproj).parts):
            continue
        try:
            with open(csproj, "r", encoding="utf-8", errors="replace") as fh:
                if pattern.search(fh.read()):
                    return {"installed": True, "evidence": f"{_rel_to(workspace_dir, csproj)} references TokenSafe.Oumv"}
        except Exception as _ts_exc:
            _ts_record_swallowed('retrofit', _ts_exc)
            continue
    return {
        "installed": False,
        "evidence": "no TokenSafe.Oumv PackageReference in a *.csproj "
                    "(run: dotnet add package TokenSafe.Oumv.AspNetCore)",
    }


def _adapter_presence(workspace_dir: str, profile: str, provider: str, framework: str,
                      entry: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Best-effort, side-effect-free check whether an adapter is available locally.

    `profile` is the entry's own profile (Next.js is a `backend` entry even though
    it fills the frontend slot). Returns {"installed": bool, "evidence": str}
    where evidence names what was actually found — never a bare True.
    """
    entry = entry or {}
    pkg_dir = _entry_dir(workspace_dir, entry)
    if provider in _NODE_PROVIDERS:
        return _npm_presence(
            workspace_dir, pkg_dir, _NODE_ADAPTER_PACKAGE,
            f"npm install -D {_NODE_ADAPTER_PACKAGE}@{BACKEND_NPM_VERSION}",
        )
    if profile == "frontend" and provider in ("react", "vue", "solid", "angular"):
        return _npm_presence(workspace_dir, pkg_dir, _UI_ADAPTER_PACKAGE, f"npm install -D {_UI_ADAPTER_PACKAGE}")
    if provider in _PYTHON_PROVIDERS:
        return _python_presence(workspace_dir, pkg_dir)
    if provider == "go":
        return _go_presence(workspace_dir, pkg_dir)
    if provider in _SIDECAR_PROVIDERS:
        return _sidecar_presence(workspace_dir, provider)
    if provider == "dotnet":
        return _dotnet_presence(workspace_dir, pkg_dir)
    return {"installed": False, "evidence": f"{provider}/{framework}: OUMV adapter not supported yet"}


def _runtime_liveness(workspace_dir: str) -> Dict[str, Dict[str, Any]]:
    """Per runtime kind ("frontend"/"backend"): live / stale / absent.

    Every descriptor the gateway reads (.oumv/runtime.json, .tokensafe/runtime.json
    and the global registry) is confirmed by a real `oumv/handshake`; a descriptor
    without one is `stale` and never makes a profile ready. One handshake per
    (url, token), each bounded by the gateway's short handshake budget.
    """
    try:
        from tokensafe import oumv_home
        from tokensafe.oumv_gateway import OUMVGateway, _is_loopback_url, _remote_runtimes_allowed
    except Exception:
        return {}
    ws = os.path.abspath(workspace_dir)
    paths = [
        os.path.join(ws, ".oumv", "runtime.json"),
        os.path.join(ws, ".tokensafe", "runtime.json"),
        OUMVGateway.global_runtime_file(ws),
    ]
    out: Dict[str, Dict[str, Any]] = {}
    handshakes: Dict[Tuple[str, Optional[str]], bool] = {}
    now = time.time()

    def _note(kind: str, record: Dict[str, Any]) -> None:
        # Later descriptors win (the global registry is authoritative), but a
        # live answer is never replaced by a stale one.
        prev = out.get(kind)
        if prev and prev["state"] == "live" and record["state"] != "live":
            return
        out[kind] = record

    for path in paths:
        if not os.path.isfile(path):
            continue
        shown = _display_path(ws, path)
        try:
            trusted = OUMVGateway._descriptor_path_is_trusted(path, ws)
        except Exception:
            trusted = True
        if not trusted:
            continue
        try:
            if now - os.path.getmtime(path) > OUMVGateway._DESCRIPTOR_MAX_AGE_SEC:
                for kind in ("frontend", "backend"):
                    _note(kind, {"state": "stale", "descriptor": shown, "url": None,
                                 "reason": f"{shown} is older than 12 h"})
                continue
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                raise ValueError("descriptor root is not an object")
        except Exception as exc:
            for kind in ("frontend", "backend"):
                _note(kind, {"state": "stale", "descriptor": shown, "url": None,
                             "reason": f"{shown} is unreadable: {exc}"})
            continue
        for kind, info in data.items():
            if not isinstance(info, dict) or not info.get("url"):
                continue
            url = str(info["url"])
            if not _is_loopback_url(url) and not _remote_runtimes_allowed():
                _note(kind, {"state": "stale", "descriptor": shown, "url": url,
                             "reason": "descriptor points at a non-loopback host (refused)"})
                continue
            token = (
                info.get("auth_token") or info.get("authToken")
                or info.get("session_token") or info.get("sessionToken")
                or oumv_home.read_session_token(ws, kind)
            )
            key = (url, token)
            if key not in handshakes:
                try:
                    handshakes[key] = OUMVGateway._handshake(url, token) is not None
                except Exception:
                    handshakes[key] = False
            if handshakes[key]:
                _note(kind, {"state": "live", "descriptor": shown, "url": url, "reason": "live OUMV handshake"})
            else:
                _note(kind, {"state": "stale", "descriptor": shown, "url": url,
                             "reason": f"{shown} names {url}, but no live OUMV handshake answers there"})
    return out


def _detected_entries(stack: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """(slot, entry) for every detected stack entry, whatever its slot name."""
    return [
        (slot, entry) for slot, entry in stack.items()
        if isinstance(entry, dict) and entry.get("framework") and "provider" in entry
    ]


def _probe_origin_guard(url: str) -> str:
    """Return 'pass' if runtime rejects evil Origin (-32007/403), 'fail' if allowed, or 'error'."""
    import urllib.request
    import urllib.error

    body = json.dumps({
        "jsonrpc": "2.0",
        "id": 999999,
        "method": "oumv/handshake",
        "params": {"protocolVersion": "1.11.0", "minVersion": "1.6.0"},
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Origin": "http://evil.invalid"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=0.6) as resp:
            raw = resp.read(65536).decode("utf-8", "replace")
            if resp.status in (401, 403):
                return "pass"
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                    if parsed["error"].get("code") in (-32007, -32003):
                        return "pass"
            except Exception as _ts_exc:
                _ts_record_swallowed('retrofit', _ts_exc)
            return "fail"
    except urllib.error.HTTPError as exc:
        return "pass" if exc.code in (401, 403) else "error"
    except Exception:
        return "error"


def _zero_footprint_vite_auto_live(
    workspace_dir: str,
    detected: Dict[str, Any],
    runtime_state: str,
) -> Tuple[bool, Optional[str], Optional[str]]:
    """True when a zero-footprint Vite bridge can start on demand via ensure_live_runtime."""
    if not detected.get("oumv_supported", True) or not detected.get("vite"):
        return False, None, None
    if (detected.get("profile") or "frontend") != "frontend":
        return False, None, None
    if detected.get("provider") not in ("react", "vue", "solid", "angular"):
        return False, None, None
    pkg_dir = _entry_dir(workspace_dir, detected)
    ws_abs = os.path.abspath(workspace_dir)
    has_deps = (
        os.path.isdir(os.path.join(pkg_dir, "node_modules"))
        or os.path.isdir(os.path.join(ws_abs, "node_modules"))
    )
    if not has_deps:
        return False, None, None
    cli = resolve_tokensafe_ui_cli(pkg_dir)
    if cli is None and os.path.abspath(pkg_dir) != ws_abs:
        cli = resolve_tokensafe_ui_cli(ws_abs)
    if cli is None:
        return False, None, None
    try:
        from tokensafe.oumv_router import auto_live_mode
        eff_auto_live = auto_live_mode(workspace_dir)
    except Exception:
        eff_auto_live = "auto"
    if runtime_state == "stale" or eff_auto_live != "auto":
        return False, cli[1], eff_auto_live
    return True, cli[1], eff_auto_live


def run_doctor(workspace_dir: str, deep_check: bool = False) -> Dict[str, Any]:
    """Diagnostics for OUMV configuration, detected adapters and agent readiness."""
    stack = detect_project_stack(workspace_dir)
    conf_path = os.path.join(workspace_dir, ".tokensafe", "oumv.json")

    has_config = os.path.isfile(conf_path)
    config_data: Dict[str, Any] = {}
    if has_config:
        try:
            with open(conf_path, "r", encoding="utf-8") as f:
                config_data = json.load(f)
        except Exception as _ts_exc:
            _ts_record_swallowed('retrofit', _ts_exc)

    runtimes = _runtime_liveness(workspace_dir)

    # Per-entry readiness, keyed by stack slot for compatibility; presence and
    # liveness use the entry's own profile (Next.js fills the frontend slot but is
    # served by the Node backend adapter).
    readiness: Dict[str, Any] = {}
    for slot, detected in _detected_entries(stack):
        profile = detected.get("profile") or slot
        provider = detected.get("provider", "")
        framework = detected.get("framework", "")
        supported = bool(detected.get("oumv_supported", True))
        if supported:
            presence = _adapter_presence(workspace_dir, profile, provider, framework, detected)
        else:
            presence = {"installed": False, "evidence": f"{provider}/{framework}: OUMV adapter not supported yet"}
        runtime = runtimes.get(profile) or {"state": "absent", "descriptor": None, "url": None, "reason": "no runtime descriptor"}
        live = runtime["state"] == "live"
        auto_live = False
        cli_source: Optional[str] = None
        eff_auto_live: Optional[str] = None
        if (
            supported
            and profile == "frontend"
            and provider in ("react", "vue", "solid", "angular")
            and not presence["installed"]
        ):
            auto_live, cli_source, eff_auto_live = _zero_footprint_vite_auto_live(
                workspace_dir, detected, runtime["state"]
            )
        if live and not presence["installed"] and profile == "frontend":
            evidence = "zero-footprint dev bridge active (live OUMV handshake)"
        elif auto_live and not presence["installed"]:
            evidence = f"zero-footprint auto-live via tokensafe-ui ({cli_source}); bridge starts on demand"
        elif (
            not presence["installed"]
            and not live
            and cli_source
            and eff_auto_live
            and eff_auto_live != "auto"
        ):
            evidence = (
                f"tokensafe-ui CLI available ({cli_source}), but auto-live is {eff_auto_live} "
                "(run `tokensafe dev` or install tokensafe-ui)"
            )
        else:
            evidence = presence["evidence"]
        if runtime["state"] == "stale":
            evidence = f"{evidence}; stale runtime: {runtime['reason']}"
        mode = (
            "zero-footprint"
            if profile == "frontend" and not presence["installed"] and (auto_live or live)
            else presence.get("mode", "in-process")
        )
        readiness[slot] = {
            "profile": profile,
            "provider": provider,
            "framework": framework,
            "supported": supported,
            "status": detected.get("status", "ready"),
            "installed": presence["installed"],
            "mode": mode,
            "evidence": evidence,
            "live": live,
            "auto_live": bool(auto_live),
            "stale": runtime["state"] == "stale",
            "runtime_state": runtime["state"],
            "runtime_url": runtime.get("url"),
            "runtime_reason": runtime.get("reason"),
            # A planned stack is never "ready": an installed npm package does not
            # create an adapter that does not exist yet. A stale descriptor is not
            # a runtime.
            "ready": bool(supported and (presence["installed"] or live or auto_live)),
        }

    permissions = dict(config_data.get("permissions") or {"observe": True, "mutate": True})
    policy_denials: Dict[str, str] = {}
    try:
        from tokensafe import oumv_home
        for action in ("observe", "mutate"):
            denial = oumv_home.permission_denial(workspace_dir, action)
            if denial:
                policy_denials[action] = denial
                permissions[action] = False
    except Exception as _ts_exc:
        _ts_record_swallowed('retrofit', _ts_exc)
    config_enabled = bool((config_data.get("oumv") or {}).get("enabled", True))
    observe_ok = bool(permissions.get("observe", True)) and "observe" not in policy_denials
    supported_items = [item for item in readiness.values() if item["supported"]]
    ready_for_agent = bool(
        config_enabled
        and observe_ok
        and supported_items
        and all(item["ready"] for item in supported_items)
    )

    blocking = [
        f"{slot}: {item['evidence']}"
        for slot, item in readiness.items()
        if not item["ready"]
    ]
    if not observe_ok:
        blocking.insert(0, policy_denials.get("observe") or "observe is disabled (.tokensafe/oumv.json: permissions.observe=false)")
    if not config_enabled:
        blocking.insert(0, "OUMV is disabled (.tokensafe/oumv.json: oumv.enabled=false)")

    live_kinds = sorted(kind for kind, rt in runtimes.items() if rt["state"] == "live")
    report = {
        "workspace": workspace_dir,
        "detected_stack": stack,
        "config_present": has_config,
        "config": config_data,
        # Compatibility: "present" now means a descriptor answered a handshake.
        "runtime_beacon_present": bool(live_kinds),
        "runtime_beacon": {kind: rt.get("url") for kind, rt in runtimes.items() if rt["state"] == "live"},
        "runtimes": runtimes,
        "stale_runtimes": {kind: rt for kind, rt in runtimes.items() if rt["state"] == "stale"},
        "permissions": permissions,
        "policy_denials": policy_denials,
        "adapter_readiness": readiness,
        "ready_for_agent": ready_for_agent,
        "blocking": blocking,
    }
    if deep_check:
        from tokensafe.oumv_gateway import OUMVGateway
        issues: List[str] = []
        ws_real = os.path.realpath(os.path.abspath(workspace_dir))
        deep: Dict[str, Any] = {
            "descriptors": {},
            "origin_guard": {},
            "workspace_mismatch": False,
        }
        try:
            gfile = OUMVGateway.global_runtime_file(workspace_dir)
            if os.path.isfile(gfile):
                with open(gfile, "r", encoding="utf-8") as fh:
                    gdata = json.load(fh)
                if isinstance(gdata, dict):
                    for slot in ("frontend", "backend"):
                        item = gdata.get(slot)
                        if isinstance(item, dict):
                            pid = item.get("pid")
                            alive = OUMVGateway._pid_is_alive(pid) if pid else None
                            deep["descriptors"][slot] = {"pid": pid, "pid_alive": alive, "url": item.get("url")}
                            if pid and alive is False:
                                issues.append(f"{slot} descriptor PID {pid} is dead")
        except Exception as exc:
            issues.append(f"descriptor check failed: {exc}")

        for kind, rt in runtimes.items():
            if rt.get("state") == "stale":
                issues.append(f"stale runtime ({kind}): {rt.get('reason')}")
            elif rt.get("state") == "live" and rt.get("url"):
                url = str(rt["url"])
                try:
                    hs = OUMVGateway._handshake(url)
                    if isinstance(hs, dict):
                        info = hs.get("runtimeInfo") if isinstance(hs.get("runtimeInfo"), dict) else {}
                        rep = info.get("workspaceRoot") or hs.get("workspaceRoot") or info.get("root") or ""
                        if rep and os.path.realpath(os.path.abspath(rep)) != ws_real:
                            deep["workspace_mismatch"] = True
                            issues.append(f"{kind} workspaceRoot mismatch: expected {ws_real}, got {rep}")
                except Exception as _ts_exc:
                    _ts_record_swallowed('retrofit', _ts_exc)
                og = _probe_origin_guard(url)
                deep["origin_guard"][kind] = og
                if og == "fail":
                    issues.append(f"{kind} Host/Origin guard accepted untrusted Origin")

        lic_info: Dict[str, Any] = {"tier": "free", "write_allowed": False}
        try:
            from tokensafe.license_manager import LicenseManager
            status = LicenseManager.get_status()
            tier = str(status.get("tier") or "free").lower()
            lic_info = {
                "tier": tier,
                "active": bool(status.get("active")),
                "write_allowed": tier in ("solo", "pro", "team", "enterprise", "unlimited"),
            }
        except Exception as _ts_exc:
            _ts_record_swallowed('retrofit', _ts_exc)
        deep["license"] = lic_info
        if blocking:
            issues.extend(blocking)
        report["deep_check"] = deep
        report["issues"] = issues
        report["checks_passed"] = len(issues) == 0
    return report


class OUMVProjectContext:
    """
    Automatic out-of-the-box OUMV Project Context & Adapter Resolver.
    Inspects project manifests, resolves active adapters (frontend & backend),
    and provisions runtime or static AST inspection seamlessly.
    """
    _cache: Dict[str, "OUMVProjectContext"] = {}
    _last_checked: float = 0.0

    def __init__(self, workspace_dir: str):
        self.workspace_dir = os.path.abspath(workspace_dir)
        self.stack = detect_project_stack(self.workspace_dir)
        self.active_adapters = self._resolve_adapters()

    @classmethod
    def get_for_workspace(cls, workspace_dir: Optional[str] = None) -> "OUMVProjectContext":
        from tokensafe.paths import get_active_workspace
        ws = os.path.abspath(workspace_dir or get_active_workspace())
        now = time.time()
        if ws not in cls._cache or (now - cls._last_checked > 10.0):
            cls._cache[ws] = cls(ws)
            cls._last_checked = now
        return cls._cache[ws]

    def _resolve_adapters(self) -> Dict[str, Any]:
        adapters: Dict[str, Any] = {}
        fe = self.stack.get("frontend")
        if fe:
            adapters["frontend"] = {
                "name": f"{fe.get('framework', 'React').title()} Adapter",
                "profile": "frontend",
                "repo": "tokensafe-ui",
                "adapter": fe.get("adapter", "tokensafe-ui/oumv/react"),
                "state_managers": fe.get("state_managers", []),
                "orm": fe.get("orm"),
                "mode": "hybrid",
            }

        be = self.stack.get("backend")
        if be:
            adapters["backend"] = {
                "name": f"{be.get('framework', 'Backend').title()} Adapter",
                "profile": "backend",
                "repo": "tokensafe-backend",
                "adapter": be.get("adapter", "tokensafe-backend"),
                "language": be.get("language"),
                "mode": "hybrid",
            }
        return adapters

    def resolve_target_runtime(self, target: Optional[str] = None) -> str:
        """Determines whether a target belongs to the frontend or backend profile."""
        if not target:
            return "auto"
        # Component files first: an absolute `/…/App.tsx` also starts with "/".
        if target.endswith((".tsx", ".jsx", ".vue", ".svelte")):
            return "frontend"
        # Backend hints
        if any(target.startswith(m) for m in ["GET ", "POST ", "PUT ", "DELETE ", "PATCH "]) or "/api/" in target or target.startswith("/"):
            return "backend"
        # Frontend hints
        if any(target.startswith(c) for c in ["#", ".", "[", "button", "input"]) or target.startswith("<") or target.endswith(".tsx") or target.endswith(".jsx"):
            return "frontend"
        return "auto"


_UI_CLI_CACHE: Dict[str, Tuple[float, Optional[Tuple[List[str], str]]]] = {}
_UI_CLI_CACHE_TTL: float = 60.0


def _resolve_tokensafe_ui_cli_uncached(workspace_dir: str) -> Optional[Tuple[List[str], str]]:
    """Finds an installed tokensafe-ui CLI without touching the network.

    Returns (argv prefix, human source) or None when the companion CLI is absent.
    """
    import shutil
    import subprocess

    ws = os.path.abspath(workspace_dir)

    # 1. Explicit override wins: lets CI pin a checkout without a global install.
    env_cli = os.environ.get("TOKENSAFE_UI_CLI")
    if env_cli and os.path.isfile(env_cli):
        return (["node", env_cli], "TOKENSAFE_UI_CLI")

    # 2. Local project node_modules/.bin/tokensafe-ui (if present). Windows
    # package managers install a ``.cmd`` shim, not a POSIX script.
    local_bin = os.path.join(ws, "node_modules", ".bin", "tokensafe-ui")
    for candidate in (local_bin, local_bin + ".cmd", local_bin + ".bat"):
        if os.path.isfile(candidate):
            return ([candidate], "local node_modules")

    # 3. Global tokensafe-ui binary on PATH
    global_bin = shutil.which("tokensafe-ui")
    if global_bin:
        return ([global_bin], "global PATH")

    # 4. npm global root package (nvm-style installs whose bin dir is not on PATH)
    try:
        from tokensafe.win_paths import resolve_executable

        npm_bin = resolve_executable("npm") or "npm"
        res = subprocess.run([npm_bin, "root", "-g"], capture_output=True, text=True, timeout=3)
        if res.returncode == 0:
            cli_js = os.path.join(res.stdout.strip(), "tokensafe-ui", "bin", "cli.js")
            if os.path.isfile(cli_js):
                return (["node", cli_js], "npm global root")
    except Exception as _ts_exc:
        _ts_record_swallowed('retrofit', _ts_exc)
    return None


def resolve_tokensafe_ui_cli(workspace_dir: str) -> Optional[Tuple[List[str], str]]:
    """Cached resolver for the tokensafe-ui CLI (60s TTL per workspace).

    Called from the command sanitizer, which runs per shell command; the npm-root
    probe alone costs ~200 ms, so it must not repeat on every invocation.
    """
    ws = os.path.abspath(workspace_dir)
    now = time.time()
    hit = _UI_CLI_CACHE.get(ws)
    if hit and (now - hit[0]) < _UI_CLI_CACHE_TTL:
        return hit[1]
    resolved = _resolve_tokensafe_ui_cli_uncached(ws)
    _UI_CLI_CACHE[ws] = (now, resolved)
    return resolved


def resolve_zero_footprint_vite_command(
    workspace_dir: str,
    port: Optional[int] = None,
    host: Optional[str] = None,
    open_browser: bool = False,
) -> Tuple[List[str], str]:
    """Resolves the zero-footprint tokensafe-ui Vite runner command without editing repo files."""
    import shutil

    ws = os.path.abspath(workspace_dir)
    cli_flags: List[str] = []
    if port is not None:
        cli_flags.append(f"--port={port}")
    if host:
        cli_flags.append(f"--host={host}")
    if open_browser:
        cli_flags.append("--open")
    # `dev` defaults to React; any other framework must say so explicitly or it
    # gets the React controller and bridge.
    stack = detect_project_stack(ws)
    frontend = stack.get("frontend") or {}
    framework = frontend.get("framework") if isinstance(frontend, dict) else None
    if framework in ("react", "vue", "solid", "angular"):
        cli_flags.append(f"--framework={framework}")

    resolved = resolve_tokensafe_ui_cli(ws)
    if resolved:
        prefix, source = resolved
        return ([*prefix, "dev", ws, *cli_flags], source)

    # Explicit `tokensafe dev` may bootstrap the companion package via npx; the
    # command sanitizer never rewrites to this path (see CommandSanitizer).
    npx_bin = shutil.which("npx") or "npx"
    return ([npx_bin, "--yes", "tokensafe-ui", "dev", ws, *cli_flags], "npx tokensafe-ui")


_STACK_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_STACK_CACHE_TTL: float = 60.0


def detect_project_stack_cached(workspace_dir: str, ttl: float = _STACK_CACHE_TTL) -> Dict[str, Any]:
    """Short-TTL cache for hot paths (read/edit hooks run per tool call).

    Direct callers keep using detect_project_stack() so tests that mutate
    manifests between calls always see fresh results.
    """
    ws = os.path.realpath(os.path.abspath(workspace_dir))
    now = time.time()
    hit = _STACK_CACHE.get(ws)
    if hit and (now - hit[0]) < ttl:
        return hit[1]
    stack = detect_project_stack(workspace_dir)
    _STACK_CACHE[ws] = (now, stack)
    return stack


# Workspaces whose stack answer is a bool, so the per-tool-call liveness of
# the adoption denominator costs a dict lookup instead of a manifest scan.
_ADAPTER_CACHE: Dict[str, Tuple[float, bool]] = {}
_ADAPTER_CACHE_TTL: float = 300.0


def workspace_has_oumv_adapter(workspace_dir: str, ttl: float = _ADAPTER_CACHE_TTL) -> bool:
    """True when any package in this workspace has an OUMV adapter.

    The adoption denominator needs "could OUMV have applied here?" on every
    tool call, and in a workspace like a Python-only repo the answer is no:
    counting those calls as missed OUMV adoption reports a failure for a
    verdict that was already correct. Cached for longer than the stack scan
    that feeds it because a workspace's adapter set changes only with an
    install, not with a turn.
    """
    if not workspace_dir:
        return False
    try:
        ws = os.path.realpath(os.path.abspath(workspace_dir))
    except Exception:
        return False
    now = time.time()
    hit = _ADAPTER_CACHE.get(ws)
    if hit and (now - hit[0]) < ttl:
        return hit[1]
    try:
        stack = detect_project_stack_cached(ws)
        verdict = any(bool(p.get("oumvSupported")) for p in (stack.get("packages") or []))
    except Exception:
        return False
    _ADAPTER_CACHE[ws] = (now, verdict)
    return verdict


def is_path_in_supported_oumv_scope(workspace_dir: str, file_path: str, use_cache: bool = False) -> Optional[Dict[str, Any]]:
    """Returns the supported stack entry owning `file_path`, or None if unsupported (e.g. backend/node)."""
    if not workspace_dir or not file_path:
        return None
    ws_abs = os.path.realpath(os.path.abspath(workspace_dir))
    f_abs = os.path.realpath(os.path.abspath(file_path if os.path.isabs(file_path) else os.path.join(ws_abs, file_path)))
    if not (f_abs == ws_abs or f_abs.startswith(ws_abs + os.sep)):
        return None

    rel = os.path.relpath(f_abs, ws_abs).replace(os.sep, "/")
    stack = detect_project_stack_cached(ws_abs) if use_cache else detect_project_stack(ws_abs)
    packages = stack.get("packages") or []
    # Match most specific package path first
    sorted_pkgs = sorted(
        packages,
        key=lambda p: (0 if p.get("path", ".") == "." else len(str(p.get("path", ".")))),
        reverse=True,
    )
    for pkg in sorted_pkgs:
        p_rel = str(pkg.get("path") or ".").replace(os.sep, "/").strip("/")
        if p_rel == "." or rel == p_rel or rel.startswith(p_rel + "/"):
            if not pkg.get("oumvSupported"):
                return None
            ext = os.path.splitext(f_abs)[1].lower()
            role = pkg.get("role")
            if role == "frontend":
                if ext in (".tsx", ".jsx", ".vue"):
                    return pkg
                # Angular components are .ts and their templates are .html; both
                # belong to the frontend that owns them.
                if ext == ".html" and pkg.get("provider") == "angular":
                    return pkg
                if ext in (".ts", ".js"):
                    # A repository-root frontend also owns scripts/, configs and
                    # tooling in .ts/.js; only nudge files under source-like dirs.
                    if p_rel != ".":
                        return pkg
                    top = rel.split("/", 1)[0].lower()
                    if "/" in rel and top in _FRONTEND_SOURCE_DIRS:
                        return pkg
                return None
            if role == "backend":
                if ext in (".go", ".py", ".java", ".php", ".cs"):
                    return pkg
                # Express/Fastify/Elysia adapters ship from npm; their sources are in scope.
                if pkg.get("provider") in ("node", "elysia") and ext in (".js", ".ts", ".mjs", ".cjs", ".jsx", ".tsx"):
                    return pkg
                return None
            return None
    return None
