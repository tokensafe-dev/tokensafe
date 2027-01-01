"""Verify verdict cache: a PASS is reused while nothing it covers has changed.

`apply_edits(verify=...)` spawns the project's test command on every edit. On a
tsc/vitest repo that is seconds per edit (tsc --noEmit on tokensafe-site: 7.84 s),
and most edits do not change what the command would say: a comment, a docstring,
a rename that the suite does not touch.

A verdict is stored only when the command PASSED — a failure is the thing the
agent is about to fix, so caching it would hide the fix. The key covers

* the real base directory and the resolved argv (a different command is a
  different verdict),
* the sha256 of every edited file's new content (already computed by the writer
  as ``applied_files_info[].version``),
* the ``(mtime, size)`` of every other file in the workspace, so a file changed
  by an unverified edit, an editor or git forces a fresh run. A tree too large to
  stamp is never reused.

The reuse is never silent: the caller gets ``reused: True`` with ``age_seconds``
and the measured ``duration_seconds``, so "passed" cannot be read as "just ran".

Off with ``TOKENSAFE_VERIFY_CACHE=0``; TTL 10 minutes.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import hashlib
import json
import os
import re
import time
from typing import Any, Dict, Iterable, List, Optional

TTL_SECONDS = 600
MAX_ENTRIES = 64
SLOW_SECONDS = 3.0
_CACHE_NAME = "verify_cache.json"


def enabled() -> bool:
    raw = os.environ.get("TOKENSAFE_VERIFY_CACHE", "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _path() -> str:
    from tokensafe.paths import resolve_data_dir

    return os.path.join(resolve_data_dir(), _CACHE_NAME)


def _command_key(real_base: str, argv: List[str]) -> str:
    joined = "\x00".join([os.path.realpath(real_base)] + [str(a) for a in argv])
    return hashlib.sha256(joined.encode("utf-8", errors="replace")).hexdigest()[:24]


_SKIP_DIRS = frozenset({
    "node_modules", "__pycache__", "venv", "dist", "build", "target", "coverage", "out",
})
_SKIP_SUFFIXES = (".pyc", ".log", ".tsbuildinfo")
_STAMP_MAX_FILES = 20000


def tree_stamp(root: str, exclude: Iterable[str] = ()) -> str:
    """Digest of (path, mtime, size) of the files under ``root``; '' when too many.

    Generated output and dot-directories are left out: a test run rewrites them.
    """
    base = os.path.realpath(root)
    skipped = {os.path.normpath(str(rel)) for rel in exclude}
    digest = hashlib.sha256()
    count = 0
    for current, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
        for name in sorted(files):
            if name.endswith(_SKIP_SUFFIXES) or name.startswith((".coverage", ".tokensafe")):
                continue
            path = os.path.join(current, name)
            rel = os.path.relpath(path, base)
            if rel in skipped:
                continue
            count += 1
            if count > _STAMP_MAX_FILES:
                return ""
            try:
                info = os.stat(path)
            except OSError:
                continue
            digest.update(f"{rel}\x00{info.st_mtime_ns}\x00{info.st_size}\n".encode("utf-8", errors="replace"))
    return digest.hexdigest()[:24]


def key_for(real_base: str, argv: List[str], applied_files_info: List[Dict[str, Any]],
            root: str = "") -> Optional[str]:
    """Verdict key: command + edited file hashes + the rest of the tree at ``root``.

    None when the tree cannot be stamped."""
    files = []
    for info in applied_files_info or []:
        if not isinstance(info, dict):
            continue
        files.append((str(info.get("path") or ""), str(info.get("version") or "")))
    files.sort()
    stamp = tree_stamp(root or real_base, exclude=[rel for rel, _sha in files])
    if not stamp:
        return None
    payload = "\x00".join(
        [
            _command_key(real_base, argv),
            stamp,
            "\n".join(f"{rel}\x01{sha}" for rel, sha in files),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()[:32]


from contextlib import contextmanager


@contextmanager
def _locked_state():
    """Yields (data, save) while holding the cache lock; yields None if unlocked."""
    from tokensafe.bounded_flock import lock_file, unlock_file

    path = _path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        handle = open(path + ".lock", "a+")
    except OSError:
        yield None
        return
    kind = ""
    try:
        kind = lock_file(handle, 1.0)
        if not kind:
            yield None
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        data.setdefault("version", 1)
        data.setdefault("entries", {})
        data.setdefault("commands", {})
        data.setdefault("passed_commands", {})

        def _prune_map(m: Any) -> Dict[str, Any]:
            now_ts = time.time()
            if not isinstance(m, dict):
                return {}
            if TTL_SECONDS > 0:
                out = {
                    k: v for k, v in m.items()
                    if isinstance(v, dict) and now_ts - float(v.get("ts") or 0) < TTL_SECONDS
                }
            else:
                out = {k: v for k, v in m.items() if isinstance(v, dict)}
            if len(out) > MAX_ENTRIES:
                newest = sorted(out.items(), key=lambda kv: float(kv[1].get("ts") or 0))
                out = dict(newest[-MAX_ENTRIES:])
            return out

        def save() -> None:
            data["entries"] = _prune_map(data.get("entries"))
            data["commands"] = _prune_map(data.get("commands"))
            data["passed_commands"] = _prune_map(data.get("passed_commands"))
            import threading as _threading
            tmp = f"{path}.{os.getpid()}.{_threading.get_ident()}.tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(data, fh)
                for _attempt in range(2):
                    try:
                        os.replace(tmp, path)
                        break
                    except PermissionError:
                        if _attempt == 0 and os.name == "nt":
                            time.sleep(0.02)
                            continue
                        raise
            except OSError:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

        yield (data, save)
    finally:
        if kind:
            unlock_file(handle, kind)
        try:
            handle.close()
        except Exception:
            pass


def lookup(key: Optional[str]) -> Optional[Dict[str, Any]]:
    if not key or not enabled():
        return None
    with _locked_state() as state:
        if not state:
            return None
        data, _save = state
        entry = (data.get("entries") or {}).get(key)
        if not isinstance(entry, dict):
            return None
        age = time.time() - float(entry.get("ts") or 0)
        if TTL_SECONDS <= 0 or age >= TTL_SECONDS:
            return None
        return {
            "age_seconds": int(max(0, age)),
            "duration_seconds": round(float(entry.get("duration_seconds") or 0.0), 2),
        }


def store(key: Optional[str], duration_seconds: float, *, real_base: str = "", argv: Optional[List[str]] = None,
          stamp: str = "") -> None:
    """Stores a PASS under ``key`` (a failure must never be stored)."""
    if not key or not enabled():
        return
    with _locked_state() as state:
        if not state:
            return
        data, save = state
        now = time.time()
        dur = round(float(duration_seconds or 0.0), 2)
        data.setdefault("entries", {})[key] = {"ts": now, "duration_seconds": dur}
        if real_base and argv:
            data.setdefault("passed_commands", {})[_command_key(real_base, argv)] = {
                "ts": now, "duration_seconds": dur, "stamp": stamp,
            }
        save()


def note_command(real_base: str, argv: List[str], duration_seconds: float, *, passed: bool = False,
                 stamp: str = "") -> None:
    """Remembers how long the command takes; only ``passed=True`` feeds semantic PASS reuse."""
    if not enabled() or not argv:
        return
    with _locked_state() as state:
        if not state:
            return
        data, save = state
        now = time.time()
        dur = round(float(duration_seconds or 0.0), 2)
        ck = _command_key(real_base, argv)
        data.setdefault("commands", {})[ck] = {"ts": now, "duration_seconds": dur}
        if passed:
            data.setdefault("passed_commands", {})[ck] = {"ts": now, "duration_seconds": dur, "stamp": stamp}
        else:
            (data.get("passed_commands") or {}).pop(ck, None)
        save()


def slow_hint(real_base: str, argv: List[str], duration_seconds: Optional[float] = None) -> Optional[float]:
    """Last measured duration when it is slow enough to warn about, else None."""
    if not enabled() or not argv:
        return None
    observed = 0.0
    try:
        with _locked_state() as state:
            if state:
                data, _save = state
                entry = (data.get("commands") or {}).get(_command_key(real_base, argv))
                if isinstance(entry, dict):
                    observed = float(entry.get("duration_seconds") or 0.0)
    except Exception:
        observed = 0.0
    if duration_seconds is not None:
        observed = max(observed, float(duration_seconds or 0.0))
    return observed if observed >= SLOW_SECONDS else None


# --- Semantic Verify Cache Reuse (v5.25) ---
_C_LIKE_EXTS = frozenset({
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".go", ".rs", ".java", ".kt", ".swift",
    ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".php", ".scala", ".dart",
})
# Comments that change what a compiler, type checker, linter or runner does.
_TOOL_COMMENT_RE = re.compile(r"@\w|go:|\+build|eslint|noqa|nolint|type:|pragma|ruff:|mypy:|pylint|istanbul|c8 |///")
# A string is kept whole. A comment only counts after a blank or punctuation that
# ends code, so a regex such as /a\\// is never taken for one.
_C_TOKEN_RE = re.compile(
    r"""("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)"""
    r"""|(?:(?<=[\s;{}(),])|^)(//[^\n]*|/\*.*?\*/)""",
    re.DOTALL | re.MULTILINE,
)


