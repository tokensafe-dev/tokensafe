#!/usr/bin/env python3
"""
TokenSafe Unified CLI Dispatcher (facade over ``tokensafe.commands``).
Used by:
- npm CLI (`bin/tokensafe.js`)
- standalone executable (`bin/tokensafe`)
- PyPI console script entrypoint (`tokensafe` via `pyproject.toml`)
"""

import json
import os
import sqlite3
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe import command_registry
from tokensafe import oumv_policy
from tokensafe import ssl_context as _ssl_context  # noqa: F401
from tokensafe.metrics import MetricsTracker

from tokensafe.commands import COMMAND_HANDLERS
from tokensafe.commands.install import _run_config_command
from tokensafe.commands.stats import _describe_age
from tokensafe.commands.wrap import (
    _emit_wrapped,
    _parse_test_verdict,
    _pop_timeout_flag,
    _run_wrapped_command,
    _wrap_note,
    _wrap_pipe_grace,
    _wrap_timeout,
    summarize_unittest_output,
)

_COMMANDS_WITH_OWN_HELP = {"review"}


def _print_help():
    """Render the command list from the registry (single source of truth)."""
    version = ""
    try:
        from tokensafe.version_checker import CURRENT_VERSION
        version = f"v{CURRENT_VERSION}"
    except Exception:
        pass
    print(command_registry.render_help(version))


def _first_path_arg(args: List[str]) -> str:
    """First positional after the command: flags must never become a path."""
    for arg in args[1:]:
        if not arg.startswith("-"):
            return arg
    return ""


def _command_help(name: str) -> bool:
    """Print one command's help from the registry; False when it is unknown."""
    entry = command_registry.lookup(name)
    if not entry:
        return False
    print(command_registry.render_command_help(entry))
    return True


