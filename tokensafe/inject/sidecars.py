"""Pinned sidecar and middleware downloads."""
from __future__ import annotations

import hashlib
import os
import shutil
from typing import Optional, Tuple

from tokensafe import oumv_policy
from tokensafe.backend_release import BACKEND_RELEASE_TAG
from tokensafe.inject.common import (_sha256_file, _tokensafe_home)


def _sidecar_cache_dir() -> str:
    return os.path.join(_tokensafe_home(), "sidecars")

# Pinned to the backend release: the sidecars are single files, so the cache is
# content-addressed by SHA-256 and a clean machine downloads the exact bytes the
# release was certified from. Bump both the tag and the hashes together.
_SIDECAR_RELEASE_TAG = BACKEND_RELEASE_TAG

_SIDECARS = {
    "spring": (
        "java/src/dev/tokensafe/oumv/OumvSpring.java",
        "OumvSpring.java",
        "1a511ed47756b6afa3770ab52536f4e14c315e715c9bb8a4297e6752e22fbc8c",
    ),
    "php": (
        "php/bin/oumv-php",
        "oumv-php",
        "450c3592010ac28f893f794e9c9953456833fb6777acaf946afa2f523c0a7020",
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
        "49f53bee828f0389ef4c60084fbf89044279f1689bf8d6a472d59fd08617aa87",
    ),
}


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
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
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
