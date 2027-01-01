"""
TokenSafe Batch Editor Engine (v3.5.0).

Consolidates multi-hunk and multi-file code modifications into a single
atomic or best-effort operation with an optional inline verification command.

Key capabilities:
- In-memory pre-validation across up to 50 files before touching disk.
- Atomic mode: validation, disk-write, and inline-verify failures all roll back
  (`rolled_back: true`); best_effort keeps successful files and reports
  `edits_kept`.
- Writes go through a same-directory temp file + os.replace, so a failed write
  never leaves a truncated file. Restore points are registered before any byte
  of a file changes.
- Only valid UTF-8 files are edited: other encodings are rejected per file
  instead of being rewritten as U+FFFD.
- Line endings follow the matched region; file permission bits are preserved.
- Secret leak prevention: detects credentials and private key fallbacks before writing.
- Inline verify command execution (allowlisted runners, shell=False) with ANSI
  stripping and head/tail output folding.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
import stat
import hashlib
import sys
import difflib
import shlex
import shutil
import subprocess
import tempfile
import time
from typing import Dict, Any, List, Optional, Tuple

from tokensafe.call_context import CallCancelled, check_cancelled, mark_write_phase_done, remaining
from tokensafe.guard import TokenSafeGuard
from tokensafe.line_origins import LineOrigins, changed_spans
from tokensafe.paths import is_plugin_or_system_dir
from tokensafe.secret_redactor import SecretRedactor
from tokensafe.format_parsers.ansi import strip_ansi

MAX_BATCH_FILES = 50
MAX_REPLACEMENT_FILE_BYTES = 256 * 1024
MAX_VERIFY_OUTPUT_CHARS = 4000
# Below these sizes a read can never have been paged, so a target-less range hunk
# needs no prior read. The byte bound matches the MCP response budget, the line
# bound keeps the historical "this file is cheap" case working.
_UNREAD_GUARD_MIN_LINES = int(os.environ.get("TOKENSAFE_UNREAD_GUARD_LINES", "80") or 80)
_UNREAD_GUARD_MIN_BYTES = int(os.environ.get("TOKENSAFE_UNREAD_GUARD_BYTES", "8000") or 8000)
# An unread range up to this size is returned inside the refusal itself.
_UNREAD_INLINE_LINES = 40
_UNREAD_INLINE_CHARS = 2500
# Payload caps: a single call that re-emits libraries is a rewrite in disguise.
MAX_REPLACEMENT_CHARS = int(os.environ.get("TOKENSAFE_MAX_REPLACEMENT_CHARS", "200000") or 200000)
MAX_HUNKS_PER_FILE = int(os.environ.get("TOKENSAFE_MAX_HUNKS_PER_FILE", "200") or 200)
MAX_BATCH_CHARS = int(os.environ.get("TOKENSAFE_MAX_BATCH_CHARS", "600000") or 600000)

_ENGINE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _verify_env() -> Dict[str, str]:
    """Environment for an inline verify subprocess.

    The npm launcher exports PYTHONPATH=<engine root> for the agent process, and
    children inherit it. An entry there shadows a project's own top-level
    packages: inside a workspace with `tests/`, `python -m unittest
    tests/test_x.py` imported the ENGINE's `tests` package and failed with
    `No module named 'tests.test_x'`. Drop only entries that point at the engine
    root; every user entry stays.
    """
    env = dict(os.environ)
    raw = env.get("PYTHONPATH")
    if not raw:
        return env
    engine = os.path.realpath(_ENGINE_ROOT)
    kept: List[str] = []
    for entry in raw.split(os.pathsep):
        if not entry.strip():
            continue
        try:
            resolved = os.path.realpath(os.path.abspath(os.path.expanduser(entry)))
        except OSError:
            kept.append(entry)
            continue
        if resolved == engine:
            continue
        kept.append(entry)
    if kept:
        env["PYTHONPATH"] = os.pathsep.join(kept)
    else:
        env.pop("PYTHONPATH", None)
    return env

_VERIFY_SIMPLE_RUNNERS = frozenset({
    "pytest", "py.test", "ruff", "mypy", "pyright", "flake8", "tox", "nox",
    "vitest", "jest", "mocha", "ava", "tsc", "eslint", "prettier", "biome",
    "oxlint", "rspec", "phpunit", "ctest",
})
_VERIFY_PYTHON_RUNNERS = frozenset({
    "python", "python3", "python3.10", "python3.11", "python3.12", "python3.13",
})
_VERIFY_PYTHON_MODULES = frozenset({
    "unittest", "pytest", "py_compile", "compileall", "mypy", "ruff", "flake8", "doctest",
})
_VERIFY_JS_PKG_MANAGERS = frozenset({"npm", "pnpm", "yarn"})
# Project-local runners a verify command may execute directly (node_modules/.bin).
_VERIFY_LOCAL_RUNNERS = frozenset({"vitest", "jest", "mocha", "ava"})
_VERIFY_SAFE_SCRIPT_PREFIXES = ("test", "lint", "check", "typecheck", "build")
_VERIFY_SUBCOMMAND_ALLOWLIST = {
    "go": frozenset({"test", "vet", "build"}),
    "cargo": frozenset({"test", "check", "clippy", "build"}),
    "dotnet": frozenset({"test", "build"}),
    "zig": frozenset({"test", "build"}),
    "swift": frozenset({"test", "build"}),
    "tokensafe": frozenset({"tests"}),
}
# Package/task managers the project resolver may return: the subcommand, not
# the executable, carries the meaning. `poetry run pytest` and `uv run pytest`
# are the project's own environment; `make test`, `mvn -q test` and
# `composer run-script test` are the project's own declared entry points.
_VERIFY_MANAGER_COMMANDS = {
    "poetry": frozenset({"run"}),
    "uv": frozenset({"run"}),
    "pipenv": frozenset({"run"}),
    "hatch": frozenset({"run"}),
    "composer": frozenset({"run-script", "test"}),
    "make": frozenset({"test", "build", "check", "lint"}),
}
_VERIFY_PYTHON_RUN_INNER = frozenset({"pytest", "py.test", "tox", "nox", "unittest"})
_VERIFY_MAVEN_TASKS = frozenset({"test", "verify", "package", "install", "compile"})
_VERIFY_GRADLE_TASKS = frozenset({"test", "check", "build", "assemble"})
# Wrappers a project keeps in its own tree; they are executable project code,
# not a name from the model, so they are allowed after a containment check.
_VERIFY_WORKSPACE_WRAPPERS = frozenset({"mvnw", "mvnw.cmd", "gradlew", "gradlew.bat"})
# Flags that execute arbitrary code or fetch packages whatever the runner. Short
# flags are runner-specific: `-c` is `python -c` but also `pytest -c pytest.ini`,
# `dotnet test -c Release` and `jest -c jest.config.js`; `-p` is `node -p` but
# also `tsc -p tsconfig.json` and `cargo test -p crate`. Interpreters are already
# limited to `python -m <module>` (and `node` is not a runner at all), so the
# short forms are only banned where they reach a JS runtime.
_VERIFY_FORBIDDEN_FLAGS = frozenset({
    "--eval", "-exec", "--exec", "-toolexec", "--registry",
})
_VERIFY_FORBIDDEN_FLAG_PREFIXES = ("--eval=", "-exec=", "-toolexec=", "--registry=")
# npm/pnpm/yarn/bun forward these to the JS runtime or the package fetcher.
_VERIFY_JS_FORBIDDEN_FLAGS = frozenset({
    "-c", "-e", "-p", "--print", "-r", "--require", "--import", "--loader",
    "-y", "--yes", "--package", "--preload",
})
_VERIFY_JS_FORBIDDEN_FLAG_PREFIXES = ("--require=", "--import=", "--loader=", "--package=", "--preload=")
_DISALLOWED_SYSTEM_DIRS = frozenset({"/etc", "/usr", "/bin", "/sbin", "/System", "/private/etc"})
# Path segments that hold tool state, not project code. Editing them corrupts a
# repository (`.git/hooks` executes on the next git command) or TokenSafe itself.
_VCS_STATE_SEGMENTS = frozenset({".git", ".hg", ".svn", "_darcs", ".tokensafe", ".gitmodules"})


def _rel_segments(path: str, base: str) -> List[str]:
    try:
        rel = os.path.relpath(path, base)
    except ValueError:
        return []
    if rel.startswith(".."):
        return []
    return [part for part in rel.replace("\\", "/").split("/") if part and part != "."]


def as_flag(value: Any) -> bool:
    """A JSON boolean, also when a host sent it as text: "false" is not True."""
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off", "none", "null")
    return bool(value)


_CONV_ID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")


def _is_claude_scratch_file(real_rep: str) -> bool:
    """A file of this user's Claude Code scratchpad: <tmp>/claude-<uid>/.../scratchpad/."""
    if not hasattr(os, "getuid"):
        return False
    base = os.path.join(os.path.realpath("/tmp"), f"claude-{os.getuid()}")
    try:
        if os.path.commonpath([base, real_rep]) != base or os.stat(base).st_uid != os.getuid():
            return False
    except (OSError, ValueError):
        return False
    return "scratchpad" in os.path.relpath(real_rep, base).split(os.sep)[:-1]


def _is_allowed_agent_scratch_file(real_rep: str) -> bool:
    """Allow replacement_file inside the agent host's own per-session scratch directory.

    Antigravity: ~/.gemini/antigravity/brain/<conv_id>/scratch/. Claude Code tells
    the model to keep temporary files in its scratchpad, never in the project.
    """
    if _is_claude_scratch_file(real_rep):
        return True
    try:
        brain_root = os.path.realpath(
            os.path.join(os.path.expanduser("~"), ".gemini", "antigravity", "brain")
        )
        if os.path.commonpath([brain_root, real_rep]) != brain_root:
            return False
        rel = os.path.relpath(real_rep, brain_root)
        parts = rel.split(os.sep)
        if len(parts) < 3:
            return False
        conv_id, subdir = parts[0], parts[1]
        return subdir == "scratch" and bool(_CONV_ID_RE.match(conv_id))
    except (OSError, ValueError):
        return False


def _catalog_edit_hint(rel_path: str) -> str:
    """When an edit fails on a string catalog, point directly at `dict` helper."""
    try:
        from tokensafe.format_parsers.i18n_strings import StringCatalogReducer
        if rel_path and StringCatalogReducer.is_string_catalog(rel_path):
            return (
                " This is a string catalog: use "
                "run_helper(action='dict', command='apply --locale <l> --patch @patch.json') "
                "after --dry-run instead of inline hunks."
            )
    except Exception:
        pass
    return ""


def _vcs_segment(path: str, base: str) -> str:
    for part in _rel_segments(path, base):
        if part in _VCS_STATE_SEGMENTS:
            return part
    return ""


def _vcs_or_service_path(path: str, base: str) -> bool:
    """True for a path inside version-control or TokenSafe service state."""
    return bool(_vcs_segment(path, base))


def _has_unquoted_shell_operators(cmd_str: str) -> bool:
    """Detects shell chaining, redirection, or command substitution operators."""
    in_single = False
    in_double = False
    escaped = False
    n = len(cmd_str)
    for i, ch in enumerate(cmd_str):
        if ch in ("\n", "\r", "\x00"):
            return True
        if escaped:
            escaped = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if not in_single:
            if ch == "`":
                return True
            if ch == "$" and i + 1 < n and cmd_str[i + 1] in ("(", "{"):
                return True
        if not in_single and not in_double and ch in (";", "|", "&", ">", "<"):
            return True
    return False


