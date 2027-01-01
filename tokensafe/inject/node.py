"""Node and Elysia entrypoint patching and revert."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.backend_release import BACKEND_NPM_VERSION
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
from tokensafe.inject.common import (_MARK_BEGIN, _MARK_END, _app_root, _backup_path, _delete_manifest, _read_manifest, _sha256_file, _write_manifest)


def _find_node_entrypoint(workspace: str) -> Optional[str]:
    """Finds the Node/Bun entry file that creates the framework app."""
    candidates: List[str] = []
    pkg_path = os.path.join(workspace, "package.json")
    try:
        with open(pkg_path, "r", encoding="utf-8") as f:
            pkg = json.load(f)
        main = pkg.get("main")
        if isinstance(main, str) and main:
            candidates.append(main)
    except Exception as _ts_exc:
        _ts_record_swallowed('auto_inject', _ts_exc)
    candidates += [
        "src/index.js", "src/server.js", "src/app.js", "index.js", "server.js", "app.js",
        # Bun/Elysia projects are TypeScript: `bun --watch src/index.ts` is the default script.
        "src/index.ts", "src/server.ts", "src/app.ts", "index.ts", "server.ts", "app.ts",
    ]
    for rel in candidates:
        path = os.path.join(workspace, rel)
        if os.path.isfile(path):
            return path
    return None


def _node_framework_of(workspace: str) -> Optional[str]:
    try:
        with open(os.path.join(workspace, "package.json"), "r", encoding="utf-8") as f:
            pkg = json.load(f)
        deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
    except Exception:
        return None
    # Elysia implies Bun; a project that has both should get the Bun mount.
    if "elysia" in deps:
        return "elysia"
    if "fastify" in deps:
        return "fastify"
    if "express" in deps:
        return "express"
    return None


def node_patch_state(workspace: str, root: str = ".") -> Dict[str, Any]:
    """Reports whether the one-line OUMV mount is already in the Node entrypoint."""
    root_dir = _app_root(workspace, root)
    path = _find_node_entrypoint(root_dir)
    framework = _node_framework_of(root_dir)
    if not path:
        return {"entrypoint": None, "patched": False, "framework": framework}
    try:
        with open(path, "r", encoding="utf-8") as f:
            source = f.read()
    except OSError:
        return {"entrypoint": path, "patched": False, "framework": framework}
    return {
        "entrypoint": os.path.relpath(path, workspace),
        "patched": _MARK_BEGIN in source and _MARK_END in source,
        "framework": framework,
    }

_NODE_PACKAGE = "tokensafe-backend-node"


def _node_package_dir(workspace: str, entrypoint: str) -> str:
    """Nearest directory holding a package.json, confined to the workspace."""
    root = os.path.abspath(workspace)
    current = os.path.dirname(os.path.abspath(entrypoint))
    while True:
        if os.path.isfile(os.path.join(current, "package.json")):
            return current
        parent = os.path.dirname(current)
        if parent == current or os.path.abspath(current) == root:
            return current if os.path.isdir(current) else root
        current = parent


def _node_install_command(package_dir: str) -> Tuple[List[str], str]:
    """(argv, manager) for an exact install of the Node adapter package."""
    from tokensafe.win_paths import resolve_executable

    package = f"{_NODE_PACKAGE}@{BACKEND_NPM_VERSION}"
    markers = (
        ("bun.lock", ["bun", "add"], "bun"),
        ("bun.lockb", ["bun", "add"], "bun"),
        ("pnpm-lock.yaml", ["pnpm", "add", "--save-exact"], "pnpm"),
        ("yarn.lock", ["yarn", "add", "--exact"], "yarn"),
        ("package-lock.json", ["npm", "install", "--save-exact"], "npm"),
    )
    for marker, prefix, manager in markers:
        if os.path.isfile(os.path.join(package_dir, marker)):
            binary = resolve_executable(prefix[0]) or prefix[0]
            return [binary, *prefix[1:], package], manager
    binary = resolve_executable("npm") or "npm"
    return [binary, "install", "--save-exact", package], "npm"


def _node_package_installed(package_dir: str) -> bool:
    return os.path.isdir(os.path.join(package_dir, "node_modules", _NODE_PACKAGE))


def _install_node_package(workspace: str, entrypoint: str) -> Dict[str, Any]:
    """Installs the adapter through the app's own package manager.

    A missing or failed install must never leave an unresolvable `require`
    behind, so the caller skips the patch instead of writing a broken line.
    ``TOKENSAFE_INJECT_NO_INSTALL=1`` is the explicit opt-out (the plan already
    names the exact command).
    """
    package_dir = _node_package_dir(workspace, entrypoint)
    argv, manager = _node_install_command(package_dir)
    command = " ".join(argv)
    if _node_package_installed(package_dir):
        return {"status": "already_installed", "manager": manager, "command": command}
    if os.environ.get("TOKENSAFE_INJECT_NO_INSTALL") == "1":
        return {"status": "opted_out", "manager": manager, "command": command}
    try:
        proc = subprocess.run(
            argv, cwd=package_dir, capture_output=True, text=True, timeout=180
        )
    except FileNotFoundError:
        return {
            "status": "unavailable",
            "manager": manager,
            "command": command,
            "reason": f"{argv[0]} is not on PATH",
        }
    except subprocess.TimeoutExpired:
        return {
            "status": "unavailable",
            "manager": manager,
            "command": command,
            "reason": "install timed out after 180s",
        }
    except OSError as exc:
        return {"status": "unavailable", "manager": manager, "command": command, "reason": str(exc)}
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return {
            "status": "failed",
            "manager": manager,
            "command": command,
            "reason": f"exit {proc.returncode}: {tail[-1] if tail else 'no output'}",
        }
    return {"status": "installed", "manager": manager, "command": command}


def apply_node_patch(workspace: str, dry_run: bool = False, root: str = ".") -> Dict[str, Any]:
    """Inserts one mount line between tokensafe markers, with a byte-exact backup."""
    root_dir = _app_root(workspace, root)
    framework = _node_framework_of(root_dir)
    path = _find_node_entrypoint(root_dir)
    if framework not in ("express", "fastify"):
        return {"status": "skipped", "reason": "no supported Node framework (express/fastify) found"}
    if not path:
        return {"status": "skipped", "reason": "no Node entrypoint found"}

    with open(path, "r", encoding="utf-8") as f:
        source = f.read()
    if _MARK_BEGIN in source:
        return {"status": "already_patched", "entrypoint": os.path.relpath(path, workspace)}

    if framework == "express":
        pattern = re.compile(r"(?m)^(?P<indent>[ \t]*)(?:const|let|var)\s+\w+\s*=\s*express\(\)[ \t]*;?[ \t]*$")
        mount = (
            f"{_MARK_BEGIN}\n"
            "require('tokensafe-backend-node').mountTokensafe(app);\n"
            f"{_MARK_END}\n"
        )
    else:
        pattern = re.compile(r"(?m)^(?P<indent>[ \t]*)(?:const|let|var)\s+(?P<var>\w+)\s*=\s*(?:Fastify|fastify)\([^)]*\)[ \t]*;?[ \t]*$")
        mount = (
            f"{_MARK_BEGIN}\n"
            "void require('tokensafe-backend-node').registerTokensafe(app);\n"
            f"{_MARK_END}\n"
        )

    found = pattern.search(source)
    if not found:
        return {
            "status": "skipped",
            "reason": f"could not find `{framework}(...)` assignment in {os.path.relpath(path, workspace)}",
        }

    line_end = source.find("\n", found.end())
    insert_at = len(source) if line_end < 0 else line_end + 1
    patched = source[:insert_at] + mount + source[insert_at:]

    argv, manager = _node_install_command(_node_package_dir(root_dir, path))
    planned_install = {"status": "planned", "manager": manager, "command": " ".join(argv)}
    if dry_run:
        return {
            "status": "dry_run",
            "entrypoint": os.path.relpath(path, workspace),
            "preview": mount.strip(),
            "install": planned_install,
        }

    install = _install_node_package(root_dir, path)
    if install["status"] in ("failed", "unavailable"):
        return {
            "status": "skipped",
            "entrypoint": os.path.relpath(path, workspace),
            "framework": framework,
            "install": install,
            "reason": (
                f"could not install {_NODE_PACKAGE} ({install.get('reason')}); "
                f"run `{install['command']}` and retry"
            ),
        }

    backup_path = _backup_path(workspace, path)
    os.makedirs(os.path.dirname(backup_path), exist_ok=True)
    shutil.copy2(path, backup_path)
    with open(path, "w", encoding="utf-8") as f:
        f.write(patched)
    _write_manifest(workspace, "node", {
        "kind": "node",
        "app": root,
        "entrypoint": path,
        "backup": backup_path,
        "patched_sha": _sha256_file(path) if os.path.isfile(path) else "",
        "framework": framework,
        "install": install,
    })
    return {
        "status": "patched",
        "entrypoint": os.path.relpath(path, workspace),
        "framework": framework,
        "mode": "node_mount",
        "backup": backup_path,
        "line": mount.splitlines()[1],
        "install": install,
    }


def revert_node_patch(
    workspace: str, root: str = ".", manifest: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    if manifest is None:
        manifest = _read_manifest(workspace, "node", ("node_mount",), app=root)
    if manifest is None:
        return {"status": "clean", "reason": "no Node patch manifest"}
    entrypoint = manifest.get("entrypoint")
    backup = manifest.get("backup")
    if not (entrypoint and backup and os.path.isfile(backup)):
        return {"status": "error", "reason": "backup missing; restore manually"}
    patched_sha = manifest.get("patched_sha")
    if patched_sha and os.path.isfile(entrypoint) and _sha256_file(entrypoint) != patched_sha:
        return {"status": "error", "reason": "modified_after_inject", "entrypoint": os.path.relpath(entrypoint, workspace)}
    shutil.copy2(backup, entrypoint)
    _delete_manifest(manifest)
    return {"status": "reverted", "entrypoint": os.path.relpath(entrypoint, workspace)}


def _elysia_app_reference(source: str) -> Optional[Tuple[str, str, int]]:
    """(var, indent, insert_at) for the `.use(oumv())` line: before `listen` when present.

    Elysia apps are usually a `.use(...)` chain ending in `app.listen(...)`. Injecting
    before `listen` keeps the chain intact and runs after every route plugin, so the
    route table `onStart` reads is complete. A file that exports the app without
    listening falls back to the `new Elysia()` assignment.
    """
    listen = re.search(r"(?m)^(?P<indent>[ \t]*)(?P<var>[A-Za-z_$][\w$]*)\.listen\(", source)
    if listen:
        return listen.group("var"), listen.group("indent"), listen.start()
    created = re.search(
        r"(?m)^(?P<indent>[ \t]*)(?:export\s+)?(?:const|let|var)\s+(?P<var>[A-Za-z_$][\w$]*)"
        r"\s*=\s*new\s+Elysia\([^)]*\)[ \t]*;?[ \t]*$",
        source,
    )
    if not created:
        return None
    line_end = source.find("\n", created.end())
    insert_at = len(source) if line_end < 0 else line_end + 1
    return created.group("var"), created.group("indent"), insert_at


def elysia_patch_state(workspace: str, root: str = ".") -> Dict[str, Any]:
    root_dir = _app_root(workspace, root)
    path = _find_node_entrypoint(root_dir)
    framework = _node_framework_of(root_dir)
    if not path or framework != "elysia":
        return {"entrypoint": None, "patched": False, "framework": framework}
    try:
        with open(path, "r", encoding="utf-8") as f:
            source = f.read()
    except OSError:
        source = ""
    return {
        "entrypoint": os.path.relpath(path, workspace),
        "patched": _MARK_BEGIN in source and _MARK_END in source,
        "framework": "elysia",
    }


def apply_elysia_patch(workspace: str, dry_run: bool = False, root: str = ".") -> Dict[str, Any]:
    """Adds `app.use(oumv())` to an Elysia app, with a byte-exact backup."""
    root_dir = _app_root(workspace, root)
    if _node_framework_of(root_dir) != "elysia":
        return {"status": "skipped", "reason": "no Elysia dependency in package.json"}
    path = _find_node_entrypoint(root_dir)
    if not path:
        return {"status": "skipped", "reason": "no Bun entrypoint found"}

    with open(path, "r", encoding="utf-8") as f:
        source = f.read()
    if _MARK_BEGIN in source:
        return {"status": "already_patched", "entrypoint": os.path.relpath(path, workspace)}

    ref = _elysia_app_reference(source)
    if not ref:
        return {
            "status": "skipped",
            "reason": f"could not find `new Elysia(...)` or `<app>.listen(...)` in {os.path.relpath(path, workspace)}",
        }
    var, indent, insert_at = ref
    mount = (
        f"{indent}{_MARK_BEGIN}\n"
        f"{indent}const {{ oumv: _oumv }} = require('tokensafe-backend-node/elysia');\n"
        f"{indent}{var}.use(_oumv());\n"
        f"{indent}{_MARK_END}\n"
    )
    patched = source[:insert_at] + mount + source[insert_at:]

    argv, manager = _node_install_command(_node_package_dir(root_dir, path))
    planned_install = {"status": "planned", "manager": manager, "command": " ".join(argv)}
    if dry_run:
        return {
            "status": "dry_run",
            "entrypoint": os.path.relpath(path, workspace),
            "framework": "elysia",
            "preview": f"{var}.use(_oumv());",
            "install": planned_install,
        }

    install = _install_node_package(root_dir, path)
    if install["status"] in ("failed", "unavailable"):
        return {
            "status": "skipped",
            "entrypoint": os.path.relpath(path, workspace),
            "framework": "elysia",
            "install": install,
            "reason": (
                f"could not install {_NODE_PACKAGE} ({install.get('reason')}); "
                f"run `{install['command']}` and retry"
            ),
        }

    backup_path = _backup_path(workspace, path)
    os.makedirs(os.path.dirname(backup_path), exist_ok=True)
    shutil.copy2(path, backup_path)
    with open(path, "w", encoding="utf-8") as f:
        f.write(patched)
    _write_manifest(workspace, "elysia", {
        "kind": "elysia",
        "app": root,
        "entrypoint": path,
        "backup": backup_path,
        "patched_sha": _sha256_file(path) if os.path.isfile(path) else "",
        "framework": "elysia",
        "install": install,
    })
    return {
        "status": "patched",
        "entrypoint": os.path.relpath(path, workspace),
        "framework": "elysia",
        "mode": "elysia_plugin",
        "backup": backup_path,
        "line": f"{var}.use(_oumv());",
        "install": install,
    }


def revert_elysia_patch(
    workspace: str, root: str = ".", manifest: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    if manifest is None:
        manifest = _read_manifest(workspace, "elysia", ("elysia_plugin",), app=root)
    if manifest is None:
        return {"status": "clean", "reason": "no Elysia patch manifest"}
    entrypoint = manifest.get("entrypoint")
    backup = manifest.get("backup")
    if not (entrypoint and backup and os.path.isfile(backup)):
        return {"status": "error", "reason": "backup missing; restore manually"}
    patched_sha = manifest.get("patched_sha")
    if patched_sha and os.path.isfile(entrypoint) and _sha256_file(entrypoint) != patched_sha:
        return {"status": "error", "reason": "modified_after_inject", "entrypoint": os.path.relpath(entrypoint, workspace)}
    shutil.copy2(backup, entrypoint)
    _delete_manifest(manifest)
    return {"status": "reverted", "entrypoint": os.path.relpath(entrypoint, workspace)}
