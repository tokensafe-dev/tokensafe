"""Go entrypoint patching and revert."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.backend_release import BACKEND_RELEASE_TAG
from tokensafe.inject.common import (_MARK_BEGIN, _MARK_END, _app_root, _backup_path, _delete_manifest, _read_manifest, _sha256_file, _write_manifest)

# net/http has no Anchor line to patch: the adapter constructs the mux itself.
# The plan shows this recipe and apply() never rewrites the user's main.go.
_GO_MANUAL_SNIPPET = '''rt := oumv.NewRuntime(oumv.Config{Name: "app"})
mux := oumvstdhttp.NewServeMux(rt)
mux.Mount("/__oumv/rpc")
// imports:
//   oumv "github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
//   oumvstdhttp "github.com/tokensafe-dev/tokensafe-backend/go/pkg/adapters/stdhttp"'''

_GO_ADAPTERS = {
    "gin": (
        "oumvgin",
        "github.com/tokensafe-dev/tokensafe-backend/go/pkg/adapters/gin",
        "gin.New()",
        "gin.Default()",
        "\toumvgin.AutoMount(r)\n",
    ),
    "chi": (
        "oumvchi",
        "github.com/tokensafe-dev/tokensafe-backend/go/pkg/adapters/chi",
        "chi.NewRouter()",
        None,
        "\t_, _ = oumvchi.AutoMount(r)\n",
    ),
}


def _go_candidates(workspace: str) -> List[str]:
    candidates: List[str] = [os.path.join(workspace, "main.go")]
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in {"node_modules", ".git", "vendor", "testdata"}]
        if "main.go" in files and os.sep + "cmd" + os.sep in root + os.sep:
            candidates.append(os.path.join(root, "main.go"))
    existing = [c for c in candidates if os.path.isfile(c)]
    def _rank(p: str) -> tuple:
        rel = os.path.relpath(p, workspace).replace("\\", "/").lower()
        if rel == "main.go":
            return (0, rel)
        if "/api/" in rel or rel.startswith("cmd/api"):
            return (1, rel)
        if "/server/" in rel or rel.startswith("cmd/server"):
            return (2, rel)
        if "/worker" in rel or "/socket" in rel or "/backfill" in rel:
            return (5, rel)
        return (3, rel)
    return sorted(existing, key=_rank)


def find_go_entrypoint(workspace: str, framework: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """Returns (path, framework) for the first main.go that looks mountable.

    `nethttp`/`stdhttp` are returned too: they cannot be auto-patched, but a
    silent miss reads as "no Go app" when the honest answer is a manual recipe.
    """
    for path in _go_candidates(workspace):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                source = f.read()
        except OSError:
            continue
        detected = framework
        if not detected:
            if "gin-gonic/gin" in source:
                detected = "gin"
            elif "go-chi/chi" in source:
                detected = "chi"
            elif "tokensafe-dev/tokensafe-backend/go/pkg/adapters/stdhttp" in source:
                detected = "stdhttp"
            elif "http.NewServeMux(" in source:
                detected = "nethttp"
        if detected in _GO_ADAPTERS and "func main(" in source:
            return path, detected
        if detected in ("stdhttp", "nethttp") and "func main(" in source:
            return path, detected
    return None, None


def _go_anchor(source: str, framework: str) -> Optional[int]:
    """Insertion point: right after the router is constructed.

    Middleware is frozen at route registration (gin and chi both), so mounting
    before ``r.Run`` was too late: routes were captured, but no request ever
    produced an L4 trace. The adapters refresh their route table on the first
    request, so the early anchor keeps both L1 routes and L4 traces.
    """
    _, _, anchor_a, anchor_b, _ = _GO_ADAPTERS[framework]
    for anchor in (anchor_a, anchor_b):
        if not anchor:
            continue
        idx = source.find(anchor)
        if idx == -1:
            continue
        line_end = source.find("\n", idx)
        return line_end if line_end != -1 else len(source)

    for marker in ("r.Run(", ".ListenAndServe(", "ListenAndServeTLS("):
        idx = source.find(marker)
        if idx != -1:
            return source.rfind("\n", 0, idx) + 1
    return None


def go_patch_state(workspace: str, root: str = ".", framework: Optional[str] = None) -> Dict[str, Any]:
    fw_hint = framework if framework in ("gin", "chi") else None
    path, detected_fw = find_go_entrypoint(_app_root(workspace, root), framework=fw_hint)
    framework = detected_fw
    if not path:
        return {"patched": False, "entrypoint": None, "framework": None}
    with open(path, "r", encoding="utf-8") as f:
        source = f.read()
    return {
        "patched": _MARK_BEGIN in source,
        "entrypoint": os.path.relpath(path, workspace),
        "framework": framework,
    }

_GO_MODULE = "github.com/tokensafe-dev/tokensafe-backend/go"

# Keep in step with the backend release tag (go/vX.Y.Z): injection must never
# downgrade an adapter that is already newer than this pin.
_GO_MODULE_VERSION = BACKEND_RELEASE_TAG


def _version_tuple(tag: str):
    """`v1.2.3` -> (1, 2, 3); raises ValueError when the tag is not semver."""
    parts = tag.lstrip("v").split(".")
    if len(parts) < 2:
        raise ValueError(tag)
    return tuple(int(part) for part in parts[:3] + ["0"] * (3 - len(parts[:3])))


def _ensure_go_dependency(workspace: str) -> Optional[str]:
    """Adds the adapter module to go.mod when missing. Returns an error reason or None."""
    go_mod = os.path.join(workspace, "go.mod")
    if not os.path.isfile(go_mod):
        return None
    try:
        with open(go_mod, "r", encoding="utf-8") as f:
            content = f.read()
    except OSError as exc:
        return f"cannot read go.mod: {exc}"

    # Never downgrade: a project already on a newer go/v* tag keeps it, and an
    # older requirement is raised to the pin.
    match = re.search(re.escape(_GO_MODULE) + r"\s+v([0-9][\w.+-]*)", content)
    if match and _version_tuple(f"v{match.group(1)}") >= _version_tuple(_GO_MODULE_VERSION):
        return None

    go_bin = shutil.which("go")
    if not go_bin:
        return "go is not on PATH: cannot add the adapter dependency"

    try:
        proc = subprocess.run(
            [go_bin, "get", f"{_GO_MODULE}@{_GO_MODULE_VERSION}"],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=180,
        )
    except Exception as exc:  # pragma: no cover - defensive
        return f"go get failed to run: {exc}"
    if proc.returncode != 0:
        output = (proc.stderr or proc.stdout or "").strip().splitlines()
        return "go get failed: " + (output[0] if output else "unknown error")
    return None


def _go_tidy(workspace: str) -> Tuple[bool, str]:
    """Runs `go mod tidy` after the import exists (tidy before would drop it)."""
    go_bin = shutil.which("go")
    if not go_bin:
        return True, "go not found on PATH — tidy skipped"
    try:
        proc = subprocess.run(
            [go_bin, "mod", "tidy"],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=180,
        )
    except Exception as exc:  # pragma: no cover - defensive
        return True, f"tidy failed to run: {exc}"
    return proc.returncode == 0, (proc.stderr or proc.stdout or "").strip()

_GO_SERVE_PATTERNS = {
    # `r.Run(":8080")` — gin
    "gin": re.compile(r'(?m)^(?P<indent>[ \t]*)(?P<router>[A-Za-z_]\w*)\.Run\((?P<addr>[^()\n]*)\)[ \t]*$'),
    # `http.ListenAndServe(":8080", r)` — chi
    "chi": re.compile(
        r'(?m)^(?P<indent>[ \t]*)http\.ListenAndServe\((?P<addr>[^,()\n]+),\s*(?P<router>[A-Za-z_]\w*)\)[ \t]*$'
    ),
}


def _go_router_var(source: str, framework: str) -> Optional[str]:
    _, _, anchor_a, anchor_b, _ = _GO_ADAPTERS[framework]
    for anchor in (anchor_a, anchor_b):
        if not anchor:
            continue
        idx = source.find(anchor)
        if idx == -1:
            continue
        line_start = source.rfind("\n", 0, idx) + 1
        line_end = source.find("\n", idx)
        line = source[line_start : line_end if line_end != -1 else len(source)]
        match = re.search(r"([A-Za-z_]\w*)\s*:?=\s*" + re.escape(anchor), line)
        if match:
            return match.group(1)
    return None


def _wrap_go_serve(source: str, framework: str) -> Optional[Tuple[str, str]]:
    """Rewrites a simple serve call to the discovery-announcing wrapper.

    `r.Run(":8080")` → `oumvgin.AutoMountAndServe(r, ":8080")`, so the §9.2
    descriptor carries the port the kernel actually assigned. Only a one-line call
    with no nested parentheses is rewritten; anything else falls back to a bare
    AutoMount (the user can swap the serve call manually).
    """
    pattern = _GO_SERVE_PATTERNS.get(framework)
    if pattern is None:
        return None
    router_var = _go_router_var(source, framework)
    for match in pattern.finditer(source):
        if router_var and match.group("router") != router_var:
            continue
        alias = _GO_ADAPTERS[framework][0]
        router = match.group("router")
        addr = match.group("addr").strip()
        indent = match.group("indent")
        block = (
            f"{indent}{_MARK_BEGIN}\n"
            f"{indent}if err := {alias}.AutoMountAndServe({router}, {addr}); err != nil {{\n"
            f"{indent}\tlog.Fatal(err)\n"
            f"{indent}}}\n"
            f"{indent}{_MARK_END}\n"
        )
        return source[: match.start()] + block + source[match.end() :], block.strip()
    return None


def _go_origin_from_addr(addr: str, scheme: str = "http") -> Optional[str]:
    """`":8080"` / `"0.0.0.0:8080"` -> `http://127.0.0.1:8080`; dynamic addrs -> None."""
    addr = str(addr or "").strip().strip('"').strip()
    if not addr or "(" in addr or "$" in addr:
        return None
    host, sep, port = addr.rpartition(":")
    if not sep or not port.isdigit() or int(port) == 0:
        return None
    host = host.strip("[]")
    if host in ("", "0.0.0.0", "::", "+", "*"):
        host = "127.0.0.1"
    return f"{scheme}://{host}:{port}"


def _go_literal_listen_addr(source: str, framework: str) -> Optional[str]:
    """The origin a mounted runtime can honestly advertise, when the source names it.

    The port must be a literal: `r.Run(port())` or an env lookup is not a fact the
    injector may bake into the discovery registry.
    """
    if framework == "gin":
        for match in re.finditer(r'\.Run\(\s*"([^"]+)"\s*\)', source):
            origin = _go_origin_from_addr(match.group(1))
            if origin:
                return origin
        return None
    if framework == "chi":
        match = re.search(r'http\.ListenAndServeTLS\(\s*"([^"]+)"', source)
        if match:
            origin = _go_origin_from_addr(match.group(1), "https")
            if origin:
                return origin
        match = re.search(r'http\.ListenAndServe\(\s*"([^"]+)"', source)
        if match:
            origin = _go_origin_from_addr(match.group(1))
            if origin:
                return origin
        # `srv := &http.Server{Addr: ":9090", ...}; srv.ListenAndServe()`
        match = re.search(r'Addr:\s*"([^"]+)"', source)
        if match:
            scheme = "https" if "ListenAndServeTLS(" in source else "http"
            return _go_origin_from_addr(match.group(1), scheme)
    return None


def _ensure_std_import(source: str, package: str) -> str:
    if re.search(r'^\s*(?:\w+\s+)?"%s"\s*$' % re.escape(package), source, re.M):
        return source
    idx = source.find("import (")
    if idx == -1:
        return source
    line_end = source.find("\n", idx)
    if line_end == -1:
        return source
    return source[: line_end + 1] + f'\t"{package}"\n' + source[line_end + 1 :]


def apply_go_patch(workspace: str, dry_run: bool = False, root: str = ".") -> Dict[str, Any]:
    """Ensures the module dependency, inserts the AutoMount call, validates with `go build`.

    The original file is backed up first and restored byte-for-byte if any step fails.
    """
    root_dir = _app_root(workspace, root)
    path, framework = find_go_entrypoint(root_dir)
    if not path or not framework:
        return {"status": "skipped", "reason": "no mountable Go entrypoint (main.go with gin/chi/net/http) found"}
    if framework in ("nethttp", "stdhttp"):
        return {
            "status": "manual",
            "entrypoint": os.path.relpath(path, workspace),
            "framework": "net/http",
            "reason": (
                "net/http needs the stdhttp adapter's mux; replace http.NewServeMux() "
                "with oumvstdhttp.NewServeMux(rt) and mount the RPC path"
            ),
            "snippet": _GO_MANUAL_SNIPPET,
        }

    with open(path, "r", encoding="utf-8") as f:
        original = f.read()

    if _MARK_BEGIN in original:
        return {"status": "already-patched", "entrypoint": path, "framework": framework}

    anchor = _go_anchor(original, framework)
    alias, import_path, _, _, call = _GO_ADAPTERS[framework]
    wrapped = _wrap_go_serve(original, framework)
    if wrapped is None and anchor is None:
        return {
            "status": "skipped",
            "reason": f"could not find router construction ({framework}) in {os.path.relpath(path, workspace)}",
        }

    if wrapped is not None:
        patched, preview = wrapped
        patched = _ensure_std_import(patched, "log")
    else:
        mount_call = call.rstrip("\n")
        public_url = _go_literal_listen_addr(original, framework)
        if public_url:
            # §9.2: a mounted runtime cannot recover the listen address itself, so the
            # literal one from the serve call is handed over explicitly.
            mount_call = mount_call.replace(
                "AutoMount(r)", f'AutoMount(r, {alias}.Options{{PublicURL: "{public_url}"}})'
            )
        insert = f"\t{_MARK_BEGIN}\n{mount_call}\n\t{_MARK_END}\n"
        patched = original[:anchor] + insert + original[anchor:]
        preview = insert.strip()

    import_line = f'\t{alias} "{import_path}"\n'
    if import_path not in patched:
        import_idx = patched.find("import (")
        if import_idx == -1:
            return {"status": "skipped", "reason": "no parenthesised import block to extend"}
        line_end = patched.find("\n", import_idx)
        patched = patched[: line_end + 1] + import_line + patched[line_end + 1 :]

    if dry_run:
        return {
            "status": "would-patch",
            "entrypoint": os.path.relpath(path, workspace),
            "framework": framework,
            "mode": "serve" if wrapped is not None else "mount",
            "preview": preview,
        }

    backup_path = _backup_path(workspace, path)
    os.makedirs(os.path.dirname(backup_path), exist_ok=True)
    shutil.copy2(path, backup_path)
    module_backups: List[Dict[str, Any]] = []
    for mod_file in ("go.mod", "go.sum"):
        src = os.path.join(root_dir, mod_file)
        if os.path.isfile(src):
            dst = _backup_path(workspace, src)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            module_backups.append({
                "path": src,
                "backup": dst,
                "before_sha": _sha256_file(src),
                "created": False,
            })
        else:
            # `go get` may create go.sum; revert must remove it, not leave it.
            module_backups.append({"path": src, "backup": None, "before_sha": None, "created": True})

    # The dependency must be added *after* the backups: `go get` rewrites
    # go.mod/go.sum, and a backup taken afterwards would restore the dependency
    # instead of the pre-inject bytes.
    dep_error = _ensure_go_dependency(root_dir)
    if dep_error:
        if os.path.isfile(backup_path):
            os.unlink(backup_path)
        for module in module_backups:
            backup = module.get("backup")
            if backup and os.path.isfile(backup):
                os.unlink(backup)
        return {"status": "skipped", "reason": dep_error}

    with open(path, "w", encoding="utf-8") as f:
        f.write(patched)

    tidy_ok, tidy_output = _go_tidy(root_dir)
    build_ok, build_output = _go_build(root_dir) if tidy_ok else (False, tidy_output)
    if not build_ok:
        shutil.copy2(backup_path, path)
        for module in module_backups:
            if module.get("created"):
                if os.path.isfile(module["path"]):
                    os.remove(module["path"])
            elif module.get("backup"):
                shutil.copy2(module["backup"], module["path"])
        first_error = next((line for line in build_output.splitlines() if line.strip()), "")
        return {
            "status": "reverted",
            "reason": "go build failed after the patch — original file restored"
                      + (f" ({first_error.strip()})" if first_error else ""),
            "build_output": build_output[-1200:],
        }

    for module in module_backups:
        if os.path.isfile(module["path"]):
            module["after_sha"] = _sha256_file(module["path"])
    _write_manifest(workspace, "go", {
        "kind": "go",
        "app": root,
        "entrypoint": path,
        "backup": backup_path,
        "patched_sha": _sha256_file(path) if os.path.isfile(path) else "",
        "framework": framework,
        "mode": "serve" if wrapped is not None else "mount",
        "modules": module_backups,
    })

    return {
        "status": "patched",
        "entrypoint": os.path.relpath(path, workspace),
        "framework": framework,
        "mode": "serve" if wrapped is not None else "mount",
        "backup": backup_path,
        "line": (preview.splitlines()[1].strip() if wrapped is not None else call.strip()),
    }


def _go_build(workspace: str) -> Tuple[bool, str]:
    go_bin = shutil.which("go")
    if not go_bin:
        return True, "go not found on PATH — build validation skipped"
    try:
        proc = subprocess.run(
            [go_bin, "build", "./..."],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=120,
        )
        return proc.returncode == 0, (proc.stderr or proc.stdout or "").strip()
    except subprocess.TimeoutExpired as exc:  # pragma: no cover - defensive
        return False, f"build validation timed out: {exc}"
    except OSError as exc:  # pragma: no cover - defensive
        return False, f"build validation failed to run: {exc}"


def revert_go_patch(
    workspace: str, root: str = ".", manifest: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    if manifest is None:
        manifest = _read_manifest(workspace, "go", ("serve", "mount", "go_patch"), app=root)
    if manifest is None:
        return {"status": "nothing-to-revert"}
    target = manifest.get("entrypoint")
    backup = manifest.get("backup")
    if not target or not backup or not os.path.isfile(backup):
        return {"status": "error", "reason": "backup missing"}
    patched_sha = manifest.get("patched_sha")
    if patched_sha and os.path.isfile(target) and _sha256_file(target) != patched_sha:
        return {
            "status": "error",
            "reason": "modified_after_inject",
            "entrypoint": os.path.relpath(target, workspace),
        }
    shutil.copy2(backup, target)
    modules: List[Dict[str, str]] = []
    for module in manifest.get("modules") or []:
        path, module_backup = module.get("path"), module.get("backup")
        after = module.get("after_sha")
        if module.get("created"):
            if not path or not os.path.isfile(path):
                modules.append({"path": path or "?", "status": "absent"})
                continue
            if after and _sha256_file(path) != after:
                modules.append({"path": os.path.relpath(path, workspace), "status": "modules_modified"})
                continue
            os.remove(path)
            modules.append({"path": os.path.relpath(path, workspace), "status": "removed"})
            continue
        if not (path and module_backup and os.path.isfile(module_backup)):
            modules.append({"path": path or "?", "status": "backup-missing"})
            continue
        if after and os.path.isfile(path) and _sha256_file(path) != after:
            modules.append({"path": os.path.relpath(path, workspace), "status": "modules_modified"})
            continue
        shutil.copy2(module_backup, path)
        modules.append({"path": os.path.relpath(path, workspace), "status": "restored"})
    _delete_manifest(manifest)
    return {
        "status": "reverted",
        "entrypoint": os.path.relpath(target, workspace),
        "modules": modules,
    }
