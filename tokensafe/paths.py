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
import re
import shutil
import sqlite3
import subprocess
from typing import Any, Dict, List, Optional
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
    _mig_fh = None
    _mig_kind = ""
    try:
        from tokensafe.bounded_flock import lock_file, unlock_file
        _mig_fh = open(os.path.join(target, ".migrated.lock"), "a+b")
        _mig_kind = lock_file(_mig_fh, 5.0)
        if not _mig_kind:
            try:
                _mig_fh.close()
            except OSError:
                pass
            return
    except Exception:
        pass
    try:
        if os.path.isfile(sentinel):
            return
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
    finally:
        if _mig_fh is not None:
            try:
                if _mig_kind:
                    from tokensafe.bounded_flock import unlock_file
                    unlock_file(_mig_fh, _mig_kind)
            except Exception:
                pass
            try:
                _mig_fh.close()
            except OSError:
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

LOCAL_ONLY_TOKENSAFE_FILES = ("oumv.json", "mistakes.jsonl", "runtime.json", ".gitignore")

_ROOT_GITIGNORE_LEGACY_BLOCK = (
    "# TokenSafe local cache & runtime metrics\n"
    ".tokensafe/"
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

    commondir_file = os.path.join(git_dir, "commondir")
    if os.path.isfile(commondir_file):
        try:
            with open(commondir_file, "r", encoding="utf-8") as f:
                cd = f.read().strip()
            if cd:
                git_dir = os.path.abspath(os.path.join(git_dir, cd))
        except Exception:
            pass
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


def _resolve_git_dir(project_root: str) -> Optional[str]:
    """Return the real git dir for ``project_root`` (supporting worktrees)."""
    git_dir = os.path.join(project_root, ".git")
    if os.path.isfile(git_dir):
        try:
            with open(git_dir, "r", encoding="utf-8") as f:
                pointer = f.read().strip()
            if pointer.startswith("gitdir:"):
                return os.path.abspath(os.path.join(project_root, pointer.split(":", 1)[1].strip()))
        except OSError:
            return None
        return None
    return git_dir if os.path.isdir(git_dir) else None


def resolve_git_common_dir(project_root: str, max_levels: int = 8) -> Optional[str]:
    """Return the canonical shared ``.git`` dir for linked git worktrees.

    Pure filesystem lookup (zero subprocesses): walks upward looking for ``.git``.
    When ``.git`` is a file pointing to a worktree gitdir containing ``commondir``,
    resolves that common dir so every linked worktree shares one repository key.
    """
    cur = os.path.realpath(os.path.abspath(project_root or "."))
    for _ in range(max(1, int(max_levels))):
        git_entry = os.path.join(cur, ".git")
        if os.path.isdir(git_entry):
            return os.path.realpath(git_entry)
        if os.path.isfile(git_entry):
            try:
                with open(git_entry, "r", encoding="utf-8") as f:
                    pointer = f.read().strip()
                if pointer.startswith("gitdir:"):
                    raw_target = pointer.split(":", 1)[1].strip()
                    git_dir = (
                        os.path.realpath(raw_target)
                        if os.path.isabs(raw_target)
                        else os.path.realpath(os.path.join(cur, raw_target))
                    )
                    commondir_file = os.path.join(git_dir, "commondir")
                    if os.path.isfile(commondir_file):
                        with open(commondir_file, "r", encoding="utf-8") as cf:
                            common_raw = cf.readline().strip()
                        if common_raw:
                            common_dir = (
                                os.path.realpath(common_raw)
                                if os.path.isabs(common_raw)
                                else os.path.realpath(os.path.join(git_dir, common_raw))
                            )
                            if os.path.isdir(common_dir):
                                return common_dir
                    return git_dir if os.path.isdir(git_dir) else None
            except OSError:
                return None
            return None
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


def _parse_check_ignore_line(line: str) -> Optional[Dict[str, Any]]:
    """Parse one line from ``git check-ignore -v --no-index``."""
    if "\t" not in line:
        return None
    meta, rel_path = line.rstrip("\r\n").split("\t", 1)
    match = re.match(r"^(.*?):(\d+):(.*)$", meta)
    if not match:
        return None
    source, line_no, pattern = match.group(1), match.group(2), match.group(3)
    return {
        "path": rel_path,
        "source": source,
        "line": int(line_no),
        "pattern": pattern,
    }


def check_tokensafe_gitignore(project_root: Optional[str]) -> Dict[str, Any]:
    """Audit effective git ignore rules for ``.tokensafe/`` via ``git check-ignore``.

    Verifies two invariants:
    1. Committable policy files (``review.json``, ``team.json``) are NOT ignored.
    2. Local runtime artifacts (``oumv.json``, ``mistakes.jsonl``, ``runtime.json``,
       ``.gitignore``) ARE ignored when ``.tokensafe/`` exists.
    """
    report: Dict[str, Any] = {
        "checked": False,
        "ok": True,
        "has_tokensafe_dir": False,
        "blocked_committable": [],
        "exposed_local": [],
        "fixable_legacy_root": False,
        "fixable_legacy_local": False,
        "recommendation": "",
    }
    if not project_root or not os.path.isdir(project_root):
        return report
    git_dir = _resolve_git_dir(project_root)
    if not git_dir:
        return report

    proj_tokensafe = os.path.join(project_root, ".tokensafe")
    has_ts_dir = os.path.isdir(proj_tokensafe)
    report["has_tokensafe_dir"] = has_ts_dir

    root_gitignore = os.path.join(project_root, ".gitignore")
    if os.path.isfile(root_gitignore):
        try:
            with open(root_gitignore, "r", encoding="utf-8", errors="replace") as f:
                if _ROOT_GITIGNORE_LEGACY_BLOCK in f.read():
                    report["fixable_legacy_root"] = True
        except OSError:
            pass

    inner_ignore = os.path.join(proj_tokensafe, ".gitignore")
    if os.path.isfile(inner_ignore):
        try:
            with open(inner_ignore, "r", encoding="utf-8", errors="replace") as f:
                if f.read() == _INNER_GITIGNORE_LEGACY:
                    report["fixable_legacy_local"] = True
        except OSError:
            pass

    exclude_path = os.path.join(git_dir, "info", "exclude")
    if os.path.isfile(exclude_path):
        try:
            with open(exclude_path, "r", encoding="utf-8", errors="replace") as f:
                if _LOCAL_EXCLUDE_LEGACY_BLOCK in f.read():
                    report["fixable_legacy_local"] = True
        except OSError:
            pass

    committable_paths = [f".tokensafe/{name}" for name in COMMITTABLE_TOKENSAFE_FILES]
    local_paths = [f".tokensafe/{name}" for name in LOCAL_ONLY_TOKENSAFE_FILES]
    probe_paths = committable_paths + (local_paths if has_ts_dir else [])
    try:
        proc = subprocess.run(
            [
                "git", "-C", project_root, "-c", "core.quotepath=false",
                "check-ignore", "-v", "--no-index", *probe_paths,
            ],
            capture_output=True, text=True, timeout=2.0,
        )
    except (OSError, subprocess.SubprocessError):
        return report
    if proc.returncode not in (0, 1):
        return report

    report["checked"] = True
    matches: Dict[str, Dict[str, Any]] = {}
    for line in proc.stdout.splitlines():
        parsed = _parse_check_ignore_line(line)
        if parsed:
            matches[parsed["path"]] = parsed

    blocked: List[Dict[str, Any]] = []
    for rel in committable_paths:
        info = matches.get(rel)
        if info and not info["pattern"].startswith("!"):
            blocked.append(info)

    exposed: List[str] = []
    if has_ts_dir:
        for rel in local_paths:
            info = matches.get(rel)
            if not info or info["pattern"].startswith("!"):
                exposed.append(rel)

    report["blocked_committable"] = blocked
    report["exposed_local"] = exposed
    report["ok"] = not blocked and not exposed
    if blocked:
        all_fixable = all(
            (item["source"] == ".gitignore" and report["fixable_legacy_root"])
            or (item["source"] != ".gitignore" and report["fixable_legacy_local"])
            for item in blocked
        )
        if all_fixable:
            report["recommendation"] = (
                "Run 'tokensafe doctor --fix' to upgrade the legacy .tokensafe/ rule "
                "to .tokensafe/* with negations for review.json and team.json."
            )
        else:
            report["recommendation"] = (
                "Replace .tokensafe/ with:\n"
                "  .tokensafe/*\n"
                "  !.tokensafe/review.json\n"
                "  !.tokensafe/team.json"
            )
    elif exposed:
        report["recommendation"] = (
            "Run 'tokensafe doctor --fix' (or add .tokensafe/* with negations for "
            "review.json and team.json to .gitignore)."
        )
    return report


def upgrade_tokensafe_gitignore(project_root: Optional[str], dry_run: bool = False) -> Dict[str, Any]:
    """Explicitly upgrade legacy auto-generated ``.tokensafe/`` ignore templates.

    Never creates a new ``.gitignore`` or ``.tokensafe/`` directory, and never
    modifies custom user-written rules. Only rewrites TokenSafe's exact legacy
    blanket blocks so ``review.json`` and ``team.json`` become committable.
    """
    result: Dict[str, Any] = {"upgraded": [], "skipped": []}
    if not project_root or not os.path.isdir(project_root):
        return result
    git_dir = _resolve_git_dir(project_root)
    if not git_dir:
        return result

    proj_tokensafe = os.path.join(project_root, ".tokensafe")
    inner_ignore = os.path.join(proj_tokensafe, ".gitignore")
    if os.path.isfile(inner_ignore):
        try:
            with open(inner_ignore, "r", encoding="utf-8", errors="replace") as f:
                existing = f.read()
            if existing == _INNER_GITIGNORE_LEGACY:
                if not dry_run:
                    with open(inner_ignore, "w", encoding="utf-8") as f:
                        f.write(_INNER_GITIGNORE_CONTENT)
                result["upgraded"].append(".tokensafe/.gitignore")
        except OSError as exc:
            result["skipped"].append(f".tokensafe/.gitignore: {exc}")

    exclude_path = os.path.join(git_dir, "info", "exclude")
    if os.path.isfile(exclude_path):
        try:
            with open(exclude_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            if _LOCAL_EXCLUDE_LEGACY_BLOCK in content:
                if not dry_run:
                    new_content = content.replace(
                        _LOCAL_EXCLUDE_LEGACY_BLOCK,
                        _LOCAL_EXCLUDE_BLOCK.rstrip("\n"),
                        1,
                    )
                    with open(exclude_path, "w", encoding="utf-8") as f:
                        f.write(new_content)
                result["upgraded"].append(".git/info/exclude")
        except OSError as exc:
            result["skipped"].append(f".git/info/exclude: {exc}")

    root_gitignore = os.path.join(project_root, ".gitignore")
    if os.path.isfile(root_gitignore):
        try:
            with open(root_gitignore, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            if _ROOT_GITIGNORE_LEGACY_BLOCK in content:
                if not dry_run:
                    new_content = content.replace(
                        _ROOT_GITIGNORE_LEGACY_BLOCK,
                        _ROOT_GITIGNORE_BLOCK.lstrip("\n").rstrip("\n"),
                        1,
                    )
                    with open(root_gitignore, "w", encoding="utf-8") as f:
                        f.write(new_content)
                result["upgraded"].append(".gitignore")
        except OSError as exc:
            result["skipped"].append(f".gitignore: {exc}")

    return result


def format_tokensafe_gitignore_warning(report: Dict[str, Any]) -> str:
    """Format a compact multi-line warning from ``check_tokensafe_gitignore``."""
    lines: List[str] = []
    for item in report.get("blocked_committable") or []:
        lines.append(
            f"  \033[33m\u26a0\033[0m {item['path']} is ignored by "
            f"{item['source']}:{item['line']} ({item['pattern']})"
        )
    exposed = report.get("exposed_local") or []
    if exposed:
        lines.append(
            f"  \033[33m\u26a0\033[0m Local TokenSafe artifact(s) not ignored: "
            f"{', '.join(exposed)}"
        )
    rec = str(report.get("recommendation") or "").strip()
    if lines and rec:
        for rec_line in rec.splitlines():
            lines.append(f"    {rec_line}")
    return "\n".join(lines)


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

