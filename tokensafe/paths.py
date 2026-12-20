"""Central data-directory resolution for TokenSafe.

Priority order:
1. ``TOKENSAFE_DATA_DIR`` — explicit override (tests, Docker ``/app/data``).
   Honored verbatim, no migration: the caller controls the environment.
2. ``~/.tokensafe/data`` — the canonical, user-level directory shared by ALL
   agents (Antigravity, Claude Code, Cursor, Codex, ...). Metrics, caches and
   telemetry state live in one SQLite/JSON set regardless of how TokenSafe was
   installed (git clone, npm, pip) or which agent runs the hook.

Migration (only when resolving the canonical dir): well-known state files are
carried over copy-if-absent from the legacy ``<repo>/data`` directory first
(the historical authoritative location), then from ``PLUGIN_DATA`` (the
per-plugin dir Antigravity exposes, which earlier builds migrated into).
``PLUGIN_DATA`` is a migration source only — it never wins resolution, so the
active directory is identical for every agent on the machine.
"""

import os
import shutil
import sqlite3
from typing import Any, Optional

from tokensafe.win_paths import is_plugin_dir, is_system_root, transient_roots

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Well-known state files carried over into the canonical directory.
_MIGRATION_FILES = (
    "metrics.db",
    "version_cache.json",
    "sync_state.json",
    "license.json",
    "config.json",
)


def user_data_dir() -> str:
    """The canonical per-user data directory shared across all agents."""
    return os.path.join(os.path.expanduser("~"), ".tokensafe", "data")


def legacy_data_dir() -> str:
    """The historical data directory inside the plugin repo (migration source)."""
    return os.path.join(PROJECT_ROOT, "data")


def plugin_data_dir() -> str:
    """Antigravity's per-plugin persistent directory (migration source)."""
    return os.environ.get("PLUGIN_DATA") or ""


def resolve_data_dir() -> str:
    """Returns the active data directory according to the priority order above."""
    explicit = os.environ.get("TOKENSAFE_DATA_DIR")
    if explicit:
        return explicit
    canonical = user_data_dir()
    _migrate_into(canonical)
    return canonical


def _ensure_private_dir(path: str) -> None:
    """Creates ``path`` if needed and pins it to user-only (0700) permissions.

    Caches, metrics and delivery snapshots live here; the default 0755 umask
    would let other local users list and read them on a shared machine.
    """
    os.makedirs(path, exist_ok=True)
    if os.name == "nt":
        return
    try:
        if os.stat(path).st_mode & 0o077:
            os.chmod(path, 0o700)
    except OSError:
        pass


def _migrate_into(target: str) -> None:
    """One-time copy-if-absent carry-over from legacy and plugin directories.

    Uses a sentinel marker (.migrated) once checked, and SQLite's online
    backup API for metrics.db so active WAL transactions are never truncated."""
    _ensure_private_dir(target)
    sentinel = os.path.join(target, ".migrated")
    if os.path.isfile(sentinel):
        return
    sources = [legacy_data_dir()]
    if plugin_data_dir():
        sources.append(plugin_data_dir())
    sources = [s for s in sources if os.path.isdir(s)]
    if not sources:
        try:
            with open(sentinel, "w", encoding="utf-8") as f:
                f.write("1")
        except Exception:
            pass
        return
    try:
        for source in sources:
            if os.path.abspath(source) == os.path.abspath(target):
                continue
            for name in _MIGRATION_FILES:
                src_file = os.path.join(source, name)
                dst_file = os.path.join(target, name)
                if os.path.isfile(src_file) and not os.path.exists(dst_file):
                    tmp_file = f"{dst_file}.migrating.{os.getpid()}"
                    if name == "metrics.db":
                        try:
                            src_conn = sqlite3.connect(src_file, timeout=5.0)
                            dst_conn = sqlite3.connect(tmp_file, timeout=5.0)
                            try:
                                src_conn.backup(dst_conn)
                            finally:
                                dst_conn.close()
                                src_conn.close()
                            os.replace(tmp_file, dst_file)
                            continue
                        except Exception:
                            if os.path.exists(tmp_file):
                                try:
                                    os.unlink(tmp_file)
                                except OSError:
                                    pass
                    shutil.copy2(src_file, tmp_file)
                    os.replace(tmp_file, dst_file)
        with open(sentinel, "w", encoding="utf-8") as f:
            f.write("1")
    except Exception:
        pass


