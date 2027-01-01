"""
TokenSafe Batch Search Engine (v3.5.0).

Executes up to 20 heterogeneous code, path, and read-only git searches
concurrently in one MCP call, cutting round-trip LLM turns and avoiding
per-command remote safety evaluation overheads.

Supported query types:
- 'text': literal substring search.
- 'regex': regular expression pattern matching.
- 'glob': file name and path pattern matching.
- 'fuzzy': case-insensitive fuzzy path and symbol search.
- 'git': read-only git queries (status, diff, log, show, branch, rev-parse,
  ls-files, blame, shortlog, describe, tag) with writing/escaping flags blocked.

`path` may point to a directory or to a single file. A missing path, an
uncompilable regex, and an unknown `file_type` are reported as per-query
errors instead of silent zero-hit results.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import base64
import json
import os
import re
import stat
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Dict, Any, Iterator, List, Optional, Tuple

from tokensafe import regex_guard
from tokensafe.scoped_search import (
    ScopedSearch, IGNORED_DIRS, IGNORED_EXTENSIONS, CODE_EXTENSIONS, ALLOWED_DOT_DIRS,
)
from tokensafe.globmatch import GlobPatternError, compile_patterns, matches_any, split_path_glob, validate as validate_glob
from tokensafe.format_parsers.ansi import strip_ansi

MAX_BATCH_QUERIES = 20
MAX_OUTPUT_CHARS = 8000
DEFAULT_QUERY_RESULTS = 25


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return value if value > 0 else default


# Wall-clock budget for one whole batch. It sits strictly below the MCP
# transport's 6.5 s `scoped_search` ceiling (5.0 s + 0.5 s grace = 5.5 s) so
# workers always return partial results instead of being abandoned by the watchdog.
BATCH_DEADLINE_SECONDS = _env_float("TOKENSAFE_BATCH_SEARCH_BUDGET", 5.0)
# Extra time the batch waits for workers that already passed the deadline to
# notice it and hand back what they found.
_DEADLINE_GRACE_SECONDS = 0.5
# Pure-Python fallback caps (ripgrep has its own native limits).
FALLBACK_MAX_FILE_BYTES = 1024 * 1024
FALLBACK_MAX_TOTAL_BYTES = 32 * 1024 * 1024
FALLBACK_MAX_FILES = 5000
_BINARY_PROBE_BYTES = 8192


class SearchBudget:
    """Shared wall-clock deadline that every search worker checks cooperatively.

    Python threads cannot be killed, so a timeout only helps when the workers
    themselves stop: they poll `expired()` between files (and between lines of
    a long file) and return what they have so far.
    """

    def __init__(self, seconds: float):
        self.deadline = time.monotonic() + max(0.0, float(seconds))
        self._cancelled = threading.Event()
        # The tools/call that owns this search (None outside the MCP server). Its
        # cancellation or timeout reaches the worker threads through `expired()`,
        # which they already poll between files.
        from tokensafe.call_context import current
        self._call = current()
        if self._call is not None and self._call.deadline is not None:
            self.deadline = min(self.deadline, self._call.deadline)

    def cancel(self) -> None:
        self._cancelled.set()

    def expired(self) -> bool:
        if self._cancelled.is_set():
            return True
        if self._call is not None and self._call.cancelled:
            self._cancelled.set()
            return True
        if time.monotonic() >= self.deadline:
            self._cancelled.set()
            return True
        return False

    def remaining(self) -> float:
        if self._cancelled.is_set():
            return 0.0
        return max(0.0, self.deadline - time.monotonic())

ALLOWED_GIT_COMMANDS = {
    "status", "diff", "log", "show", "branch", "rev-parse",
    "ls-files", "blame", "shortlog", "describe", "tag"
}

HARDENED_GIT_BASE_ARGS = [
    "--no-optional-locks",
    "-c", "core.fsmonitor=false",
    "-c", "core.quotePath=false",
    "-c", "diff.external=",
    "-c", "gpg.program=false",
    "--no-pager",
]

# Subcommands that support --no-textconv (a per-command option, not a global one)
_TEXTCONV_SUBCOMMANDS = frozenset({"diff", "log", "show", "blame"})


# Real git long options that happen to be prefixes of a blocked one. git's
# parse-options takes an exact match over an abbreviation, so these stay legal.
_EXACT_SAFE_GIT_LONG_OPTIONS = frozenset({"--text"})


def _abbreviates_blocked_git_option(tok: str, blocked: Tuple[str, ...]) -> bool:
    """True when `tok` is an abbreviation git would expand to a blocked long option.

    git accepts any unambiguous prefix of a long option, so `--cont /etc/hosts`
    means `--contents /etc/hosts` and the exact-match block list missed it.
    """
    if not tok.startswith("--") or len(tok) <= 2:
        return False
    name = tok.split("=", 1)[0].lower()
    if name in _EXACT_SAFE_GIT_LONG_OPTIONS:
        return False
    return any(p.startswith("--") and p != name and p.startswith(name) for p in blocked)


def _is_git_command_safe(args_str: str) -> Tuple[bool, str, List[str]]:
    """Checks if git command is strictly read-only and returns tokens."""
    tokens = [t for t in re.split(r"\s+", args_str.strip()) if t]
    if not tokens:
        return False, "Empty git command.", []
    subcmd = tokens[0].lower()
    if subcmd.startswith("git"):
        tokens = tokens[1:]
        if not tokens:
            return False, "Empty git command.", []
        subcmd = tokens[0].lower()

    if subcmd not in ALLOWED_GIT_COMMANDS:
        return False, f"Git subcommand '{subcmd}' is not in the read-only allowlist ({', '.join(sorted(ALLOWED_GIT_COMMANDS))}).", []

    # Block destructive, config-overriding, escaping, or helper-executing options.
    # --no-index/--contents/--pathspec-from-file read arbitrary files outside the
    # workspace root the MCP handler confines sub-queries to; --textconv runs
    # repo-configured helpers, so it is blocked and --no-textconv is forced below.
    _BLOCKED_GIT_PREFIXES = (
        "-c", "-C", "--git-dir", "--work-tree", "--exec-path", "--output",
        "--ext-diff", "--exec", "--no-index", "--contents", "--pathspec-from-file",
        "--textconv",
    )
    _READ_ONLY_BRANCH_TAG_FLAGS = {
        "-l", "--list", "-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose",
        "--show-current", "--contains", "--no-contains", "--merged", "--no-merged",
        "--sort", "--format", "--points-at", "--color", "--no-color", "--abbrev",
    }
    for idx, tok in enumerate(tokens[1:], start=1):
        low_tok = tok.lower()
        if tok in ("--delete", "-d", "-D", "-m", "-M", "--hard", "--reset", "--force", "-f", "--interactive", "-i"):
            return False, f"Destructive flag '{tok}' is disallowed in batch_search.", []
        if any(tok == p or tok.startswith(p + "=") for p in _BLOCKED_GIT_PREFIXES):
            return False, f"Git flag '{tok}' is disallowed in batch_search.", []
        if _abbreviates_blocked_git_option(tok, _BLOCKED_GIT_PREFIXES):
            return False, f"Git flag '{tok}' abbreviates a disallowed option in batch_search.", []
        if subcmd in ("branch", "tag") and not tok.startswith("-"):
            prev = tokens[idx - 1]
            if prev not in ("--contains", "--no-contains", "--merged", "--no-merged", "--sort", "--format", "--points-at", "-l", "--list"):
                return False, f"Positional argument '{tok}' with git {subcmd} is disallowed (read-only flags only).", []
        elif subcmd in ("branch", "tag") and tok.startswith("-") and tok.split("=", 1)[0] not in _READ_ONLY_BRANCH_TAG_FLAGS:
            return False, f"Flag '{tok}' with git {subcmd} is not in read-only list.", []

    return True, "", tokens


def _run_git_query(
    pattern: str,
    cwd: str,
    timeout_sec: float = 5,
    max_results: int = 50,
    budget: Optional[SearchBudget] = None,
) -> Dict[str, Any]:
    """Runs a read-only git query."""
    is_safe, err_msg, tokens = _is_git_command_safe(pattern)
    if not is_safe:
        return {"error": err_msg, "matches": [], "count": 0}
    if budget is not None:
        if budget.expired():
            return {"error": "batch search deadline reached before this git query ran",
                    "matches": [], "count": 0, "partial": True, "stopped_reason": "time_budget"}
        timeout_sec = max(0.5, min(float(timeout_sec), budget.remaining()))

    git_bin = shutil.which("git")
    if not git_bin:
        return {"error": "git executable not found in PATH", "matches": [], "count": 0}

    # --no-textconv is a per-subcommand option (diff/log/show/blame), so it must
    # follow the subcommand, not sit in the global option block.
    if tokens and tokens[0].lower() in _TEXTCONV_SUBCOMMANDS:
        cmd = [git_bin, *HARDENED_GIT_BASE_ARGS, tokens[0], "--no-textconv", *tokens[1:]]
    else:
        cmd = [git_bin, *HARDENED_GIT_BASE_ARGS, *tokens]

    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_PAGER"] = "cat"
    # Never let git consume the MCP server's own stdin (rev-parse --parseopt blocks on it).
    stdin_devnull = subprocess.DEVNULL

    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            stdin=stdin_devnull,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_sec,
            env=env
        )
        if proc.returncode != 0:
            err = proc.stderr.strip() or f"git exited with code {proc.returncode}"
            return {"error": err, "matches": [], "count": 0}

        raw_out = strip_ansi(proc.stdout or "").strip()
        lines = [l for l in raw_out.splitlines() if l.strip()]
        limited = lines[:max_results]
        return {
            "matches": limited,
            # count is the true number of matching lines; matches may be truncated.
            "count": len(lines),
            "truncated": len(lines) > len(limited),
            "raw": "\n".join(limited),
        }
    except subprocess.TimeoutExpired:
        return {"error": f"git query timed out after {timeout_sec:.1f}s", "matches": [], "count": 0}
    except Exception as e:
        return {"error": f"git execution error: {e}", "matches": [], "count": 0}


def _rg_json_text(field: Any) -> Optional[str]:
    """Decodes a ripgrep JSON `{"text": ...}` / `{"bytes": base64}` value."""
    if not isinstance(field, dict):
        return None
    if isinstance(field.get("text"), str):
        return field["text"]
    raw = field.get("bytes")
    if isinstance(raw, str):
        try:
            return base64.b64decode(raw).decode("utf-8", errors="replace")
        except Exception:
            return None
    return None


_RG_EXCLUDED_DIRS = (
    "node_modules", ".git", "dist", "build", ".venv", "__pycache__",
    ".cache", ".npm", ".bun", ".rustup", ".cargo", ".local",
    ".gemini", ".system_generated",
)


def _rg_exclude_args(path_filter: Optional[str]) -> List[str]:
    """`--glob` excludes for heavy directories and secrets.

    `!node_modules/**` is anchored to the working directory, so a nested
    `packages/app/node_modules` was searched; `**/` matches every depth. A
    directory the caller names in `path` is not excluded from its own search.
    """
    named = set(str(path_filter or "").replace("\\", "/").split("/"))
    args: List[str] = []
    for d in _RG_EXCLUDED_DIRS:
        if d not in named:
            args.extend(["--glob", f"!**/{d}/**"])
    for pat in (".env", ".env.*", "*.pem", "*.key"):
        args.extend(["--glob", f"!{pat}"])
    return args


def _rg_target(path_filter: Optional[str], cwd: str) -> str:
    """Search target relative to ``cwd``: rg matches `--glob src/*.ts` against
    that spelling, and an absolute one through a symlink (`/tmp`) never fits."""
    return _display_path(os.path.join(cwd, str(path_filter or ".")), cwd)


def _display_path(full_path: str, cwd: str) -> str:
    """Root-relative path; absolute for a file outside the root, which a chain
    of `../` would leave the caller to work out."""
    rel = os.path.relpath(full_path, cwd)
    return full_path if rel.split(os.sep, 1)[0] == ".." else rel


def _hit_text(line: str, found: str, width: int = 180) -> str:
    """The trimmed line, windowed so that a long line still shows its match."""
    text = line.strip()
    if len(text) <= width:
        return text
    at = text.find(found) if found else -1
    if at < 0 or at + len(found) <= width:
        return text[:width]
    start = max(0, at - width // 3)
    return "..." + text[start:start + width]


def _parse_rg_json(
    stdout: Any,
    cwd: str,
    scope: str = "all",
    max_results: int = 25,
) -> List[Dict[str, Any]]:
    """Parses `rg --json` output into match dicts.

    The JSON stream carries the path, the line number and the line text as
    separate fields, so a colon in the matched text (`10:30:45`) or in the path
    (`C:\\repo`, `a:b.txt`) can no longer shift the path/line/text split the
    way the old `^(.*):(\\d+):(.*)$` text parse did. A truncated stream (rg was
    killed at the deadline) simply ends: its incomplete last line is skipped.
    """
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", errors="replace")
    scope_all = str(scope or "all").lower() in ("", "all")
    matches: List[Dict[str, Any]] = []
    for raw_line in (stdout or "").splitlines():
        if len(matches) >= max_results:
            break
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            event = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "match":
            continue
        data = event.get("data") or {}
        raw_file = _rg_json_text(data.get("path"))
        if not raw_file:
            continue
        try:
            l_num = int(data.get("line_number") or 0)
        except (TypeError, ValueError):
            l_num = 0
        text = _rg_json_text(data.get("lines")) or ""
        abs_file = raw_file if os.path.isabs(raw_file) else os.path.join(cwd, raw_file)
        f_path = _display_path(abs_file, cwd)
        # ripgrep has no notion of TokenSafe scopes: apply the same matcher
        # the Python fallback uses so results do not change with rg presence.
        if not scope_all:
            try:
                if not ScopedSearch.is_match_file(f_path, f_path, str(scope).lower()):
                    continue
            except Exception as _ts_exc:
                _ts_record_swallowed('batch_search', _ts_exc)
        subs = _rg_submatch_texts(data)
        matches.append({"file": f_path, "line": l_num, "content": _hit_text(text, subs[0] if subs else "")})
    return matches


def _run_rg_query(
    pattern: str,
    cwd: str,
    path_filter: Optional[str] = None,
    is_regex: bool = False,
    case_sensitive: bool = False,
    file_type: Optional[str] = None,
    glob_filter: Optional[str] = None,
    max_results: int = 25,
    scope: str = "all",
    budget: Optional[SearchBudget] = None,
    stats: Optional[Dict[str, Any]] = None,
) -> Optional[List[Dict[str, Any]]]:
    """Attempts fast search via ripgrep if available.

    Returns None when ripgrep is missing or failed, so the caller falls back to
    the pure-Python search. A ripgrep run cut by the deadline returns the
    matches it streamed before it was killed and reports `time_budget` in
    `stats` instead of restarting the whole search in Python.
    """
    rg_bin = shutil.which("rg")
    if not rg_bin:
        return None

    stats = stats if stats is not None else {}
    timeout = 5.0
    if budget is not None:
        if budget.expired():
            stats["stopped_reason"] = "time_budget"
            return []
        timeout = max(0.1, min(timeout, budget.remaining()))

    # --json reports every path even for a single-file target and keeps the
    # path, line number and text in separate fields (see _parse_rg_json).
    cmd = [rg_bin, "--json", "--color=never", "--max-count", str(max_results)]
    if not is_regex:
        cmd.append("--fixed-strings")
    if not case_sensitive:
        cmd.append("--ignore-case")
    else:
        cmd.append("--case-sensitive")

    if file_type:
        cmd.extend(["--type", file_type])
    if glob_filter:
        cmd.extend(["--glob", glob_filter])

    # Hidden dirs are where CI/deploy configs live (.github/workflows). The
    # Python walker allowlists the safe ones; rg needs --hidden plus explicit
    # excludes for secrets and heavy caches.
    cmd.append("--hidden")
    cmd.extend(_rg_exclude_args(path_filter))

    cmd.extend(["--", pattern, _rg_target(path_filter, cwd)])

    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        stats["stopped_reason"] = "time_budget"
        return _parse_rg_json(exc.stdout or exc.output or "", cwd, scope, max_results)
    except Exception:
        return None

    try:
        err_text = (proc.stderr or "").strip()
        # rg exits 1 for "no matches" (not an error) and 2 for real failures.
        if proc.returncode not in (0, 1) and err_text:
            raise RuntimeError(f"ripgrep failed: {err_text.splitlines()[0]}")
        matches = _parse_rg_json(proc.stdout, cwd, scope, max_results)
        if len(matches) >= max_results:
            stats["stopped_reason"] = "max_results"
        return matches
    except Exception:
        return None


def _rg_submatch_texts(data: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for sub in data.get("submatches") or []:
        if isinstance(sub, dict):
            text = _rg_json_text(sub.get("match"))
            if text:
                out.append(text)
    return out


def _run_rg_text_group(
    patterns: List[str],
    cwd: str,
    path_filter: Optional[str] = None,
    case_sensitive: bool = False,
    file_type: Optional[str] = None,
    glob_filter: Optional[str] = None,
    max_results: Optional[List[int]] = None,
    scope: str = "all",
    budget: Optional[SearchBudget] = None,
) -> Optional[List[Tuple[List[Dict[str, Any]], Dict[str, Any]]]]:
    """Runs several literal-text queries that share every option in ONE rg pass.

    A batch of 20 text queries used to start 20 rg processes, each walking the
    same tree. Here rg gets every pattern (`-e`) and streams JSON matches;
    each matching line is attributed to every query whose literal occurs in it
    (case-folded like `--ignore-case`, or exactly), and rg is stopped as soon
    as every query has its `max_results`. There is no `--max-count`: one
    shared per-file cap would let a frequent pattern starve the others.

    Returns one (matches, stats) pair per pattern, or None when rg is missing
    or failed (callers then run each query on its own).
    """
    rg_bin = shutil.which("rg")
    if not rg_bin or not patterns:
        return None
    caps = list(max_results or [DEFAULT_QUERY_RESULTS] * len(patterns))
    results: List[List[Dict[str, Any]]] = [[] for _ in patterns]
    stats: List[Dict[str, Any]] = [{} for _ in patterns]

    timeout = 5.0
    if budget is not None:
        if budget.expired():
            return [([], {"stopped_reason": "time_budget"}) for _ in patterns]
        timeout = max(0.1, min(timeout, budget.remaining()))

    cmd = [rg_bin, "--json", "--color=never", "--fixed-strings"]
    cmd.append("--case-sensitive" if case_sensitive else "--ignore-case")
    if file_type:
        cmd.extend(["--type", file_type])
    if glob_filter:
        cmd.extend(["--glob", glob_filter])
    cmd.append("--hidden")
    cmd.extend(_rg_exclude_args(path_filter))
    for pat in patterns:
        cmd.extend(["-e", pat])
    cmd.extend(["--", _rg_target(path_filter, cwd)])

    needles = patterns if case_sensitive else [p.lower() for p in patterns]
    scope_all = str(scope or "all").lower() in ("", "all")
    killed = {"deadline": False, "done": False}

    import tempfile
    try:
        err_file = tempfile.TemporaryFile()
        proc = subprocess.Popen(
            cmd, cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=err_file,
        )
    except Exception:
        return None

    def _on_deadline() -> None:
        killed["deadline"] = True
        try:
            proc.kill()
        except Exception as _ts_exc:
            _ts_record_swallowed('batch_search', _ts_exc)

    timer = threading.Timer(timeout, _on_deadline)
    timer.daemon = True
    timer.start()
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            if all(len(r) >= c for r, c in zip(results, caps)):
                killed["done"] = True
                break
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("type") != "match":
                continue
            data = event.get("data") or {}
            raw_file = _rg_json_text(data.get("path"))
            if not raw_file:
                continue
            try:
                l_num = int(data.get("line_number") or 0)
            except (TypeError, ValueError):
                l_num = 0
            text = _rg_json_text(data.get("lines")) or ""
            abs_file = raw_file if os.path.isabs(raw_file) else os.path.join(cwd, raw_file)
            f_path = _display_path(abs_file, cwd)
            if not scope_all:
                try:
                    if not ScopedSearch.is_match_file(f_path, f_path, str(scope).lower()):
                        continue
                except Exception as _ts_exc:
                    _ts_record_swallowed('batch_search', _ts_exc)
            hay = text if case_sensitive else text.lower()
            raw_subs = _rg_submatch_texts(data)
            subs = raw_subs if case_sensitive else [x.lower() for x in raw_subs]
            entry = {"file": f_path, "line": l_num}
            for i, needle in enumerate(needles):
                if len(results[i]) >= caps[i]:
                    continue
                if needle in hay or needle in subs:
                    shown = next((r for r, s in zip(raw_subs, subs) if needle in s), "")
                    results[i].append({**entry, "content": _hit_text(text, shown)})
    except Exception:
        try:
            proc.kill()
        except Exception as _ts_exc:
            _ts_record_swallowed('batch_search', _ts_exc)
        timer.cancel()
        try:
            err_file.close()
        except Exception as _ts_exc:
            _ts_record_swallowed('batch_search', _ts_exc)
        return None
    finally:
        if killed["done"]:
            try:
                proc.kill()
            except Exception:
                pass
        timer.cancel()
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass
        try:
            proc.stdout.close()  # type: ignore[union-attr]
        except Exception:
            pass

    err_text = ""
    try:
        if not killed["deadline"] and not killed["done"]:
            err_file.seek(0)
            err_text = err_file.read().decode("utf-8", errors="replace").strip()
    except Exception:
        err_text = ""
    finally:
        try:
            err_file.close()
        except Exception:
            pass
    if err_text and proc.returncode not in (0, 1):
        return None

    for i, cap in enumerate(caps):
        if len(results[i]) >= cap:
            stats[i]["stopped_reason"] = "max_results"
        elif killed["deadline"]:
            stats[i]["stopped_reason"] = "time_budget"
    return list(zip(results, stats))


def _rg_group_key(query_dict: Any, cwd: str) -> Optional[Tuple[Any, ...]]:
    """Grouping key for queries one rg pass can answer, or None.

    Only literal `text` queries qualify (a match's attribution to a regex
    would need Rust-regex semantics in Python); they must share path, case,
    file type, glob and scope, and have a pattern rg accepts as one line.
    """
    if not isinstance(query_dict, dict):
        return None
    q_type = str(query_dict.get("type") or "text").lower().strip()
    if q_type != "text":
        return None
    pattern = str(query_dict.get("pattern") or query_dict.get("query") or "").strip()
    if not pattern or "\n" in pattern or "\r" in pattern:
        return None
    path_filter = query_dict.get("path")
    if path_filter and not os.path.exists(os.path.normpath(os.path.join(cwd, str(path_filter)))):
        return None
    try:
        int(query_dict.get("max_results") or DEFAULT_QUERY_RESULTS)
    except (TypeError, ValueError):
        return None
    raw_scope = str(query_dict.get("scope") or "all")
    q_scope = raw_scope.lower()
    if (
        (not path_filter or str(path_filter) in ("", "."))
        and q_scope not in ("", "all", "code", "config", "ext", "subfolder")
        and "*" not in q_scope and "?" not in q_scope
        and (q_scope in (".", "./") or "/" in q_scope or "\\" in q_scope or not q_scope.startswith("."))
        and f".{q_scope}" not in CODE_EXTENSIONS
        and os.path.isdir(os.path.normpath(os.path.join(cwd, raw_scope)))
    ):
        path_filter = raw_scope
        q_scope = "all"
    return (
        str(path_filter or ""),
        bool(query_dict.get("case_sensitive")),
        str(query_dict.get("file_type") or ""),
        str(query_dict.get("glob") or ""),
        q_scope,
    )


def _iter_search_files(
    search_root: str,
    cwd: str,
    budget: Optional[SearchBudget] = None,
) -> Iterator[Tuple[str, str]]:
    """Yields (full_path, rel_path) for an explicit file target or a directory tree.

    Stops early once `budget` expires; callers check `budget.expired()` to tell
    a finished walk from a cut one.
    """
    if os.path.isfile(search_root):
        yield search_root, _display_path(search_root, cwd)
        return
    for root, dirs, files in os.walk(search_root):
        if budget is not None and budget.expired():
            return
        _in_claude = os.path.basename(root) == ".claude"
        # Sorted: a search cut by its budget covers the same files on every run.
        dirs[:] = [
            d for d in sorted(dirs)
            if d not in IGNORED_DIRS
            and (not d.startswith(".") or d in ALLOWED_DOT_DIRS)
            and not (_in_claude and d == "worktrees")
        ]
        for f in sorted(files):
            if budget is not None and budget.expired():
                return
            # Secrets stay invisible even when the dot-dir allowlist lets the
            # walker into .github/.claude. `.env.example` remains searchable.
            if f == ".env" or (f.startswith(".env.") and f != ".env.example") or f.endswith((".pem", ".key")):
                continue
            full_path = os.path.join(root, f)
            yield full_path, _display_path(full_path, cwd)


def _read_regular_file(full_path: str, limit: int) -> Optional[Tuple[bytes, bool]]:
    """Reads at most `limit` bytes of a regular file; None for anything else.

    FIFOs, sockets and devices are rejected by `stat` before any `open`: opening
    a FIFO for reading blocks until a writer appears, and a device such as
    /dev/zero never ends. The descriptor is opened non-blocking and re-checked
    with `fstat`, so a path swapped for a FIFO after the `stat` still cannot hang.
    Returns (data, cut) where `cut` says the file was longer than `limit`.
    """
    try:
        if not stat.S_ISREG(os.stat(full_path).st_mode):
            return None
    except OSError:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(full_path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks: List[bytes] = []
        remaining = limit + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > limit:
        return data[:limit], True
    return data, False


# Approximation of ripgrep's --type map for the pure-Python fallback, so the
# file_type filter is not silently ignored when rg is unavailable.
FILE_TYPE_EXTENSIONS = {
    "typescript": {".ts", ".tsx", ".mts", ".cts"},
    "ts": {".ts", ".tsx", ".mts", ".cts"},
    "javascript": {".js", ".jsx", ".mjs", ".cjs"},
    "js": {".js", ".jsx", ".mjs", ".cjs"},
    "python": {".py", ".pyi"},
    "py": {".py", ".pyi"},
    "rust": {".rs"},
    "go": {".go"},
    "java": {".java"},
    "ruby": {".rb"},
    "php": {".php"},
    "c": {".c", ".h"},
    "cpp": {".cpp", ".cc", ".cxx", ".hpp", ".hh"},
    "csharp": {".cs"},
    "markdown": {".md", ".markdown"},
    "md": {".md", ".markdown"},
    "json": {".json"},
    "yaml": {".yaml", ".yml"},
    "toml": {".toml"},
    "html": {".html", ".htm"},
    "css": {".css", ".scss", ".sass", ".less"},
    "sql": {".sql"},
    "shell": {".sh", ".bash", ".zsh"},
    "swift": {".swift"},
    "kotlin": {".kt", ".kts"},
}


def _run_python_text_search(
    pattern: str,
    cwd: str,
    path_filter: Optional[str] = None,
    is_regex: bool = False,
    case_sensitive: bool = False,
    scope: str = "all",
    glob_filter: Optional[str] = None,
    file_type: Optional[str] = None,
    max_results: int = 25,
    budget: Optional[SearchBudget] = None,
    stats: Optional[Dict[str, Any]] = None,
    max_file_bytes: int = FALLBACK_MAX_FILE_BYTES,
    max_total_bytes: int = FALLBACK_MAX_TOTAL_BYTES,
    max_files: int = FALLBACK_MAX_FILES,
) -> List[Dict[str, Any]]:
    """Pure Python search fallback. Raises ValueError for an unusable regex or file_type.

    Bounded like ripgrep would be: only regular files are read (never FIFOs,
    sockets or devices), each file is read up to `max_file_bytes`, the walk
    stops after `max_files` files or `max_total_bytes`, and the shared `budget`
    deadline is checked between files and every few thousand lines. `stats`,
    when given, receives scanned_files, bytes_scanned, files_cut (files longer
    than the per-file cap) and stopped_reason (complete, max_results,
    time_budget, file_budget or byte_budget).
    """
    stats = stats if stats is not None else {}
    stats.update({"scanned_files": 0, "bytes_scanned": 0, "files_cut": 0, "stopped_reason": "complete"})
    search_root = os.path.normpath(os.path.join(cwd, path_filter)) if path_filter else cwd
    if not os.path.exists(search_root):
        return []

    type_exts = None
    if file_type:
        type_exts = FILE_TYPE_EXTENSIONS.get(str(file_type).lower().lstrip("."))
        if type_exts is None:
            raise ValueError(
                f"unsupported file_type '{file_type}' (known: {', '.join(sorted(FILE_TYPE_EXTENSIONS))})"
            )

    regex = None
    if is_regex:
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            regex = regex_guard.compile_guarded(pattern, flags, budget.remaining() if budget is not None else 5.0)
        except re.error as e:
            # Never degrade to a literal search: that silently returns bogus hits.
            raise ValueError(f"invalid regular expression: {e}")

    matches: List[Dict[str, Any]] = []
    reading = ""
    try:
        target_lower = pattern if case_sensitive else pattern.lower()
        explicit_file = os.path.isfile(search_root)
        scope_all = str(scope or "all").lower() in ("", "all")
        glob_patterns = compile_patterns(glob_filter) if glob_filter else None
        # ripgrep honours .gitignore natively; the answer must not depend on it
        # being installed. A file or ignored folder named in `path` is still read.
        ignored: set = set()
        if not explicit_file:
            left = budget.remaining() if budget is not None else 1.0
            if left > 0.3:
                ignored = ScopedSearch._gitignored(search_root, timeout=min(1.0, left / 2))

        for full_path, rel_p in _iter_search_files(search_root, cwd, budget):
            if ignored and ScopedSearch._is_gitignored(
                os.path.relpath(full_path, search_root).replace("\\", "/"), ignored
            ):
                continue
            # An explicitly named file is searched as-is: extension, scope, and glob
            # filters only make sense when walking a directory tree.
            if not explicit_file:
                ext = os.path.splitext(full_path)[1].lower()
                if ext in IGNORED_EXTENSIONS:
                    continue
                # One matcher for every scope ("code", "config", extensions, globs):
                # reusing ScopedSearch keeps the fallback identical to the rg path.
                if not scope_all:
                    try:
                        if not ScopedSearch.is_match_file(full_path, rel_p, str(scope).lower()):
                            continue
                    except Exception:
                        if scope == "code" and ext not in CODE_EXTENSIONS:
                            continue
                if type_exts is not None and ext not in type_exts:
                    continue
                if glob_patterns and not matches_any(
                    glob_patterns, rel_p.replace("\\", "/"), os.path.basename(full_path)
                ):
                    continue

            if stats["scanned_files"] >= max_files:
                stats["stopped_reason"] = "file_budget"
                break
            if stats["bytes_scanned"] >= max_total_bytes:
                stats["stopped_reason"] = "byte_budget"
                break

            read = _read_regular_file(full_path, min(max_file_bytes, max_total_bytes - stats["bytes_scanned"]))
            if read is None:
                continue
            data, cut = read
            stats["scanned_files"] += 1
            stats["bytes_scanned"] += len(data)
            if cut:
                stats["files_cut"] += 1
            # Skip binary files when walking a tree, as ripgrep does.
            if not explicit_file and b"\x00" in data[:_BINARY_PROBE_BYTES]:
                continue

            text = data.decode("utf-8", errors="replace")
            # Split on "\n" only, so line numbers agree with ripgrep's.
            lines = text.split("\n")
            if lines and lines[-1] == "":
                lines.pop()
            reading = rel_p
            regex_guard.prefetch(regex, lines)
            for line_idx, line in enumerate(lines):
                if line_idx and line_idx % 2048 == 0 and budget is not None and budget.expired():
                    stats["stopped_reason"] = "time_budget"
                    return matches
                if regex:
                    found = regex.search(line)
                    hit = found is not None
                    shown = found.group(0) if found else ""
                else:
                    at = line.find(pattern) if case_sensitive else line.lower().find(target_lower)
                    hit = at >= 0
                    shown = line[at:at + len(pattern)] if hit else ""

                if hit:
                    matches.append({
                        "file": rel_p,
                        "line": line_idx + 1,
                        "content": _hit_text(line, shown)
                    })
                    if len(matches) >= max_results:
                        stats["stopped_reason"] = "max_results"
                        return matches

        if stats["stopped_reason"] == "complete" and budget is not None and budget.expired():
            stats["stopped_reason"] = "time_budget"
        return matches
    except regex_guard.RegexStopped as stopped:
        stats["stopped_reason"] = "time_budget"
        stats["regex_note"] = regex_guard.stopped_note(stopped, reading)
        return matches
    finally:
        regex_guard.close(regex)


def _run_glob_search(
    pattern: str,
    cwd: str,
    path_filter: Optional[str] = None,
    max_results: int = 50,
    budget: Optional[SearchBudget] = None,
) -> Tuple[List[str], int, Optional[int]]:
    """Finds matching files by a brace-aware glob.

    Returns (hits, scanned, total); the walk completes unless the batch deadline
    cuts it, in which case total is None so the caller reports partial coverage.
    """
    validate_glob(pattern)
    patterns = compile_patterns(pattern)
    search_root = os.path.normpath(os.path.join(cwd, path_filter)) if path_filter else cwd
    if not os.path.exists(search_root):
        raise FileNotFoundError(search_root)

    if os.path.isfile(search_root):
        rel_p = os.path.relpath(search_root, cwd).replace("\\", "/")
        return ([rel_p] if matches_any(patterns, rel_p) else []), 1, 1

    results: List[str] = []
    scanned = 0
    for full_path, rel_p in _iter_search_files(search_root, cwd, budget):
        scanned += 1
        rel_p = rel_p.replace("\\", "/")
        if matches_any(patterns, rel_p, os.path.basename(full_path)):
            if len(results) < max_results:
                results.append(rel_p)
    if budget is not None and budget.expired():
        return results, scanned, None
    return results, scanned, scanned


def _run_fuzzy_search(
    pattern: str,
    cwd: str,
    path_filter: Optional[str] = None,
    max_results: int = 30,
    budget: Optional[SearchBudget] = None,
) -> List[str]:
    """Case-insensitive fuzzy match across relative file paths."""
    search_root = os.path.normpath(os.path.join(cwd, path_filter)) if path_filter else cwd
    if not os.path.exists(search_root):
        return []

    pat_lower = pattern.lower().replace(" ", "")
    results = []
    for _, rel_p in _iter_search_files(search_root, cwd, budget):
        name_lower = rel_p.lower()
        # Subsequence match
        it = iter(name_lower)
        if all(ch in it for ch in pat_lower):
            results.append(rel_p)
            if len(results) >= max_results:
                return results
    return results


def _missing_path_error(path_filter: str, cwd: str, budget: SearchBudget) -> str:
    """Names the root a path was joined to and where a file of that name is.

    "path does not exist: src/x.py" left the caller guessing whether the path or
    the root was wrong, and the usual next call was another wrong guess.
    """
    want = os.path.basename(os.path.normpath(str(path_filter)))
    near: List[str] = []
    for _, rel in _iter_search_files(cwd, cwd, budget):
        rel = rel.replace("\\", "/")
        parts = rel.split("/")
        found = rel if parts[-1] == want else (
            "/".join(parts[:parts.index(want) + 1]) if want in parts[:-1] else ""
        )
        if found and found not in near:
            near.append(found)
            if len(near) >= 3:
                break
    hint = "; did you mean " + ", ".join(f"'{n}'" for n in near) + "?" if near else ""
    return f"path does not exist: {path_filter} (under root '{cwd}'){hint}"


def _execute_single_query(
    query_dict: Dict[str, Any],
    cwd: str,
    budget: Optional[SearchBudget] = None,
    rg_result: Optional[Tuple[List[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Executes a single search query dict.

    `budget` is the batch's shared deadline; without one a private budget of
    BATCH_DEADLINE_SECONDS applies, so a direct call is bounded too.
    """
    if budget is None:
        budget = SearchBudget(BATCH_DEADLINE_SECONDS)
    pattern = str(query_dict.get("pattern") or query_dict.get("query") or "").strip()
    q_type = str(query_dict.get("type") or "text").lower().strip()
    path_filter = query_dict.get("path")
    max_res = int(query_dict.get("max_results") or DEFAULT_QUERY_RESULTS)
    case_sensitive = bool(query_dict.get("case_sensitive"))
    output_mode = str(query_dict.get("output_mode") or "content").lower()
    file_type = query_dict.get("file_type")
    glob_filter = query_dict.get("glob")
    scope = str(query_dict.get("scope") or "all").lower()
    # UX safeguard: callers occasionally pass a subdirectory name in `scope` (e.g. scope="src").
    if (
        (not path_filter or str(path_filter) in ("", "."))
        and scope not in ("", "all", "code", "config", "ext", "subfolder")
        and "*" not in scope and "?" not in scope
        and (scope in (".", "./") or "/" in scope or "\\" in scope or not scope.startswith("."))
        and f".{scope}" not in CODE_EXTENSIONS
        and os.path.isdir(os.path.normpath(os.path.join(cwd, str(query_dict.get("scope") or ""))))
    ):
        path_filter = str(query_dict.get("scope"))
        scope = "all"

    if not pattern and q_type != "git":
        return {"type": q_type, "pattern": pattern, "error": "Empty pattern.", "matches": [], "count": 0}

    # A path that does not exist must be an explicit error: an empty result list
    # is indistinguishable from a genuine zero-hit search.
    if path_filter:
        search_root = os.path.normpath(os.path.join(cwd, str(path_filter)))
        if not os.path.exists(search_root):
            return {
                "type": q_type,
                "pattern": pattern,
                "error": _missing_path_error(str(path_filter), cwd, budget),
                "matches": [],
                "count": 0,
            }

    if q_type == "git":
        git_cwd = os.path.normpath(os.path.join(cwd, str(path_filter))) if path_filter else cwd
        res = _run_git_query(pattern, git_cwd, max_results=max_res, budget=budget)
        return {"type": "git", "pattern": pattern, **res}

    if q_type == "symbol":
        symbol_root = os.path.normpath(os.path.join(cwd, str(path_filter))) if path_filter else cwd
        raw_boost = query_dict.get("graph_boost")
        graph_boost = True if raw_boost is None else (
            raw_boost if isinstance(raw_boost, bool)
            else str(raw_boost).strip().lower() not in ("0", "false", "no", "off")
        )
        res = ScopedSearch.symbol_search(
            pattern,
            project_path=symbol_root,
            scope=scope,
            max_results=max_res,
            per_file=int(query_dict.get("per_file") or 0),
            kind=query_dict.get("kind"),
            graph_boost=graph_boost,
        )
        symbol_matches = res.get("matches") or []
        base = {
            "type": "symbol",
            "pattern": pattern,
            "source": res.get("source") or "symbol_index",
            "truncated": bool(res.get("truncated")),
            "partial": bool(res.get("partial")),
        }
        if output_mode == "count":
            return {**base, "count": len(symbol_matches)}
        return {**base, "matches": symbol_matches, "count": len(symbol_matches)}

    if q_type == "glob":
        try:
            matched_paths, scanned, total = _run_glob_search(
                pattern, cwd, path_filter=path_filter, max_results=max_res, budget=budget
            )
        except GlobPatternError as e:
            return {
                "type": "glob", "pattern": pattern,
                "error": f"invalid glob pattern: {e}",
                "matches": [], "count": 0,
                "scanned_files": 0, "total_files": None, "partial": False,
            }
        partial = total is None
        base = {
            "type": "glob", "pattern": pattern,
            "scanned_files": scanned, "total_files": total,
            "partial": partial, "truncated": len(matched_paths) >= max_res,
        }
        if partial:
            base["stopped_reason"] = "time_budget"
        if not matched_paths:
            base["note"] = "glob matched no files (braces are expanded; ** is accepted)"
        if output_mode == "count":
            return {**base, "count": len(matched_paths)}
        return {**base, "matches": matched_paths, "count": len(matched_paths)}

    if q_type == "fuzzy":
        matched_paths = _run_fuzzy_search(
            pattern, cwd, path_filter=path_filter, max_results=max_res, budget=budget
        )
        fuzzy_extra: Dict[str, Any] = {}
        if len(matched_paths) < max_res and budget.expired():
            fuzzy_extra = {"partial": True, "stopped_reason": "time_budget"}
        elif len(matched_paths) >= max_res:
            fuzzy_extra = {"truncated": True}
        if output_mode == "count":
            return {"type": "fuzzy", "pattern": pattern, "count": len(matched_paths), **fuzzy_extra}
        return {"type": "fuzzy", "pattern": pattern, "matches": matched_paths,
                "count": len(matched_paths), **fuzzy_extra}

    is_regex = (q_type == "regex")
    stats: Dict[str, Any] = {}
    if rg_result is not None:
        # Answered by a shared rg pass over the batch (_run_rg_text_group).
        rg_matches, stats = rg_result[0], dict(rg_result[1])
    else:
        # Try ripgrep first
        rg_matches = _run_rg_query(
            pattern=pattern,
            cwd=cwd,
            path_filter=path_filter,
            is_regex=is_regex,
            case_sensitive=case_sensitive,
            file_type=file_type,
            glob_filter=glob_filter,
            max_results=max_res,
            scope=scope,
            budget=budget,
            stats=stats,
        )

    try:
        if rg_matches is not None:
            matches = rg_matches
            source = "ripgrep"
        else:
            stats = {}
            matches = _run_python_text_search(
                pattern=pattern,
                cwd=cwd,
                path_filter=path_filter,
                is_regex=is_regex,
                case_sensitive=case_sensitive,
                scope=scope,
                glob_filter=glob_filter,
                file_type=file_type,
                max_results=max_res,
                budget=budget,
                stats=stats,
            )
            source = "python"
    except ValueError as e:
        return {"type": q_type, "pattern": pattern, "error": str(e), "matches": [], "count": 0}

    # 'A|B' sent as text (the default type) searched the literal string and
    # answered a silent "0 match(es)". When a complete literal pass finds
    # nothing and the pattern is obvious regex syntax, retry once as regex and
    # label it; a literal that genuinely occurs is never reinterpreted.
    zero_note: Optional[str] = None
    if (
        q_type == "text"
        and not matches
        and str(stats.get("stopped_reason") or "complete") == "complete"
        and not budget.expired()
        and ScopedSearch.looks_like_intended_regex(pattern)
    ):
        retry_stats: Dict[str, Any] = {}
        try:
            retry_matches = _run_rg_query(
                pattern=pattern, cwd=cwd, path_filter=path_filter, is_regex=True,
                case_sensitive=case_sensitive, file_type=file_type,
                glob_filter=glob_filter, max_results=max_res, scope=scope,
                budget=budget, stats=retry_stats,
            )
            retry_source = "ripgrep"
            if retry_matches is None:
                retry_stats = {}
                retry_matches = _run_python_text_search(
                    pattern=pattern, cwd=cwd, path_filter=path_filter, is_regex=True,
                    case_sensitive=case_sensitive, scope=scope, glob_filter=glob_filter,
                    file_type=file_type, max_results=max_res, budget=budget,
                    stats=retry_stats,
                )
                retry_source = "python"
        except ValueError:
            retry_matches = []
        if retry_matches or retry_stats.get("regex_note"):
            matches, stats, source = retry_matches, retry_stats, retry_source
            zero_note = f"_[auto-retried as regex: literal '{pattern}' had 0 matches]_"
        else:
            zero_note = f"_0 matches for '{pattern}' as literal and as regex._"

    # Caps are reported the way glob reports them: `truncated` for the result
    # cap, `partial` (+ stopped_reason) when a budget cut the search short.
    stopped_reason = str(stats.get("stopped_reason") or "complete")
    meta: Dict[str, Any] = {
        "source": source,
        "truncated": len(matches) >= max_res,
        "partial": stopped_reason in ("time_budget", "file_budget", "byte_budget"),
    }
    if stopped_reason != "complete":
        meta["stopped_reason"] = stopped_reason
    if stats.get("regex_note"):
        zero_note = "\n".join(filter(None, (zero_note, stats["regex_note"])))
    if zero_note:
        meta["regex_note"] = zero_note
        meta["retried_as_regex"] = bool(matches) and q_type == "text"
    if source == "python":
        meta["scanned_files"] = stats.get("scanned_files", 0)
        if stats.get("files_cut"):
            meta["files_cut"] = stats["files_cut"]

    if output_mode == "files_with_matches":
        unique_files = list(dict.fromkeys(m["file"] for m in matches if isinstance(m, dict) and "file" in m))
        return {"type": q_type, "pattern": pattern, "matches": unique_files, "count": len(unique_files), **meta}
    elif output_mode == "count":
        return {"type": q_type, "pattern": pattern, "count": len(matches), **meta}

    return {"type": q_type, "pattern": pattern, "matches": matches, "count": len(matches), **meta}


