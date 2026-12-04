"""Hand the control panel to the desktop shell (TokenSafe.app).

The shell is a thin Tauri window over the same loopback panel plus a
menu-bar/tray icon; none of the UI lives here. This module only finds the
shell, starts it detached, and explains how to get it when it is missing.

Deliberately stdlib-only, like the panel: no new runtime dependencies for the
CLI, and the browser path (`tokensafe panel`) keeps working on its own.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

APP_ENV = "TOKENSAFE_DESKTOP_APP"
RELEASES_URL = "https://github.com/tokensafe-dev/tokensafe-desktop/releases/latest"

_MAC_BUNDLE = "TokenSafe.app"
_WIN_BINARY = "TokenSafe.exe"
_NIX_BINARY = "tokensafe-desktop"


def _home() -> str:
    return os.environ.get("TOKENSAFE_HOME") or os.path.expanduser("~/.tokensafe")


def candidates() -> list:
    """Where the shell may live, most specific first."""
    explicit = os.environ.get(APP_ENV, "").strip()
    paths = [explicit] if explicit else []
    local = os.path.join(_home(), "desktop")
    if sys.platform == "darwin":
        paths += [
            os.path.join(local, _MAC_BUNDLE),
            os.path.expanduser(os.path.join("~", "Applications", _MAC_BUNDLE)),
            os.path.join("/Applications", _MAC_BUNDLE),
        ]
    elif os.name == "nt":
        for base in (os.environ.get("LOCALAPPDATA", ""), os.environ.get("PROGRAMFILES", ""),
                     os.environ.get("PROGRAMFILES(X86)", "")):
            if base:
                paths += [
                    os.path.join(base, "TokenSafe", _WIN_BINARY),
                    os.path.join(base, "Programs", "TokenSafe", _WIN_BINARY),
                ]
        paths.append(os.path.join(local, _WIN_BINARY))
    else:
        paths += [
            os.path.join(local, _NIX_BINARY),
            shutil.which(_NIX_BINARY) or "",
            os.path.expanduser(os.path.join("~", ".local", "bin", _NIX_BINARY)),
        ]
    return [path for path in paths if path and os.path.exists(path)]


def find() -> str:
    """The installed shell, or "" when it is not there."""
    found = candidates()
    return found[0] if found else ""


def launch(app: str = "") -> tuple:
    """Start the shell detached. Returns (ok, message).

    The shell owns the engine process: it starts or reuses `tokensafe panel`
    and only then shows the window, so nothing here waits for the UI.
    """
    target = app or find()
    if not target:
        return False, f"the desktop app is not installed - download it from {RELEASES_URL}"
    if not os.path.exists(target):
        return False, f"{target} does not exist"
    command = ["open", "-a", target] if sys.platform == "darwin" else [target]
    options = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        options["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        options["start_new_session"] = True
    try:
        subprocess.Popen(command, **options)
    except OSError as exc:
        return False, f"could not start {target}: {exc}"
    return True, target