def validate_verify_command(
    verify_cmd: str, base_dir: str = ""
) -> Tuple[Optional[List[str]], Optional[str], Optional[str]]:
    """
    Validates an inline verify command through TokenSafeGuard, shell-operator
    rejection, shlex tokenization, and a strict verification-runner allowlist.
    Returns (argv, error_reason, guard_check_name).
    """
    cmd_str = str(verify_cmd or "").strip()
    if not cmd_str:
        return None, "Verification command cannot be empty.", "VERIFY_COMMAND_BLOCKED"

    guard_res = TokenSafeGuard.inspect_command(cmd_str, cwd=base_dir)
    if guard_res.blocked:
        return (
            None,
            f"TokenSafe Security Guard ({guard_res.check_name}) blocked verify command: {guard_res.reason}",
            guard_res.check_name,
        )

    if _has_unquoted_shell_operators(cmd_str):
        return (
            None,
            "Shell chaining, redirection, and command substitution operators are disallowed in apply_edits.verify.",
            "VERIFY_COMMAND_BLOCKED",
        )

    try:
        argv = shlex.split(cmd_str)
    except ValueError as exc:
        return None, f"Malformed verify command syntax: {exc}", "VERIFY_COMMAND_BLOCKED"

    if not argv:
        return None, "Verification command cannot be empty.", "VERIFY_COMMAND_BLOCKED"

    raw_exe = argv[0]
    if "/" in raw_exe or "\\" in raw_exe:
        # Two allowed shapes: the project's own node_modules/.bin runner (a
        # store-broken package manager must not be the only way to run tests)
        # and an executable inside the workspace (the project venv's python,
        # mvnw/gradlew, vendor/bin/phpunit). Both are proven by realpath
        # containment; the allowlist check below then sees the basename.
        real_base = os.path.realpath(os.path.abspath(base_dir or "."))
        raw_abs = os.path.abspath(
            raw_exe if os.path.isabs(raw_exe) else os.path.join(real_base, raw_exe)
        )
        raw_dir_real = os.path.realpath(os.path.dirname(raw_abs))
        candidate = os.path.realpath(raw_abs)
        runner = os.path.basename(candidate).lower()
        if runner.endswith(".exe"):
            runner = runner[:-4]
        raw_runner = os.path.basename(raw_abs).lower()
        for _suf in (".exe", ".cmd", ".bat"):
            if raw_runner.endswith(_suf):
                raw_runner = raw_runner[: -len(_suf)]
                break
        node_modules_root = os.path.join(real_base, "node_modules")
        local_bin = os.path.join(node_modules_root, ".bin")
        inside = candidate == real_base or candidate.startswith(real_base + os.sep)
        inside_node_modules = (
            candidate == node_modules_root
            or candidate.startswith(node_modules_root + os.sep)
        )
        # node_modules and .git are dependency/VCS trees, not the project's own
        # scripts; everything else inside the workspace is project code the
        # project itself would run (same trust level as the `make` target).
        excluded = (node_modules_root, os.path.join(real_base, ".git"))
        inside_project = inside and not any(
            candidate == root or candidate.startswith(root + os.sep) for root in excluded
        )
        executable = os.name == "nt" or os.access(candidate, os.X_OK)
        # Symlinked runners in node_modules/.bin/ (e.g. vitest -> ../vitest/vitest.mjs)
        # resolve outside .bin, so check raw_dir_real against local_bin (handles
        # /var -> /private/var on macOS) while pinning the real target inside node_modules.
        node_runner = (
            (raw_dir_real == local_bin or os.path.dirname(candidate) == local_bin)
            and inside_node_modules
            and os.path.isfile(candidate)
            and (raw_runner in _VERIFY_LOCAL_RUNNERS or runner in _VERIFY_LOCAL_RUNNERS)
        )
        workspace_script = inside_project and os.path.isfile(candidate) and executable
        workspace_runner = workspace_script and (
            runner in _VERIFY_PYTHON_RUNNERS
            or runner in _VERIFY_SIMPLE_RUNNERS
            or runner in _VERIFY_WORKSPACE_WRAPPERS
        )
        if not (node_runner or workspace_script):
            return (
                None,
                f"Path-qualified executables ('{raw_exe}') are disallowed in apply_edits.verify.",
                "VERIFY_COMMAND_BLOCKED",
            )
        # A declared project script runs as itself; a known runner keeps the
        # basename allowlist so `python -m <module>` / `-c`, `-e` rules apply.
        if not workspace_runner:
            return argv, None, None
        raw_exe = runner

    exe = raw_exe.lower()
    if exe.endswith(".exe"):
        exe = exe[:-4]

    args_rest = argv[1:]
    banned = next(
        (a for a in args_rest if a in _VERIFY_FORBIDDEN_FLAGS or a.startswith(_VERIFY_FORBIDDEN_FLAG_PREFIXES)),
        None,
    )
    if banned is None and (exe in _VERIFY_JS_PKG_MANAGERS or exe == "bun"):
        banned = next(
            (a for a in args_rest
             if a in _VERIFY_JS_FORBIDDEN_FLAGS or a.startswith(_VERIFY_JS_FORBIDDEN_FLAG_PREFIXES)),
            None,
        )
    if banned is not None:
        return (
            None,
            f"Flag '{banned}' is disallowed for '{exe}' in apply_edits.verify.",
            "VERIFY_COMMAND_BLOCKED",
        )

    if exe in _VERIFY_PYTHON_RUNNERS:
        if len(argv) >= 3 and argv[1] == "-m" and argv[2] in _VERIFY_PYTHON_MODULES:
            return argv, None, None
        return (
            None,
            f"Python verify commands must use '-m <allowed_module>' (one of {sorted(_VERIFY_PYTHON_MODULES)}).",
            "VERIFY_COMMAND_BLOCKED",
        )

    if exe in _VERIFY_JS_PKG_MANAGERS:
        if args_rest and args_rest[0] in ("test", "t", "lint", "check", "typecheck", "build"):
            return argv, None, None
        if len(args_rest) >= 2 and args_rest[0] == "run" and args_rest[1].startswith(_VERIFY_SAFE_SCRIPT_PREFIXES):
            return argv, None, None
        return (
            None,
            f"'{exe}' verify command only allows test/lint/check/typecheck/build subcommands.",
            "VERIFY_COMMAND_BLOCKED",
        )

    if exe == "bun":
        if args_rest and args_rest[0] == "test":
            return argv, None, None
        if len(args_rest) >= 2 and args_rest[0] == "run" and args_rest[1].startswith(_VERIFY_SAFE_SCRIPT_PREFIXES):
            return argv, None, None
        return (
            None,
            "'bun' verify command only allows 'bun test' or 'bun run <test|lint|check|typecheck|build>*'.",
            "VERIFY_COMMAND_BLOCKED",
        )

    if exe in _VERIFY_SUBCOMMAND_ALLOWLIST:
        allowed_subs = _VERIFY_SUBCOMMAND_ALLOWLIST[exe]
        if args_rest and args_rest[0] in allowed_subs:
            return argv, None, None
        return (
            None,
            f"'{exe}' verify command only allows subcommands: {sorted(allowed_subs)}.",
            "VERIFY_COMMAND_BLOCKED",
        )

    if exe in ("godot", "godot4"):
        has_headless = "--headless" in args_rest
        has_quit = "--quit" in args_rest
        forbidden_godot = ("--script", "-s", "--eval", "--python", "--editor", "-e")
        has_forbidden = any(a in forbidden_godot or a.startswith("--script=") for a in args_rest)
        if has_headless and has_quit and not has_forbidden:
            return argv, None, None
        return (
            None,
            "'godot' verify command only allows headless '--headless ... --quit' without script execution flags.",
            "VERIFY_COMMAND_BLOCKED",
        )

    if exe in ("mvn", "mvnw"):
        rest = [a for a in args_rest if a not in ("-q", "-B", "--batch-mode", "--quiet")]
        if rest and rest[0] in _VERIFY_MAVEN_TASKS:
            return argv, None, None
        return (
            None,
            f"'{exe}' verify command only allows tasks: {sorted(_VERIFY_MAVEN_TASKS)}.",
            "VERIFY_COMMAND_BLOCKED",
        )

    if exe in ("gradle", "gradlew"):
        rest = [a for a in args_rest if a not in ("-q", "--quiet")]
        if rest and rest[0] in _VERIFY_GRADLE_TASKS:
            return argv, None, None
        return (
            None,
            f"'{exe}' verify command only allows tasks: {sorted(_VERIFY_GRADLE_TASKS)}.",
            "VERIFY_COMMAND_BLOCKED",
        )

    if exe in _VERIFY_MANAGER_COMMANDS:
        head = args_rest[0] if args_rest else ""
        if head not in _VERIFY_MANAGER_COMMANDS[exe]:
            return (
                None,
                f"'{exe}' verify command only allows: {sorted(_VERIFY_MANAGER_COMMANDS[exe])}.",
                "VERIFY_COMMAND_BLOCKED",
            )
        if exe in ("poetry", "uv", "pipenv") and head == "run":
            inner = args_rest[1] if len(args_rest) > 1 else ""
            if inner not in _VERIFY_PYTHON_RUN_INNER:
                return (
                    None,
                    f"'{exe} run' must name a test runner: {sorted(_VERIFY_PYTHON_RUN_INNER)}.",
                    "VERIFY_COMMAND_BLOCKED",
                )
        if exe == "hatch" and head == "run":
            inner = args_rest[1] if len(args_rest) > 1 else ""
            if not inner.startswith(("test", "check", "lint", "build")):
                return None, "'hatch run' must name a test/check environment.", "VERIFY_COMMAND_BLOCKED"
        if exe == "composer" and head == "run-script":
            name = args_rest[1] if len(args_rest) > 1 else ""
            if not name.startswith(_VERIFY_SAFE_SCRIPT_PREFIXES):
                return (
                    None,
                    f"composer run-script only allows scripts starting with {_VERIFY_SAFE_SCRIPT_PREFIXES}.",
                    "VERIFY_COMMAND_BLOCKED",
                )
        return argv, None, None

    if exe in _VERIFY_SIMPLE_RUNNERS:
        return argv, None, None

    if exe == "npx":
        # `npx <bin>` is how Node projects run their locally installed test tools
        # (`npx tsx src/bin/oracle-runner.ts`, `npx vitest run`). Only a binary that
        # already exists in this project's node_modules/.bin is allowed: that proves
        # no package download, and the resolved path is never taken from the model —
        # the path-qualified check above still bans `./node_modules/.bin/...`.
        # `--no-install` is npm's "never fetch" switch, so it is allowed as a prefix.
        rest = list(args_rest)
        while rest and rest[0] in ("--no-install", "--no"):
            rest.pop(0)
        if any(
            a in ("-y", "--call") or a.startswith(("--yes", "--package", "--registry"))
            for a in rest
        ):
            return (
                None,
                "'npx' verify commands may not install packages (--yes/--package/--registry/--call are disallowed).",
                "VERIFY_COMMAND_BLOCKED",
            )
        bin_name = rest[0] if rest else ""
        if not bin_name or bin_name.startswith("-") or "/" in bin_name or "\\" in bin_name:
            return (
                None,
                "'npx' verify commands must name a locally installed binary: npx <bin> [args].",
                "VERIFY_COMMAND_BLOCKED",
            )
        project = os.path.realpath(base_dir) if base_dir else ""
        local_bin = os.path.join(project, "node_modules", ".bin", bin_name) if project else ""
        inside = False
        if local_bin:
            try:
                inside = os.path.commonpath([os.path.realpath(local_bin), project]) == project
            except ValueError:
                inside = False
        if not inside or not os.path.isfile(local_bin):
            return (
                None,
                f"'{bin_name}' is not installed in this project's node_modules/.bin; "
                "npx cannot fetch packages for apply_edits.verify.",
                "VERIFY_COMMAND_BLOCKED",
            )
        return argv, None, None

    return (
        None,
        f"Executable '{raw_exe}' is disallowed: it is not in the allowlisted verification runners for apply_edits.verify.",
        "VERIFY_COMMAND_BLOCKED",
    )


def _target_occurrence_lines(content: str, target: str, limit: int = 5) -> List[str]:
    """Start lines of the first `limit` occurrences of `target` in `content`."""
    out: List[str] = []
    scan = 0
    # Occurrences ascend, so count newlines only since the previous hit:
    # one pass over the prefix instead of a recount from 0 per occurrence.
    line = 1
    counted_to = 0
    while len(out) < limit:
        pos = content.find(target, scan)
        if pos < 0:
            break
        line += content.count("\n", counted_to, pos)
        counted_to = pos
        out.append(str(line))
        scan = pos + 1
    return out


def _count_lines(text: str) -> int:
    """Physical lines counted the way a reader numbers them: one per ``\\n``.

    ``str.splitlines()`` also breaks on ``\\x0c``, ``\\x85`` and U+2028, so a hunk
    numbered from a read result would silently shift on any file that contains one
    of those characters. Every line count and slice here uses this definition.
    """
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def _ws_normalized(lines: List[str]) -> List[str]:
    """Whitespace-insensitive view of a block: runs of whitespace collapsed to
    one space, ends stripped, blank lines dropped."""
    return [" ".join(part.split()) for part in lines if part.strip()]


def _ws_equivalent_spans(region_text: str, target: str) -> List[Tuple[int, int]]:
    """Every block of `region_text` equal to `target` modulo whitespace, as
    0-based half-open line ranges."""
    wanted = _ws_normalized(target.split("\n"))
    anchors = [(idx, " ".join(part.split())) for idx, part in enumerate(region_text.split("\n")) if part.strip()]
    size = len(wanted)
    if not size:
        return []
    return [
        (anchors[offset][0], anchors[offset + size - 1][0] + 1)
        for offset in range(len(anchors) - size + 1)
        if all(anchors[offset + k][1] == wanted[k] for k in range(size))
    ]


def _locate_whitespace_equivalent(
    region_text: str, target: str, base: int = 0
) -> Tuple[Optional[Tuple[int, int]], str]:
    """Finds the block of `region_text` equal to `target` modulo whitespace.

    Trailing space, indentation, inner spacing and blank lines are ignored, so
    a target that lost a blank line still finds its block. Returns
    ``((start, end), "")`` for exactly one match (0-based, half-open line range
    of `region_text`), ``(None, "")`` for none and ``(None, reason)`` when
    several blocks match. `base` is the line offset of `region_text` inside
    the file, for messages.
    """
    spans = _ws_equivalent_spans(region_text, target)
    if not spans:
        return None, ""
    if len(spans) == 1:
        return spans[0], ""
    near = ", ".join(str(base + a + 1) for a, _b in spans[:5])
    return None, f"in {len(spans)} places (near lines {near}): add start_line/end_line to pick one"


def _replace_line_span(
    content: str, lines: List[str], start_idx: int, end_idx: int, replacement: str, newline: str
) -> str:
    """Replaces whole lines ``[start_idx, end_idx)`` (0-based), EOL-preserving."""
    start_char = sum(len(part) + 1 for part in lines[:start_idx])
    end_char = start_char + sum(len(part) + 1 for part in lines[start_idx:end_idx])
    if end_idx >= len(lines):
        end_char -= 1  # the final physical line has no trailing newline
    tail = ""
    if replacement and not replacement.endswith(("\n", "\r")) and end_idx < len(lines):
        # Text-like semantics: the block's own line break stays after it, so a
        # replacement written without one still lands on its own line.
        tail = newline
    # The byte order mark belongs to the file, not to line 1: no reader shows it,
    # so a caller replacing that line cannot know it has to send it back.
    bom = "\ufeff" if start_char == 0 and content.startswith("\ufeff") and not replacement.startswith("\ufeff") else ""
    return content[:start_char] + bom + _normalize_eol(replacement, newline) + tail + content[end_char:]


def _diff_label(ln: str) -> str:
    """One unified-diff line for a diagnosis: capped, blank lines spelled out."""
    if len(ln) > 200:
        return ln[:200] + "…"
    return ln[0] + "<blank line>" if not ln[1:].strip() else ln


# Consecutive matched lines may drift this far apart (inserted or deleted lines)
# and still belong to one block.
_LOCATE_DRIFT = 25


def _locate_closest_block(target_lines: List[str], file_lines: List[str]) -> Optional[Dict[str, Any]]:
    """Finds the file block a missed target was meant for, by line alignment.

    Stripped lines are aligned with difflib and the block is anchored on the
    lines that do match: a blank line the target lost shifts only the lines
    after it, so the start comes from the first match and the end from the
    last. ``confident`` is False when under half of the target lined up, i.e.
    the block is only a guess. Returns 0-based, half-open ``[start, end)``.
    """
    matcher = difflib.SequenceMatcher(
        None, [part.strip() for part in file_lines], [part.strip() for part in target_lines], autojunk=False
    )
    blocks = [block for block in matcher.get_matching_blocks() if block.size]
    if not blocks:
        return None
    clusters: List[List[Any]] = [[]]
    for block in blocks:
        previous = clusters[-1]
        if previous and abs((block.a - block.b) - (previous[-1].a - previous[-1].b)) > _LOCATE_DRIFT:
            clusters.append([block])
        else:
            previous.append(block)
    cluster = max(clusters, key=lambda items: sum(item.size for item in items))
    matched = sum(item.size for item in cluster)
    first, last = cluster[0], cluster[-1]
    start = max(0, first.a - first.b)
    end = min(len(file_lines), last.a + last.size + len(target_lines) - (last.b + last.size))
    if end <= start:
        return None
    # A range hunk replaces whatever sits on those lines, so it is offered only
    # when at least two substantive lines lined up: braces and blank lines
    # match all over a file and prove nothing.
    meaningful = sum(
        1 for item in cluster for index in range(item.a, item.a + item.size)
        if len(file_lines[index].strip()) >= 4
    )
    confident = meaningful >= 2 and matched * 2 >= len(target_lines)
    return {"start": start, "end": end, "matched": matched, "confident": confident}


def _locate_similar_block(target_lines: List[str], file_lines: List[str]) -> Optional[Dict[str, Any]]:
    """Fallback for a target no line of which matches: the window of the target's
    length (plus/minus one line) whose lines are on average most similar.

    Scored line by line: one long string runs into difflib's autojunk, which
    declared the common characters of a block junk and found nothing.
    """
    first = target_lines[0].strip()
    if not first:
        return None
    span = len(target_lines)
    matcher = difflib.SequenceMatcher(None)
    candidates = []
    for idx, line in enumerate(file_lines):
        matcher.set_seq2(first)
        matcher.set_seq1(line.strip())
        if matcher.ratio() < 0.45:
            continue
        for size in (span, max(1, span - 1), span + 1):
            if idx + size > len(file_lines):
                continue
            total = 0.0
            for want, have in zip(target_lines, file_lines[idx:idx + size]):
                matcher.set_seq2(want.strip())
                matcher.set_seq1(have.strip())
                total += matcher.ratio()
            candidates.append((total / max(len(target_lines), size), idx, size))
        if len(candidates) > 900:
            break
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], -item[1]), reverse=True)
    ratio, idx, size = candidates[0]
    if ratio < 0.55:
        return None
    rival = next(
        (item for item in candidates[1:] if item[0] >= ratio - 0.03 and abs(item[1] - idx) >= size),
        None,
    )
    # A near-identical, unopposed window is as good as a lined-up one.
    confident = ratio >= 0.8 and rival is None
    return {
        "start": idx,
        "end": idx + size,
        "matched": round(ratio * len(target_lines)) if confident else 0,
        "confident": confident,
        "rival": (rival[1] + 1) if rival else 0,
    }