_STOP_LABELS = {
    "time_budget": "deadline reached",
    "file_budget": f"file cap ({FALLBACK_MAX_FILES} files) reached",
    "byte_budget": f"byte cap ({FALLBACK_MAX_TOTAL_BYTES // (1024 * 1024)} MiB) reached",
}


def _coverage_note(res: Dict[str, Any]) -> Optional[str]:
    """One compact line saying how much of the tree a batch query covered.

    Same vocabulary as the single-query tool (`_coverage: scanned X/Y files`),
    because the two answers are read side by side: a batch that printed only
    `_capped` left the caller unable to tell a complete scan from one that
    stopped after 37 of 1,920 files. `total unknown` is the honest answer for
    a streaming search that stops at the result cap before enumerating the
    tree, and matches what the single-query tool says in the same position.
    """
    if str(res.get("type") or "") == "git":
        return None  # a git query has no file tree to cover
    source = str(res.get("source") or "")
    suffix = f" · source: {source}" if source and source != "disk_scan" else ""
    scanned = res.get("scanned_files")
    total = res.get("total_files")
    scanned_txt = f"{scanned:,}" if isinstance(scanned, int) else ""
    where = f"scanned {scanned_txt} files" if scanned_txt else "files scanned not reported"
    if res.get("partial"):
        reason = _STOP_LABELS.get(str(res.get("stopped_reason") or ""), "search stopped early")
        return f"_coverage: {where}, partial: {reason}{suffix}; narrow `path` for a complete search._"
    if res.get("truncated"):
        return (
            f"_capped: result limit reached; {where}, total unknown{suffix}; "
            "more matches may exist in unscanned files; narrow `path` or raise `max_results`._"
        )
    if isinstance(scanned, int) and isinstance(total, int):
        return f"_coverage: scanned {scanned:,}/{total:,} files, complete{suffix}._"
    if isinstance(scanned, int):
        return f"_coverage: scanned {scanned:,} files, total unknown (complete){suffix}._"
    return None