def _drop_plain_comment(match: "re.Match[str]") -> str:
    comment = match.group(2)
    if comment is None or _TOOL_COMMENT_RE.search(comment):
        return match.group(0)
    return "\n" if "\n" in comment else " "


def ast_digest(path: str, content: str) -> str:
    """Compute a comment/docstring/whitespace-insensitive semantic digest.

    - For Python (`.py`): `ast.dump` after stripping module/class/function
      docstrings (so comment/docstring/formatting-only edits preserve the
      exact same digest and reuse a prior PASS verdict).
    - For JS/TS/Go/Rust/Java/C-like: strips `//` and `/* ... */` comments
      outside string literals, indentation and blank lines. Comments a tool
      reads (`@ts-ignore`, `//go:build`, `eslint-...`) count as code, and so do
      `# type:`/`noqa` comments and doctests in Python.
    - For anything else (YAML, JSON, shell, ...): the text itself.
    - For docs/markdown/text (`.md`, `.mdx`, `.txt`, `.rst`): returns a
      constant sentinel `'doc_only'` so doc edits never invalidate code tests.
    """
    ext = os.path.splitext(str(path or ""))[1].lower()
    if ext in (".md", ".mdx", ".txt", ".rst", ".adoc"):
        return "doc_only"
    text = str(content or "")
    if ext == ".py":
        try:
            import ast as _ast
            import warnings as _warnings
            with _warnings.catch_warnings():
                _warnings.simplefilter("ignore", SyntaxWarning)
                tree = _ast.parse(text)
            read_by_tools = [line for line in text.splitlines()
                             if "#" in line and _TOOL_COMMENT_RE.search(line)]
            for node in _ast.walk(tree):
                if isinstance(node, (_ast.Module, _ast.ClassDef, _ast.FunctionDef, _ast.AsyncFunctionDef)):
                    body = getattr(node, "body", None)
                    if (
                        isinstance(body, list)
                        and body
                        and isinstance(body[0], _ast.Expr)
                        and isinstance(body[0].value, _ast.Constant)
                        and isinstance(body[0].value.value, str)
                        and ">>>" not in body[0].value.value  # a doctest is code
                    ):
                        node.body = body[1:] or [_ast.Pass()]
            dumped = "\n".join([_ast.dump(tree, include_attributes=False), *read_by_tools])
            return hashlib.sha256(dumped.encode("utf-8", "replace")).hexdigest()[:24]
        except Exception:
            return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:24]
    if ext in _C_LIKE_EXTS:
        text = _C_TOKEN_RE.sub(_drop_plain_comment, text)
        text = "\n".join(line.strip() for line in text.split("\n") if line.strip())
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:24]