def _find_closest_line_hint(target: str, content: str) -> str:
    """Diagnoses a missed target against the closest block in the file.

    Advisory only: nothing is applied automatically. The block itself is not
    echoed (the caller has its own version and it can run to thousands of
    chars): only the lines that differ are, plus the exits that finish the
    edit in one retry.
    """
    target_lines = [line.rstrip() for line in target.rstrip("\n").split("\n")]
    if not target_lines or not target.strip():
        return "Target string is empty."
    file_lines = content.split("\n")
    if not file_lines:
        return "Target string not found anywhere in file."

    located = _locate_closest_block(target_lines, file_lines) or _locate_similar_block(target_lines, file_lines)
    if not located:
        return "Target string not found anywhere in file: no line of it, or similar to it, is there."
    start = located["start"] + 1
    end = located["end"]
    block_lines = [part.rstrip() for part in file_lines[located["start"]:located["end"]]]
    same_modulo_ws = _ws_normalized(target_lines) == _ws_normalized(block_lines)
    kind = "whitespace_only" if same_modulo_ws else "content_differs"
    diff = [
        _diff_label(ln)
        for ln in difflib.unified_diff(target_lines, block_lines, lineterm="", n=1)
        if ln[:1] in ("+", "-") and ln[:3] not in ("+++", "---")
    ]

    ambiguity = ""
    if same_modulo_ws:
        spans = _ws_equivalent_spans(content, target)
        if len(spans) > 1:
            ambiguity = f" (a second candidate is at line {spans[1][0] + 1})"
    elif located.get("rival"):
        ambiguity = f" (a second candidate is at line {located['rival']})"

    # The range hunk is offered only for a block that is certainly the one
    # meant: it replaces whatever sits on those lines.
    exits = []
    if located["confident"] and not ambiguity:
        exits.append(
            f"the same hunk without 'target', start_line={start}, end_line={end} — replaces exactly those lines"
        )
    if same_modulo_ws:
        scoped = " and start_line/end_line naming one of them" if ambiguity else ""
        exits.append(f"the same hunk with match_whitespace: true{scoped} (only whitespace differs)")
    exits.append("correct 'target' from the diff below")

    if located["confident"]:
        coverage = ""
    elif located["matched"]:
        coverage = f"; only {located['matched']} of {len(target_lines)} target lines match"
    else:
        coverage = "; no target line matches exactly"
    hint = (
        f"closest block is lines {start}-{end}{ambiguity} ({kind}, {len(diff)} line(s) differ{coverage}). Next: "
        + "; ".join(f"({i}) {text}" for i, text in enumerate(exits, 1))
        + "."
    )
    if diff:
        more = len(diff) - 20
        hint += (
            "\nDiff (target -> file):\n" + "\n".join(diff[:20])
            + (f"\n... {more} more differing line(s)" if more > 0 else "")
        )
    # Self-healing numbered context window (~15 lines) when the miss is not a
    # tiny confident diff (which already echoes the exact differing lines).
    file_lines = [line.rstrip("\r") for line in content.split("\n")[:_count_lines(content)]]
    if file_lines and (not located["confident"] or len(diff) >= 4) and 1 <= start <= len(file_lines):
        win_lo = start
        win_hi = min(len(file_lines), min(end, win_lo + 14))
        if win_lo <= win_hi:
            numbered = "\n".join(f"{ln}: {file_lines[ln - 1]}" for ln in range(win_lo, win_hi + 1))
            hint += f"\nContext (L{win_lo}-L{win_hi}):\n{numbered}"
    return hint


def _dominant_newline(text: str) -> str:
    """Returns the newline style used most often in `text` (defaults to LF)."""
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    return "\r\n" if crlf > lf else "\n"


def _create_overwrite_guard_enabled() -> bool:
    """The create+overwrite guard follows the Output Guard policy (v5.8.0): it
    fails a rewrite only under TOKENSAFE_OUTPUT_GUARD=enforce, because the
    payload was generated before the check runs. TOKENSAFE_CREATE_OVERWRITE_GUARD=0
    stays as the direct kill switch."""
    if (os.environ.get("TOKENSAFE_CREATE_OVERWRITE_GUARD") or "1").strip().lower() in ("0", "false", "no"):
        return False
    from tokensafe.adapter_core import output_guard_mode
    return output_guard_mode() == "enforce"


def _normalize_eol(text: str, newline: str) -> str:
    """Rewrites every line ending in `text` to `newline`."""
    if "\n" not in text:
        return text
    return text.replace("\r\n", "\n").replace("\n", newline)


def _tree_before_edit(root: str, prepared: Dict[str, Dict[str, Any]]) -> str:
    """Stamp of the tree when this batch only touches comments or formatting, else ""."""
    try:
        from tokensafe import verify_cache
        if verify_cache.enabled() and all(
            not info.get("is_create") and verify_cache.is_semantically_unchanged(
                str(info.get("rel_path") or ""), info.get("original_text") or "", info.get("new_content") or "")
            for info in prepared.values()
        ):
            return verify_cache.tree_stamp(root)
    except Exception as _ts_exc:
        _ts_record_swallowed('batch_editor', _ts_exc)
    return ""


def _make_parents(abs_path: str) -> List[str]:
    """Creates the missing parent directories; returns them, outermost first."""
    missing: List[str] = []
    current = os.path.dirname(abs_path)
    while current and not os.path.isdir(current) and current != os.path.dirname(current):
        missing.append(current)
        current = os.path.dirname(current)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    return list(reversed(missing))


def _apply_hunk_to_text(
    content: str,
    target: str,
    replacement: str,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
    replace_all: bool = False,
    match_whitespace: bool = False,
) -> Tuple[Optional[str], Optional[str], Optional[Dict[str, int]]]:
    """Applies a single hunk to text in-memory, preserving the region's line endings.

    Returns ``(new_text, error_message, relocation)``. ``relocation`` is set when a
    unique target had to be found outside the declared range: it carries the
    actual line so the caller can report the move instead of applying it silently.

    Lines are counted exactly as a reader numbers them (one per ``\\n``), so the
    ``start_line``/``end_line`` an agent took from a read result address the same
    bytes here even when the file contains ``\\x0c``/``\\x85``/U+2028.
    """
    # A target-less hunk replaces exactly start_line..end_line: nothing is
    # matched, so it cannot miss (an empty replacement deletes the lines; one
    # that does not end in a newline keeps the line break after the block).
    # `match_whitespace` is the caller's explicit
    # opt-in to apply at the block that differs from `target` in whitespace only.
    if not target and (start_line is None or end_line is None):
        return None, (
            "Target string cannot be empty. A hunk without 'target' replaces exactly "+
            "start_line..end_line, so both bounds are required."
        ), None

    if start_line is not None and start_line < 1:
        return None, f"start_line must be a positive integer (got {start_line}).", None
    if end_line is not None and end_line < 1:
        return None, f"end_line must be a positive integer (got {end_line}).", None

    lines = content.split("\n")

    def _prepare_match(region: str) -> Tuple[str, str]:
        """Resolves the target spelling present in `region` and the newline to emit."""
        matched = target
        if matched not in region:
            alt = _normalize_eol(matched, _dominant_newline(region))
            if alt in region:
                matched = alt
        nl = _dominant_newline(matched) if "\n" in matched else _dominant_newline(region)
        return matched, nl

    # Line-bounded search if start_line or end_line is specified
    if start_line is not None or end_line is not None:
        s_idx = start_line - 1 if start_line is not None else 0
        line_total = _count_lines(content) or 1  # an empty file still has line 1
        e_idx = end_line if end_line is not None else line_total
        if s_idx >= line_total:
            hint = (f" To append, replace line {line_total} with its own text plus the new lines."
                    if start_line == line_total + 1 else "")
            return None, f"start_line {start_line} is outside file length ({line_total} lines).{hint}", None
        if e_idx > line_total:
            return None, f"end_line {end_line} is outside file length ({line_total} lines).", None
        if s_idx >= e_idx:
            return None, f"Inverted line range: start_line {start_line} must be <= end_line {end_line}.", None
        # Character offsets derived from the "one line per \n" model: the slice
        # keeps the region's own bytes (CRLF included) and no line-ending is rebuilt.
        start_char = sum(len(part) + 1 for part in lines[:s_idx])
        end_char = start_char + sum(len(part) + 1 for part in lines[s_idx:e_idx])
        if e_idx >= len(lines):
            end_char -= 1  # the final physical line has no trailing newline
        if not target:
            return _replace_line_span(content, lines, s_idx, e_idx, replacement, _dominant_newline(content)), None, None
        sub_text = content[start_char:end_char]
        match_target, nl = _prepare_match(sub_text)
        if match_whitespace and match_target not in sub_text:
            located, ambiguity = _locate_whitespace_equivalent(sub_text, target, base=s_idx)
            if ambiguity:
                return None, f"Target matches modulo whitespace {ambiguity}", None
            if located is not None:
                return _replace_line_span(content, lines, s_idx + located[0], s_idx + located[1], replacement, nl), None, None
        if match_target not in sub_text:
            # start_line/end_line disambiguate *where* a snippet lives; they are not a
            # hard constraint on its span. A window one line short of a multi-line
            # target used to fail the whole batch even when the snippet was unique in
            # the file (the caller had simply mis-measured end_line). The move is
            # reported in `relocation` so it is never silent.
            full_target, full_nl = _prepare_match(content)
            full_count = content.count(full_target) if full_target else 0
            if full_count == 1:
                prepared_replacement = _normalize_eol(replacement, full_nl)
                occ = _target_occurrence_lines(content, full_target)
                relocation = {
                    "declared_start": int(start_line) if start_line is not None else 1,
                    "declared_end": int(end_line) if end_line is not None else line_total,
                    "actual_line": int(occ[0]) if occ else (s_idx + 1),
                }
                return content.replace(full_target, prepared_replacement, 1), None, relocation
            if full_count > 1:
                occ = _target_occurrence_lines(content, full_target)
                retry = ""
                if occ:
                    first = int(occ[0])
                    span = max(1, full_target.count("\n") + 1)
                    retry = (
                        f" Retry with start_line={first}, end_line={first + span - 1}, "
                        f"or drop start_line/end_line."
                    )
                return None, (
                    f"Target not found in lines {s_idx+1}..{e_idx}, but it occurs {full_count} times "
                    f"elsewhere in the file (near lines {', '.join(occ)}).{retry}"
                ), None
            hint = _find_closest_line_hint(target, content)
            return None, f"Target not found in lines {s_idx+1}..{e_idx} nor anywhere in the file: {hint}", None
        count = sub_text.count(match_target)
        if count > 1 and not replace_all:
            # Report where: the caller just narrowed to a window and needs the exact
            # sub-range (or a longer unique snippet) to finish the edit in one retry.
            occ = _target_occurrence_lines(sub_text, match_target)
            occ = [str(int(o) + s_idx) for o in occ]
            locs = f" (near lines {', '.join(occ)})" if occ else ""
            retry = ""
            if occ:
                first = int(occ[0])
                span = max(1, target.count("\n") + 1)
                retry = f" Retry with start_line={first}, end_line={first + span - 1}."
            return None, f"Target occurs {count} times within lines {s_idx+1}..{e_idx}{locs}.{retry} Or set replace_all=True.", None
        prepared_replacement = _normalize_eol(replacement, nl)
        new_sub = sub_text.replace(match_target, prepared_replacement) if replace_all else sub_text.replace(match_target, prepared_replacement, 1)
        return content[:start_char] + new_sub + content[end_char:], None, None

    match_target, nl = _prepare_match(content)
    if match_whitespace and match_target not in content:
        located, ambiguity = _locate_whitespace_equivalent(content, target)
        if ambiguity:
            return None, f"Target matches modulo whitespace {ambiguity}", None
        if located is not None:
            return _replace_line_span(content, lines, located[0], located[1], replacement, nl), None, None
    if match_target not in content:
        hint = _find_closest_line_hint(target, content)
        return None, f"Target not found: {hint}", None

    count = content.count(match_target)
    if count > 1 and not replace_all:
        occ_lines = _target_occurrence_lines(content, match_target)
        locs = f"lines {', '.join(occ_lines[:5])}" if occ_lines else "multiple locations"
        retry = ""
        if occ_lines:
            first = int(occ_lines[0])
            span = max(1, target.count("\n") + 1)
            retry = f" Retry with start_line={first}, end_line={first + span - 1}."
        return None, f"Target occurs {count} times (near {locs}).{retry} Or set replace_all=True.", None

    prepared_replacement = _normalize_eol(replacement, nl)
    new_content = content.replace(match_target, prepared_replacement) if replace_all else content.replace(match_target, prepared_replacement, 1)
    return new_content, None, None


def _explain_on_original(
    original: str, hunk: Dict[str, Any], start_line: Any, end_line: Any, replace_all: bool, match_whitespace: bool
) -> str:
    """Why a hunk failed, in the line numbers of the file on disk.

    A miss is found in the partly edited text, but the batch is rejected as a
    whole and the retry addresses the untouched file: a suggested start_line
    taken from the edited text pointed at other lines.
    """
    total = _count_lines(original) or 1
    target = str(hunk.get("target") or "")
    _text, err, _moved = _apply_hunk_to_text(
        original, target=target, replacement=str(hunk.get("replacement") or ""),
        start_line=int(start_line) if start_line is not None else None,
        end_line=min(int(end_line), total) if end_line is not None else None,
        replace_all=replace_all, match_whitespace=match_whitespace,
    )
    if err is not None:
        return err
    at = _target_occurrence_lines(original, target, limit=1) if target else []
    where = f" (line {at[0]} of the file on disk)" if at else ""
    return (f"Target matches the file on disk{where}, but an earlier hunk of this batch changed or repeated "
            "that text. Merge the two hunks, or give this one start_line/end_line.")


_PY_TEST_DIRS = ("tests", "test")


def _is_python_test_file(rel: str) -> bool:
    """pytest's default discovery names: test_*.py and *_test.py."""
    name = os.path.basename(rel)
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _python_tests_for_source(base_dir: str, rel: str) -> List[str]:
    """Existing test files that cover one edited Python source, repo-relative.

    Conventions checked, in order: `tests/test_<name>.py` (and `test/`), the
    same under a mirror of the source's directories (`tests/pkg/test_x.py`,
    with or without the top package), then siblings `<dir>/test_<name>.py`,
    `<dir>/<name>_test.py` and `<dir>/tests/test_<name>.py`. A package's
    `__init__.py` maps by the package name.
    """
    rel = rel.replace("\\", "/")
    directory, name = os.path.split(rel)
    stem = name[:-3] if name.endswith(".py") else name
    parts = [p for p in directory.split("/") if p]
    if stem == "__init__":
        stem = parts[-1] if parts else ""
    if not stem:
        return []
    names = (f"test_{stem}.py", f"{stem}_test.py")
    candidates: List[str] = []
    for test_dir in _PY_TEST_DIRS:
        for n in names:
            candidates.append(f"{test_dir}/{n}")
        for i in range(len(parts)):
            sub = "/".join(parts[i:])
            for n in names:
                candidates.append(f"{test_dir}/{sub}/{n}")
    prefix = f"{directory}/" if directory else ""
    for n in names:
        candidates.append(f"{prefix}{n}")
    for test_dir in _PY_TEST_DIRS:
        candidates.append(f"{prefix}{test_dir}/test_{stem}.py")
    found: List[str] = []
    for cand in candidates:
        if cand not in found and cand != rel and os.path.isfile(os.path.join(base_dir, cand)):
            found.append(cand)
    return found


def _select_python_test_targets(base_dir: str, files: List[str]) -> Tuple[Optional[List[str]], str]:
    """Which pytest file arguments verify the edited Python files.

    Returns ``(targets, note)``:
    - ``([], "")``  — run the whole suite: no Python edits (the old contract) or
      an edited `conftest.py`, which changes every test under it;
    - ``([...], note)`` — the edited test files plus the tests mapped from the
      edited sources; ``note`` names sources no test file maps to;
    - ``(None, note)`` — Python sources were edited and no test maps to any of
      them. Passing the sources themselves made pytest collect nothing (exit
      5, reported as a failure), and an unscoped run is what the `files`
      narrowing exists to avoid, so verify is skipped with this note.
    """
    py_files: List[str] = []
    for f in files or []:
        if not str(f).endswith(".py"):
            continue
        rel = os.path.relpath(os.path.abspath(os.path.join(base_dir, f)), base_dir).replace("\\", "/")
        if not rel.startswith("..") and rel not in py_files:
            py_files.append(rel)
    if not py_files:
        return [], ""
    if any(os.path.basename(rel) == "conftest.py" for rel in py_files):
        return [], ""
    # The import graph reaches tests the `<name>` convention cannot: an edited
    # `utils.py` imported by `api.py` is covered by `tests/test_api.py`.
    try:
        from tokensafe.project_commands import select_impact_tests
        graph_targets, _impact_note = select_impact_tests(base_dir, py_files)
    except Exception:
        graph_targets = []
    if graph_targets:
        return graph_targets, ""
    targets: List[str] = []
    unmapped: List[str] = []
    for rel in py_files:
        if _is_python_test_file(rel):
            mapped = [rel]
        else:
            mapped = _python_tests_for_source(base_dir, rel)
        if not mapped:
            unmapped.append(rel)
        for t in mapped:
            if t not in targets:
                targets.append(t)
    if not targets:
        return None, (
            "no test file maps to the edited source(s) "
            f"({', '.join(unmapped[:5])}{', ...' if len(unmapped) > 5 else ''}); looked for "
            "tests/test_<name>.py, <dir>/test_<name>.py and <name>_test.py. "
            "Pass verify='<command>' to choose the tests."
        )
    note = ""
    if unmapped:
        note = f"ran mapped tests only; no test file maps to: {', '.join(unmapped[:5])}"
    return targets, note