def _make_stdio_tolerant() -> None:
    """Never abort a command because a redirected console has a narrow encoding."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass


class _PlainStream:
    """stdout/stderr without color codes, for NO_COLOR and captured output."""

    _ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        self._stream.write(self._ANSI.sub("", text) if "\x1b" in text else text)
        return len(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


# These render for a host that shows color, or pass another program's bytes on.
_KEEPS_ITS_OWN_BYTES = frozenset({"statusline", "mcp", "mcp-proxy", "acp", "wrap", "test", "tests"})


def _wants_plain_output(command: Optional[str], stream: Any) -> bool:
    if os.environ.get("NO_COLOR"):
        return True
    if command in _KEEPS_ITS_OWN_BYTES or os.environ.get("FORCE_COLOR"):
        return False
    try:
        return not stream.isatty()
    except (AttributeError, ValueError):
        return False


def _drop_unwanted_colors(command: Optional[str]) -> None:
    """Only the process's own streams: a caller that captures output in-process
    (tests, the panel) keeps what it asked for."""
    if sys.stdout is sys.__stdout__ and _wants_plain_output(command, sys.stdout):
        sys.stdout = _PlainStream(sys.stdout)  # type: ignore[assignment]
    if sys.stderr is sys.__stderr__ and _wants_plain_output(command, sys.stderr):
        sys.stderr = _PlainStream(sys.stderr)  # type: ignore[assignment]


def _handle_empty_args() -> Optional[str]:
    """Handle bare `tokensafe` invocation without args; returns fallback command or None."""
    from tokensafe.installer import AgentInstaller

    if not AgentInstaller.any_agent_configured():
        print("TokenSafe is installed but not wired into an agent yet.")
        if sys.stdin.isatty():
            AgentInstaller.run_interactive()
        else:
            res = AgentInstaller.install_all(force=False)
            print(f"  Configured {len(res.get('agents', {}))} detected agent(s) non-interactively.")
        return None
    return "stats"


def _handle_version_command(args: List[str]) -> None:
    """Side-effect-free version check path."""
    from tokensafe.version_checker import CURRENT_VERSION, VersionChecker

    print(f"TokenSafe v{CURRENT_VERSION}")
    if "--check" in args or "-c" in args:
        info = VersionChecker.check_version(force_fetch=True, timeout=10.0)
        banner = VersionChecker.get_banner(cache_only=True) if info.get("update_available") else None
        if banner:
            print(banner)
        elif info.get("state") == "offline":
            latest = info.get("latest_version") or "unknown"
            print(
                f"\033[33m⚠ Could not reach api.tokensafe.dev — "
                f"update status unconfirmed (last known latest: {latest}).\033[0m"
            )
        else:
            print("\033[32m✔ TokenSafe is up to date.\033[0m")
        if "--notify" in args or "--prompt" in args:
            VersionChecker.notify_os_update(force=True)


def _maybe_handle_help(command: str, args: List[str]) -> bool:
    """Handle top-level or subcommand help flags cleanly."""
    if command in ("--help", "-h", "help"):
        if not (len(args) > 1 and _command_help(args[1])):
            _print_help()
        return True
    if len(args) > 1 and args[1] in ("--help", "-h") and command not in _COMMANDS_WITH_OWN_HELP:
        return bool(_command_help(command))
    return False


def _pipe_has_no_reader(stream: Any) -> bool:
    try:
        import select

        probe = select.poll()
        probe.register(stream.fileno(), select.POLLOUT)
        return any(event & (select.POLLERR | select.POLLHUP) for _fd, event in probe.poll(0))
    except (AttributeError, OSError, TypeError, ValueError):  # no poll() on Windows, or not a real stream
        return False


def _stdout_reader_gone() -> bool:
    """True when stdout's reader closed the pipe (`tokensafe stats | head -1`).

    stdout then points at devnull, so the interpreter's own flush at exit does
    not print "Exception ignored ... BrokenPipeError".
    """
    try:
        sys.stdout.flush()
        # A write larger than the buffer fails by itself and leaves nothing to flush.
        gone = _pipe_has_no_reader(sys.stdout)
    except BrokenPipeError:
        gone = True
    except (OSError, ValueError, AttributeError):
        return False
    if gone:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.close(devnull)
        except (OSError, ValueError):
            pass
    return gone


def main(argv: Optional[List[str]] = None):
    """Runs a command; a closed pipe or a deleted folder ends it without a traceback."""
    from tokensafe.paths import safe_getcwd

    saved = sys.stdout, sys.stderr
    args = sys.argv[1:] if argv is None else list(argv)
    _make_stdio_tolerant()
    _drop_unwanted_colors(args[0] if args else None)
    try:
        _dispatch(args)
    except BrokenPipeError:
        if not _stdout_reader_gone():
            raise
        sys.exit(141)
    except FileNotFoundError:
        if safe_getcwd():
            raise
        # Falling back to HOME would let init or uninstall edit the wrong folder.
        print("TokenSafe: the current folder no longer exists. Run `cd` to an existing folder and try again.",
              file=sys.stderr)
        sys.exit(1)
    except sqlite3.DatabaseError as exc:
        if isinstance(exc, (sqlite3.ProgrammingError, sqlite3.IntegrityError)):
            raise
        from tokensafe.paths import resolve_data_dir
        print(f"TokenSafe: a local database in {resolve_data_dir()} cannot be used ({exc}).", file=sys.stderr)
        sys.exit(1)
    finally:
        _stdout_reader_gone()
        sys.stdout, sys.stderr = saved


def _dispatch(args: List[str]) -> None:
    command = args[0] if args else _handle_empty_args()
    if command is None or _maybe_handle_help(command, args):
        return
    if command in ("version", "--version", "-v"):
        _handle_version_command(args)
        return

    handler = COMMAND_HANDLERS.get(command)
    if handler is not None:
        handler(command, args, sys.modules[__name__])
        return

    print(command_registry.render_unknown(command))
    sys.exit(1)


__all__ = [
    "COMMAND_HANDLERS",
    "MetricsTracker",
    "PROJECT_ROOT",
    "SCRIPT_DIR",
    "_COMMANDS_WITH_OWN_HELP",
    "_command_help",
    "_describe_age",
    "_emit_wrapped",
    "_first_path_arg",
    "_make_stdio_tolerant",
    "_parse_test_verdict",
    "_pop_timeout_flag",
    "_print_help",
    "_run_config_command",
    "_run_wrapped_command",
    "_wrap_note",
    "_wrap_pipe_grace",
    "_wrap_timeout",
    "main",
    "summarize_unittest_output",
]


if __name__ == "__main__":
    main()