def execute_batch_search(
    queries: List[Dict[str, Any]],
    cwd: Optional[str] = None,
    deadline_s: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Executes up to 20 mixed search queries concurrently and returns a consolidated report.

    Every worker shares one wall-clock deadline (`deadline_s`, default
    BATCH_DEADLINE_SECONDS) and checks it cooperatively, so the batch returns
    partial results instead of outliving the caller's own timeout.
    """
    if not isinstance(queries, list) or not queries:
        return {
            "success": False,
            "error": "Queries must be a non-empty array of query specifications.",
            "results": [],
            "summary_md": "Error: queries array is empty."
        }

    # A model that sends `queries: ["foo", "bar"]` — a bare string list — is
    # asking for text searches. Left as strings every later `.get()` raised
    # `'str' object has no attribute 'get'` and the whole batch returned one
    # error per query (Antigravity 2026-12-07/12/15/16). Normalize first.
    queries = [{"query": q} if isinstance(q, str) else q for q in queries]

    # `glob` is the natural key for type='glob' (and `regex` for regex); the
    # executor reads `pattern`, so treat a bare glob= as the pattern too.
    for q in queries:
        if not isinstance(q, dict):
            continue
        if not (q.get("pattern") or q.get("query")) and isinstance(q.get("glob"), str) and q["glob"].strip():
            q["pattern"] = q["glob"]
            q.setdefault("type", "glob")

    # Hosts/models sometimes send `regex` as the pattern key. Treat it as a
    # pattern and default the query type to regex unless the caller chose one.
    for q in queries:
        if not isinstance(q, dict):
            continue
        if not (q.get("pattern") or q.get("query")) and isinstance(q.get("regex"), str) and q["regex"].strip():
            q["pattern"] = q["regex"]
            q.setdefault("type", "regex")

    if len(queries) > MAX_BATCH_QUERIES:
        return {
            "success": False,
            "error": f"Batch search exceeds maximum of {MAX_BATCH_QUERIES} queries (got {len(queries)}).",
            "results": [],
            "summary_md": "Error: query count exceeds maximum."
        }

    base_dir = os.path.abspath(cwd or os.getcwd())
    # A glob in `path` (`src/**/*.ts`) names a directory and a file filter.
    for q in queries:
        if not isinstance(q, dict) or q.get("glob") or not q.get("path"):
            continue
        if str(q.get("type") or "text").lower() not in ("text", "regex"):
            continue
        if os.path.exists(os.path.join(base_dir, str(q["path"]))):
            continue  # brackets are ordinary characters in real names: app/[id]
        split = split_path_glob(str(q["path"]))
        if split:
            q["path"], q["glob"] = split[0], str(q["path"]).replace("\\", "/")
            if os.path.isabs(q["glob"]):
                q["glob"] = os.path.relpath(q["glob"], base_dir).replace("\\", "/")
    results: List[Dict[str, Any]] = [{} for _ in queries]
    budget = SearchBudget(BATCH_DEADLINE_SECONDS if deadline_s is None else deadline_s)

    # Concurrent execution across queries. The executor is not used as a
    # context manager: its __exit__ joins every worker, which would block past
    # the deadline on a worker stuck in one slow system call.
    # An obviously regex pattern (alternation, class escapes) must not pay a
    # literal pass first: the paidz session re-scanned the repo for 59 of 97
    # queries after an empty literal pass. Explicit type="text" stays literal.
    for q in queries:
        if not isinstance(q, dict):
            continue
        if str(q.get("type") or "").strip():
            continue
        pattern = str(q.get("pattern") or q.get("query") or "")
        if pattern and ScopedSearch._looks_like_regex(pattern):
            q["type"] = "regex"

    # Literal text queries that share every option run as one rg pass.
    groups: Dict[Tuple[Any, ...], List[int]] = {}
    for i, q in enumerate(queries):
        key = _rg_group_key(q, base_dir)
        if key is not None:
            groups.setdefault(key, []).append(i)
    jobs: List[List[int]] = []
    grouped = set()
    if shutil.which("rg"):
        for members in groups.values():
            if len(members) > 1:
                jobs.append(members)
                grouped.update(members)
    jobs.extend([i] for i in range(len(queries)) if i not in grouped)

    def _run_job(members: List[int]) -> List[Tuple[int, Dict[str, Any]]]:
        if len(members) == 1:
            i = members[0]
            return [(i, _execute_single_query(queries[i], base_dir, budget))]
        qs = [queries[i] for i in members]
        path_filter = qs[0].get("path")
        group = _run_rg_text_group(
            [str(q.get("pattern") or q.get("query") or "").strip() for q in qs],
            base_dir,
            path_filter=path_filter,
            case_sensitive=bool(qs[0].get("case_sensitive")),
            file_type=qs[0].get("file_type"),
            glob_filter=qs[0].get("glob"),
            max_results=[int(q.get("max_results") or DEFAULT_QUERY_RESULTS) for q in qs],
            scope=str(qs[0].get("scope") or "all").lower(),
            budget=budget,
        )
        out = []
        for pos, i in enumerate(members):
            pre = group[pos] if group is not None else None
            out.append((i, _execute_single_query(queries[i], base_dir, budget, rg_result=pre)))
        return out

    executor = ThreadPoolExecutor(max_workers=min(len(jobs), 8))
    try:
        future_to_members = {
            executor.submit(_run_job, members): members for members in jobs
        }
        done, not_done = wait(
            list(future_to_members), timeout=budget.remaining() + _DEADLINE_GRACE_SECONDS
        )
        for future in done:
            members = future_to_members[future]
            try:
                for idx, res in future.result():
                    results[idx] = res
            except Exception as e:
                for idx in members:
                    results[idx] = {"error": str(e), "matches": [], "count": 0}
        for future in not_done:
            future.cancel()
            for idx in future_to_members[future]:
                q = queries[idx] if isinstance(queries[idx], dict) else {}
                results[idx] = {
                    "type": str(q.get("type") or "text").lower(),
                    "pattern": str(q.get("pattern") or q.get("query") or ""),
                    "error": "batch search deadline reached before this query finished",
                    "matches": [], "count": 0,
                    "partial": True, "stopped_reason": "time_budget",
                }
    finally:
        # Tell any straggler to stop at its next checkpoint, then return
        # without waiting for it.
        budget.cancel()
        executor.shutdown(wait=False, cancel_futures=True)

    # Format into markdown summary
    md_lines: List[str] = [f"## TokenSafe Batch Search Report ({len(queries)} queries)"]
    for i, res in enumerate(results):
        q_type = res.get("type")
        pattern = res.get("pattern")
        if not q_type or not pattern:
            # A crashed query carries no type/pattern; show what was asked,
            # so the report is not eight lines of `[search] ``` `.
            asked = queries[i] if isinstance(queries[i], dict) else {}
            q_type = q_type or str(asked.get("type") or "search")
            pattern = pattern or str(asked.get("pattern") or asked.get("query") or "")
        count = res.get("count", 0)
        err = res.get("error")

        if err:
            md_lines.append(f"\n### Q{i+1} [{q_type}] `{pattern}` — Error: {err}")
            continue

        md_lines.append(f"\n### Q{i+1} [{q_type}] `{pattern}` — {count} match(es)")
        matches = res.get("matches") or []

        if q_type == "git":
            raw_git = res.get("raw")
            if raw_git:
                md_lines.append("```text\n" + raw_git + "\n```")
            elif not matches:
                md_lines.append("*(clean / no output)*")
        elif isinstance(matches, list):
            # Honor the caller's max_results instead of a fixed 15-item cap;
            # the Zero-Spill Guard folds oversized payloads at the MCP boundary.
            # A file's path is printed with its first hit only: repeating it on
            # every line was 14% of all search output in recorded sessions.
            by_file: Dict[str, List[Dict[str, Any]]] = {}
            for m in matches:
                if isinstance(m, dict):
                    by_file.setdefault(str(m.get("file", "")), []).append(m)
                elif isinstance(m, str):
                    md_lines.append(f"- `{m}`")
            for f_name, hits in by_file.items():
                for n, m in enumerate(hits):
                    where = f"  - L{m.get('line', '')}" if n else f"- `{f_name}:{m.get('line', '')}`"
                    md_lines.append(f"{where}: {m.get('content') or m.get('text') or ''}")
        if res.get("regex_note"):
            md_lines.append(str(res["regex_note"]))
        note = _coverage_note(res)
        if note:
            md_lines.append(note)

    summary_md = "\n".join(md_lines)
    errored = [r for r in results if isinstance(r, dict) and r.get("error")]
    return {
        "success": not (errored and len(errored) == len(results)),
        "query_count": len(queries),
        "results": results,
        "summary_md": summary_md
    }
