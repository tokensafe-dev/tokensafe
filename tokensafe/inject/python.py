"""Python autoload, config state and run hints."""
from __future__ import annotations

import glob
import json
import os
from typing import Any, Dict, Optional

from tokensafe import oumv_policy
from tokensafe.inject.common import (_INJECT_DIRNAME, _delete_manifest, _inject_dir, _read_manifest, _sha256_file, _tokensafe_home, pyhooks_dir)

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
