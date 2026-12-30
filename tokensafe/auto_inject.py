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
import hashlib
import json
import os

from tokensafe import angular_cli
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from tokensafe import oumv_policy
from tokensafe.backend_release import BACKEND_DOTNET_VERSION, BACKEND_NPM_VERSION, BACKEND_RELEASE_TAG
from tokensafe.retrofit import detect_project_stack, generate_config, get_adapters_catalog

_PYHOOKS_DIRNAME = "pyhooks"
_INJECT_DIRNAME = "inject"
_MARK_BEGIN = "// tokensafe:oumv:begin"
_MARK_END = "// tokensafe:oumv:end"

# net/http has no Anchor line to patch: the adapter constructs the mux itself.
# The plan shows this recipe and apply() never rewrites the user's main.go.
_GO_MANUAL_SNIPPET = '''rt := oumv.NewRuntime(oumv.Config{Name: "app"})
mux := oumvstdhttp.NewServeMux(rt)
mux.Mount("/__oumv/rpc")
// imports:
//   oumv "github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
//   oumvstdhttp "github.com/tokensafe-dev/tokensafe-backend/go/pkg/adapters/stdhttp"'''

# WSGI hosts (Flask, Django) are certified adapters but mount explicitly: the
# adapter wraps the WSGI application, so there is no app factory or mux line to
# patch safely. The plan shows the recipe and apply() writes nothing.
_PY_MANUAL_SNIPPETS = {
    "flask": '''# in the app factory, after `app = Flask(__name__)`
from tokensafe_python.adapters.flask import mount_tokensafe
mount_tokensafe(app)   # wraps app.wsgi_app; routes come from app.url_map''',
    "django": '''# in <project>/wsgi.py, after `application = get_wsgi_application()`
from tokensafe_python.adapters.django import mount_tokensafe
application = mount_tokensafe(application)''',
}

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


def _tokensafe_home() -> str:
    return os.environ.get("TOKENSAFE_HOME") or os.path.expanduser("~/.tokensafe")


def _workspace_id(workspace: str) -> str:
    return hashlib.sha256(os.path.realpath(workspace).encode("utf-8")).hexdigest()[:16]


def _inject_dir(workspace: str) -> str:
    return os.path.join(_tokensafe_home(), _INJECT_DIRNAME, _workspace_id(workspace))


def _manifest_path(workspace: str, kind: str, app: str = ".") -> str:
    """One manifest per adapter kind *and app*: a monorepo can carry several Go
    services at once, and a single shared file would lose the first one's backup."""
    suffix = ""
    if app and app not in (".", ""):
        suffix = "--" + hashlib.sha256(app.encode("utf-8")).hexdigest()[:12]
    return os.path.join(_inject_dir(workspace), "manifests", f"{kind}{suffix}.json")


def _write_manifest(workspace: str, kind: str, payload: Dict[str, Any]) -> str:
    path = _manifest_path(workspace, kind, payload.get("app") or ".")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    return path


