"""ASP.NET Core entrypoint patching and revert."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Any, Dict, Optional, Tuple

from tokensafe.backend_release import BACKEND_DOTNET_VERSION
from tokensafe.inject.common import (_app_root, _backup_path, _delete_manifest, _read_manifest, _sha256_file, _write_manifest)

_DOTNET_MARK_BEGIN = "// tokensafe:oumv:begin"

_DOTNET_MARK_END = "// tokensafe:oumv:end"

_DOTNET_PACKAGE = "TokenSafe.Oumv.AspNetCore"

_DOTNET_PACKAGE_VERSION = BACKEND_DOTNET_VERSION


def _dotnet_cli() -> str:
    """Resolves the dotnet executable: explicit override, then DOTNET_ROOT, then PATH.

    A machine can carry an old SDK on PATH (this one had 7.0) while a current one
    lives under DOTNET_ROOT; the build pre-flight must use the latter or a net10
    project fails to compile for the wrong reason.
    """
    override = os.environ.get("TOKENSAFE_DOTNET")
    if override and os.path.isfile(override):
        return override
    root = os.environ.get("DOTNET_ROOT")
    if root:
        candidate = os.path.join(root, "dotnet.exe" if os.name == "nt" else "dotnet")
        if os.path.isfile(candidate):
            return candidate
    return "dotnet"


def _dotnet_web_project(workspace: str) -> Optional[str]:
    """Finds a web csproj (Microsoft.NET.Sdk.Web or the ASP.NET Core framework reference)."""
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in ("bin", "obj", "node_modules", ".git", ".tokensafe")]
        for name in files:
            if not name.endswith(".csproj"):
                continue
            path = os.path.join(root, name)
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    content = handle.read()
            except OSError:
                continue
            if "Microsoft.NET.Sdk.Web" in content or "Microsoft.AspNetCore.App" in content:
                return path
    return None


def _find_dotnet_entrypoint(workspace: str, project: Optional[str] = None) -> Optional[str]:
    """Program.cs next to the web project (top-level statements), if present."""
    if project:
        candidate = os.path.join(os.path.dirname(project), "Program.cs")
        if os.path.isfile(candidate):
            return candidate
    candidate = os.path.join(workspace, "Program.cs")
    return candidate if os.path.isfile(candidate) else None


def dotnet_patch_state(workspace: str, root: str = ".") -> Dict[str, Any]:
    """Reports whether the OUMV mount is already present in Program.cs."""
    root_dir = _app_root(workspace, root)
    project = _dotnet_web_project(root_dir)
    entrypoint = _find_dotnet_entrypoint(root_dir, project)
    if not entrypoint:
        return {"entrypoint": None, "patched": False, "project": project}
    try:
        with open(entrypoint, "r", encoding="utf-8") as handle:
            source = handle.read()
    except OSError:
        return {"entrypoint": os.path.relpath(entrypoint, workspace), "patched": False, "project": project}
    return {
        "entrypoint": os.path.relpath(entrypoint, workspace),
        "patched": _DOTNET_MARK_BEGIN in source and _DOTNET_MARK_END in source,
        "project": os.path.relpath(project, workspace) if project else None,
    }


def _dotnet_build(project: str) -> Tuple[bool, str]:
    try:
        result = subprocess.run(
            [_dotnet_cli(), "build", project, "-c", "Release", "--nologo", "-v", "quiet"],
            capture_output=True,
            text=True,
            timeout=600,
        )
        return result.returncode == 0, (result.stdout + result.stderr)[-1500:]
    except FileNotFoundError:
        return False, "dotnet SDK not found on PATH"
    except subprocess.TimeoutExpired:
        return False, "dotnet build timed out"


def _ensure_dotnet_dependency(project: str) -> Tuple[Optional[str], bool]:
    """Adds the NuGet package once; returns (note, mutated)."""
    try:
        with open(project, "r", encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        return f"could not read {project}", False
    if _DOTNET_PACKAGE in content:
        return None, False
    try:
        result = subprocess.run(
            [_dotnet_cli(), "add", project, "package", _DOTNET_PACKAGE, "--version", _DOTNET_PACKAGE_VERSION],
            capture_output=True,
            text=True,
            timeout=300,
        )
    except FileNotFoundError:
        return (
            f"dotnet SDK not found; add <PackageReference Include=\"{_DOTNET_PACKAGE}\" "
            f"Version=\"{_DOTNET_PACKAGE_VERSION}\" /> manually",
            False,
        )
    except subprocess.TimeoutExpired:
        return "dotnet add package timed out", False
    if result.returncode != 0:
        return (
            f"dotnet add package failed; add the PackageReference manually: "
            f"{(result.stdout + result.stderr)[-300:]}",
            False,
        )
    return None, True


def apply_dotnet_patch(workspace: str, dry_run: bool = False, root: str = ".") -> Dict[str, Any]:
    """Inserts `using`, `AddTokensafe()` and `UseTokensafe()` between tokensafe markers."""
    root_dir = _app_root(workspace, root)
    project = _dotnet_web_project(root_dir)
    if not project:
        return {"status": "skipped", "reason": "no ASP.NET Core (Microsoft.NET.Sdk.Web) project found"}
    entrypoint = _find_dotnet_entrypoint(root_dir, project)
    if not entrypoint:
        return {"status": "skipped", "reason": "no Program.cs next to the web project"}

    with open(entrypoint, "r", encoding="utf-8") as handle:
        source = handle.read()
    if _DOTNET_MARK_BEGIN in source:
        return {"status": "already_patched", "entrypoint": os.path.relpath(entrypoint, workspace)}

    builder = re.search(
        r"(?m)^(?P<indent>[ \t]*)(?:var|WebApplicationBuilder)\s+(?P<builder>\w+)\s*=\s*WebApplication\.CreateBuilder\(",
        source,
    )
    app = re.search(
        r"(?m)^(?P<indent>[ \t]*)(?:var|WebApplication)\s+(?P<app>\w+)\s*=\s*(?P<builder>\w+)\.Build\(\)\s*;",
        source,
    )
    if not builder or not app:
        return {
            "status": "skipped",
            "reason": "could not find `WebApplication.CreateBuilder(...)` and `builder.Build()` in Program.cs",
        }
    if builder.group("builder") != app.group("builder"):
        return {"status": "skipped", "reason": "Program.cs builds the app from a different builder variable"}

    def insertion(line_match: "re.Match[str]", body: str) -> Tuple[int, str]:
        line_end = source.find("\n", line_match.end())
        insert_at = len(source) if line_end < 0 else line_end + 1
        indent = line_match.group("indent")
        block = f"{_DOTNET_MARK_BEGIN}\n{indent}{body}\n{_DOTNET_MARK_END}\n"
        return insert_at, block

    services_at, services_block = insertion(
        builder, f"{builder.group('builder')}.Services.AddTokensafe();"
    )
    mount_at, mount_block = insertion(app, f"{app.group('app')}.UseTokensafe();")

    using_block = ""
    if not re.search(r"(?m)^\s*using\s+TokenSafe\.Oumv\s*;", source):
        using_lines = list(re.finditer(r"(?m)^using\s+[^;]+;\s*$", source))
        using_block = f"{_DOTNET_MARK_BEGIN}\nusing TokenSafe.Oumv;\n{_DOTNET_MARK_END}\n"
        if using_lines:
            last = using_lines[-1]
            line_end = source.find("\n", last.end())
            using_at = len(source) if line_end < 0 else line_end + 1
        else:
            using_at = 0

    patched = source
    # Insert from the bottom up so earlier offsets stay valid.
    for position, block in sorted(((services_at, services_block), (mount_at, mount_block)), reverse=True):
        patched = patched[:position] + block + patched[position:]
    if using_block:
        patched = patched[:using_at] + using_block + patched[using_at:]

    if dry_run:
        return {
            "status": "dry_run",
            "entrypoint": os.path.relpath(entrypoint, workspace),
            "preview": f"{builder.group('builder')}.Services.AddTokensafe();\n{app.group('app')}.UseTokensafe();",
        }

    backup_path = _backup_path(workspace, entrypoint)
    os.makedirs(os.path.dirname(backup_path), exist_ok=True)
    shutil.copy2(entrypoint, backup_path)

    # `dotnet add package` rewrites the csproj: back it up so revert can undo it.
    project_backup = project_before = project_after = None
    try:
        with open(project, "r", encoding="utf-8") as handle:
            project_before_content = handle.read()
    except OSError:
        project_before_content = ""
    if _DOTNET_PACKAGE not in project_before_content:
        project_backup = _backup_path(workspace, project)
        os.makedirs(os.path.dirname(project_backup), exist_ok=True)
        shutil.copy2(project, project_backup)
        project_before = _sha256_file(project)

    with open(entrypoint, "w", encoding="utf-8") as handle:
        handle.write(patched)

    dependency_note, mutated = _ensure_dotnet_dependency(project)
    if mutated and project_backup:
        project_after = _sha256_file(project)
    build_ok, build_output = _dotnet_build(project) if dependency_note is None else (False, "skipped")
    if not build_ok:
        shutil.copy2(backup_path, entrypoint)
        os.unlink(backup_path)
        if project_backup and mutated and os.path.isfile(project_backup):
            shutil.copy2(project_backup, project)
            os.unlink(project_backup)
        return {
            "status": "reverted",
            "entrypoint": os.path.relpath(entrypoint, workspace),
            "reason": dependency_note or "dotnet build failed",
            "build": build_output[-800:],
        }

    _write_manifest(workspace, "dotnet", {
        "kind": "dotnet",
        "app": root,
        "entrypoint": entrypoint,
        "backup": backup_path,
        "patched_sha": _sha256_file(entrypoint) if os.path.isfile(entrypoint) else "",
        "framework": "aspnetcore",
        "project": project,
        "project_backup": project_backup,
        "project_before_sha": project_before,
        "project_after_sha": project_after,
    })
    return {
        "status": "patched",
        "entrypoint": os.path.relpath(entrypoint, workspace),
        "framework": "aspnetcore",
        "mode": "dotnet_mount",
        "backup": backup_path,
        "line": f"{app.group('app')}.UseTokensafe();",
        "dependency": f"{_DOTNET_PACKAGE}@{_DOTNET_PACKAGE_VERSION}",
    }


def revert_dotnet_patch(
    workspace: str, root: str = ".", manifest: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    if manifest is None:
        manifest = _read_manifest(workspace, "dotnet", ("dotnet_mount",), app=root)
    if manifest is None:
        return {"status": "clean", "reason": "no .NET patch manifest"}
    entrypoint = manifest.get("entrypoint")
    backup = manifest.get("backup")
    if not (entrypoint and backup and os.path.isfile(backup)):
        return {"status": "error", "reason": "backup missing; restore manually"}
    patched_sha = manifest.get("patched_sha")
    if patched_sha and os.path.isfile(entrypoint) and _sha256_file(entrypoint) != patched_sha:
        return {"status": "error", "reason": "modified_after_inject", "entrypoint": os.path.relpath(entrypoint, workspace)}
    shutil.copy2(backup, entrypoint)
    project = manifest.get("project") or _dotnet_web_project(workspace)
    project_backup = manifest.get("project_backup")
    project_after = manifest.get("project_after_sha")
    project_status = "unchanged"
    if project and project_backup and os.path.isfile(project_backup):
        if project_after and os.path.isfile(project) and _sha256_file(project) != project_after:
            project_status = "project_modified"
        else:
            shutil.copy2(project_backup, project)
            project_status = "restored"
    elif project and os.path.isfile(project):
        # Legacy manifest: no csproj backup, remove only the exact PackageReference.
        pattern = re.compile(
            r'[ \t]*<PackageReference\s+Include="' + re.escape(_DOTNET_PACKAGE) + r'"[^>]*/>[ \t]*\r?\n?'
        )
        try:
            with open(project, "r", encoding="utf-8") as handle:
                content = handle.read()
        except OSError:
            content = ""
        stripped, count = pattern.subn("", content)
        if count:
            with open(project, "w", encoding="utf-8") as handle:
                handle.write(stripped)
            project_status = "package_reference_removed"
    _delete_manifest(manifest)
    return {
        "status": "reverted",
        "entrypoint": os.path.relpath(entrypoint, workspace),
        "project": project_status,
    }