def _resolve_with_scope(
    base_dir: str, files: Optional[List[str]] = None
) -> Tuple[Optional[List[str]], str, str, str, List[str]]:
    """`(argv, note, source, scope_dir, scope_files)` for auto-verify.

    Resolution runs in the edited files' own project (``resolve_for_files``),
    not blindly in the workspace root: in a folder of repos / monorepo the
    workspace root can belong to a different project, and running its suite for
    an edit in another project collected unrelated tests. ``scope_dir`` is where
    the command must run and where edited paths are relative to.
    """
    from tokensafe.project_commands import project_roots, resolve_for_files

    resolved, scope_dir, scope_files = resolve_for_files(base_dir, "test", files=files)
    if resolved.argv is None:
        skip_note = _python_verify_skip_note(scope_dir, list(scope_files))
        return None, skip_note or resolved.note, resolved.source, scope_dir, scope_files
    argv = list(resolved.argv)
    note = resolved.note
    if _is_pytest_argv(argv) or _is_unittest_argv(argv):
        # A Python runner cannot verify a TypeScript/CSS edit from a sibling project.
        # The workspace root declares pytest, so an edit in a JS sub-project ran the
        # whole Python suite and reported its collection error as a failed verify
        # (2026-12-16: a .tsx edit in tokensafe-site was marked FAIL on a fixture
        # import). Only a non-Python edit that belongs to its own sub-project skips:
        # a non-Python file in the Python project itself still runs the suite.
        edited_now = [str(f) for f in (scope_files or []) if str(f).strip()]
        if edited_now and not any(f.endswith(".py") for f in edited_now):
            foreign = [r for r in project_roots(scope_dir, edited_now)
                       if os.path.normcase(r) != os.path.normcase(scope_dir)]
            if foreign:
                _cmd = " ".join(argv[:2])
                return None, (
                    "the edited files belong to another project ("
                    f"{os.path.relpath(foreign[0], scope_dir)}) that the Python test command "
                    f"({_cmd}) cannot verify — auto-verify skipped "
                    "(pass verify='<command>' to run it anyway)"
                ), resolved.source, scope_dir, scope_files
    if _is_pytest_argv(argv):
        # Tests, not the edited sources: `pytest -q pkg/module.py` collects
        # nothing and exits 5, which used to be reported as a failed verify.
        targets, target_note = _select_python_test_targets(scope_dir, list(scope_files))
        if targets is None:
            return None, target_note, resolved.source, scope_dir, scope_files
        argv = argv + targets
        note = target_note or note
    return argv, note, resolved.source, scope_dir, scope_files


def _resolve_test_command(
    base_dir: str, files: Optional[List[str]] = None
) -> Tuple[Optional[List[str]], str, str]:
    """The project's declared test command as ``(argv, note, source)``.

    The decision lives in ``tokensafe.project_commands``: policy first, then the
    project's own declaration. Nothing here invents a runner — ``argv=None``
    means the project declared no test command and the caller must say so.
    """
    argv, note, source, _scope_dir, _scope_files = _resolve_with_scope(base_dir, files)
    return argv, note, source


def resolve_auto_verify(
    base_dir: str, files: Optional[List[str]] = None, with_source: bool = False
) -> Any:
    """`verify="auto"` resolution: ``(argv, note)``; argv None means skip, note says why.

    ``with_source=True`` also returns where the command came from
    (``policy``/``project``/``override``/``none``), so the result can report
    provenance instead of implying TokenSafe chose the runner.
    """
    edited = [str(f) for f in (files or []) if str(f).strip()]
    if edited and all(_is_doc_or_asset(f) for f in edited):
        # A README or an image cannot change a test verdict; running the whole
        # suite for it cost up to the full verify budget on every docs edit.
        note = (
            "only documentation/asset files were edited; auto-verify skipped "
            "(pass verify='<command>' to run tests anyway)"
        )
        return (None, note, "none") if with_source else (None, note)
    argv, note, source, scope_dir, scope_files = _resolve_with_scope(base_dir, files)
    if argv is None:
        return (None, note, source) if with_source else (None, note)
    scoped_edited = [str(f) for f in (scope_files or []) if str(f).strip()]
    if _is_pytest_argv(argv):
        interpreter = argv[0] if os.path.basename(argv[0]).lower().startswith("python") else "python3"
        if _python_module_available("pytest", scope_dir, interpreter) is False:
            # The project's interpreter has no pytest: running it only produced
            # "No module named pytest", reported as a failed verify of a good edit.
            targets, _target_note = _select_python_test_targets(scope_dir, scoped_edited)
            fallback = _unittest_argv(scope_dir, targets or [], interpreter)
            if fallback is None:
                message = (
                    "pytest is not installed for the project interpreter and the tests are not "
                    "unittest-based; auto-verify skipped (install pytest or pass verify='<command>')"
                )
                return (None, message, source) if with_source else (None, message)
            argv = fallback
            note = "; ".join(
                part for part in ("pytest is not installed for the project interpreter: ran unittest", note) if part
            )
    if _is_unittest_argv(argv) and scoped_edited:
        # A unittest project resolves to whole-suite discovery; run only the
        # tests mapped from the edited files instead of the whole suite.
        targets, target_note = _select_python_test_targets(scope_dir, scoped_edited)
        if targets:
            interpreter = argv[0] if os.path.basename(argv[0]).lower().startswith("python") else "python3"
            mapped = _unittest_argv(scope_dir, targets, interpreter)
            if mapped:
                argv = mapped
                note = "; ".join(
                    part for part in ("mapped to the edited files' tests", note) if part
                )
        elif targets is None and source not in ("policy", "override"):
            # A Python source no test maps to: whole-suite discovery meant the
            # project's entire suite on a one-file edit (the pytest branch above
            # already skips with this note). A command the project declared
            # explicitly (policy / verify.json) stays the project's decision.
            return (None, target_note, source) if with_source else (None, target_note)
    return (argv, note, source) if with_source else (argv, note)


def _is_doc_or_asset(rel: str) -> bool:
    """Delegates to the shared narrow classifier (docs + binary assets)."""
    from tokensafe.file_kinds import is_doc_or_asset

    return is_doc_or_asset(rel)


_MODULE_PROBE_CACHE: Dict[Tuple[str, str, str], bool] = {}


class _VerifyCancelled(Exception):
    """The verify command was stopped because its tools/call was cancelled."""