def is_plugin_or_system_dir(path: str) -> bool:
    """Returns True if path is a system root or inside an agent plugin directory."""
    return is_system_root(path) or is_plugin_dir(path)


def pick_workspace_root(workspace_paths: Any = None, cwd: str = "") -> str:
    """Pick the project root an Antigravity hook payload actually refers to.

    The hook process cwd is often the plugin/host application directory while
    `workspacePaths` carries the opened folder. Prefer the first declared path
    that is a real, non-plugin directory; fall back to the declared path, then
    the payload cwd, then the process cwd.
    """
    candidates = [str(p) for p in (workspace_paths or []) if str(p).strip()]
    fallback = (candidates[0] if candidates else "") or str(cwd or "").strip()
    for cand in candidates + ([str(cwd).strip()] if cwd else []):
        try:
            if cand and os.path.isdir(cand) and not is_plugin_or_system_dir(cand):
                return cand
        except Exception:
            continue
    return fallback or safe_getcwd() or os.getcwd()


_INSTALLED_PACKAGE_SEGMENTS = frozenset({
    "node_modules", "site-packages", "dist-packages",
    ".venv", "venv", ".nvm", ".pyenv",
})


def safe_getcwd() -> str:
    """`os.getcwd()` that survives a deleted working directory.

    A host can replace the directory a long-lived MCP server was spawned in
    (npm reinstall, package upgrade). On POSIX the process keeps the unlinked
    inode, so every later `os.getcwd()` raises FileNotFoundError with no
    filename — which used to surface as a bare ENOENT from unrelated tools.
    Returning "" lets the caller fall back to a declared client root.
    """
    try:
        cwd = os.getcwd()
    except OSError:
        return ""
    return cwd if os.path.isdir(cwd) else ""


def is_installed_package_dir(path: str) -> bool:
    """True for an installed package/runtime directory, never a user workspace.

    The npm launcher and the managed CPython live under `node_modules`,
    `site-packages` or `~/.tokensafe/{venv,runtime}`. Those paths pass the
    plugin/system filter, so a server spawned there treated the package as the
    project root: relative paths resolved into the package and every real repo
    looked foreign.
    """
    if not path:
        return False
    normalized = os.path.abspath(path).replace("\\", "/").lower()
    parts = [part for part in normalized.split("/") if part]
    if any(part in _INSTALLED_PACKAGE_SEGMENTS for part in parts):
        return True
    managed_home = os.environ.get("TOKENSAFE_HOME") or os.path.expanduser("~/.tokensafe")
    managed = os.path.abspath(managed_home).replace("\\", "/").lower().rstrip("/")
    return bool(managed) and (normalized == managed or normalized.startswith(managed + "/"))


_TRANSIENT_ROOTS = ()


def is_transient_dir(path: str) -> bool:
    """True for OS scratch space (tempfile/TMPDIR, /tmp, /var/folders).

    A temp directory is a legitimate workspace for a test process, but it must
    never become the machine-wide active-project marker: every other agent
    session would then validate real repo paths against a directory that is
    about to disappear, and reject them as "outside project root".
    """
    if not path:
        return True
    real = os.path.realpath(os.path.abspath(path))
    roots = [os.path.realpath(p) for p in transient_roots()]
    try:
        import tempfile
        roots.append(os.path.realpath(tempfile.gettempdir()))
    except Exception:
        pass
    for root in roots:
        if not root or root == os.sep:
            continue
        if real == root:
            return True
        try:
            if os.path.commonpath([real, root]) == root:
                return True
        except ValueError:
            continue
    return False


def save_active_workspace(path: str) -> None:
    """Records the active user workspace directory observed by lifecycle hooks."""
    if not path or not os.path.isabs(path) or not os.path.isdir(path):
        return
    if is_plugin_or_system_dir(path):
        return
    if is_transient_dir(path):
        return
    try:
        import threading
        data_dir = resolve_data_dir()
        _ensure_private_dir(data_dir)
        marker = os.path.join(data_dir, ".active_workspace")
        tmp_marker = f"{marker}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp_marker, "w", encoding="utf-8") as f:
            f.write(os.path.abspath(path))
        os.replace(tmp_marker, marker)
    except Exception:
        pass