def _read_manifest(workspace: str, kind: str, legacy_modes: tuple, app: str = ".") -> Optional[Dict[str, Any]]:
    """Own manifest first; a legacy single manifest.json only when its mode belongs
    to this adapter (the old file was shared by every kind)."""
    own = _manifest_path(workspace, kind, app)
    if os.path.isfile(own):
        try:
            with open(own, "r", encoding="utf-8") as f:
                data = json.load(f)
            data["_manifest"] = own
            return data
        except Exception:
            return None
    # The shared legacy file belongs to the workspace root only; a nested app
    # must never consume the root app's backup.
    if app not in (".", ""):
        return None
    legacy = os.path.join(_inject_dir(workspace), "manifest.json")
    if os.path.isfile(legacy):
        try:
            with open(legacy, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None
        if data.get("mode") in legacy_modes:
            data["_manifest"] = legacy
            return data
    return None


def _delete_manifest(manifest: Dict[str, Any]) -> None:
    path = manifest.get("_manifest")
    if path and os.path.isfile(path):
        os.unlink(path)


def _backup_path(workspace: str, path: str) -> str:
    """Byte-exact backup location for one patched source file."""
    return os.path.join(
        _inject_dir(workspace),
        os.path.relpath(path, workspace).replace(os.sep, "__") + ".bak",
    )


def _app_root(workspace: str, root: Optional[str]) -> str:
    """Absolute directory of one detected app; `.` is the workspace itself."""
    if not root or root in (".", ""):
        return os.path.abspath(workspace)
    return os.path.abspath(os.path.join(workspace, root))


def pyhooks_dir() -> str:
    return os.path.join(_tokensafe_home(), _PYHOOKS_DIRNAME)


# --------------------------------------------------------------------------- #
# Python autoload (no repository changes)
# --------------------------------------------------------------------------- #

_SITECUSTOMIZE = '''"""TokenSafe OUMV autoload (generated) — see `tokensafe inject --status`.

Mounts `mount_tokensafe(app)` on a FastAPI app the moment uvicorn resolves it.
Inert unless TOKENSAFE_OUMV_AUTOMOUNT=1, which `tokensafe run-backend` sets.

TOKENSAFE_OUMV_READ_ONLY=1 mounts the spec §8.5 read-only deployment: the writing
methods are not registered at all, so applyEdit/previewEdit/verify/build answer
-32601 instead of being refused by a handler.

Python imports only the first `sitecustomize` on sys.path, and this directory is
prepended to PYTHONPATH, so the one it shadows (a venv's, a distro's, the
project's own) is located and run below.
"""
import os


def _tokensafe_chain_sitecustomize():
    import sys
    import importlib.machinery
    import importlib.util

    try:
        here = os.path.dirname(os.path.realpath(__file__))
    except NameError:
        return
    rest = [p for p in sys.path if os.path.realpath(p or os.curdir) != here]
    try:
        spec = importlib.machinery.PathFinder.find_spec("sitecustomize", rest)
    except Exception:
        return
    if spec is None or spec.loader is None or not spec.origin:
        return
    if os.path.realpath(spec.origin) == os.path.realpath(__file__):
        return
    try:
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception as exc:  # the shadowed hook's own failure stays visible
        print(f"[tokensafe] chained sitecustomize {spec.origin} failed: {exc}", file=sys.stderr)


_tokensafe_chain_sitecustomize()

if os.environ.get("TOKENSAFE_OUMV_AUTOMOUNT") == "1":
    _READ_ONLY = os.environ.get("TOKENSAFE_OUMV_READ_ONLY") in ("1", "true", "yes", "on")

    def _install():
        try:
            from tokensafe_python.adapters.fastapi import mount_tokensafe as _mount
        except Exception:  # tokensafe-python not installed — nothing to do
            return

        import uvicorn.importer as _importer

        if getattr(_importer.import_from_string, "_tokensafe_wrapped", False):
            return

        _original = _importer.import_from_string

        def _patched(import_str, *args, **kwargs):
            app = _original(import_str, *args, **kwargs)
            try:
                _mount(app, read_only=_READ_ONLY)
            except Exception as exc:  # never break the user's server
                import sys
                print(f"[tokensafe] OUMV autoload skipped: {exc}", file=sys.stderr)
            return app

        _patched._tokensafe_wrapped = True
        _importer.import_from_string = _patched

        # uvicorn/config.py binds the function by name at import time, so patching
        # the module attribute alone is not enough.
        try:
            import uvicorn.config as _config
            _config.import_from_string = _patched
        except Exception:
            pass

    _install()
'''


def ensure_python_autoload() -> Dict[str, Any]:
    """Writes the global sitecustomize hook. Returns what was done."""
    target_dir = pyhooks_dir()
    target = os.path.join(target_dir, "sitecustomize.py")
    os.makedirs(target_dir, exist_ok=True)
    current = None
    if os.path.isfile(target):
        with open(target, "r", encoding="utf-8") as f:
            current = f.read()
    if current == _SITECUSTOMIZE:
        return {"status": "unchanged", "path": target}
    with open(target, "w", encoding="utf-8") as f:
        f.write(_SITECUSTOMIZE)
    return {"status": "written", "path": target}


def python_autoload_present() -> bool:
    target = os.path.join(pyhooks_dir(), "sitecustomize.py")
    try:
        with open(target, "r", encoding="utf-8") as f:
            return f.read() == _SITECUSTOMIZE
    except OSError:
        return False


def revert_python_autoload(
    workspace: str, manifest: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Removes the global hook only when no other workspace still uses it."""
    if manifest is None:
        manifest = _read_manifest(workspace, "python", ("python_autoload",))
    if manifest is None:
        return {"status": "clean", "reason": "no Python autoload manifest"}
    _delete_manifest(manifest)
    others = glob.glob(
        os.path.join(_tokensafe_home(), _INJECT_DIRNAME, "*", "manifests", "python*.json")
    )
    if others:
        return {"status": "kept", "reason": f"{len(others)} other workspace manifest(s) still use it"}
    target = os.path.join(pyhooks_dir(), "sitecustomize.py")
    if not os.path.isfile(target):
        return {"status": "absent"}
    try:
        with open(target, "r", encoding="utf-8") as f:
            current = f.read()
    except OSError:
        return {"status": "error", "reason": "cannot read sitecustomize.py"}
    if current != _SITECUSTOMIZE:
        return {"status": "modified", "path": target}
    os.remove(target)
    return {"status": "removed", "path": target}


def _config_state_path(workspace: str) -> str:
    return os.path.join(_inject_dir(workspace), "config.json")


def _write_config_state(workspace: str, path: str, created: bool) -> None:
    state_path = _config_state_path(workspace)
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    previous: Dict[str, Any] = {}
    if os.path.isfile(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as handle:
                previous = json.load(handle)
        except Exception:
            previous = {}
    owned = bool(created)
    sha = _sha256_file(path) if created and path and os.path.isfile(path) else None
    # A second `inject` sees the file it created and would otherwise record
    # `created: false`, leaving the config behind after --revert.
    if not owned and previous.get("created") and previous.get("path") == path:
        owned = True
        sha = previous.get("sha") or (_sha256_file(path) if path and os.path.isfile(path) else None)
    payload = {"path": path, "created": owned, "sha": sha}
    with open(state_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)


def revert_config(workspace: str) -> Dict[str, Any]:
    """Removes .tokensafe/oumv.json only when inject created it and it is unchanged."""
    state_path = _config_state_path(workspace)
    if not os.path.isfile(state_path):
        return {"status": "nothing-to-revert"}
    try:
        with open(state_path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except Exception:
        return {"status": "error", "reason": "unreadable config state"}
    os.unlink(state_path)
    path = state.get("path")
    if not state.get("created"):
        return {"status": "preserved", "reason": "config existed before inject"}
    if not path or not os.path.isfile(path):
        return {"status": "absent"}
    sha = state.get("sha")
    if sha and _sha256_file(path) != sha:
        return {"status": "config_modified", "path": path}
    os.remove(path)
    return {"status": "removed", "path": path}


def backend_env(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Environment that activates the Python autoload hook without touching the repo."""
    base = dict(env if env is not None else os.environ)
    existing = base.get("PYTHONPATH", "")
    hook = pyhooks_dir()
    base["PYTHONPATH"] = f"{hook}{os.pathsep}{existing}" if existing else hook
    base["TOKENSAFE_OUMV_AUTOMOUNT"] = "1"
    # P0-2 follow-up: Go's environment detection fails closed when no tier is set,
    # and `run-backend` is a development launcher by definition. Name the tier for
    # runtimes that require one; an explicit production value always wins.
    if not any(base.get(name) for name in ("APP_ENV", "ENVIRONMENT", "GO_ENV")):
        base["APP_ENV"] = "development"
    if oumv_policy.current()[0] == oumv_policy.PROFILE_READ_ONLY:
        base["TOKENSAFE_OUMV_READ_ONLY"] = "1"
    return base


def python_run_hint(workspace: str) -> str:
    """The command an agent should use to start a FastAPI dev server with OUMV."""
    prefix = ""
    if oumv_policy.current()[0] == oumv_policy.PROFILE_READ_ONLY:
        prefix = "TOKENSAFE_OUMV_READ_ONLY=1 "
    return (
        f'{prefix}TOKENSAFE_OUMV_AUTOMOUNT=1 PYTHONPATH="{pyhooks_dir()}:$PYTHONPATH" '
        "uvicorn <module:app> --reload"
    )


# --------------------------------------------------------------------------- #
# Go one-line patch (reversible)
# --------------------------------------------------------------------------- #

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


# --------------------------------------------------------------------------- #
# Plan / apply / revert for the CLI and the first-prompt hook
# --------------------------------------------------------------------------- #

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



# Next.js App Router: the adapter is a Route Handler created by the npm package.
# Nothing is patched inside app components — `tokensafe inject` writes three files
# (RPC route, bridge route, instrumentation-client) and `--revert` removes exactly
# what it created, so the worktree returns to its old shape.
_NEXT_RPC_REL = ("api", "tokensafe", "route.ts")
_NEXT_BRIDGE_REL = ("api", "tokensafe", "bridge", "route.ts")
_NEXT_INSTRUMENTATION = "instrumentation-client.ts"
# `instrumentation-client` exists since Next 15.3; older apps get the route files
# and a manual snippet instead of a pretend install.
_NEXT_INSTRUMENTATION_MIN = (15, 3)

_NEXT_RPC_SOURCE = """// TokenSafe OUMV Route Handler (App Router, wire 1.6.0).
// Generated by `tokensafe inject`; delete this file (or run `tokensafe inject --revert`) to unmount.
import { createNextRouteHandlers } from 'tokensafe-backend-node';

const handlers = createNextRouteHandlers({
  workspaceDir: process.cwd(),
  // Spec §7.4: binds this runtime to the page broker (BridgeBroker), so client
  // components are observable and DOM-target verify reaches the live tab.
  bridge: true,
  publicUrl: `${process.env.TOKENSAFE_OUMV_PUBLIC_URL ?? 'http://127.0.0.1:3000'}/api/tokensafe`,
});

export const POST = handlers.POST;
export const GET = handlers.GET;
"""

_NEXT_BRIDGE_SOURCE = """// TokenSafe OUMV Bridge Route Handler (App Router, spec §7.4).
// Generated by `tokensafe inject`; delete this file (or run `tokensafe inject --revert`) to unmount.
// The page registers for a short-lived session token, pushes snapshots and
// traces, and receives observe/verify commands. 404 in production.
import { createNextBridgeHandlers } from 'tokensafe-backend-node';

const bridge = createNextBridgeHandlers({ workspaceDir: process.cwd() });

export const GET = bridge.GET;
export const POST = bridge.POST;
"""

_NEXT_INSTRUMENTATION_SOURCE = """// TokenSafe OUMV client bridge (spec §7.4).
// Generated by `tokensafe inject`; delete this file (or run `tokensafe inject --revert`) to unmount.
// Next >= 15.3 loads this module in the browser before the app code, which is
// what lets the bridge see client components. installNextBridge() is a no-op in
// a production build.
import { installNextBridge } from 'tokensafe-backend-node/next-bridge';

installNextBridge();
"""

# The v1 generator wrote one file without the bridge; kept verbatim so an upgrade
# can recognise its own output and replace it, and never a user-edited route.
_NEXT_LEGACY_ROUTE_SOURCE = """// TokenSafe OUMV Route Handler (App Router, wire 1.6.0).
// Generated by `tokensafe inject`; delete this file (or run `tokensafe inject --revert`) to unmount.
import { createNextRouteHandlers } from 'tokensafe-backend-node';

const handlers = createNextRouteHandlers({
  workspaceDir: process.cwd(),
  publicUrl: `${process.env.TOKENSAFE_OUMV_PUBLIC_URL ?? 'http://127.0.0.1:3000'}/__oumv/rpc`,
});

export const POST = handlers.POST;
export const GET = handlers.GET;
"""


def _next_app_dir(workspace: str) -> Tuple[str, str]:
    """Next keeps the App Router at app/ or src/app/; both are first-class."""
    src_app = os.path.join(workspace, "src", "app")
    if os.path.isdir(src_app):
        return src_app, "src"
    return os.path.join(workspace, "app"), ""


def next_route_path(workspace: str) -> str:
    app_dir, _ = _next_app_dir(workspace)
    return os.path.join(app_dir, *_NEXT_RPC_REL)


def _next_instrumentation_path(workspace: str) -> str:
    _, source_root = _next_app_dir(workspace)
    # Next resolves instrumentation-client from the project root, or src/ when the
    # app itself lives under src/.
    return os.path.join(workspace, source_root, _NEXT_INSTRUMENTATION) if source_root else os.path.join(workspace, _NEXT_INSTRUMENTATION)


def _next_instrumentation_candidates(workspace: str) -> List[str]:
    """Every extension Next would load, so we never shadow a user's own loader."""
    base = os.path.splitext(_next_instrumentation_path(workspace))[0]
    return [base + ext for ext in (".ts", ".js", ".tsx", ".jsx", ".mjs")]


def _next_existing_instrumentation(workspace: str) -> Optional[str]:
    for path in _next_instrumentation_candidates(workspace):
        if os.path.isfile(path):
            return path
    return None


def _file_mentions(path: Optional[str], needle: str) -> bool:
    if not path or not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return needle in handle.read()
    except Exception:
        return False


def _next_instrumentation_installed(workspace: str) -> bool:
    return _file_mentions(_next_existing_instrumentation(workspace), "installNextBridge")


def _next_files(workspace: str) -> List[Tuple[str, str]]:
    app_dir, _ = _next_app_dir(workspace)
    files: List[Tuple[str, str]] = [
        (os.path.join(app_dir, *_NEXT_RPC_REL), _NEXT_RPC_SOURCE),
        (os.path.join(app_dir, *_NEXT_BRIDGE_REL), _NEXT_BRIDGE_SOURCE),
    ]
    # Next <15.3 never loads instrumentation-client, so writing it would be a file
    # that pretends to work. Those apps get the two route files plus the manual
    # snippet; the bridge itself is unchanged once the loader exists.
    if next_bridge_mode(workspace) == "instrumentation":
        existing = _next_existing_instrumentation(workspace)
        if existing is None:
            files.append((_next_instrumentation_path(workspace), _NEXT_INSTRUMENTATION_SOURCE))
        # An existing loader is the user's file: never create a second one next to
        # it. apply() reports whether it already calls installNextBridge().
    return files


def _parse_next_version(raw: Any) -> Optional[Tuple[int, int]]:
    text = str(raw or "").strip().lstrip("^~>= v")
    match = re.match(r"(\d+)(?:\.(\d+))?", text)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2) or 0)


