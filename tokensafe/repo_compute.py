"""Out-of-context compute over repository files.

A restricted Python program receives already-read file contents in memory and
returns one JSON result. Inputs never enter the model context; only the result
does. This is a cooperative sandbox (AST allowlist + restricted builtins +
rlimits + repo path jail), not a security boundary against a determined escape.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import ast
import contextlib
import glob as _glob
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, Iterable, List, Tuple

try:  # POSIX-only rlimits; the timeout still applies on Windows.
    import resource
except ImportError:  # pragma: no cover - Windows
    resource = None  # type: ignore[assignment]

MAX_PROGRAM_CHARS = 20_000
MAX_FILES = 200
MAX_INPUT_BYTES = 5 * 1024 * 1024
MAX_RESULT_BYTES = 64 * 1024
DEFAULT_TIMEOUT_MS = 5000
MAX_TIMEOUT_MS = 15_000
MAX_FILE_BYTES = 512 * 1024

ALLOWED_IMPORTS = frozenset({
    "json", "re", "math", "statistics", "collections", "itertools", "functools",
    "operator", "string", "datetime", "decimal", "fractions", "heapq", "bisect",
    "textwrap", "unicodedata",
})
BANNED_NAMES = frozenset({
    "open", "exec", "eval", "compile", "__import__", "globals", "locals", "vars",
    "getattr", "setattr", "delattr", "input", "breakpoint", "exit", "quit", "help",
})
from tokensafe.repo_layout import DEFAULT_IGNORED_DIRS

IGNORED_DIRS = DEFAULT_IGNORED_DIRS | frozenset({".tokensafe"})

_HARNESS = r'''
import builtins, json, os, sys

SAFE_IMPORTS = set(json.loads(sys.argv[4]))
_real_import = builtins.__import__


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0 or name.split(".")[0] not in SAFE_IMPORTS:
        raise ImportError("import not allowed: " + str(name))
    return _real_import(name, globals, locals, fromlist, level)


_BUILTIN_NAMES = (
    "abs", "all", "any", "bool", "dict", "enumerate", "filter", "float", "format",
    "frozenset", "int", "isinstance", "issubclass", "iter", "len", "list", "map",
    "max", "min", "next", "ord", "pow", "range", "repr", "reversed", "round", "set",
    "slice", "sorted", "str", "sum", "tuple", "type", "zip", "Exception",
    "ValueError", "TypeError", "KeyError", "IndexError", "RuntimeError",
    "ZeroDivisionError", "AttributeError", "StopIteration",
)
SAFE_BUILTINS = {name: getattr(builtins, name) for name in _BUILTIN_NAMES}
SAFE_BUILTINS["__import__"] = _safe_import

with open(sys.argv[1], "r", encoding="utf-8", errors="replace") as _fh:
    INPUT = json.load(_fh)
with open(sys.argv[2], "r", encoding="utf-8", errors="replace") as _fh:
    _source = _fh.read()

_scope = {"INPUT": INPUT, "__builtins__": SAFE_BUILTINS, "__name__": "__compute__"}
_limit = int(sys.argv[3])
_timeout_s = int(sys.argv[5]) if len(sys.argv) > 5 else 10
if os.name == "posix":
    try:
        import resource as _res
        for _rl, _val in (
            (_res.RLIMIT_CPU, (_timeout_s + 1, _timeout_s + 1)),
            (_res.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024)),
            (_res.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024)),
            (_res.RLIMIT_CORE, (0, 0)),
        ):
            try:
                _res.setrlimit(_rl, _val)
            except (ValueError, OSError):
                pass
    except Exception:
        pass
try:
    exec(compile(_source, "<compute>", "exec"), _scope)
except Exception as _exc:
    print(json.dumps({"ok": False, "error": "program_error",
                      "message": (type(_exc).__name__ + ": " + str(_exc))[:500]}))
    raise SystemExit(0)
if "RESULT" not in _scope:
    print(json.dumps({"ok": False, "error": "no_result"}))
    raise SystemExit(0)
try:
    _payload = json.dumps({"ok": True, "result": _scope["RESULT"]},
                          ensure_ascii=False, default=str)
except Exception as _exc:
    print(json.dumps({"ok": False, "error": "invalid_result",
                      "message": (type(_exc).__name__ + ": " + str(_exc))[:500]}))
    raise SystemExit(0)
if len(_payload.encode("utf-8", "replace")) > _limit:
    print(json.dumps({"ok": False, "error": "result_too_large"}))
    raise SystemExit(0)
print(_payload)
'''


class ComputeError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def _validate_program(program: str) -> None:
    if not program or not program.strip():
        raise ComputeError("empty_program")
    if len(program) > MAX_PROGRAM_CHARS:
        raise ComputeError("program_too_large")
    try:
        tree = ast.parse(program, mode="exec")
    except SyntaxError as exc:
        raise ComputeError("syntax_error", f"{exc.msg} at line {exc.lineno}") from exc
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] not in ALLOWED_IMPORTS:
                    raise ComputeError("import_not_allowed", alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".")[0]
            if node.level != 0 or module not in ALLOWED_IMPORTS:
                raise ComputeError("import_not_allowed", node.module or "<relative>")
        elif isinstance(node, ast.Name) and node.id in BANNED_NAMES:
            raise ComputeError("name_not_allowed", node.id)
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") or node.attr.endswith("__"):
                raise ComputeError("dunder_attribute", node.attr)


def _iter_candidate_paths(root: str, patterns: Iterable[str]) -> List[str]:
    found: List[str] = []
    seen = set()
    for pattern in patterns:
        raw = str(pattern or "").strip()
        if not raw:
            continue
        if os.path.isabs(raw):
            candidates = [raw]
        else:
            candidates = _glob.glob(os.path.join(root, raw), recursive=True)
        for candidate in candidates:
            real = os.path.realpath(candidate)
            if not real.startswith(os.path.realpath(root) + os.sep) and real != os.path.realpath(root):
                raise ComputeError("path_outside_root", raw)
            if not os.path.isfile(real):
                continue
            if any(part in IGNORED_DIRS for part in real.split(os.sep)):
                continue
            if real in seen:
                continue
            seen.add(real)
            found.append(real)
            if len(found) >= MAX_FILES:
                return found
    return found


def _read_inputs(root: str, patterns: Iterable[str]) -> Tuple[List[Dict[str, str]], int, Dict[str, int]]:
    paths = _iter_candidate_paths(root, patterns)
    files: List[Dict[str, str]] = []
    total = 0
    skipped = {"missing": 0, "binary": 0, "too_large": 0}
    for path in paths:
        try:
            size = os.path.getsize(path)
        except OSError:
            skipped["missing"] += 1
            continue
        if size > MAX_FILE_BYTES:
            skipped["too_large"] += 1
            continue
        try:
            with open(path, "rb") as fh:
                blob = fh.read()
        except OSError:
            skipped["missing"] += 1
            continue
        if b"\x00" in blob[:4096]:
            skipped["binary"] += 1
            continue
        total += len(blob)
        if total > MAX_INPUT_BYTES:
            raise ComputeError("input_too_large", f"{total} bytes")
        files.append({
            "path": os.path.relpath(path, root).replace(os.sep, "/"),
            "text": blob.decode("utf-8", "replace"),
        })
    return files, total, skipped


def _limits(timeout_s: int):
    def _apply() -> None:
        if resource is None:
            return
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (timeout_s + 1, timeout_s + 1))
            resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        except Exception as _ts_exc:
            _ts_record_swallowed('repo_compute', _ts_exc)

    return _apply


def _cleanup_compute_tmp(path: str, attempts: int = 5) -> None:
    """Best-effort removal of the sandbox dir, retried on Windows locks.

    A child that was killed on timeout still holds its cwd for a moment on
    Windows, and TemporaryDirectory.__exit__ then raised PermissionError —
    turning a finished compute result into a tool crash (2026-12-16).
    """
    import shutil as _shutil
    for attempt in range(max(1, attempts)):
        try:
            _shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt + 1 >= attempts:
                return
            time.sleep(0.15)


@contextlib.contextmanager
def _sandbox_dir():
    path = tempfile.mkdtemp(prefix="tokensafe-compute-")
    try:
        yield path
    finally:
        _cleanup_compute_tmp(path)


def _run_impl(
    program: str,
    paths: Any,
    root: str = "",
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    max_result_bytes: int = MAX_RESULT_BYTES,
) -> Dict[str, Any]:
    """Run one restricted program over repository files; return its JSON result."""
    started = time.time()
    try:
        _validate_program(program)
        root_real = os.path.realpath(str(root or os.getcwd()))
        from tokensafe.paths import is_plugin_or_system_dir

        if is_plugin_or_system_dir(root_real):
            raise ComputeError("root_refused", root_real)
        if not os.path.isdir(root_real):
            raise ComputeError("invalid_root", root_real)
        if isinstance(paths, str):
            patterns = [paths]
        elif isinstance(paths, (list, tuple)):
            patterns = [str(item) for item in paths if str(item or "").strip()]
        else:
            patterns = []
        if not patterns:
            raise ComputeError("paths_required")
        files, input_bytes, skipped = _read_inputs(root_real, patterns)
        timeout_ms = max(100, min(int(timeout_ms or DEFAULT_TIMEOUT_MS), MAX_TIMEOUT_MS))
        timeout_s = max(1, int(round(timeout_ms / 1000.0)))
        max_result_bytes = max(1024, min(int(max_result_bytes or MAX_RESULT_BYTES), MAX_RESULT_BYTES))
    except ComputeError as exc:
        return {"ok": False, "error": exc.code, "message": exc.message}

    with _sandbox_dir() as tmp:
        harness_path = os.path.join(tmp, "harness.py")
        program_path = os.path.join(tmp, "program.py")
        input_path = os.path.join(tmp, "input.json")
        with open(harness_path, "w", encoding="utf-8") as fh:
            fh.write(_HARNESS)
        with open(program_path, "w", encoding="utf-8") as fh:
            fh.write(program)
        with open(input_path, "w", encoding="utf-8") as fh:
            json.dump({"root": root_real, "files": files}, fh, ensure_ascii=False)

        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": tmp,
            "TMPDIR": tmp,
            "TEMP": tmp,
            "TMP": tmp,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONHASHSEED": "0",
        }
        if os.name == "nt":
            for _wk in ("SYSTEMROOT", "WINDIR", "COMSPEC"):
                if os.environ.get(_wk):
                    env[_wk] = os.environ[_wk]
        try:
            proc = subprocess.Popen(
                [
                    sys.executable, "-I", "-S", harness_path,
                    input_path, program_path, str(max_result_bytes),
                    json.dumps(sorted(ALLOWED_IMPORTS)), str(int(timeout_s)),
                ],
                cwd=tmp,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                start_new_session=True,
            )
        except Exception as exc:
            return {"ok": False, "error": "spawn_failed", "message": str(exc)}

        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                if os.name == "nt":
                    # os.killpg does not exist on Windows; without a kill the
                    # child kept running and held the temp dir open.
                    proc.kill()
                else:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception as _ts_exc:
                _ts_record_swallowed('repo_compute', _ts_exc)
            try:
                stdout, stderr = proc.communicate(timeout=2)
            except Exception:
                stdout, stderr = "", ""
        elapsed_ms = int((time.time() - started) * 1000)
        if timed_out:
            return {
                "ok": False,
                "error": "timeout",
                "files_read": len(files),
                "input_bytes": input_bytes,
                "elapsed_ms": elapsed_ms,
            }
        if len(stdout.encode("utf-8", "replace")) > max_result_bytes + 4096:
            return {"ok": False, "error": "result_too_large", "elapsed_ms": elapsed_ms}
        lines = [line for line in (stdout or "").splitlines() if line.strip()]
        if not lines:
            return {
                "ok": False,
                "error": "program_failed",
                "message": (stderr or "")[:500],
                "files_read": len(files),
                "input_bytes": input_bytes,
                "elapsed_ms": elapsed_ms,
            }
        try:
            payload = json.loads(lines[-1])
        except json.JSONDecodeError:
            return {
                "ok": False,
                "error": "invalid_json",
                "message": (stdout or "")[:500],
                "elapsed_ms": elapsed_ms,
            }
        if not isinstance(payload, dict):
            return {"ok": False, "error": "invalid_json", "elapsed_ms": elapsed_ms}
        payload.setdefault("files_read", len(files))
        payload.setdefault("input_bytes", input_bytes)
        payload.setdefault("result_bytes", len(stdout.encode("utf-8", "replace")))
        payload.setdefault("elapsed_ms", elapsed_ms)
        payload.setdefault("skipped", skipped)
        return payload


_ERROR_HINTS = {
    "program_error": (
        "the file map is INPUT['files'] (a list of {path, text}); "
        "set RESULT = ... before the program ends"
    ),
    "no_result": "assign RESULT before the program ends",
    "import_not_allowed": (
        "only allowlisted stdlib modules may be imported; `paths` already "
        "expands globs, so iterate INPUT['files'] instead"
    ),
    "name_not_allowed": "open/exec/eval/... are blocked; read files through INPUT['files']",
    "dunder_attribute": "dunder attribute access is blocked",
    "timeout": "the program exceeded timeout_ms; narrow the paths or the work",
    "result_too_large": "return a smaller RESULT or raise max_result_bytes",
    "path_outside_root": "paths must stay inside root",
    "input_too_large": "narrow paths or the per-file size",
    "program_failed": "the child produced no result; check stderr/message",
}


def run(
    program: str,
    paths: Any,
    root: str = "",
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    max_result_bytes: int = MAX_RESULT_BYTES,
) -> Dict[str, Any]:
    """Run one restricted program over repository files; return its JSON result."""
    result = _run_impl(
        program, paths, root=root, timeout_ms=timeout_ms,
        max_result_bytes=max_result_bytes,
    )
    if isinstance(result, dict) and not result.get("ok"):
        hint = _ERROR_HINTS.get(str(result.get("error") or ""))
        if hint:
            result.setdefault("hint", hint)
    return result