def get_active_workspace() -> Optional[str]:
    """Retrieves the last known active user workspace directory.

    A marker pointing at scratch space (already-poisoned installs, test
    leftovers) is ignored rather than returned: it is never a usable project
    root for a search or a read."""
    try:
        data_dir = resolve_data_dir()
        marker = os.path.join(data_dir, ".active_workspace")
        if os.path.isfile(marker):
            with open(marker, "r", encoding="utf-8") as f:
                path = f.read().strip()
                if path and os.path.isabs(path) and os.path.isdir(path):
                    if not is_plugin_or_system_dir(path) and not is_transient_dir(path):
                        return path
    except Exception:
        pass
    return None


# Project-level config files inside .tokensafe/ that are documented as meant to
# be committed (review gatekeeper policy, team sync policy). Local runtime
# artifacts (mistakes.jsonl, oumv.json, runtime.json, .gitignore) stay ignored.
COMMITTABLE_TOKENSAFE_FILES = ("review.json", "team.json")

_INNER_GITIGNORE_LEGACY = "# TokenSafe local runtime artifacts & caches\n*\n!.gitignore\n"
_INNER_GITIGNORE_CONTENT = (
    "# TokenSafe local runtime artifacts & caches\n"
    "*\n"
    + "".join(f"!{name}\n" for name in COMMITTABLE_TOKENSAFE_FILES)
)

_ROOT_GITIGNORE_BLOCK = (
    "\n# TokenSafe local cache & runtime metrics\n"
    ".tokensafe/*\n"
    + "".join(f"!.tokensafe/{name}\n" for name in COMMITTABLE_TOKENSAFE_FILES)
)

_LOCAL_EXCLUDE_LEGACY_BLOCK = (
    "# TokenSafe local runtime artifacts (local-only, never committed)\n"
    ".tokensafe/"
)
_LOCAL_EXCLUDE_BLOCK = (
    "# TokenSafe local runtime artifacts (local-only, never committed)\n"
    ".tokensafe/*\n"
    + "".join(f"!.tokensafe/{name}\n" for name in COMMITTABLE_TOKENSAFE_FILES)
)

_TOKENSAFE_IGNORE_ENTRIES = frozenset({
    ".tokensafe",
    ".tokensafe/",
    "/.tokensafe",
    "/.tokensafe/",
    ".tokensafe/*",
    "/.tokensafe/*",
})


def _ensure_inner_tokensafe_gitignore(proj_tokensafe: str) -> bool:
    """Create or upgrade the auto-generated .tokensafe/.gitignore.

    Never overwrites a user-customized file; only writes when absent or when it
    matches the exact legacy blanket template (which hid review.json/team.json
    and surfaced .tokensafe/.gitignore once the parent rule switched to /*).
    """
    inner_ignore = os.path.join(proj_tokensafe, ".gitignore")
    try:
        if os.path.isfile(inner_ignore):
            with open(inner_ignore, "r", encoding="utf-8", errors="replace") as f:
                existing = f.read()
            if existing != _INNER_GITIGNORE_LEGACY:
                return False
        with open(inner_ignore, "w", encoding="utf-8") as f:
            f.write(_INNER_GITIGNORE_CONTENT)
        return True
    except Exception:
        return False