def is_semantically_unchanged(path: str, before_text: str, after_text: str) -> bool:
    """True when an edit only changed comments, docstrings, whitespace, or docs."""
    if before_text == after_text:
        return True
    ext = os.path.splitext(str(path or ""))[1].lower()
    if ext in (".md", ".mdx", ".txt", ".rst", ".adoc"):
        return True
    return ast_digest(path, before_text) == ast_digest(path, after_text)


def lookup_semantic(
    real_base: str,
    argv: List[str],
    changed_pairs: List[Any],
    stamp: str = "",
    new_stamp: str = "",
) -> Optional[Dict[str, Any]]:
    """Return prior PASS verdict for `(real_base, argv)` if ALL changed files are semantically unchanged.

    ``stamp`` is the tree right before this edit: it must be the tree that passed.
    ``new_stamp`` (the tree now) takes its place on a hit, so the next such edit hits too.
    """
    if not enabled() or not argv or not changed_pairs:
        return None
    if not all(is_semantically_unchanged(p, b, a) for p, b, a in changed_pairs):
        return None
    with _locked_state() as state:
        if not state:
            return None
        data, save = state
        cmd_k = _command_key(real_base, argv)
        cmd_entry = (data.get("passed_commands") or {}).get(cmd_k)
        if not isinstance(cmd_entry, dict) or str(cmd_entry.get("stamp") or "") != stamp:
            return None
        age = time.time() - float(cmd_entry.get("ts") or 0)
        if TTL_SECONDS <= 0 or age >= TTL_SECONDS:
            return None
        if new_stamp:
            cmd_entry["stamp"] = new_stamp
            save()
        return {
            "age_seconds": int(max(0, age)),
            "duration_seconds": round(float(cmd_entry.get("duration_seconds") or 0.0), 2),
            "reason": "ast_unchanged",
        }
