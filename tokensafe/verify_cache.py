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
* a digest of the graph's ``(mtime, size)`` manifest for the rest of the tree,
  when a graph is warm — cheap, and it catches "another file changed too".

The reuse is never silent: the caller gets ``reused: True`` with ``age_seconds``
and the measured ``duration_seconds``, so "passed" cannot be read as "just ran".

Off with ``TOKENSAFE_VERIFY_CACHE=0``; TTL 10 minutes.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import hashlib
import json
import os
import time
from typing import Any, Dict, List, Optional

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


def tree_stamp(root: str) -> str:
    """Digest of the graph's (mtime, size) manifest, or '' when no graph is warm."""
    try:
        from tokensafe.graph_engine import GraphEngine

        graph = GraphEngine.get_cached(root)
        stats = getattr(graph, "file_stats", None) if graph is not None else None
        if not isinstance(stats, dict) or not stats:
            return ""
        digest = hashlib.sha256()
        for rel in sorted(stats):
            entry = stats[rel]
            try:
                mtime, size = entry[0], entry[1]
            except Exception as _ts_exc:
                _ts_record_swallowed('verify_cache', _ts_exc)
                continue
            digest.update(f"{rel}\x00{mtime}\x00{size}\n".encode("utf-8", errors="replace"))
        return digest.hexdigest()[:24]
    except Exception:
        return ""


def key_for(real_base: str, argv: List[str], applied_files_info: List[Dict[str, Any]]) -> str:
    """Verdict key: command + edited file hashes + tree digest."""
    files = []
    for info in applied_files_info or []:
        if not isinstance(info, dict):
            continue
        files.append((str(info.get("path") or ""), str(info.get("version") or "")))
    files.sort()
    payload = "\x00".join(
        [
            _command_key(real_base, argv),
            tree_stamp(real_base),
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


def store(key: Optional[str], duration_seconds: float, *, real_base: str = "", argv: Optional[List[str]] = None) -> None:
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
                "ts": now, "duration_seconds": dur,
            }
        save()


def note_command(real_base: str, argv: List[str], duration_seconds: float, *, passed: bool = False) -> None:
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
            data.setdefault("passed_commands", {})[ck] = {"ts": now, "duration_seconds": dur}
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
def ast_digest(path: str, content: str) -> str:
    """Compute a comment/docstring/whitespace-insensitive semantic digest.

    - For Python (`.py`): `ast.dump` after stripping module/class/function
      docstrings (so comment/docstring/formatting-only edits preserve the
      exact same digest and reuse a prior PASS verdict).
    - For JS/TS/Go/Rust/Java/C-like: strips `//` and `/* ... */` comments and
      collapses whitespace runs.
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
            for node in _ast.walk(tree):
                if isinstance(node, (_ast.Module, _ast.ClassDef, _ast.FunctionDef, _ast.AsyncFunctionDef)):
                    body = getattr(node, "body", None)
                    if (
                        isinstance(body, list)
                        and body
                        and isinstance(body[0], _ast.Expr)
                        and isinstance(body[0].value, _ast.Constant)
                        and isinstance(body[0].value.value, str)
                    ):
                        node.body = body[1:] or [_ast.Pass()]
            dumped = _ast.dump(tree, include_attributes=False)
            return hashlib.sha256(dumped.encode("utf-8", "replace")).hexdigest()[:24]
        except Exception:
            return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:24]
    import re as _re
    stripped = _re.sub(r"/\*.*?\*/", "", text, flags=_re.DOTALL)
    stripped = _re.sub(r"//[^\n]*", "", stripped)
    stripped = " ".join(stripped.split())
    return hashlib.sha256(stripped.encode("utf-8", "replace")).hexdigest()[:24]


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
) -> Optional[Dict[str, Any]]:
    """Return prior PASS verdict for `(real_base, argv)` if ALL changed files are semantically unchanged."""
    if not enabled() or not argv or not changed_pairs:
        return None
    if not all(is_semantically_unchanged(p, b, a) for p, b, a in changed_pairs):
        return None
    with _locked_state() as state:
        if not state:
            return None
        data, _save = state
        cmd_k = _command_key(real_base, argv)
        cmd_entry = (data.get("passed_commands") or {}).get(cmd_k)
        if not isinstance(cmd_entry, dict):
            return None
        age = time.time() - float(cmd_entry.get("ts") or 0)
        if TTL_SECONDS <= 0 or age >= TTL_SECONDS:
            return None
        return {
            "age_seconds": int(max(0, age)),
            "duration_seconds": round(float(cmd_entry.get("duration_seconds") or 0.0), 2),
            "reason": "ast_unchanged",
        }
