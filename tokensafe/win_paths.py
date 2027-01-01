"""Cross-platform path semantics used by every workspace boundary check.

The engine grew up POSIX-first: ``startswith(abspath(root))`` passes on a
case-sensitive filesystem with one separator, and every guard that used it was
wrong on Windows in a different way (backslashes, drive letters, case folding,
``.cmd`` wrappers, POSIX quoting). This module is the single place those
decisions live.

Nothing here writes to disk; all helpers are pure and cheap enough for the hook
path.
"""

from __future__ import annotations

import os
from typing import Iterable, List, Optional

# Path module used for every boundary decision. Tests swap it for ``ntpath``
# (with a small realpath shim) to exercise Windows semantics on POSIX CI.
_path = os.path


def norm_key(path: str) -> str:
    """Canonical comparison key: absolute, resolved, case-folded on Windows.

    Missing paths resolve through :func:`os.path.realpath`'s parent handling, so
    a not-yet-created file still compares inside its workspace on POSIX and on
    Windows alike.
    """
    try:
        expanded = _path.expanduser(str(path))
    except (TypeError, ValueError):
        return ""
    if not expanded:
        return ""
    if os.name == "nt" and expanded.startswith("\\\\?\\"):
        # Extended-length prefix: preserve UNC roots (`\\?\UNC\server\share` -> `\\server\share`).
        if expanded.upper().startswith("\\\\?\\UNC\\"):
            expanded = "\\\\" + expanded[8:]
        else:
            expanded = expanded[4:]
    try:
        real = _path.realpath(_path.abspath(expanded))
    except (OSError, ValueError):
        return ""
    return _path.normcase(real)


def state_key(path: str) -> str:
    """Stable state-file key: absolute, case-folded on Windows, no symlink walk.

    Symlink resolution is deliberately excluded: state files persist across runs
    and a moved link must not orphan every entry.
    """
    try:
        return _path.normcase(_path.abspath(_path.expanduser(str(path))))
    except (TypeError, ValueError):
        return ""


def is_within(root: str, path: str) -> bool:
    """True when ``path`` is ``root`` or lives under it, case/separator-safe."""
    root_key = norm_key(root)
    path_key = norm_key(path)
    if not root_key or not path_key:
        return False
    if root_key == path_key:
        return True
    try:
        return _path.commonpath([root_key, path_key]) == root_key
    except ValueError:
        # Different drives on Windows, or a UNC root vs a local path.
        return False


def path_segments(path: str) -> List[str]:
    """Lower-cased path components with both separators normalised."""
    raw = str(path or "").replace("\\", "/")
    return [segment.lower() for segment in raw.split("/") if segment]


def _has_segment_sequence(path: str, sequence: Iterable[str]) -> bool:
    want = [segment.lower() for segment in sequence]
    parts = path_segments(path)
    width = len(want)
    if width == 0 or len(parts) < width:
        return False
    return any(parts[idx:idx + width] == want for idx in range(len(parts) - width + 1))


# Operating-system state: never a project, at any depth. `/usr/src`, `/usr/local`,
# `/opt`, `/srv` and `/var/www` are left out because real projects live there.
_SYSTEM_TREES = tuple(
    prefix + tree
    for tree in ("/etc", "/var/db", "/var/log", "/var/root", "/var/run")
    for prefix in ("", "/private")
) + (
    "/bin", "/sbin", "/usr/bin", "/usr/sbin", "/boot", "/dev", "/proc", "/sys", "/run",
    "/system/library", "/library/keychains", "/library/preferences",
)
_SYSTEM_PARENTS = ("/users", "/home", "/root", "/usr", "/var", "/private", "/private/var", "/system", "/library")


