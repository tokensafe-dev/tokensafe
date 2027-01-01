"""Marks, paths and the injection manifest shared by every stack."""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Dict, Optional



_PYHOOKS_DIRNAME = "pyhooks"

_INJECT_DIRNAME = "inject"

_MARK_BEGIN = "// tokensafe:oumv:begin"

_MARK_END = "// tokensafe:oumv:end"


def _tokensafe_home() -> str:
    return os.environ.get("TOKENSAFE_HOME") or os.path.expanduser("~/.tokensafe")


def _workspace_id(workspace: str) -> str:
    return hashlib.sha256(os.path.realpath(workspace).encode("utf-8")).hexdigest()[:16]


def _write_source(path: str, text: str) -> None:
    """Writes a patched file of the user's project atomically, keeping its CRLF endings.

    The patch is computed on text read with universal newlines."""
    from tokensafe.atomic_io import write_atomic
    with open(path, "rb") as handle:
        before = handle.read()
    text = text.replace("\r\n", "\n")
    crlf = before.count(b"\r\n")
    if crlf and crlf * 2 > before.count(b"\n"):
        text = text.replace("\n", "\r\n")
    write_atomic(os.path.realpath(path), text)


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


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()