def next_bridge_mode(workspace: str) -> str:
    """`instrumentation` when Next >= 15.3 can load the client, else `manual`."""
    package_json = os.path.join(workspace, "package.json")
    try:
        with open(package_json, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        return "manual"
    deps = {}
    for key in ("dependencies", "devDependencies"):
        deps.update(data.get(key) or {})
    version = _parse_next_version(deps.get("next"))
    if version is None:
        return "manual"
    return "instrumentation" if version >= _NEXT_INSTRUMENTATION_MIN else "manual"


def next_patch_state(workspace: str, root: str = ".") -> Dict[str, Any]:
    root_dir = _app_root(workspace, root)
    files = _next_files(root_dir)
    existing = [path for path, _ in files if os.path.isfile(path)]
    loader = _next_existing_instrumentation(root_dir)
    installed = _next_instrumentation_installed(root_dir)
    mode = next_bridge_mode(root_dir)
    return {
        "entrypoint": existing[0] if existing else None,
        "patched": len(existing) == len(files) and (mode != "instrumentation" or installed),
        "files": [os.path.relpath(path, workspace) for path, _ in files],
        "missing": [os.path.relpath(path, workspace) for path, _ in files if not os.path.isfile(path)],
        "bridge": mode,
        "instrumentation": os.path.relpath(loader, workspace) if loader else None,
        "instrumentation_installed": installed,
    }


def _next_route_has_bridge(path: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return "bridge: true" in handle.read()
    except Exception:
        return False


def _next_manual_note(workspace: str, root_dir: str, files: List[Tuple[str, str]], mode: str) -> Optional[Dict[str, str]]:
    snippet = "import { installNextBridge } from 'tokensafe-backend-node/next-bridge';\ninstallNextBridge();"
    if mode == "manual":
        return {
            "reason": "instrumentation-client requires Next >= 15.3; load the bridge by hand in this app",
            "snippet": snippet,
        }
    loader = _next_existing_instrumentation(root_dir)
    own_paths = {path for path, _ in files}
    if loader and loader not in own_paths and not _next_instrumentation_installed(root_dir):
        return {
            "reason": f"{os.path.relpath(loader, workspace)} already exists — add the installer call to it instead of letting the engine shadow it",
            "snippet": snippet,
        }
    return None


def apply_next_patch(workspace: str, dry_run: bool = False, root: str = ".") -> Dict[str, Any]:
    root_dir = _app_root(workspace, root)
    files = _next_files(root_dir)
    mode = next_bridge_mode(root_dir)
    entrypoint = os.path.relpath(files[0][0], workspace)
    actions: List[Dict[str, str]] = []
    created: List[str] = []
    restore: Dict[str, str] = {}

    for path, source in files:
        rel = os.path.relpath(path, workspace)
        if os.path.isfile(path):
            if path == files[0][0] and not _next_route_has_bridge(path):
                try:
                    with open(path, "r", encoding="utf-8") as handle:
                        current = handle.read()
                except Exception:
                    current = ""
                if current != _NEXT_LEGACY_ROUTE_SOURCE:
                    return {
                        "status": "skipped",
                        "reason": f"{rel} exists without bridge: true — add it by hand or run `tokensafe inject --revert` first",
                        "entrypoint": rel,
                    }
                actions.append({"path": rel, "action": "upgrade"})
                restore[path] = _backup_path(workspace, path)
            else:
                actions.append({"path": rel, "action": "keep"})
            continue
        actions.append({"path": rel, "action": "create"})
        created.append(path)

    if dry_run:
        return {
            "status": "dry_run",
            "entrypoint": entrypoint,
            "bridge": mode,
            "files": actions,
            "would_create": [os.path.relpath(path, workspace) for path in created],
            "would_upgrade": [os.path.relpath(path, workspace) for path in restore],
        }

    # Nothing was written: a manifest here would let revert delete user files.
    if not created and not restore:
        result: Dict[str, Any] = {
            "status": "already_patched",
            "entrypoint": entrypoint,
            "bridge": mode,
            "files": actions,
            "created": [],
        }
        note = _next_manual_note(workspace, root_dir, files, mode)
        if note:
            result["bridge_manual"] = note
        return result

    # An upgraded v1 route is the user's file; keep its bytes for revert.
    for path, backup in restore.items():
        os.makedirs(os.path.dirname(backup), exist_ok=True)
        shutil.copy2(path, backup)

    for path, source in files:
        if path not in created and path not in restore:
            continue
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(source)

    _write_manifest(workspace, "next", {
        "kind": "next",
        "app": root,
        "ownership": 2,
        "entrypoint": files[0][0],
        "framework": "nextjs",
        "mode": "next_route_v2",
        "bridge": mode,
        "files": [path for path, _ in files],
        "created": created,
        "restore": restore,
        "after_shas": {path: _sha256_file(path) for path, _ in files if os.path.isfile(path)},
    })
    result = {
        "status": "patched",
        "entrypoint": entrypoint,
        "bridge": mode,
        "files": actions,
        "created": [os.path.relpath(path, workspace) for path in created],
        "upgraded": [os.path.relpath(path, workspace) for path in restore],
    }
    note = _next_manual_note(workspace, root_dir, files, mode)
    if note:
        result["bridge_manual"] = note
    return result


def _remove_empty_dirs(workspace: str, removed: List[str]) -> None:
    # Remove only directories this adapter emptied, never a non-empty parent.
    for directory in sorted({os.path.dirname(path) for path in removed}, key=len, reverse=True):
        while os.path.abspath(directory) != os.path.abspath(workspace) and os.path.isdir(directory):
            try:
                os.rmdir(directory)
            except OSError:
                break
            directory = os.path.dirname(directory)


def _revert_legacy_next_patch(workspace: str, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Manifests before `ownership: 2` cannot tell created files from pre-existing
    ones. Delete only bytes this adapter wrote; keep everything else."""
    candidates = manifest.get("owned") or manifest.get("created") or []
    if not candidates and manifest.get("entrypoint"):
        candidates = [manifest["entrypoint"]]
    removed: List[str] = []
    kept: List[Dict[str, str]] = []
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                content = handle.read()
        except OSError:
            kept.append({"path": os.path.relpath(path, workspace), "reason": "unreadable; left in place"})
            continue
        if content in (_NEXT_RPC_SOURCE, _NEXT_BRIDGE_SOURCE, _NEXT_INSTRUMENTATION_SOURCE):
            os.remove(path)
            removed.append(path)
        elif content == _NEXT_LEGACY_ROUTE_SOURCE:
            kept.append({"path": os.path.relpath(path, workspace), "reason": "pre-existing legacy route; left in place"})
        else:
            kept.append({"path": os.path.relpath(path, workspace), "reason": "content was not generated by this adapter"})
    _remove_empty_dirs(workspace, removed)
    _delete_manifest(manifest)
    return {
        "status": "reverted" if removed else "kept",
        "entrypoint": manifest.get("entrypoint"),
        "removed": [os.path.relpath(path, workspace) for path in removed],
        "kept": kept,
    }


def revert_next_patch(
    workspace: str, root: str = ".", manifest: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    if manifest is None:
        manifest = _read_manifest(workspace, "next", ("next_route", "next_route_v2"), app=root)
    if not manifest:
        return {"status": "nothing-to-revert"}
    if manifest.get("ownership") != 2:
        return _revert_legacy_next_patch(workspace, manifest)
    created = manifest.get("created") or []
    restore = manifest.get("restore") or {}
    removed: List[str] = []
    restored: List[str] = []
    kept: List[Dict[str, str]] = []
    after_shas = manifest.get("after_shas") or {}
    for path in created:
        if path and os.path.isfile(path):
            expected = after_shas.get(path)
            if expected and _sha256_file(path) != expected:
                kept.append({"path": os.path.relpath(path, workspace), "reason": "modified_after_inject; left in place"})
                continue
            os.remove(path)
            removed.append(path)
    for path, backup in restore.items():
        if path and backup and os.path.isfile(backup):
            expected = after_shas.get(path)
            if expected and os.path.isfile(path) and _sha256_file(path) != expected:
                kept.append({"path": os.path.relpath(path, workspace), "reason": "modified_after_inject; left in place"})
                continue
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            shutil.copy2(backup, path)
            restored.append(path)
        else:
            kept.append({"path": os.path.relpath(path, workspace) if path else "?", "reason": "backup missing; left in place"})
    _remove_empty_dirs(workspace, removed)
    _delete_manifest(manifest)
    return {
        "status": "reverted" if (removed or restored) else "clean",
        "entrypoint": manifest.get("entrypoint"),
        "removed": [os.path.relpath(path, workspace) for path in removed],
        "restored": [os.path.relpath(path, workspace) for path in restored],
        "kept": kept,
    }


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

def _sidecar_cache_dir() -> str:
    return os.path.join(_tokensafe_home(), "sidecars")


# --- ASP.NET Core -----------------------------------------------------------------
#
# The .NET adapter is a NuGet package with a middleware mount, so injection is the
# same shape as Go/Node: one visible, reversible block in Program.cs. The builder
# line is required only because ASP.NET Core does not expose the service collection
# after Build(), and EF Core DbContext discovery needs it.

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


# Pinned to the backend release: the sidecars are single files, so the cache is
# content-addressed by SHA-256 and a clean machine downloads the exact bytes the
# release was certified from. Bump both the tag and the hashes together.
_SIDECAR_RELEASE_TAG = BACKEND_RELEASE_TAG
_SIDECARS = {
    "spring": (
        "java/src/dev/tokensafe/oumv/OumvSpring.java",
        "OumvSpring.java",
        "8b1a65025cdcb91b55e4e3e8691f96b060d372b2254fe431c63f633e0113ec8b",
    ),
    "php": (
        "php/bin/oumv-php",
        "oumv-php",
        "dd4484bdccd16bbb5ef61940832810d3a1dea35407b981a6a4ccda79241a0f69",
    ),
}

# The in-process dry-run sandbox is what turns `verify.sandboxRollback` from a
# structural claim into an observed rollback: the sidecar sends the dry-run
# request, the middleware rolls it back on the application's own connection and
# reports what it saw. Same release, same content addressing — `tokensafe inject`
# copies the certified bytes into the project instead of asking the user to
# hand-copy a file whose exact content is the thing being certified.
_MIDDLEWARE = {
    "spring": (
        "java/src/dev/tokensafe/oumv/OumvSandboxFilter.java",
        "OumvSandboxFilter.java",
        "911d65792895fccb8a914a595c87200c152d44469f28c7ed94f143e85fce95f0",
    ),
    "php": (
        "php/laravel/OumvSandbox.php",
        "OumvSandbox.php",
        "6b09d512e40ad1211b5888be18dfd1da947878046bfa6cfa7d483e560ee49211",
    ),
}


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sidecar_run_command(kind: str, sidecar_path: str, workspace: str) -> Optional[str]:
    """The exact command that starts the sidecar against `workspace`."""
    if not sidecar_path:
        return None
    # Java only knows the CLI flag; the PHP sidecar also reads OUMV_READ_ONLY and
    # OUMV_APP_URL, which run-backend sets, so its command line stays unchanged.
    read_only = " --read-only" if oumv_policy.current()[0] == oumv_policy.PROFILE_READ_ONLY else ""
    # Pointing a sidecar at the running app is what turns verify into a real
    # dispatch and observe L4 into recorded traces (wire 1.6.0).
    app_url = (os.environ.get("TOKENSAFE_OUMV_APP_URL") or "").strip().rstrip("/")
    dispatch = f" --app-url {app_url}" if app_url else ""
    # §14.2: a DSN turns on the read-only query surface; without one the sidecar
    # answers -32006 and never advertises the capability.
    db_dsn = (os.environ.get("TOKENSAFE_OUMV_DB") or "").strip()
    query_flag = f" --db {db_dsn}" if db_dsn else ""
    if (os.environ.get("TOKENSAFE_OUMV_PERMISSIONS_QUERY") or "").strip().lower() in {"false", "0", "no", "off"}:
        query_flag += " --no-query"
    if kind == "spring":
        return (
            f"tokensafe run-backend java {sidecar_path} --root {workspace} --port 7331"
            f"{read_only}{dispatch}{query_flag}"
        )
    if kind == "php":
        return f"tokensafe run-backend php -S 127.0.0.1:7332 {sidecar_path} --root {workspace}{query_flag}"
    return None


def sidecar_cached(kind: str) -> Tuple[Optional[str], str]:
    """Cache-only lookup: `inject --status` must never touch the network."""
    if kind not in _SIDECARS:
        return None, f"unknown sidecar {kind!r}"
    _, filename, expected_sha = _SIDECARS[kind]
    target = os.path.join(_sidecar_cache_dir(), filename)
    if os.path.isfile(target) and _sha256_file(target) == expected_sha:
        return target, f"cached at {_SIDECAR_RELEASE_TAG}"
    return None, (
        f"not cached — run `tokensafe inject` to download {_SIDECAR_RELEASE_TAG} "
        "(or set OUMV_BACKEND_REPO for an unpinned local checkout)"
    )


def ensure_sidecar(kind: str) -> Tuple[Optional[str], str]:
    """Caches OumvSpring.java / oumv-php at the pinned release and verifies SHA-256."""
    if kind not in _SIDECARS:
        return None, f"unknown sidecar {kind!r}"
    rel_source, filename, expected_sha = _SIDECARS[kind]
    return _ensure_pinned(rel_source, filename, expected_sha, kind, executable=kind == "php")


def ensure_middleware(kind: str) -> Tuple[Optional[str], str]:
    """Caches OumvSandboxFilter.java / OumvSandbox.php at the pinned release."""
    if kind not in _MIDDLEWARE:
        return None, f"unknown sandbox middleware {kind!r}"
    rel_source, filename, expected_sha = _MIDDLEWARE[kind]
    return _ensure_pinned(rel_source, filename, expected_sha, kind)


def _ensure_pinned(
    rel_source: str, filename: str, expected_sha: str, kind: str, executable: bool = False
) -> Tuple[Optional[str], str]:
    """Pinned-file cache shared by the sidecars and the sandbox middleware.

    Order: a valid cache → a local checkout whose bytes match the pin (developer
    flow, no network) → download from the release tag. A hash mismatch is never
    accepted silently; the note says what failed instead of handing back a
    different file under the certified name. An explicit `OUMV_BACKEND_REPO` is
    the only way to use unpinned local bytes, and the note says so.
    """
    cache_dir = _sidecar_cache_dir()
    target = os.path.join(cache_dir, filename)

    def adopt(source: str, note: str) -> Tuple[str, str]:
        os.makedirs(cache_dir, exist_ok=True)
        shutil.copy2(source, target)
        if executable:
            os.chmod(target, 0o755)
        return target, note

    if os.path.isfile(target) and _sha256_file(target) == expected_sha:
        return target, f"cached at {_SIDECAR_RELEASE_TAG}"

    repo_candidates = []
    env_repo = os.environ.get("OUMV_BACKEND_REPO")
    explicit_repo = bool(env_repo)
    if env_repo:
        repo_candidates.append(env_repo)
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    repo_candidates += [
        os.path.join(os.path.dirname(here), "tokensafe-backend"),
        os.path.join(here, "..", "tokensafe-backend"),
    ]
    local_mismatch = None
    explicit_mismatch = None
    for repo in repo_candidates:
        candidate = os.path.join(os.path.abspath(repo), rel_source)
        if not os.path.isfile(candidate):
            continue
        if _sha256_file(candidate) == expected_sha:
            return adopt(candidate, f"cached from local checkout matching {_SIDECAR_RELEASE_TAG}")
        local_mismatch = candidate
        if explicit_repo and os.path.abspath(repo) == os.path.abspath(env_repo):
            explicit_mismatch = candidate

    def explicit_unpinned(note: str) -> Tuple[Optional[str], str]:
        if explicit_repo and explicit_mismatch:
            return adopt(explicit_mismatch, f"unpinned (OUMV_BACKEND_REPO): {explicit_mismatch}")
        return None, note

    if os.environ.get("TOKENSAFE_SIDECAR_OFFLINE") == "1":
        if local_mismatch:
            return explicit_unpinned(
                f"offline and no local sidecar matches {_SIDECAR_RELEASE_TAG}; "
                f"candidate {local_mismatch} is unpinned (set OUMV_BACKEND_REPO to use it)"
            )
        return None, f"offline (TOKENSAFE_SIDECAR_OFFLINE=1) and no cached sidecar matching {_SIDECAR_RELEASE_TAG}"

    url = (
        f"https://raw.githubusercontent.com/tokensafe-dev/tokensafe-backend/"
        f"{_SIDECAR_RELEASE_TAG}/{rel_source}"
    )
    try:
        import urllib.request

        with urllib.request.urlopen(url, timeout=30) as response:
            payload = response.read()
    except Exception as exc:
        if local_mismatch:
            return explicit_unpinned(
                f"download failed ({exc}); local candidate {local_mismatch} is unpinned "
                f"(set OUMV_BACKEND_REPO to use it)"
            )
        return None, f"cannot download {url}: {exc}"

    actual = hashlib.sha256(payload).hexdigest()
    if actual != expected_sha:
        return None, f"sha256 mismatch for {url}: expected {expected_sha}, got {actual}"
    os.makedirs(cache_dir, exist_ok=True)
    with open(target, "wb") as handle:
        handle.write(payload)
    if executable:
        os.chmod(target, 0o755)
    return target, f"downloaded from {_SIDECAR_RELEASE_TAG}"


# --------------------------------------------------------------------------- #
# Sandbox middleware (verify.sandboxRollback)
# --------------------------------------------------------------------------- #
#
# Both runtimes dispatch `verify` over HTTP, so a rollback on the sidecar's own
# connection proves nothing: the write happens in the application's transaction.
# The middleware is the side that can observe it. Java is dropped where Spring
# Boot's component scan already looks (the entry class's package) as a filter plus
# an `@Configuration` that registers it; PHP is written into the Laravel skeleton
# and appended to the global middleware stack in `bootstrap/app.php`.

_SPRING_FILTER_CLASS = "OumvSandboxFilter"
_SPRING_CONFIG_CLASS = "TokenSafeSandboxConfig"
_SPRING_CONFIG_TEMPLATE = '''package {package};

import org.springframework.boot.web.servlet.FilterRegistrationBean;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

/**
 * Generated by `tokensafe inject` (revert with `tokensafe inject --revert`).
 *
 * Registers the OUMV dry-run filter for the whole application. The filter only
 * acts on requests carrying the X-TokenSafe-Dry-Run header, so leaving it mounted
 * in every profile changes nothing else. It needs a PlatformTransactionManager
 * bean; without one it answers not_applicable instead of inventing a rollback.
 */
@Configuration
public class {config} {{

    @Bean
    public FilterRegistrationBean<{filter}> tokenSafeSandboxFilter() {{
        FilterRegistrationBean<{filter}> registration = new FilterRegistrationBean<>();
        registration.setFilter(new {filter}());
        registration.addUrlPatterns("/*");
        registration.setOrder(1);
        return registration;
    }}
}}
'''

_PHP_MIDDLEWARE_REL = os.path.join("app", "Http", "Middleware", "OumvSandbox.php")
_PHP_MIDDLEWARE_FQCN = "\\App\\Http\\Middleware\\OumvSandbox"
_PHP_KERNEL_REL = os.path.join("app", "Http", "Kernel.php")
_PHP_BOOTSTRAP_REL = os.path.join("bootstrap", "app.php")


def _spring_entry_package(app_root: str) -> Optional[Tuple[str, str]]:
    """(package, directory) of the `@SpringBootApplication` class, or None.

    Spring Boot scans the entry class's package and everything below it, so a
    component dropped there is picked up without patching the application's own
    configuration files — the only reversible way to mount a filter in a project
    whose bootstrap we do not otherwise understand.
    """
    pattern = os.path.join(app_root, "src", "main", "java", "**", "*.java")
    fallback: Optional[Tuple[str, str]] = None
    for path in sorted(glob.glob(pattern, recursive=True)):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        if "@SpringBootApplication" not in text:
            continue
        match = re.search(r"(?m)^\s*package\s+([\w.]+)\s*;", text)
        if not match:
            continue
        found = (match.group(1), os.path.dirname(path))
        if os.path.basename(path).endswith("Application.java"):
            return found
        fallback = fallback or found
    return fallback


def _spring_jakarta(app_root: str) -> Optional[bool]:
    """True for Spring Boot 3+ (jakarta.servlet), False for Boot 2, None if unknown.

    The pinned filter imports `jakarta.servlet`; writing it into a Boot 2 project
    would break their build, so an unproven version is treated as "do not write".
    """
    candidates = [
        os.path.join(app_root, "pom.xml"),
        os.path.join(app_root, "build.gradle"),
        os.path.join(app_root, "build.gradle.kts"),
    ]
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        versions = re.findall(
            r"(?:(?:spring-boot-starter-parent|spring-boot-dependencies|spring-boot-starter-web)"
            r"</artifactId>\s*<version>|"
            r"(?:springBootVersion|spring-boot\.version)\s*[=:]\s*['\"]|"
            r"id\s*\(?\s*['\"]org\.springframework\.boot['\"]\s*\)?\s*version\s*['\"])([0-9][^'\"<\s]*)",
            text,
        )
        for version in versions:
            major = version.split(".")[0]
            if major == "2":
                return False
            if major.isdigit() and int(major) >= 3:
                return True
    return None


def _spring_targets(app_root: str) -> Optional[List[str]]:
    found = _spring_entry_package(app_root)
    if not found:
        return None
    package, directory = found
    target_dir = os.path.join(directory, "tokensafe")
    return [
        os.path.join(target_dir, _SPRING_FILTER_CLASS + ".java"),
        os.path.join(target_dir, _SPRING_CONFIG_CLASS + ".java"),
    ]


def _already_present(app_root: str, relative_root: str, filename: str, targets: List[str]) -> Optional[str]:
    """A copy of the middleware outside our target paths: inject must not mount it twice."""
    pattern = os.path.join(app_root, relative_root, "**", filename)
    wanted = {os.path.abspath(path) for path in targets}
    for path in sorted(glob.glob(pattern, recursive=True)):
        if os.path.abspath(path) not in wanted:
            return os.path.relpath(path, app_root)
    return None


def _php_register_in_bootstrap(text: str) -> Optional[str]:
    """Adds the append line to `bootstrap/app.php`, or None when there is no anchor.

    An existing `->withMiddleware(...)` closure is preferred: the line goes inside
    it and reuses the closure's own parameter name. Otherwise a whole
    `->withMiddleware(...)` call is inserted before `->create()`. Returning None
    means the file is shaped in a way we refuse to guess about.
    """
    if re.search(r"append\s*\([^)]*OumvSandbox", text):
        return text
    match = re.search(
        r"->withMiddleware\s*\(\s*(?:static\s+)?function\s*\(([^)]*)\)[^{]*\{", text
    )
    if match:
        params = re.findall(r"\$(\w+)", match.group(1))
        variable = params[-1] if params else "middleware"
        line_start = text.rfind("\n", 0, match.start()) + 1
        indent = re.match(r"[ \t]*", text[line_start:]).group(0) + "    "
        line = f"\n{indent}${variable}->append({_PHP_MIDDLEWARE_FQCN}::class);"
        return text[: match.end()] + line + text[match.end():]
    create = text.rfind("->create()")
    if create < 0:
        return None
    line_start = text.rfind("\n", 0, create) + 1
    indent = text[line_start:create]
    if indent.strip():
        # `->create()` shares a line with other calls: there is no clean anchor.
        return None
    block = (
        f"{indent}->withMiddleware(function "
        f"(\\Illuminate\\Foundation\\Configuration\\Middleware $middleware): void {{\n"
        f"{indent}    $middleware->append({_PHP_MIDDLEWARE_FQCN}::class);\n"
        f"{indent}}})\n"
    )
    return text[:line_start] + block + text[line_start:]


def plan_middleware(workspace: str, provider: str, app_root: str) -> Dict[str, Any]:
    """What injecting the sandbox middleware would write (no network, no writes)."""
    if provider == "spring":
        targets = _spring_targets(app_root)
        if not targets:
            return {
                "status": "manual",
                "writes_repo": False,
                "reason": (
                    "no @SpringBootApplication class under src/main/java — mount "
                    "OumvSandboxFilter by hand (Spring adapter docs)"
                ),
            }
        elsewhere = _already_present(
            app_root, os.path.join("src", "main", "java"), _SPRING_FILTER_CLASS + ".java", targets
        )
        if elsewhere:
            return {
                "status": "already_present",
                "writes_repo": False,
                "files": [elsewhere],
                "reason": (
                    f"the filter already exists at {elsewhere}; nothing is written "
                    "(a second mount would roll the same request back twice)"
                ),
            }
        jakarta = _spring_jakarta(app_root)
        if jakarta is False:
            return {
                "status": "skipped",
                "writes_repo": False,
                "reason": "Spring Boot 2 uses javax.servlet; the pinned filter targets Jakarta (Boot 3+)",
            }
        if jakarta is None:
            return {
                "status": "manual",
                "writes_repo": False,
                "auto": False,
                "reason": "could not confirm Spring Boot 3+ (jakarta.servlet) — add the filter by hand",
            }
        return {
            "status": "ready",
            "writes_repo": True,
            "auto": True,
            "files": [os.path.relpath(path, workspace) for path in targets],
            "registration": "component scan (@Configuration next to the entry class)",
            "description": (
                "OumvSandboxFilter.java plus a TokenSafeSandboxConfig that registers it for /*; "
                "the filter is inert without X-TokenSafe-Dry-Run"
            ),
        }
    if provider == "php":
        bootstrap = os.path.join(app_root, _PHP_BOOTSTRAP_REL)
        target = os.path.join(app_root, _PHP_MIDDLEWARE_REL)
        relative = os.path.relpath(target, workspace)
        elsewhere = _already_present(app_root, "app", os.path.basename(_PHP_MIDDLEWARE_REL), [target])
        if elsewhere:
            return {
                "status": "already_present",
                "writes_repo": False,
                "files": [elsewhere],
                "reason": f"the middleware already exists at {elsewhere}; nothing is written",
            }
        if os.path.isfile(bootstrap):
            try:
                with open(bootstrap, "r", encoding="utf-8", errors="replace") as handle:
                    text = handle.read()
            except OSError:
                text = ""
            if "Application::configure" in text and _php_register_in_bootstrap(text) is not None:
                return {
                    "status": "ready",
                    "writes_repo": True,
                    "auto": True,
                    "files": [relative],
                    "registration": _PHP_BOOTSTRAP_REL,
                    "registered": bool(re.search(r"append\s*\([^)]*OumvSandbox", text)),
                    "description": (
                        "Laravel middleware plus one $middleware->append(...) line in bootstrap/app.php; "
                        "inert without X-TokenSafe-Dry-Run"
                    ),
                }
        if os.path.isfile(os.path.join(app_root, _PHP_KERNEL_REL)):
            return {
                "status": "manual",
                "writes_repo": True,
                "auto": True,
                "files": [relative],
                "reason": "Laravel 10 kernel: the file is written, the one-line registration is manual",
                "snippet": (
                    "// app/Http/Kernel.php, in protected $middleware = [\n"
                    f"{_PHP_MIDDLEWARE_FQCN}::class,"
                ),
            }
        return {
            "status": "skipped",
            "writes_repo": False,
            "reason": (
                "not a Laravel skeleton (no bootstrap/app.php or app/Http/Kernel.php); "
                "Symfony wiring stays manual"
            ),
        }
    return {"status": "skipped", "writes_repo": False, "reason": f"no sandbox middleware for {provider!r}"}


def apply_middleware(
    workspace: str, app_root: str, provider: str, dry_run: bool = False
) -> Dict[str, Any]:
    """Writes the pinned sandbox middleware into `app_root`; revertible per file."""
    plan = plan_middleware(workspace, provider, app_root)
    if dry_run:
        return {**plan, "status": "would-write" if plan.get("auto") else plan["status"]}
    if not plan.get("auto"):
        return plan

    cached, note = ensure_middleware(provider)
    if not cached:
        return {"status": "needs-source", "note": note, "reason": "middleware source is not cached"}

    if provider == "spring":
        return _apply_spring_middleware(workspace, app_root, cached)
    return _apply_php_middleware(workspace, app_root, cached, plan)


def _write_bytes(path: str, payload: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(payload)


def _existing_bytes(path: str) -> Optional[bytes]:
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def _missing_dirs(app_root: str, paths: List[str]) -> List[str]:
    """Directories a write would create, so revert can remove the empty ones."""
    created: List[str] = []
    for path in paths:
        directory = os.path.dirname(path)
        while os.path.abspath(directory).startswith(os.path.abspath(app_root)):
            if not os.path.isdir(directory):
                created.append(os.path.relpath(directory, app_root))
                directory = os.path.dirname(directory)
                continue
            break
    return sorted(set(created))


def _apply_spring_middleware(workspace: str, app_root: str, cached: str) -> Dict[str, Any]:
    found = _spring_entry_package(app_root)
    if not found:
        return {"status": "manual", "reason": "the entry class disappeared between plan and apply"}
    package = found[0] + ".tokensafe"
    targets = _spring_targets(app_root) or []
    with open(cached, "r", encoding="utf-8") as handle:
        filter_source = handle.read()
    rewritten = re.sub(
        r"(?m)^\s*package\s+[\w.]+\s*;", f"package {package};", filter_source, count=1
    )
    if rewritten == filter_source and f"package {package};" not in filter_source:
        # The pin guarantees the bytes, but a file without a package line cannot be
        # moved into the scan root: refuse instead of writing code that will not compile.
        return {"status": "error", "reason": "the pinned filter has no package declaration to rewrite"}
    config_source = _SPRING_CONFIG_TEMPLATE.format(
        package=package, config=_SPRING_CONFIG_CLASS, filter=_SPRING_FILTER_CLASS
    )
    payloads = [
        (targets[0], rewritten.encode("utf-8")),
        (targets[1], config_source.encode("utf-8")),
    ]

    conflicts = [
        os.path.relpath(path, workspace)
        for path, payload in payloads
        if _existing_bytes(path) not in (None, payload)
    ]
    if conflicts:
        return {
            "status": "conflict",
            "kept": [{"path": path, "reason": "exists with different content"} for path in conflicts],
            "reason": "refusing to overwrite an existing file that is not the pinned middleware",
        }

    created = []
    dirs = _missing_dirs(workspace, [path for path, _ in payloads])
    for path, payload in payloads:
        if _existing_bytes(path) == payload:
            continue
        _write_bytes(path, payload)
        created.append({"path": os.path.relpath(path, workspace), "sha": hashlib.sha256(payload).hexdigest()})

    app_rel = os.path.relpath(app_root, workspace)
    if created:
        _write_manifest(workspace, "spring_middleware", {
            "kind": "spring_middleware",
            "app": app_rel,
            "provider": "spring",
            "package": package,
            "created": created,
            "dirs": dirs,
        })
    return {
        "status": "patched" if created else "already_patched",
        "files": [entry["path"] for entry in created] or [os.path.relpath(path, workspace) for path, _ in payloads],
        "registration": "component scan (@Configuration next to the entry class)",
        "note": "verify.sandboxRollback reports not_applicable until the app exposes a PlatformTransactionManager",
    }


def _apply_php_middleware(
    workspace: str, app_root: str, cached: str, plan: Dict[str, Any]
) -> Dict[str, Any]:
    target = os.path.join(app_root, _PHP_MIDDLEWARE_REL)
    with open(cached, "rb") as handle:
        payload = handle.read()
    existing = _existing_bytes(target)
    if existing not in (None, payload):
        return {
            "status": "conflict",
            "kept": [{"path": os.path.relpath(target, workspace), "reason": "exists with different content"}],
            "reason": "refusing to overwrite an existing file that is not the pinned middleware",
        }

    created = []
    if existing is None:
        dirs = _missing_dirs(workspace, [target])
        _write_bytes(target, payload)
        created.append({"path": os.path.relpath(target, workspace), "sha": hashlib.sha256(payload).hexdigest()})
    else:
        dirs = []

    registration: Dict[str, Any] = {"status": "manual", "path": _PHP_KERNEL_REL}
    bootstrap = os.path.join(app_root, _PHP_BOOTSTRAP_REL)
    bootstrap_rel = os.path.relpath(bootstrap, workspace)
    if os.path.isfile(bootstrap):
        with open(bootstrap, "r", encoding="utf-8") as handle:
            original = handle.read()
        patched = _php_register_in_bootstrap(original)
        if patched is None:
            registration = {"status": "manual", "path": bootstrap_rel}
        elif patched == original:
            registration = {"status": "already_registered", "path": bootstrap_rel}
        else:
            backup = _backup_path(workspace, bootstrap)
            os.makedirs(os.path.dirname(backup), exist_ok=True)
            shutil.copy2(bootstrap, backup)
            with open(bootstrap, "w", encoding="utf-8", newline="") as handle:
                handle.write(patched)
            registration = {
                "status": "registered",
                "path": bootstrap_rel,
                "backup": backup,
                "patched_sha": _sha256_file(bootstrap),
            }

    app_rel = os.path.relpath(app_root, workspace)
    if created or registration.get("status") == "registered":
        _write_manifest(workspace, "php_middleware", {
            "kind": "php_middleware",
            "app": app_rel,
            "provider": "php",
            "created": created,
            "dirs": dirs,
            "registration": registration,
        })
    status = "patched" if created or registration.get("status") == "registered" else "already_patched"
    result = {
        "status": status,
        "files": [entry["path"] for entry in created] or [os.path.relpath(target, workspace)],
        "registration": registration.get("status"),
    }
    if registration.get("status") == "manual":
        result["snippet"] = plan.get("snippet") or (
            "// bootstrap/app.php: add one ->withMiddleware(...) append, or register in app/Http/Kernel.php"
        )
        result["reason"] = "the app skeleton has no anchor we can patch safely"
    return result


def _remove_created(workspace: str, manifest: Dict[str, Any]) -> Tuple[List[str], List[Dict[str, str]]]:
    """Deletes the files inject created, but only while they are still its bytes."""
    removed: List[str] = []
    kept: List[Dict[str, str]] = []
    for entry in manifest.get("created") or []:
        target = os.path.join(workspace, entry.get("path", ""))
        if not os.path.isfile(target):
            continue
        if entry.get("sha") and _sha256_file(target) != entry["sha"]:
            kept.append({"path": entry["path"], "reason": "modified after inject"})
            continue
        os.unlink(target)
        removed.append(entry["path"])
    for relative in sorted(manifest.get("dirs") or [], key=len, reverse=True):
        try:
            os.rmdir(os.path.join(workspace, relative))
        except OSError:
            pass
    return removed, kept


def revert_spring_middleware(workspace: str, manifest: Dict[str, Any]) -> Dict[str, Any]:
    removed, kept = _remove_created(workspace, manifest)
    _delete_manifest(manifest)
    result: Dict[str, Any] = {"status": "reverted", "removed": removed}
    if kept:
        result["kept"] = kept
    return result


def revert_php_middleware(workspace: str, manifest: Dict[str, Any]) -> Dict[str, Any]:
    restored: List[str] = []
    kept: List[Dict[str, str]] = []
    registration = manifest.get("registration") or {}
    if registration.get("status") == "registered":
        bootstrap = os.path.join(workspace, registration.get("path") or _PHP_BOOTSTRAP_REL)
        backup = registration.get("backup") or ""
        if not os.path.isfile(bootstrap):
            kept.append({"path": registration.get("path"), "reason": "bootstrap/app.php is gone"})
        elif not backup or not os.path.isfile(backup):
            kept.append({"path": registration.get("path"), "reason": "backup is missing"})
        elif registration.get("patched_sha") and _sha256_file(bootstrap) != registration["patched_sha"]:
            kept.append({"path": registration.get("path"), "reason": "modified after inject"})
        else:
            shutil.copy2(backup, bootstrap)
            os.unlink(backup)
            restored.append(registration.get("path"))
    removed, created_kept = _remove_created(workspace, manifest)
    kept.extend(created_kept)
    _delete_manifest(manifest)
    result: Dict[str, Any] = {"status": "reverted", "removed": removed}
    if restored:
        result["restored"] = restored
    if kept:
        result["kept"] = kept
    return result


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