def is_system_root(path: str) -> bool:
    """Drive root, POSIX root, the user's home, or an operating-system dir."""
    key = norm_key(path)
    if not key:
        return True
    home_key = norm_key(_path.expanduser("~")) if _path.expanduser("~") else ""
    if home_key and key == home_key:
        return True
    drive, tail = _path.splitdrive(key)
    if drive:
        if tail in ("", _path.sep, "/"):
            return True
        if os.name == "nt":
            low = tail.lower()
            if low in (_path.sep + "users", _path.sep + "windows") or low.startswith(_path.sep + "windows" + _path.sep):
                return True
    else:
        if key == _path.normcase(_path.sep):
            return True
        if os.name != "nt":
            low = key.lower()
            if low in _SYSTEM_PARENTS or any(low == tree or low.startswith(tree + "/") for tree in _SYSTEM_TREES):
                return True
    return False


_PLUGIN_SEGMENTS = (
    (".gemini", "config", "plugins"),
    (".gemini", "config", "plugins", "tokensafe"),
    (".cursor", "extensions"),
    ("plugins", "tokensafe"),
    (".tokensafe",),
    # Host application data, never a user workspace: Antigravity spawns MCP
    # servers with its own state dir as cwd (and hooks report it as
    # workspacePaths). Treating it as a project root made relative paths
    # resolve inside the app dir and rejected the real repo as foreign.
    (".gemini", "antigravity"),
    (".antigravity",),
    ("application support", "antigravity"),
    ("application support", "google", "antigravity"),
    ("appdata", "roaming", "antigravity"),
    ("appdata", "local", "antigravity"),
    ("appdata", "local", "programs", "antigravity"),
    ("program files", "antigravity"),
    ("applications", "antigravity.app"),
)


def is_plugin_dir(path: str) -> bool:
    """True inside an agent plugin/config directory (both separators).

    Antigravity creates user scratch projects under
    ``~/.gemini/antigravity/scratch/<project>/``. That subdirectory is a real
    working project (not host state or plugin code), so only the bare
    ``scratch`` root and every other ``.gemini/antigravity`` subtree (``brain``,
    ``mcp``, ``plugins``, etc.) stay flagged.
    """
    if not path:
        return True
    parts = path_segments(path)
    is_scratch_project = any(
        parts[idx:idx + 3] == [".gemini", "antigravity", "scratch"]
        and idx + 3 < len(parts)
        for idx in range(len(parts) - 3)
    )
    return any(
        _has_segment_sequence(path, sequence)
        for sequence in _PLUGIN_SEGMENTS
        if not (is_scratch_project and sequence == (".gemini", "antigravity"))
    )


def transient_roots() -> List[str]:
    """OS scratch directories for this platform (``/tmp`` is not ``C:\\tmp``)."""
    roots: List[str] = []
    if os.name != "nt":
        roots.extend(("/tmp", "/var/tmp", "/private/tmp", "/var/folders", "/private/var/folders"))
    try:
        import tempfile

        roots.append(tempfile.gettempdir())
    except Exception:
        pass
    return roots


def quote_hook_command(argv: List[str]) -> str:
    """Shell command string for a host config file, quoted for that shell.

    POSIX hosts run hooks through ``/bin/sh`` and accept single quotes; Windows
    hosts run ``cmd.exe``, where ``shlex.quote`` wraps the path in single quotes
    that cmd.exe does not treat as quoting and the hook never starts.
    """
    parts = [str(arg) for arg in argv]
    if os.name == "nt":
        import subprocess as _subprocess

        return _subprocess.list2cmdline(parts)
    import shlex as _shlex

    return " ".join(_shlex.quote(part) for part in parts)


def resolve_executable(name: str) -> Optional[str]:
    """``npm`` -> ``npm.cmd`` on Windows (``CreateProcess`` needs the extension)."""
    if not name:
        return None
    import shutil as _shutil

    found = _shutil.which(name)
    if found:
        return found
    if os.name == "nt" and not name.lower().endswith((".cmd", ".bat", ".exe")):
        return _shutil.which(name + ".cmd") or _shutil.which(name + ".bat")
    return None