def ensure_tokensafe_gitignore(project_root: Optional[str]) -> bool:
    """
    Ensures local .tokensafe/ runtime artifacts never leak into git while
    keeping committable team/review policies (review.json, team.json) visible.
    1. If <project_root>/.tokensafe exists, drops/upgrades an internal .gitignore.
    2. If <project_root>/.gitignore exists without a .tokensafe rule, appends
       .tokensafe/* plus negations for review.json and team.json.
    """
    if not project_root or not os.path.isdir(project_root):
        return False

    updated = False
    proj_tokensafe = os.path.join(project_root, ".tokensafe")
    if os.path.isdir(proj_tokensafe):
        if _ensure_inner_tokensafe_gitignore(proj_tokensafe):
            updated = True

    root_gitignore = os.path.join(project_root, ".gitignore")
    if os.path.isfile(root_gitignore):
        try:
            with open(root_gitignore, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            lines = [ln.strip() for ln in content.splitlines()]
            has_entry = any(ln in _TOKENSAFE_IGNORE_ENTRIES for ln in lines)
            if not has_entry:
                with open(root_gitignore, "a", encoding="utf-8") as f:
                    if content and not content.endswith("\n"):
                        f.write("\n")
                    f.write(_ROOT_GITIGNORE_BLOCK)
                updated = True
        except Exception:
            pass

    return updated


def ensure_local_git_exclude(project_root: Optional[str]) -> bool:
    """Ignores local ``.tokensafe/`` artifacts WITHOUT editing any tracked file.

    ``ensure_tokensafe_gitignore`` appends to the project's ``.gitignore``, which
    is a tracked file — a visible diff in the user's repository. For the
    zero-trace injection flow we instead write to ``$GIT_DIR/info/exclude``
    (local-only, never committed) and drop a selective
    ``.tokensafe/.gitignore`` so local artifacts stay invisible while
    ``review.json`` and ``team.json`` remain trackable.
    """
    if not project_root or not os.path.isdir(project_root):
        return False

    updated = False
    proj_tokensafe = os.path.join(project_root, ".tokensafe")
    if os.path.isdir(proj_tokensafe):
        if _ensure_inner_tokensafe_gitignore(proj_tokensafe):
            updated = True

    git_dir = os.path.join(project_root, ".git")
    if os.path.isfile(git_dir):
        # Worktrees/submodules: .git is a file pointing at the real git dir.
        try:
            with open(git_dir, "r", encoding="utf-8") as f:
                pointer = f.read().strip()
            if pointer.startswith("gitdir:"):
                git_dir = os.path.abspath(os.path.join(project_root, pointer.split(":", 1)[1].strip()))
        except Exception:
            pass
    elif not os.path.isdir(git_dir):
        return updated

    exclude_path = os.path.join(git_dir, "info", "exclude")
    try:
        content = ""
        if os.path.isfile(exclude_path):
            with open(exclude_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        entries = {ln.strip() for ln in content.splitlines()}
        if _LOCAL_EXCLUDE_LEGACY_BLOCK in content:
            new_content = content.replace(
                _LOCAL_EXCLUDE_LEGACY_BLOCK,
                _LOCAL_EXCLUDE_BLOCK.rstrip("\n"),
                1,
            )
            with open(exclude_path, "w", encoding="utf-8") as f:
                f.write(new_content)
            updated = True
        elif not (_TOKENSAFE_IGNORE_ENTRIES & entries):
            os.makedirs(os.path.dirname(exclude_path), exist_ok=True)
            with open(exclude_path, "a", encoding="utf-8") as f:
                if content and not content.endswith("\n"):
                    f.write("\n")
                f.write(_LOCAL_EXCLUDE_BLOCK)
            updated = True
    except Exception:
        pass

    return updated


_PROJECT_MARKER_FILES = (
    "package.json", "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt",
    "go.mod", "Cargo.toml", "pom.xml", "build.gradle", "build.gradle.kts",
    "composer.json", "Gemfile", "mix.exs", "Makefile", "CMakeLists.txt",
)


def is_project_root(path: str) -> bool:
    """True when ``path`` looks like a real working project the agent can code in.

    Used to gate project-scoped SessionStart injections (cold-start brief /
    God Nodes banner): plain chats and plugin/system directories must stay
    banner-free. A directory qualifies when it carries a VCS root or any
    well-known project manifest, and is neither the home directory, a hidden
    home subdirectory, nor a plugin/system dir per ``is_plugin_or_system_dir``.
    Fail-open is deliberately NOT used here: an unrecognized directory simply
    gets no brief (additive-only behavior, never breaks existing sessions).
    """
    try:
        if not path or not os.path.isdir(path):
            return False
        if is_plugin_or_system_dir(path):
            return False
        real = os.path.realpath(path)
        home = os.path.expanduser("~")
        if real == home or real.startswith(home + os.sep + "."):
            return False
        if os.path.isdir(os.path.join(real, ".git")) or os.path.isfile(os.path.join(real, ".git")):
            return True
        return any(os.path.exists(os.path.join(real, marker)) for marker in _PROJECT_MARKER_FILES)
    except Exception:
        return False