def _python_module_available(module: str, base_dir: str, interpreter: str = "python3") -> Optional[bool]:
    """Whether ``interpreter`` (as found on PATH, the one verify runs) can import ``module``.

    None means the probe itself could not run; callers keep the declared command then.
    """
    exe = shutil.which(interpreter)
    if not exe:
        return False
    key = (exe, module, os.path.realpath(base_dir or "."))
    if key in _MODULE_PROBE_CACHE:
        return _MODULE_PROBE_CACHE[key]
    try:
        # Runs inside apply_edits' write lock: cancellable, whole group stopped.
        from tokensafe.proc_run import run_cancellable
        proc = run_cancellable(
            [exe, "-c", "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec(sys.argv[1]) else 1)", module],
            cwd=base_dir or None,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.status != "exited":
        return None
    available = proc.returncode == 0
    _MODULE_PROBE_CACHE[key] = available
    return available


_UNITTEST_IMPORT_RE = re.compile(r"^\s*(?:import\s+unittest\b|from\s+unittest\b)", re.MULTILINE)


def _uses_unittest(path: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return bool(_UNITTEST_IMPORT_RE.search(handle.read(200_000)))
    except OSError:
        return False


def _unittest_argv(base_dir: str, targets: List[str], interpreter: str = "python3") -> Optional[List[str]]:
    """``python -m unittest`` for the same tests, or None when they are not unittest-based.

    pytest-style tests (bare ``def test_x(): assert``) collect nothing under unittest,
    and before Python 3.12 that is exit 0 — a pass nobody earned — so they are
    never handed to unittest. ``interpreter`` is the project's own venv python
    when it has one; the fallback must not run in TokenSafe's interpreter.
    """
    if targets:
        if not all(_uses_unittest(os.path.join(base_dir, t)) for t in targets):
            return None
        return [interpreter, "-m", "unittest", "-q"] + list(targets)
    for test_dir in _PY_TEST_DIRS:
        root = os.path.join(base_dir, test_dir)
        if not os.path.isdir(root):
            continue
        seen = 0
        for dirpath, _dirs, names in os.walk(root):
            for name in names:
                if not _is_python_test_file(name):
                    continue
                seen += 1
                if _uses_unittest(os.path.join(dirpath, name)):
                    argv = [interpreter, "-m", "unittest", "discover", "-q", "-s", test_dir]
                    if os.path.isfile(os.path.join(root, "__init__.py")):
                        # A package test dir imports as `tests.x`; anchor at the repo root.
                        argv += ["-t", "."]
                    return argv
                if seen >= 200:
                    return None
        return None
    return None


def _python_verify_skip_note(base_dir: str, files: Optional[List[str]]) -> str:
    if not _python_project_declared(base_dir):
        return ""
    targets, note = _select_python_test_targets(base_dir, list(files or []))
    return note if targets is None else ""


def _python_project_declared(base_dir: str) -> bool:
    from tokensafe.project_commands import _python_declared

    return _python_declared(base_dir)


def _is_pytest_argv(argv: Optional[List[str]]) -> bool:
    if not argv:
        return False
    head = os.path.basename(str(argv[0]))
    if head in ("pytest", "py.test"):
        return True
    return "-m" in argv[:3] and argv[argv.index("-m") + 1:argv.index("-m") + 2] == ["pytest"]


def _is_unittest_argv(argv: Optional[List[str]]) -> bool:
    if not argv or "-m" not in argv[:3]:
        return False
    idx = argv.index("-m")
    return argv[idx + 1:idx + 2] == ["unittest"]


def detect_verify_command(base_dir: str, files: Optional[List[str]] = None) -> Optional[List[str]]:
    """The project's own test command, for `apply_edits(verify="auto")`.

    Resolution lives in ``tokensafe.project_commands``: policy first, then the
    project's own declaration (package.json scripts run through the lockfile's
    manager, a Makefile target, tox/nox/poetry/uv/the project venv, composer
    scripts, mvnw/gradlew, go.mod, Cargo.toml, dotnet). Returning None is a
    normal outcome: the caller then says "applied unverified" instead of
    inventing a verdict.

    `files` (the paths being edited) narrows pytest and `go test` to the edited
    packages: an unscoped suite can outlive the MCP tool timeout and be red on
    unrelated pre-existing failures.
    """
    return _resolve_test_command(base_dir, files)[0]


STRING_REPLACEMENT_WARNING = (
    'replacement as a string is deprecated: send an array of lines'
)

# A hunk that names a file and also carries text is ambiguous; the file is the
# payload-free form and wins, but the caller is told (silence here deleted lines
# on 2026-12-12: an empty `replacement` beside `replacement_file` was read as
# "delete", because the schema requires the field).
REPLACEMENT_FILE_WINS = (
    'replacement_file was given with a non-empty `replacement`; the file content was used'
)

# 5.14.1 warns; 5.15 flips this to 'reject' (the rejection path and its test
# already exist, so the release is a one-line default change).
# The env override exists so the whole suite can run against the FUTURE policy
# before the flip lands (`TOKENSAFE_STRING_REPLACEMENT_POLICY=reject`) instead
# of trusting that no test still sends the string form.
STRING_REPLACEMENT_POLICY = (
    os.environ.get("TOKENSAFE_STRING_REPLACEMENT_POLICY") or "warn"
).strip().lower()


def _normalize_hunk_text(value: Any) -> Any:
    """Accepts a string or an array of lines for a hunk field.

    Models break JSON mostly by putting raw newlines inside a string: 16
    apply_edits calls in sess_ba3e8135 died as SyntaxError before the request
    ever reached this server. An array of lines removes newline escaping from
    the payload; everything downstream keeps seeing one string.
    """
    if isinstance(value, list):
        return "\n".join(str(part) for part in value)
    return value


def _normalize_hunks(
    edits: List[Any],
    base_dir: str = "",
    warnings: Optional[List[Dict[str, str]]] = None,
) -> Optional[str]:
    """In-place: joins array-form target/replacement into strings.
    
    A hunk may also carry its replacement in a file (`replacement_file`) rather
    than in the JSON payload. Code with quotes and backslashes is exactly what
    killed five apply_edits calls on 2026-12-10 before they reached this
    server, and a file needs no escaping at all.
    """
    seen_string_paths: set = set()
    for edit in edits:
        if not isinstance(edit, dict):
            continue
        if (not isinstance(edit.get("hunks"), list) or not edit.get("hunks")):
            if isinstance(edit.get("replacements"), list) and edit.get("replacements"):
                edit["hunks"] = edit.pop("replacements")
            elif (
                not edit.get("create")
                and not edit.get("op")
                and not edit.get("overwrite")
                and (
                    any(edit.get(k) is not None for k in ("target", "old", "old_text", "search"))
                    or (edit.get("start_line") is not None and edit.get("end_line") is not None)
                )
                and any(edit.get(k) is not None for k in ("replacement", "new", "new_text", "replace", "replacement_file"))
            ):
                _lifted = {}
                for _lk in ("target", "old", "old_text", "search", "replacement", "new", "new_text", "replace", "start_line", "end_line", "match_whitespace", "replace_all", "replacement_file"):
                    if _lk in edit:
                        _lifted[_lk] = edit.pop(_lk)
                edit["hunks"] = [_lifted]
        hunks = edit.get("hunks")
        if not isinstance(hunks, list):
            continue
        for hunk in hunks:
            if not isinstance(hunk, dict):
                continue
            if "target" not in hunk:
                for _tk in ("old", "old_text", "search"):
                    if _tk in hunk:
                        hunk["target"] = hunk.pop(_tk)
                        break
            if "replacement" not in hunk:
                for _rk in ("new", "new_text", "replace"):
                    if _rk in hunk:
                        hunk["replacement"] = hunk.pop(_rk)
                        break
            rel = str(edit.get("path") or "")
            file_spec = hunk.get("replacement_file")
            file_path = file_spec.strip() if isinstance(file_spec, str) else ""
            current = hunk.get("replacement")
            # The schema requires `replacement`, so a caller that supplies a file
            # has nothing else to send but an empty string. Reading that as
            # "delete these lines" silently removed the text the file carried.
            placeholder = isinstance(current, str) and not current.strip()
            if isinstance(current, str) and not placeholder:
                if STRING_REPLACEMENT_POLICY == "reject":
                    return (
                        f"{rel}: `replacement` must be an array of lines, not a string. "
                        "A dense string cannot be escaped reliably by the host parser and is "
                        "rejected since 5.15: send start_line/end_line + replacement as an array "
                        "of lines, split the hunk, or pass replacement_file with a path."
                    )
                if warnings is not None and rel not in seen_string_paths:
                    seen_string_paths.add(rel)
                    warnings.append(
                        {
                            "message": STRING_REPLACEMENT_WARNING,
                            "path": rel,
                            "code": "STRING_REPLACEMENT",
                        }
                    )
            for key in ("target", "replacement"):
                value = hunk.get(key)
                if isinstance(value, list):
                    # A null or nested entry is a parse drop; str() wrote "None" into the file.
                    broken = next((i for i, part in enumerate(value)
                                   if isinstance(part, bool) or not isinstance(part, (str, int, float))), None)
                    if broken is not None:
                        return (f"{rel}: `{key}`[{broken}] is {type(value[broken]).__name__}, not a line of text: "
                                "send an array of strings, one per line. 0 files modified.")
                    hunk[key] = _normalize_hunk_text(value)
            if hunk.get("target") == "":
                # No text to match: this is a line-range hunk and gets its checks
                # (overlap with earlier hunks, range delivered this session).
                hunk["target"] = None
            if not file_path:
                continue
            effective_base = os.path.realpath(base_dir or os.getcwd())
            raw_path = file_path if os.path.isabs(file_path) else os.path.join(effective_base, file_path)
            real_rep = os.path.realpath(raw_path)
            try:
                inside = os.path.commonpath([effective_base, real_rep]) == effective_base
            except ValueError:
                inside = False
            if not inside and not _is_allowed_agent_scratch_file(real_rep):
                return (
                    f"replacement_file '{file_path}' escapes workspace root '{effective_base}'. "
                    "Write the snippet inside the workspace (e.g. '.tokensafe_tmp_patch.txt') "
                    "or your session's scratch/ or scratchpad/ directory and pass that path."
                )
            try:
                from tokensafe.mcp.read_tools import is_sensitive_credential_basename
                if is_sensitive_credential_basename(real_rep) or is_sensitive_credential_basename(file_path):
                    return f"replacement_file '{file_path}' refuses sensitive credential file."
            except ImportError:
                _low_names = (os.path.basename(real_rep).lower(), os.path.basename(file_path).lower())
                _sens_exact = (".env", "id_rsa", "id_ed25519", "id_ecdsa", ".npmrc", ".pypirc", ".netrc", "credentials", "credentials.json")
                _sens_ext = (".pem", ".key", ".p12", ".pfx")
                if any(n in _sens_exact or n.startswith(".env.") or n.endswith(_sens_ext) for n in _low_names):
                    return f"replacement_file '{file_path}' refuses sensitive credential file."
            try:
                import stat as _stat
                _open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                _fd = os.open(real_rep, _open_flags)
                try:
                    st_rep = os.fstat(_fd)
                    if not _stat.S_ISREG(st_rep.st_mode):
                        return f"replacement_file '{file_path}' is not a regular file."
                    with os.fdopen(_fd, "r", encoding="utf-8", newline="") as handle:
                        _fd = -1
                        data = handle.read(MAX_REPLACEMENT_FILE_BYTES + 1)
                finally:
                    if _fd >= 0:
                        os.close(_fd)
            except (OSError, UnicodeDecodeError) as exc:
                return f"replacement_file '{file_path}' is not readable: {exc}"
            if len(data) > MAX_REPLACEMENT_FILE_BYTES:
                return (f"replacement_file '{file_path}' is larger than "
                        f"{MAX_REPLACEMENT_FILE_BYTES} bytes; split the edit.")
            _had_nonempty = (
                (isinstance(current, str) and bool(current.strip()))
                or (isinstance(current, list) and any(isinstance(x, str) and bool(x.strip()) for x in current))
            )
            if _had_nonempty and warnings is not None:
                warnings.append({
                    "message": REPLACEMENT_FILE_WINS,
                    "path": rel,
                    "code": "REPLACEMENT_FILE_WINS",
                })
            hunk["replacement"] = data
    return None


def _lock_targets(edits: Any, cwd: Optional[str]) -> List[str]:
    """Real paths the batch may write (best-effort; validation decides the rest)."""
    base_dir = os.path.abspath(cwd or os.getcwd())
    targets: List[str] = []
    if not isinstance(edits, list):
        return targets
    for item in edits:
        if not isinstance(item, dict):
            continue
        rel_path = str(item.get("path") or "").strip()
        if not rel_path:
            continue
        try:
            joined = rel_path if os.path.isabs(rel_path) else os.path.join(base_dir, rel_path)
            targets.append(os.path.realpath(os.path.normpath(joined)))
        except (OSError, ValueError):
            continue
    return targets


def execute_batch_edits(
    edits: List[Dict[str, Any]],
    best_effort: bool = False,
    dry_run: bool = False,
    verify: Optional[str] = None,
    verify_timeout_sec: int = 120,
    strict_verify: bool = False,
    cwd: Optional[str] = None,
    read_coverage: Optional[Any] = None,
    allow_unread_range: bool = False,
) -> Dict[str, Any]:
    """Applies a batch under TokenSafe's per-file write locks.

    Every target file is locked (``oumv_home.file_write_lock``, in canonical
    order) from the first read through the last write, so a concurrent
    ``oumv mutate`` or another ``apply_edits`` cannot land between this call's
    read and its ``os.replace``. The locks are released before the verify
    command runs. External editors do not take these advisory locks; the
    write path re-compares each file with the bytes it read and refuses a
    file that changed underneath it.
    """
    if dry_run:
        return _execute_batch_edits_impl(edits, best_effort, dry_run, verify, verify_timeout_sec,
                                         strict_verify, cwd, release_locks=None,
                                         read_coverage=read_coverage,
                                         allow_unread_range=allow_unread_range)
    from contextlib import ExitStack
    from tokensafe import oumv_home
    from tokensafe.atomic_io import recover_journals
    recover_journals()
    with ExitStack() as stack:
        try:
            stack.enter_context(oumv_home.file_write_locks(_lock_targets(edits, cwd)))
        except TimeoutError as exc:
            return {
                "success": False,
                "error": str(exc),
                "applied_count": 0,
                "applied_files": [],
                "failed_count": 0,
                "failed_files": [],
                "dry_run": dry_run,
            }
        return _execute_batch_edits_impl(edits, best_effort, dry_run, verify, verify_timeout_sec,
                                         strict_verify, cwd, release_locks=stack.close,
                                         read_coverage=read_coverage,
                                         allow_unread_range=allow_unread_range)


def _execute_batch_edits_impl(
    edits: List[Dict[str, Any]],
    best_effort: bool,
    dry_run: bool,
    verify: Optional[str],
    verify_timeout_sec: int,
    strict_verify: bool,
    cwd: Optional[str],
    release_locks: Optional[Any] = None,
    read_coverage: Optional[Any] = None,
    allow_unread_range: bool = False,
) -> Dict[str, Any]:
    """
    Applies multi-file, multi-hunk edits in memory, writes atomically or best-effort,
    and optionally executes an inline verify command.

    `strict_verify` only decides what a failed verify does to the tree: with it, the
    edit is rolled back (the old atomic contract); without it, the edits stay and the
    verdict is reported, because a red suite is information rather than an instruction
    to discard the caller's work.
    """
    if not isinstance(edits, list) or not edits:
        return {
            "success": False,
            "error": "Edits list must be a non-empty array of file edit objects.",
            "applied_files": [],
            "failed_files": []
        }

    base_dir = os.path.abspath(cwd or os.getcwd())
    shape_warnings: List[Dict[str, str]] = []
    norm_error = _normalize_hunks(edits, base_dir, shape_warnings)
    if norm_error:
        return {
            "success": False,
            "error": norm_error,
            "applied_files": [],
            "failed_files": [],
        }

    if len(edits) > MAX_BATCH_FILES:
        return {
            "success": False,
            "error": f"Batch edits exceeds maximum of {MAX_BATCH_FILES} files per call (got {len(edits)}).",
            "applied_files": [],
            "failed_files": []
        }

    base_dir = os.path.abspath(cwd or os.getcwd())
    real_base = os.path.realpath(base_dir)
    if is_plugin_or_system_dir(base_dir) or real_base in _DISALLOWED_SYSTEM_DIRS or not os.path.isdir(real_base):
        return {
            "success": False,
            "error": f"Refusing batch edits in system, plugin, or non-existent directory '{cwd or base_dir}'.",
            "applied_files": [],
            "failed_files": []
        }

    verify_off = isinstance(verify, str) and verify.strip().lower() in (
        "off", "none", "skip", "false", "0",
    )
    if verify is True:
        verify = "auto"
    elif verify is False or verify_off:
        verify = None

    verified_argv: Optional[List[str]] = None
    verify_cwd = real_base
    auto_verify_note = ""
    auto_run_note = ""
    auto_source = ""
    auto_verify = False
    if verify:
        # verify="auto" runs the project's own declared test command. It is resolved
        # after the write (see below): finding it is our work, not the caller's
        # input, so it may neither delay the edit nor refuse it.
        auto_verify = str(verify).strip().lower() == "auto"
        if not auto_verify:
            verified_argv, verify_err, verify_check = validate_verify_command(str(verify), base_dir=real_base)
            if verify_err or not verified_argv:
                return {
                    "success": False,
                    "blocked": True,
                    "check_name": verify_check or "VERIFY_COMMAND_BLOCKED",
                    "error": verify_err or "Verification command blocked.",
                    "applied_count": 0,
                    "applied_files": [],
                    "failed_count": 0,
                    "failed_files": [],
                    "dry_run": dry_run,
                }

    # Pre-validation & secret check
    prepared_files: Dict[str, Dict[str, Any]] = {}
    failed_files: List[Dict[str, Any]] = []
    warnings: List[Dict[str, str]] = list(shape_warnings)
    wide_rewrite_count = 0
    total_payload_chars = 0

    for item in edits:
        # Cooperative cancellation: a timed-out or cancelled call stops while it
        # is still validating, before any byte reaches the disk.
        check_cancelled()
        if not isinstance(item, dict):
            failed_files.append({"path": "unknown", "error": f"Invalid edit entry: expected object, got {type(item).__name__}"})
            continue

        rel_path = str(item.get("path") or "").strip()
        if not rel_path:
            failed_files.append({"path": "", "error": "Missing 'path' parameter in edit entry."})
            continue
        if "\0" in rel_path:
            failed_files.append({"path": rel_path.replace("\0", "\\0"), "error": "'path' contains a NUL byte."})
            continue

        if os.path.isabs(rel_path):
            # Defense in depth: the MCP wrapper rebases absolute paths that live
            # inside one known root. A direct caller is accepted only inside the
            # selected base, so containment remains the single write boundary.
            abs_candidate = os.path.realpath(os.path.abspath(rel_path))
            try:
                inside = os.path.commonpath([real_base, abs_candidate]) == real_base
            except ValueError:
                inside = False
            if not inside:
                failed_files.append({
                    "path": rel_path,
                    "error": (
                        f"absolute path '{rel_path}' is outside the working directory. "
                        "Pass 'cwd' (the repo root) with a repo-relative 'path' value."
                    ),
                })
                continue
            rel_path = os.path.relpath(abs_candidate, real_base).replace("\\", "/")

        abs_path = os.path.normpath(os.path.join(base_dir, rel_path))
        real_target = os.path.realpath(abs_path)

        # Strict containment check (blocks ../sibling, symlinks, drive escapes)
        try:
            contained = os.path.commonpath([real_base, real_target]) == real_base
        except ValueError:
            contained = False
        if not contained or real_target == real_base:
            failed_files.append({"path": rel_path, "error": "Path traversal outside workspace root is disallowed."})
            continue
        abs_path = real_target

        # The OUMV policy file is the user's, not the agent's: an agent that could
        # rewrite it could grant itself every permission it denies. Checked before
        # the VCS guard so its own, more specific refusal is what the caller sees.
        from tokensafe import oumv_home
        if oumv_home.is_policy_config_path(abs_path):
            failed_files.append({"path": rel_path, "error": oumv_home.policy_edit_refusal(abs_path)})
            continue

        # Version-control and service state are never the agent's to edit. A hunk
        # rewrote <repo>/.git/HEAD in the 2026-12-11 audit, which breaks or
        # hijacks the repository (a planted hook runs on the next git command).
        # Realpath is already applied, so a symlink cannot launder the path.
        if _vcs_or_service_path(real_target, real_base):
            failed_files.append({
                "path": rel_path,
                "error": ("Refusing to edit version-control or service state "
                          f"('{_vcs_segment(real_target, real_base)}/'); edit project files instead."),
            })
            continue

        # Sensitive credential files (.env, *.env, .npmrc, credentials.json, private keys)
        # are never the agent's to modify either.
        from tokensafe.mcp.read_tools import is_sensitive_credential_basename
        if is_sensitive_credential_basename(real_target) or is_sensitive_credential_basename(rel_path):
            failed_files.append({
                "path": rel_path,
                "error": f"Refusing to edit sensitive credential file '{os.path.basename(real_target)}'.",
            })
            continue

        # File creation vs hunk modification
        create_content = item.get("create")
        overwrite = as_flag(item.get("overwrite"))
        hunks = item.get("hunks") or []
        item_path = str(item.get("path") or "?")

        if isinstance(create_content, str) and len(create_content) > MAX_REPLACEMENT_CHARS:
            failed_files.append({
                "path": item_path,
                "error": f"'create' content is {len(create_content):,} chars (cap {MAX_REPLACEMENT_CHARS:,}). Send hunks or split the file.",
            })
            continue
        if isinstance(hunks, list) and len(hunks) > MAX_HUNKS_PER_FILE:
            failed_files.append({
                "path": item_path,
                "error": f"{len(hunks)} hunks in one file (cap {MAX_HUNKS_PER_FILE}). Split into smaller calls.",
            })
            continue
        total_payload_chars += (
            len(create_content) if isinstance(create_content, str)
            else sum(len(str(h.get("target") or "")) + len(str(h.get("replacement") or "")) for h in hunks if isinstance(h, dict))
        )

        if create_content is not None:
            # Creation mode
            if not isinstance(create_content, str):
                failed_files.append({"path": rel_path, "error": "'create' content must be a string."})
                continue

            # Secret check on new content
            is_leak, leak_reason = SecretRedactor.check_secret_fallback(create_content, file_path=rel_path)
            if is_leak:
                failed_files.append({"path": rel_path, "error": f"TokenSafe Security Guard blocked edit: {leak_reason}"})
                continue

            if abs_path in prepared_files:
                failed_files.append({"path": rel_path, "error": f"Path '{rel_path}' already has hunk edits in this batch. Cannot also 'create' it."})
                continue

            if os.path.exists(abs_path) and not overwrite:
                failed_files.append({"path": rel_path, "error": f"File '{rel_path}' already exists. Set 'overwrite: true' to overwrite."})
                continue

            if os.path.exists(abs_path) and overwrite and _create_overwrite_guard_enabled():
                try:
                    with open(abs_path, "rb") as bf:
                        existing_text = bf.read().decode("utf-8")
                    existing_lines = existing_text.split("\n")
                    if len(existing_lines) >= 40:
                        ratio = difflib.SequenceMatcher(None, existing_text, create_content).quick_ratio()
                        if ratio >= 0.6:
                            failed_files.append({
                                "path": rel_path,
                                "error": (
                                    f"TokenSafe Output Guard: 'create'+overwrite re-emits ~{ratio:.0%} of "
                                    f"'{rel_path}' ({len(existing_lines)} lines). Send hunks instead of the whole file."
                                ),
                            })
                            continue
                except (OSError, UnicodeDecodeError):
                    pass

            prepared_files[abs_path] = {
                "rel_path": rel_path,
                "new_content": create_content,
                "is_create": not os.path.exists(abs_path),
                "allow_overwrite": overwrite,
                "hunk_count": 0,
                "noop_hunks": 0,
                "clamped_hunks": 0,
            }
            continue

        # Hunk edit mode
        _cat_hint = _catalog_edit_hint(rel_path)
        if isinstance(hunks, str):
            # A JSON string here means the host lost the array while parsing the
            # payload; the generic "non-empty hunks array" message read as if the
            # caller had sent nothing (2026-12-11 audit). Name the real fix.
            failed_files.append({
                "path": rel_path,
                "error": (
                    "'hunks' arrived as a string, not an array: the JSON payload was not parsed "
                    "cleanly. Retry with one small hunk as a real array "
                    "(hunks=[{start_line, end_line, replacement:[...]}])."
                    + _cat_hint
                ),
            })
            continue
        if not isinstance(hunks, list) or not hunks:
            failed_files.append({
                "path": rel_path,
                "error": (
                    "Must specify either 'create' string or non-empty 'hunks' array. "
                    "Example: {\"path\": \"" + rel_path + "\", \"hunks\": [{\"start_line\": 1, \"end_line\": 1, "
                    "\"replacement\": [\"...\"]}]} (or pass replacement_file for multi-line/regex edits)."
                    + _cat_hint
                ),
            })
            continue

        prior_prepared = prepared_files.get(abs_path)
        if prior_prepared is not None:
            current_text = prior_prepared["new_content"]
            prev_hunk_count = prior_prepared["hunk_count"]
            prev_noop_count = prior_prepared.get("noop_hunks", 0)
            prev_clamped_count = prior_prepared.get("clamped_hunks", 0)
            is_create = prior_prepared["is_create"]
            original_chars = prior_prepared.get("original_chars", len(current_text))
            original_lines = prior_prepared.get("original_lines", _count_lines(current_text))
            line_shifts: List[Dict[str, Any]] = list(prior_prepared.get("line_shifts") or [])
            relocated_hunks: List[Dict[str, Any]] = list(prior_prepared.get("relocated") or [])
            range_hunks: List[Dict[str, Any]] = list(prior_prepared.get("range_hunks") or [])
        else:
            if not os.path.exists(abs_path):
                hint = ""
                resolved = None
                if not os.path.isabs(rel_path):
                    try:
                        import glob as _glob

                        from tokensafe.workspace_roots import known_roots

                        roots = []
                        for root in [base_dir, *known_roots()]:
                            if root and root not in roots:
                                roots.append(root)
                        candidates = []
                        for root in roots:
                            direct = os.path.join(root, rel_path)
                            if os.path.isfile(direct):
                                candidates.append((root, rel_path))
                                continue
                            for depth in (1, 2):
                                pattern = os.path.join(root, *(["*"] * depth), rel_path)
                                for match in _glob.glob(pattern):
                                    if os.path.isfile(match):
                                        rel_match = os.path.relpath(match, root).replace(os.sep, "/")
                                        candidates.append((root, rel_match))
                        if not candidates:
                            wanted = os.path.basename(rel_path)
                            if wanted and wanted not in (".", ".."):
                                for root in roots:
                                    for depth in (1, 2, 3):
                                        pattern = os.path.join(root, *(["*"] * depth), wanted)
                                        for match in _glob.glob(pattern):
                                            if os.path.isfile(match):
                                                rel_match = os.path.relpath(match, root).replace(os.sep, "/")
                                                candidates.append((root, rel_match))
                        unique = []
                        for pair in candidates:
                            if pair not in unique:
                                unique.append(pair)
                        if len(unique) == 1:
                            root_match, rel_match = unique[0]
                            cand_abs = os.path.realpath(os.path.join(root_match, rel_match))
                            try:
                                in_base = os.path.commonpath([real_base, cand_abs]) == real_base
                            except ValueError:
                                in_base = False
                            if in_base:
                                resolved = (rel_match, cand_abs)
                            else:
                                hint = (f" did you mean '{rel_match}'? re-send with cwd set to "
                                        f"that project root and path='{rel_match}'")
                        elif len(unique) > 1:
                            names = ", ".join(f"'{r}'" for _root, r in unique[:5])
                            hint = f" candidates: {names}"
                    except Exception as _ts_exc:
                        _ts_record_swallowed('batch_editor', _ts_exc)
                if resolved is None:
                    failed_files.append({
                        "path": rel_path,
                        "error": (
                            f"File '{rel_path}' does not exist on disk under the workspace.{hint}"
                        ),
                    })
                    continue
                rel_match, cand_abs = resolved
                warnings.append({
                    "path": rel_match,
                    "message": f"path '{rel_path}' did not exist; resolved to '{rel_match}' and applied there.",
                })
                rel_path = rel_match
                abs_path = cand_abs
                real_target = cand_abs

            try:
                with open(abs_path, "rb") as f:
                    current_text = f.read().decode("utf-8")
            except UnicodeDecodeError:
                failed_files.append({
                    "path": rel_path,
                    "error": "File is not valid UTF-8 (possibly cp1251/latin-1/UTF-16 or binary). "
                             "Convert it explicitly before editing; apply_edits never rewrites non-UTF-8 bytes.",
                })
                continue
            except Exception as e:
                failed_files.append({"path": rel_path, "error": f"Failed to read file: {e}"})
                continue
            prev_hunk_count = 0
            prev_noop_count = 0
            prev_clamped_count = 0
            is_create = False
            original_chars = len(current_text)
            original_lines = _count_lines(current_text)
            line_shifts = []
            relocated_hunks = []
            range_hunks = []
        # What was on disk when this call read the file: the write re-checks it.
        original_text = prior_prepared.get("original_text") if prior_prepared is not None else current_text
        # The text hunk line numbers address: the file as read, or for a file this
        # batch creates, the created content.
        if prior_prepared is None:
            numbered_text = current_text
        else:
            numbered_text = prior_prepared.get("numbered_text") or original_text or current_text
        line_origins = (prior_prepared or {}).get("line_origins") or LineOrigins(current_text)

        # Compact OCC-guarded line-range edits (v5.25): optional expected_version
        # proves the caller holds a fresh SHA prefix from smart_read_file (`ver=`).
        _exp_ver = str(item.get("expected_version") or item.get("expectedVersion") or "").strip().lower()
        if _exp_ver.startswith("sha256:"):
            _exp_ver = _exp_ver[7:]
        _occ_verified = False
        # op=delete|move|rename planned its hunks from a read made before the file
        # lock: bare line numbers must not land on a file another writer changed.
        _planned = item.get("_planned_sha256")
        if _planned and hashlib.sha256(numbered_text.encode("utf-8")).hexdigest() != _planned:
            failed_files.append({
                "path": rel_path,
                "error": (f"CONFLICT_DETECTED: '{rel_path}' changed while this edit was being planned "
                          "(another writer); re-read it and retry."),
            })
            continue
        if _exp_ver and os.path.isfile(abs_path):
            _cur_sha = hashlib.sha256(numbered_text.encode("utf-8", errors="replace")).hexdigest()
            if not _cur_sha.startswith(_exp_ver):
                failed_files.append({
                    "path": rel_path,
                    "error": (
                        f"CONFLICT_DETECTED: expected_version '{_exp_ver}' does not match "
                        f"current version '{_cur_sha[:12]}'. Re-read '{rel_path}' before retrying."
                    ),
                })
                continue
            _occ_verified = True

        file_failed = False
        applied_hunk_count = 0
        noop_hunk_count = prev_noop_count
        clamped_hunk_count = 0
        hunk_clamped = False
        hunk_errors: List[str] = []

        for hunk_idx, hunk in enumerate(hunks):
            if not isinstance(hunk, dict):
                if hunk is None:
                    msg = (
                        f"Hunk #{hunk_idx+1} is not a valid dictionary "
                        "(received null — host/JSON parse drop or malformed hunk). "
                        "Next: do NOT resend backslash/regex-heavy text inline — write the "
                        "replacement snippet to a temporary file inside the workspace "
                        "(e.g. '.tokensafe_tmp_patch.txt') or your conversation scratch/ directory "
                        "and pass replacement_file with start_line/end_line "
                        "(or use delete_range/move_range/rename_symbol when no replacement text is needed)."
                        + _cat_hint
                    )
                else:
                    msg = f"Hunk #{hunk_idx+1} is not a valid dictionary (got {type(hunk).__name__})."
                failed_files.append({"path": rel_path, "error": msg})
                file_failed = True
                break

            target = hunk.get("target")
            replacement = hunk.get("replacement")
            start_line = hunk.get("start_line")
            end_line = hunk.get("end_line")
            replace_all = as_flag(hunk.get("replace_all"))
            match_whitespace = as_flag(hunk.get("match_whitespace"))

            # A target-less hunk replaces exactly start_line..end_line: the cheapest
            # edit (no old text to emit) and the exit a mismatch diagnosis names.
            if replacement is None or (target is None and (start_line is None or end_line is None)):
                failed_files.append({"path": rel_path, "error": f"Hunk #{hunk_idx+1} needs 'replacement' and either 'target' or both 'start_line' and 'end_line'."})
                file_failed = True
                break

            # Wrong scalar types used to be coerced with str()/int(): an int
            # target searched for the text "123", and an int replacement wrote
            # the digit into the file as if it were source (2026-12-11 audit).
            # Reject them with the shape the caller should have sent.
            if target is not None and not isinstance(target, (str, list)):
                failed_files.append({
                    "path": rel_path,
                    "error": (
                        f"Hunk #{hunk_idx+1}: 'target' must be a string or an array of lines, "
                        f"got {type(target).__name__}."
                    ),
                })
                file_failed = True
                break
            if not isinstance(replacement, (str, list)):
                failed_files.append({
                    "path": rel_path,
                    "error": (
                        f"Hunk #{hunk_idx+1}: 'replacement' must be a string or an array of lines, "
                        f"got {type(replacement).__name__}."
                    ),
                })
                file_failed = True
                break
            if isinstance(start_line, bool) or isinstance(end_line, bool):
                failed_files.append({
                    "path": rel_path,
                    "error": (
                        f"Hunk #{hunk_idx+1}: start_line/end_line must be integers, "
                        "got a boolean."
                    ),
                })
                file_failed = True
                break

            # Secret check on replacement
            is_leak, leak_reason = SecretRedactor.check_secret_fallback(replacement, file_path=rel_path)
            if is_leak:
                failed_files.append({"path": rel_path, "error": f"TokenSafe Security Guard: {leak_reason}"})
                file_failed = True
                break

            try:
                s_val = int(start_line) if start_line is not None else None
                e_val = int(end_line) if end_line is not None else None
            except (TypeError, ValueError):
                failed_files.append({"path": rel_path, "error": f"Hunk #{hunk_idx+1}: start_line/end_line must be integers."})
                file_failed = True
                break

            # Clamp end_line beyond EOF: clients routinely read N lines and pass
            # start+limit, and a hard error costs a whole extra turn. The result
            # reports clamped_hunks so a shrunken region is never silent. The bound
            # is the ORIGINAL file: start_line/end_line address the text the agent
            # read, not the text after earlier hunks in this batch shifted it.
            original_line_count = _count_lines(numbered_text) or 1
            if e_val is not None and e_val > 0 and e_val > original_line_count:
                e_val = original_line_count
                hunk_clamped = True

            # A target-less hunk addresses raw line numbers. Refuse to replace a
            # region the model never received: the 2026-12-08 paidz replay edited
            # lines 785-792 after response-budget paging had stopped at 749, and
            # the repair cost an hour. `allow_unread_range` is the explicit exit.
            #
            # The guard applies when the file is big enough that a read could
            # have been paged — in lines or in bytes, the reason the guard
            # exists. A file that always fits one response needs no prior read,
            # and the old fixed `> 80 lines` rule left a 120-line file unguarded
            # while blocking a 24-byte one (2026-12-11 audit).
            if (
                target is None
                and read_coverage is not None
                and not allow_unread_range
                and not _occ_verified
                and not as_flag(hunk.get("allow_unread_range"))
                and not as_flag(item.get("allow_unread_range"))
                and s_val is not None
                and e_val is not None
                and (original_line_count > _UNREAD_GUARD_MIN_LINES
                     or len(numbered_text.encode("utf-8", "replace")) > _UNREAD_GUARD_MIN_BYTES)
            ):
                try:
                    covered, requested = read_coverage(abs_path, s_val, e_val)
                except Exception:
                    covered, requested = [], 0
                covered_lines = sum(int(hi) - int(lo) + 1 for lo, hi in (covered or []))
                if requested and covered_lines < int(requested):
                    head = (f"Hunk #{hunk_idx+1} replaces lines {s_val}-{e_val}, but only "
                            f"{covered_lines} of {requested} were delivered this session. ")
                    block = "\n".join(
                        f"{n}: {line}" for n, line in enumerate(
                            numbered_text.split("\n")[s_val - 1:e_val], s_val))
                    if requested <= _UNREAD_INLINE_LINES and len(block) <= _UNREAD_INLINE_CHARS:
                        # Cheaper than sending the caller away for a read: the
                        # refusal itself delivers the lines.
                        hunk_errors.append(
                            head + "They are shown below: if this is the block you mean, repeat the "
                            "same call (allow_unread_range=true skips this check).\n"
                            f"Context (L{s_val}-L{e_val}):\n{block}")
                    else:
                        hunk_errors.append(
                            head + f"Read the range first: smart_read_file(path='{rel_path}', "
                            f"start_line={s_val}, end_line={e_val}) — or pass "
                            "allow_unread_range=true (top level of the call or on this hunk).")
                    continue

            # Hunks address the original file; earlier ones moved its lines.
            if target is None:
                clash = line_origins.overlap(s_val, e_val)
                if clash is not None:
                    hunk_errors.append(
                        f"Hunk #{hunk_idx+1} replaces lines {s_val}-{e_val}, but an earlier hunk in "
                        f"this batch already changed line {clash}. Line numbers address the original "
                        "file, so merge the overlapping hunks into one."
                    )
                    continue
            s_val, e_val = line_origins.rebase(s_val, e_val)

            new_text, err, relocation = _apply_hunk_to_text(
                current_text,
                target=str(target) if target is not None else "",
                replacement=str(replacement),
                start_line=s_val,
                end_line=e_val,
                replace_all=replace_all,
                match_whitespace=match_whitespace,
            )

            if err is not None:
                if current_text != numbered_text:
                    err = _explain_on_original(
                        numbered_text, hunk, start_line, end_line, replace_all, match_whitespace) or err
                # Nothing of this file is written any more, but the later hunks are
                # still checked: one reply names every hunk that needs a correction.
                hunk_errors.append(f"Hunk #{hunk_idx+1} failed: {err}")
                continue

            # A unique target found outside the declared range was applied anyway;
            # record the real line so the move is reported, never silent.
            if relocation:
                relocated_hunks.append({"hunk": hunk_idx + 1, **relocation})
            # The hunk -> lines map: a range hunk reports the original lines it
            # replaced, a target hunk the line it landed on.
            spans = changed_spans(current_text, new_text, str(target) if target is not None else None,
                                  str(replacement), s_val, e_val, replace_all)
            landed = line_origins.record(spans, _count_lines(new_text))
            if landed is not None and target is not None and s_val is None:
                landed = spans[0][:2]
            if landed is not None:
                line_shifts.append({
                    "hunk": hunk_idx + 1,
                    "start": landed[0],
                    "end": landed[1],
                    "lines": _count_lines(str(replacement)),
                    "delta": _count_lines(new_text) - _count_lines(current_text),
                })

            if new_text == current_text:
                noop_hunk_count += 1
                continue

            current_text = new_text
            applied_hunk_count += 1
            if target is None and line_shifts:
                # A range hunk has no target to echo back: the report names the
                # lines it actually replaced, so a blind replacement is never
                # silent and the agent can confirm it hit the intended block.
                range_hunks.append({
                    "hunk": hunk_idx + 1,
                    "start_line": line_shifts[-1]["start"],
                    "end_line": line_shifts[-1]["end"],
                })
            if hunk_clamped:
                clamped_hunk_count += 1
                hunk_clamped = False

        if hunk_errors:
            more = len(hunk_errors) - 5
            failed_files.append({
                "path": rel_path,
                "error": "\n".join(hunk_errors[:5]) + (f"\n+{more} more hunk(s) failed" if more > 0 else ""),
            })
            file_failed = True
        if not file_failed:
            replacement_chars = sum(len(str(h.get("replacement") or "")) for h in hunks if isinstance(h, dict))
            if original_lines >= 40 and replacement_chars / max(1, original_chars) >= 0.6:
                # Metered, never warned (v5.8.0): the payload was generated before
                # this ran, so a warning saves nothing — and it used to push wide
                # hunks away right after the write guard denied the rewrite.
                wide_rewrite_count += 1
            prepared_files[abs_path] = {
                "rel_path": rel_path,
                "new_content": current_text,
                "is_create": is_create,
                "hunk_count": prev_hunk_count + applied_hunk_count,
                "noop_hunks": noop_hunk_count,
                "clamped_hunks": prev_clamped_count + clamped_hunk_count,
                "original_chars": original_chars,
                "original_lines": original_lines,
                "original_text": original_text,
                "numbered_text": numbered_text,
                "allow_overwrite": bool((prior_prepared or {}).get("allow_overwrite")),
                "line_shifts": line_shifts,
                "line_origins": line_origins,
                "relocated": relocated_hunks,
                "range_hunks": range_hunks,
            }

    if total_payload_chars > MAX_BATCH_CHARS:
        return {
            "success": False,
            "error": f"Batch payload is {total_payload_chars:,} chars (cap {MAX_BATCH_CHARS:,}); split into smaller calls.",
            "applied_count": 0,
            "applied_files": [],
            "failed_count": len(failed_files),
            "failed_files": failed_files,
            "warnings": warnings,
        }

    # Atomic enforcement: if any file failed and not best_effort, reject all
    if failed_files and not best_effort:
        # The top-level error carries the per-file reason: a model that reads only
        # `error` (or a proxy that summarizes it) used to see just "validation
        # failed" and retry the same hunk blind (2026-12-17, 6/32 rejects).
        reasons = []
        for _failed in failed_files[:3]:
            _path = str(_failed.get("path") or "?")
            _reason = str(_failed.get("error") or "").strip()
            reasons.append(f"{_path}: {_reason}" if _reason else _path)
        if len(failed_files) > 3:
            reasons.append(f"+{len(failed_files) - 3} more")
        _reason_text = "; ".join(reasons)
        return {
            "success": False,
            "error": (
                f"Batch edit validation failed on {len(failed_files)} file(s). "
                f"0 files modified. Rejected: {_reason_text}"
            ),
            "applied_count": 0,
            "applied_files": [],
            "failed_count": len(failed_files),
            "failed_files": failed_files,
            "dry_run": dry_run
        }

    # Syntax gate: a range hunk can be syntactically complete per-file math and
    # still leave unbalanced braces/JSX (2026-12-08 paidz: 23 TS/TSX errors and
    # 12 repair edits). Parse the new content before any byte is written.
    _syntax_failures: List[Dict[str, str]] = []
    _syntax_enabled = os.environ.get("TOKENSAFE_SYNTAX_CHECK", "1").strip().lower() not in (
        "0", "false", "off", "no", "disabled",
    )
    if _syntax_enabled:
        try:
            from tokensafe.syntax_guard import check_syntax as _check_syntax
        except Exception:
            _check_syntax = None
        if _check_syntax is not None:
            for _syntax_path, _syntax_info in prepared_files.items():
                if int(_syntax_info.get("hunk_count") or 0) == 0 and not _syntax_info.get("is_create") and not _syntax_info.get("new_content"):
                    continue
                _syntax_result = _check_syntax(
                    _syntax_path, str(_syntax_info.get("new_content") or "")
                )
                _syntax_info["syntax"] = _syntax_result
                if _syntax_result.get("status") == "failed":
                    _before = _syntax_info.get("original_text")
                    if _before and _check_syntax(_syntax_path, _before).get("status") == "failed":
                        # Broken (or beyond this checker) before the edit: refusing
                        # would make the file uneditable, including its own repair.
                        _syntax_info["syntax"] = {
                            "status": "failed", "tool": _syntax_result.get("tool"),
                            "warning": (f"{_syntax_result.get('error')}; the file already failed this check "
                                        "before the edit, so it was applied"),
                        }
                        continue
                    _line_no = re.search(r"line (\d+)", str(_syntax_result.get("error") or ""))
                    _new_lines = str(_syntax_info.get("new_content") or "").split("\n")
                    if _line_no and 1 <= int(_line_no.group(1)) <= len(_new_lines):
                        # The rejected text is not on disk: quote the line.
                        _syntax_result["error"] = (
                            f"{_syntax_result.get('error')}: `{_new_lines[int(_line_no.group(1)) - 1].strip()[:160]}`")
                    _syntax_failures.append({
                        "path": _syntax_info.get("rel_path") or _syntax_path,
                        "error": (
                            f"Syntax check failed ({_syntax_result.get('tool')}): "
                            f"{_syntax_result.get('error')}"
                        ),
                    })
    if _syntax_failures:
        return {
            "success": False,
            "error": f"Syntax check failed on {len(_syntax_failures)} file(s). 0 files modified.",
            "applied_count": 0,
            "applied_files": [],
            "failed_count": len(_syntax_failures),
            "failed_files": _syntax_failures,
            "dry_run": dry_run,
        }

    applied_files_info: List[Dict[str, Any]] = []
    # Restore points for atomic rollback: registered BEFORE a file can be truncated.
    backups: List[Tuple[str, Optional[bytes], Optional[bytes], Optional[int]]] = []
    rolled_back = False
    created_dirs: List[str] = []
    tree_before = ""
    rollback_conflicts: List[str] = []
    rollback_errors: List[Dict[str, str]] = []

    def _restore_backups() -> None:
        # Only undo bytes this call wrote, atomically preserving original mode.
        from tokensafe.atomic_io import write_atomic
        for b_path, b_bytes, written_bytes, b_mode in reversed(backups):
            try:
                current: Optional[bytes] = None
                if os.path.exists(b_path):
                    with open(b_path, "rb") as cf:
                        current = cf.read()
                if current == b_bytes:
                    continue  # never written, or already restored
                if written_bytes is not None and current != written_bytes:
                    rollback_conflicts.append(b_path)
                    continue
                if b_bytes is None:
                    if current is not None:
                        os.remove(b_path)
                else:
                    write_atomic(b_path, b_bytes, mode=stat.S_IMODE(b_mode) if b_mode is not None else None)
            except OSError as exc:
                rollback_errors.append({"path": b_path, "error": str(exc)})
        backups.clear()

    # Write files to disk if not dry_run (atomic rollback on write/verify failure when best_effort=False)
    if not dry_run:
        # Last cancellation point. Once the first file is written the batch runs to
        # the end (or rolls back): never stop between a write and its rename, and
        # never leave a multi-file edit half-applied.
        check_cancelled()
        write_aborted = False
        if (verified_argv or auto_verify) and prepared_files:
            tree_before = _tree_before_edit(real_base, prepared_files)
        # Every new file body is written and flushed next to its target first; the
        # loop below only renames. Running out of space or permission therefore
        # fails before the first target changes, and a kill has a sub-millisecond
        # window between files instead of one disk flush per file.
        from tokensafe.atomic_io import (
            commit_staged, discard_staged, fsync_directory, open_journal, stage_write, sweep_stale,
        )
        staged: Dict[str, str] = {}
        unstaged: set = set()
        to_write = [
            (abs_p, p_info) for abs_p, p_info in prepared_files.items()
            if p_info["hunk_count"] or p_info["is_create"] or p_info.get("allow_overwrite")
        ]
        for directory in {os.path.dirname(abs_p) for abs_p, _info in to_write}:
            sweep_stale(directory)
        for abs_p, p_info in to_write:
            try:
                if os.path.isdir(abs_p):
                    raise IsADirectoryError("it is a directory")
                created_dirs.extend(_make_parents(abs_p))
                # A created file must be readable by the project's tools: mkstemp's
                # 0600 default left every new source file owner-only.
                mode = stat.S_IMODE(os.stat(abs_p).st_mode) if os.path.exists(abs_p) else 0o644
                staged[abs_p] = stage_write(abs_p, p_info["new_content"].encode("utf-8"), mode)
            except Exception as e:
                unstaged.add(abs_p)
                failed_files.append({"path": p_info["rel_path"], "error": f"Disk write failed: {e}"})
                if not best_effort:
                    write_aborted = True
                    break
        journal = open_journal([(tmp, target) for target, tmp in staged.items()]) \
            if len(staged) > 1 and not write_aborted else ""
        for abs_p, p_info in ([] if write_aborted else prepared_files.items()):
            if abs_p in unstaged:
                continue  # best_effort: already reported as failed
            try:
                if (p_info["hunk_count"] == 0 and not p_info["is_create"]
                        and not p_info.get("allow_overwrite")):
                    # Pure no-op batch entry: report it, but never rewrite identical
                    # bytes (that would bump mtime/inode and invalidate readers).
                    # `create` + `overwrite: true` on an existing file is NOT a
                    # no-op: its whole purpose is to replace the content, and the
                    # old check reported "Applied 1 file(s)" while writing nothing
                    # (2026-12-11 audit).
                    noop_info = {
                        "path": p_info["rel_path"],
                        "hunks": 0,
                        "noop_hunks": p_info.get("noop_hunks", 0),
                        "clamped_hunks": p_info.get("clamped_hunks", 0),
                        "is_create": False,
                        "unchanged": True,
                    }
                    if p_info.get("relocated"):
                        noop_info["relocated"] = p_info["relocated"]
                    applied_files_info.append(noop_info)
                    continue
                existed = os.path.exists(abs_p)
                orig_bytes: Optional[bytes] = None
                orig_mode: Optional[int] = None
                if existed:
                    with open(abs_p, "rb") as bf:
                        orig_bytes = bf.read()
                    orig_mode = os.stat(abs_p).st_mode
                # TOCTOU: a file that appeared after validation must not be clobbered.
                if p_info.get("is_create") and existed and not p_info.get("allow_overwrite"):
                    raise FileExistsError(
                        f"File '{p_info['rel_path']}' appeared on disk after validation; "
                        "refusing to overwrite without 'overwrite: true'."
                    )
                # Final re-check: TokenSafe writers are serialized by the lock, an
                # external editor is not. Never overwrite bytes this call did not read.
                snapshot = p_info.get("original_text")
                if snapshot is not None and orig_bytes != snapshot.encode("utf-8"):
                    raise RuntimeError(
                        f"'{p_info['rel_path']}' {'changed on disk' if existed else 'was deleted'} after it was read "
                        "(another writer); re-read it and retry"
                    )
                # Register the restore point before any byte of this file changes.
                new_bytes = p_info["new_content"].encode("utf-8")
                backups.append((abs_p, orig_bytes, new_bytes, orig_mode))
                if orig_bytes != new_bytes:
                    commit_staged(staged.pop(abs_p), abs_p, fsync=False)
                written_info = {
                    "path": p_info["rel_path"],
                    "hunks": p_info["hunk_count"],
                    "noop_hunks": p_info.get("noop_hunks", 0),
                    "clamped_hunks": p_info.get("clamped_hunks", 0),
                    "is_create": not existed,
                    # Post-write content hash: the next read/call can use it as
                    # the version instead of guessing from mtime.
                    "version": hashlib.sha256(p_info["new_content"].encode("utf-8")).hexdigest(),
                    "syntax": p_info.get("syntax"),
                }
                if p_info.get("line_shifts"):
                    written_info["line_shifts"] = p_info["line_shifts"]
                if p_info.get("relocated"):
                    written_info["relocated"] = p_info["relocated"]
                if p_info.get("range_hunks"):
                    written_info["range_hunks"] = p_info["range_hunks"]
                applied_files_info.append(written_info)
            except Exception as e:
                failed_files.append({"path": p_info["rel_path"], "error": f"Disk write failed: {e}"})
                if not best_effort:
                    write_aborted = True
                    break
        for directory in {os.path.dirname(path) for path, _old, _new, _mode in backups}:
            fsync_directory(directory)
        discard_staged(staged.values())
        if write_aborted:
            _restore_backups()
            for directory in reversed(created_dirs):
                try:
                    os.rmdir(directory)
                except OSError:
                    break
            if rollback_conflicts:
                warnings.append({"message": f"Rollback conflicts: {len(rollback_conflicts)}", "code": "ROLLBACK_CONFLICTS"})
            if rollback_errors:
                warnings.append({"message": f"Rollback errors: {len(rollback_errors)}", "code": "ROLLBACK_ERRORS"})
            rolled_back = True
            applied_files_info = []
        if journal:
            discard_staged([journal])
    else:
        for abs_p, p_info in prepared_files.items():
            dry_info = {
                "path": p_info["rel_path"],
                "hunks": p_info["hunk_count"],
                "noop_hunks": p_info.get("noop_hunks", 0),
                "clamped_hunks": p_info.get("clamped_hunks", 0),
                "is_create": p_info["is_create"],
                "version": hashlib.sha256(p_info["new_content"].encode("utf-8")).hexdigest(),
                "syntax": p_info.get("syntax"),
                "dry_run": True
            }
            if p_info.get("line_shifts"):
                dry_info["line_shifts"] = p_info["line_shifts"]
            if p_info.get("relocated"):
                dry_info["relocated"] = p_info["relocated"]
            if p_info.get("range_hunks"):
                dry_info["range_hunks"] = p_info["range_hunks"]
            applied_files_info.append(dry_info)

    # Writes are done: the verify command must not hold other writers off, and a
    # call cut from here on can be told exactly which files are on disk.
    if not dry_run:
        mark_write_phase_done(
            [] if rolled_back else [str(i.get("path") or "") for i in applied_files_info if not i.get("unchanged")])
    if release_locks is not None:
        release_locks()
    if not dry_run and applied_files_info:
        # The process just changed source files: re-index exactly those paths
        # instead of dirtying the whole graph (a full invalidate re-walks the repo).
        try:
            from tokensafe.graph_engine import GraphEngine
            changed_paths = [str(info.get("path") or "") for info in applied_files_info]
            if any(changed_paths):
                GraphEngine.invalidate_paths(cwd or ".", changed_paths)
            else:
                GraphEngine.invalidate(cwd or ".")
        except Exception as _ts_exc:
            _ts_record_swallowed('batch_editor', _ts_exc)

    total_changed_hunks = sum(int(info.get("hunks") or 0) for info in applied_files_info)
    result: Dict[str, Any] = {
        "success": len(applied_files_info) > 0 and len(failed_files) == 0,
        "applied_count": len(applied_files_info),
        "applied_files": applied_files_info,
        "changed_hunks": total_changed_hunks,
        "failed_count": len(failed_files),
        "failed_files": failed_files,
        "warnings": warnings,
        "wide_rewrites": wide_rewrite_count,
        "dry_run": dry_run,
        "rolled_back": rolled_back,
    }

    def _rollback_after_verify_failure() -> None:
        """Report a failed verdict; only `strict_verify` restores the tree."""
        nonlocal rolled_back
        if best_effort:
            return
        if not strict_verify:
            result["edits_kept"] = True
            if isinstance(result.get("verify"), dict):
                result["verify"]["rolled_back"] = False
                result["verify"]["hint"] = (
                    "Edits kept: a failed verify is a verdict, not a rollback. "
                    "Pass strict_verify=true to restore the files on failure."
                )
            return
        from tokensafe import oumv_home
        lock_paths = [entry[0] for entry in backups]
        if lock_paths:
            with oumv_home.file_write_locks(lock_paths):
                _restore_backups()
        else:
            _restore_backups()
        for directory in reversed(created_dirs):
            try:
                os.rmdir(directory)
            except OSError:
                break
        rolled_back = True
        if rollback_conflicts:
            result["rollback_conflicts"] = list(rollback_conflicts)
        if rollback_errors:
            result["rollback_errors"] = list(rollback_errors)
        result["rolled_back"] = True
        result["applied_count"] = 0
        result["applied_files"] = []
        result["changed_hunks"] = 0
        result["edits_kept"] = False
        try:
            from tokensafe.graph_engine import GraphEngine
            _rb_paths = [os.path.relpath(entry[0], cwd or ".") for entry in backups if entry and entry[0]]
            if _rb_paths:
                GraphEngine.invalidate_paths(cwd or ".", _rb_paths)
            else:
                GraphEngine.invalidate(cwd or ".")
        except Exception as _ts_exc:
            _ts_record_swallowed('batch_editor', _ts_exc)
        if isinstance(result.get("verify"), dict):
            result["verify"]["rolled_back"] = True

    # Execute inline verify command if requested and at least one byte actually
    # changed (a created or overwritten file has no hunks, but it is a change).
    something_written = not dry_run and any(not info.get("unchanged") for info in applied_files_info)
    if auto_verify and something_written:
        requested = [str(info.get("path") or "") for info in applied_files_info if not info.get("unchanged")]
        try:
            verified_argv, resolve_note, auto_source = resolve_auto_verify(real_base, files=requested, with_source=True)
            if verified_argv:
                # Run in the edited files' own project: a scoped command (`npm test`
                # in a nested package) would fail from the workspace root, and the
                # root may belong to an unrelated project.
                from tokensafe.project_commands import resolve_for_files
                verify_cwd = resolve_for_files(real_base, "test", files=requested)[1]
                # shlex.join round-trips through validate_verify_command's shlex.split
                # (a test path with a space stays one argument).
                verify = shlex.join(verified_argv)
                auto_run_note = resolve_note
                verified_argv, verify_err, _check = validate_verify_command(verify, base_dir=real_base)
                if not verified_argv:
                    auto_verify_note = f"the project's test command was not run: {verify_err}"
            else:
                auto_verify_note = resolve_note
        except CallCancelled:
            verified_argv, auto_verify_note = None, "the call ran out of time before the project's tests were found"
    _verify_cache_hit = None
    _verify_cache_key = None
    if verified_argv and something_written:
        try:
            from tokensafe import verify_cache

            _verify_cache_key = verify_cache.key_for(verify_cwd, verified_argv, applied_files_info, root=real_base)
            _verify_cache_hit = verify_cache.lookup(_verify_cache_key)
            if _verify_cache_hit is None:
                _sem_pairs = [
                    (pf.get("rel_path") or p, pf.get("original_text") or "", pf.get("new_content") or "")
                    for p, pf in prepared_files.items()
                    if isinstance(pf, dict) and not pf.get("is_create")
                ]
                if _sem_pairs and tree_before:
                    _verify_cache_hit = verify_cache.lookup_semantic(
                        verify_cwd, verified_argv, _sem_pairs, stamp=tree_before,
                        new_stamp=verify_cache.tree_stamp(real_base))
        except Exception:
            _verify_cache_hit = None
    if _verify_cache_hit is not None:
        result['verify'] = {
            'command': str(verify).strip(),
            'passed': True,
            'exit_code': 0,
            'duration_seconds': _verify_cache_hit.get('duration_seconds', 0.0),
            'reused': True,
            'age_seconds': _verify_cache_hit.get('age_seconds', 0),
            'output': '',
        }
        if auto_run_note:
            result['verify']['note'] = auto_run_note
    elif verified_argv and something_written and _verify_budget(verify_timeout_sec) < 1:
        auto_verify_note = (f"no time left in this call to run `{str(verify).strip()}`; "
                            "run it separately or raise verify_timeout_sec")
    elif verified_argv and something_written:
        cmd_str = str(verify).strip()
        t0 = time.time()
        verify_budget = _verify_budget(verify_timeout_sec)
        tree_tested = ""
        if _verify_cache_key:
            from tokensafe.verify_cache import tree_stamp
            tree_tested = tree_stamp(real_base)
        try:
            # Own process group, polled against the tools/call context: a cancelled
            # or timed-out call stops the whole test-runner tree within ~2 s instead
            # of holding the workspace write lock for the full verify budget.
            from tokensafe.proc_run import run_cancellable
            proc = run_cancellable(
                verified_argv,
                cwd=verify_cwd,
                env=_verify_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=verify_budget,
            )
            if proc.status == "timeout":
                raise subprocess.TimeoutExpired(verified_argv, verify_budget, output=proc.stdout)
            if proc.status == "cancelled":
                raise _VerifyCancelled(proc.stdout or "")
            elapsed = time.time() - t0
            raw_out = strip_ansi(proc.stdout or "")
            if len(raw_out) > MAX_VERIFY_OUTPUT_CHARS:
                lines = raw_out.splitlines()
                if len(lines) > 35:
                    head = lines[:20]
                    tail = lines[-15:]
                    folded_lines = head + [f"... [{len(lines) - 35} lines folded] ..."] + tail
                    compact_out = "\n".join(folded_lines)
                else:
                    half = MAX_VERIFY_OUTPUT_CHARS // 2
                    compact_out = raw_out[:half] + "\n... [output truncated] ...\n" + raw_out[-half:]
            else:
                compact_out = raw_out

            result["verify"] = {
                "command": cmd_str,
                "passed": proc.returncode == 0,
                "exit_code": proc.returncode,
                "duration_seconds": round(elapsed, 2),
                "output": compact_out.strip() or "(no output)"
            }
            if proc.returncode != 0:
                _failures = _summarize_verify_failures(compact_out)
                if _failures:
                    result["verify"]["failures"] = _failures
            if auto_run_note:
                result["verify"]["note"] = auto_run_note
            # Exit 5 is pytest's (and Python 3.12+ unittest's) "no tests ran":
            # nothing was verified, which is not the same as a red suite, so the
            # edit is reported unverified and never rolled back for it.
            try:
                from tokensafe import verify_cache

                verify_cache.note_command(verify_cwd, verified_argv, elapsed,
                                          passed=(proc.returncode == 0 and bool(tree_tested)), stamp=tree_tested)
                if proc.returncode == 0:
                    verify_cache.store(_verify_cache_key, elapsed)
                _slow = verify_cache.slow_hint(verify_cwd, verified_argv, elapsed)
                if _slow:
                    result['verify']['slow_seconds'] = _slow
                    _note = result['verify'].get('note') or ''
                    result['verify']['note'] = '; '.join(
                        part for part in (
                            _note,
                            f"this verify takes ~{f'{_slow:.2f}'.rstrip('0').rstrip('.')} s; the verdict is reused while files stay unchanged",
                        ) if part
                    )
            except Exception as _ts_exc:
                _ts_record_swallowed('batch_editor', _ts_exc)
            missing = _verify_runner_missing(verified_argv, proc.returncode, raw_out)
            if proc.returncode == 5 and (_is_pytest_argv(verified_argv) or _is_unittest_argv(verified_argv)):
                result["verify"]["passed"] = None
                result["verify"]["no_tests_collected"] = True
                result["verify"]["note"] = "; ".join(
                    part for part in ("no tests collected (exit 5): the edit is unverified, not failed", auto_run_note) if part
                )
            elif missing:
                # The runner never started, so nothing was tested: unverified, not red.
                result["verify"]["passed"] = None
                result["verify"]["runner_missing"] = True
                result["verify"]["note"] = "; ".join(
                    part for part in (f"{missing}: the edit is unverified, not failed", auto_run_note) if part
                )
            elif proc.returncode != 0:
                result["success"] = False
                _rollback_after_verify_failure()
        except subprocess.TimeoutExpired as _to_exc:
            # A timeout is still a verdict: keep the tail of whatever the runner
            # printed before the cut so the caller sees where it hung instead of
            # re-running the suite blind.
            _partial = _to_exc.output if isinstance(_to_exc.output, str) else (
                (_to_exc.output or b"").decode("utf-8", "replace") if _to_exc.output else "")
            _partial = strip_ansi(_partial or "").strip()
            result["verify"] = {
                "command": cmd_str,
                "passed": False,
                "exit_code": -1,
                "duration_seconds": round(time.time() - t0, 2),
                "timed_out": True,
                "error": f"Verification command timed out after {verify_budget:.0f}s"
            }
            if _partial:
                result["verify"]["output"] = _partial[-1500:]
            result["success"] = False
            _rollback_after_verify_failure()
        except _VerifyCancelled:
            # The call was cancelled (client) or ran out of its tool budget: the
            # verify process group was stopped. Nothing was tested, nothing is
            # rolled back: the edits stay on disk, unverified.
            result["verify"] = {
                "command": cmd_str,
                "passed": None,
                "exit_code": None,
                "cancelled": True,
                "duration_seconds": round(time.time() - t0, 2),
                "note": "cancelled: the verify command was stopped; the edits are on disk, unverified",
            }
            result["edits_kept"] = True
        except FileNotFoundError:
            result["verify"] = {
                "command": cmd_str,
                "passed": None,
                "exit_code": None,
                "runner_missing": True,
                "note": f"'{verified_argv[0]}' is not on PATH: the edit is unverified, not failed",
            }
        except Exception as e:
            result["verify"] = {
                "command": cmd_str,
                "passed": False,
                "exit_code": -1,
                "error": f"Failed to execute verify command: {e}"
            }
            result["success"] = False
            _rollback_after_verify_failure()

    if auto_verify_note and applied_files_info and not dry_run:
        # Asked to verify, could not: say so plainly instead of reporting success as a pass.
        result["verify"] = {
            "command": "auto",
            "passed": None,
            "note": auto_verify_note,
            "commandSource": auto_source or "none",
        }
    if isinstance(result.get("verify"), dict) and not result["verify"].get("commandSource"):
        # Provenance, not a claim: "policy" and "project" say whose command ran.
        result["verify"]["commandSource"] = auto_source or "explicit"

    if best_effort and applied_files_info:
        result.setdefault("edits_kept", True)

    # `success` folds in the verify verdict; callers that report the edit itself
    # need to know whether bytes landed (a red verify with edits kept is not a
    # failed edit).
    result["edits_applied"] = bool(result.get("applied_files")) and not result.get("rolled_back") and not dry_run
    return result


# Kept back from the call's deadline so the verdict still reaches the client:
# stopping the test runner's process group (up to 4 s) and writing the report.
_VERIFY_REPLY_RESERVE_SEC = 6.0


def _verify_budget(declared: float) -> float:
    """Seconds the verify command may run: what was asked for, and what the call has left."""
    budget = float(max(1, min(declared, 120)))
    left = remaining()
    return budget if left is None else min(budget, left - _VERIFY_REPLY_RESERVE_SEC)


def _verify_runner_missing(argv: Optional[List[str]], returncode: int, output: str) -> str:
    """Why the verify runner itself never started, or "" when it ran."""
    if not argv or returncode == 0:
        return ""
    head = "\n".join((output or "").strip().splitlines()[:3])
    if "-m" in argv[:3]:
        idx = argv.index("-m")
        module = argv[idx + 1] if idx + 1 < len(argv) else ""
        if module and re.search(rf"No module named {re.escape(module)}\b", head):
            return f"'{module}' is not installed for {argv[0]}"
    # 127 is the shell's "command not found" (npm/pnpm scripts run through sh);
    # cmd.exe says it in words with exit 1.
    if returncode == 127 or "is not recognized as an internal or external command" in head:
        return "the test runner is not installed (command not found)"
    return ""


_VERIFY_FAILURE_PATTERNS = (
    # pytest: FAILED tests/test_x.py::Cls::test_y - AssertionError
    re.compile(r"^(?:FAILED|ERROR)\s+([^\s]+::[^\s]+)"),
    # unittest: FAIL: test_name (module.Class)
    re.compile(r"^(?:FAIL|ERROR):\s+([^\s(]+)"),
    # go test: --- FAIL: TestName (0.00s)
    re.compile(r"^---\s+FAIL:\s+([^\s(]+)"),
    # go build failure: FAIL\tgithub.com/x/y [build failed]
    re.compile(r"^FAIL\t([^\s\[]+)"),
)


def _summarize_verify_failures(output: str, limit: int = 8) -> List[str]:
    """Names of the tests/packages that failed, in order of appearance.

    The verdict line names them ("failed: test_a, test_b") so a red verify is
    readable without parsing the whole output block; a build failure names the
    package instead of a test."""
    seen: List[str] = []
    for line in (output or "").splitlines():
        line = line.rstrip()
        for pat in _VERIFY_FAILURE_PATTERNS:
            m = pat.match(line)
            if m:
                name = m.group(1).strip()
                if name and name not in seen:
                    seen.append(name)
                break
        if len(seen) >= limit:
            break
    return seen


# --- Structural edit planners -------------------------------------------------
# delete_range / move_range / rename_symbol carry no source text from the client:
# the server reads the file, plans plain range hunks, and hands them to
# execute_batch_edits. That removes quote/tab/backslash escaping from the JSON
# payload for the three most common refactors (2026-12-09 JSON-parse audit).

_IDENTIFIER_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*\Z")
_STRUCTURAL_MAX_HUNKS = 150


def _structural_lines(text: str) -> List[str]:
    if not text:
        return []
    parts = text.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return [p[:-1] if p.endswith("\r") else p for p in parts]


def plan_delete_range(text: str, start: Any, end: Any):
    """Return (hunks, error). Deletes 1-based inclusive lines [start, end]."""
    total = len(_structural_lines(text))
    if total == 0:
        return None, "file is empty; nothing to delete"
    try:
        s_val, e_val = int(start), int(end)
    except (TypeError, ValueError):
        return None, "start and end must be integers"
    if s_val < 1 or e_val < 1:
        return None, "start and end are 1-based positive line numbers"
    if e_val < s_val:
        return None, f"Inverted line range: start {s_val} must be <= end {e_val}"
    if s_val > total:
        return None, f"start_line {s_val} is outside file length ({total} lines)"
    if e_val > total:
        e_val = total
    if s_val == 1 and e_val >= total:
        return None, ("refusing to delete every line of the file; use apply_edits with "
                      "overwrite/create, or a narrower range")
    # Array of lines, not a string: the string form is rejected from 5.15, and a
    # planner has no reason to emit the deprecated shape.
    return [{"start_line": s_val, "end_line": e_val, "replacement": []}], None


def plan_move_range(text: str, from_line: Any, to_line: Any, dest: Any):
    """Return (hunks, error). Moves 1-based [from, to] before `dest`.

    Coordinates are the ORIGINAL file: the engine rebases later hunks by the
    line delta of earlier ones, so the delete comes first and the insert second.
    """
    lines = _structural_lines(text)
    total = len(lines)
    if total == 0:
        return None, "file is empty; nothing to move"
    try:
        f_val, t_val, d_val = int(from_line), int(to_line), int(dest)
    except (TypeError, ValueError):
        return None, "from, to and dest must be integers"
    if f_val < 1 or t_val < 1 or d_val < 1:
        return None, "from, to and dest are 1-based positive line numbers"
    if t_val < f_val:
        return None, f"Inverted line range: from {f_val} must be <= to {t_val}"
    if t_val > total:
        return None, f"to {t_val} is outside file length ({total} lines)"
    if d_val > total + 1:
        return None, f"dest {d_val} is outside 1..{total + 1}"
    if f_val <= d_val <= t_val + 1:
        return None, (f"dest must point outside the moved block (block is {f_val}-{t_val}; "
                      f"dest {d_val} would be a no-op or land inside it)")
    block = lines[f_val - 1:t_val]
    # A trailing "" in a replacement array means "ends with a newline", so a real
    # blank last line needs one more.
    def _complete(rows):
        return rows + [""] if rows and rows[-1] == "" else rows
    if d_val <= total:
        # Insert before line dest by re-emitting that line after the block: the
        # engine rejects start_line > end_line, so an empty-span hunk is not an option.
        insert = {"start_line": d_val, "end_line": d_val,
                  "replacement": _complete(block + [lines[d_val - 1]])}
    else:
        insert = {"start_line": total, "end_line": total,
                  "replacement": _complete([lines[total - 1]] + block)}
    # Arrays of lines in every hunk: `replacement` as a string is rejected from 5.15.
    return [{"start_line": f_val, "end_line": t_val, "replacement": []}, insert], None


def plan_rename_symbol(text: str, old: Any, new: Any):
    """Return (hunks, error). Identifier-boundary rename inside one file."""
    old_s, new_s = str(old or ""), str(new or "")
    if not _IDENTIFIER_RE.match(old_s) or not _IDENTIFIER_RE.match(new_s):
        return None, "old and new must be identifier-shaped ([A-Za-z_$][A-Za-z0-9_$]*)"
    if old_s == new_s:
        return None, "new must differ from old"
    pattern = re.compile(r"(?<![\w$])" + re.escape(old_s) + r"(?![\w$])")
    lines = _structural_lines(text)
    changed = []
    occurrences = 0
    for index, line in enumerate(lines):
        matches = pattern.findall(line)
        if not matches:
            continue
        occurrences += len(matches)
        changed.append((index, pattern.sub(lambda _m: new_s, line)))
    if not changed:
        return None, f"no identifier-boundary occurrences of '{old_s}'"
    # Arrays of lines in both shapes: `replacement` as a string is rejected from 5.15.
    if len(changed) <= _STRUCTURAL_MAX_HUNKS:
        hunks = [{"start_line": i + 1, "end_line": i + 1, "replacement": [line]}
                 for i, line in changed]
    else:
        first, last = changed[0][0], changed[-1][0]
        replaced = {i: line for i, line in changed}
        block = [replaced.get(i, lines[i]) for i in range(first, last + 1)]
        hunks = [{"start_line": first + 1, "end_line": last + 1, "replacement": block}]
    return hunks, None
