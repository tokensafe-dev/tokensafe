"""
TokenSafe Persistent Revert & Failure Memory (Mistakes Ledger) (v3.3.0).

Prevents AI coding agents from repeating known dead-ends, failed hypotheses,
and reverted code patterns across turns and sessions.

Synergizes directly with:
1. `LoopDetector`: Captures repetitive tool-execution loops and converts them to persistent memory.
2. Git Rollback Tracking: Detects git reverts/checkouts and logs the abandoned direction.
3. Anti-Stuck Prompt Guard: Injects a compact (<80 tokens) warning into context before execution.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
import json
import sys
import tempfile
import time
import hashlib
import threading
import subprocess
from typing import Dict, Any, List, Optional, Tuple
from tokensafe.paths import resolve_data_dir, ensure_tokensafe_gitignore
from tokensafe.secret_redactor import SecretRedactor

# (path, mtime, size) -> parsed entries: one hook run reads the ledger twice.
_READ_CACHE: Dict[Tuple[str, float, int], List[Dict[str, Any]]] = {}


def one_line(text: Any, limit: int = 0) -> str:
    """Collapse a value to a single line, optionally capped with an ellipsis.

    A recorded command can be a heredoc: the raw text carried newlines into the
    ledger, and from there into a PreInvocation system message, where one
    dead-end rendered as three broken fragments.
    """
    collapsed = " ".join(str(text or "").split())
    if limit <= 0 or len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip(" ,;:-/") + "…"


def _find_project_mistakes_file(project_root: Optional[str] = None, create: bool = True) -> str:
    """Finds (and on a write, creates) the mistakes ledger for a project.

    Reads must not touch the workspace: ``list_mistakes`` used to ``makedirs``
    and append to ``.gitignore`` on every hook turn just to look at a file that
    might not exist.
    """
    if project_root and os.path.isdir(project_root):
        proj_dir = os.path.join(project_root, ".tokensafe")
        ledger = os.path.join(proj_dir, "mistakes.jsonl")
        if not create:
            # Reads see only this project's ledger: falling back to the global
            # file would merge every other workspace's dead ends into a project
            # that has recorded none.
            return ledger
        try:
            os.makedirs(proj_dir, exist_ok=True)
            ensure_tokensafe_gitignore(project_root)
            return ledger
        except Exception as _ts_exc:
            _ts_record_swallowed('mistakes', _ts_exc)
    # Fallback to global data dir
    global_dir = resolve_data_dir()
    if "unittest" in sys.modules or "pytest" in sys.modules:
        # A test bench has no project of its own; without this redirection
        # every fixture that recorded a failure appended to the user's real
        # ~/.tokensafe/data/mistakes.jsonl (and then injected those rows into
        # the next real session's PreInvocation guard).
        global_dir = os.path.join(tempfile.gettempdir(), "tokensafe-test-data")
    if create:
        os.makedirs(global_dir, exist_ok=True)
    return os.path.join(global_dir, "mistakes.jsonl")


class MistakesLedger:
    """Persistent ledger of failed hypotheses and reverted code patterns."""

    MAX_ENTRIES = 50

    @classmethod
    def record_failure(
        cls,
        summary: str,
        file_path: Optional[str] = None,
        source: str = "loop_guard",
        details: Optional[str] = None,
        project_root: Optional[str] = None,
        symbol: Optional[str] = None,
        command: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Records a failed attempt or dead-end in the persistent ledger.
        """
        ledger_path = _find_project_mistakes_file(project_root)
        f_basename = os.path.basename(file_path) if file_path else ""

        anchor = cls._compute_code_anchor(file_path, project_root=project_root, symbol=symbol)
        entry = {
            "id": hashlib.sha256(f"{f_basename}:{summary}:{time.time()}".encode("utf-8")).hexdigest()[:12],
            "timestamp": time.time(),
            "source": source,
            "file": f_basename,
            "file_full": file_path or "",
            "rel_path": anchor.get("rel_path", ""),
            "content_sha256": anchor.get("content_sha256", ""),
            "symbol": anchor.get("symbol", ""),
            "symbol_sha256": anchor.get("symbol_sha256", ""),
            "git_head": anchor.get("git_head", ""),
            "summary": one_line(summary, 200),
            # `details` is for a human reading the ledger, not for injection, so
            # a traceback keeps its line breaks.
            "details": (details or "").strip()[:500],
            "active": True
        }

        if command:
            entry["command_key"] = cls._command_key(command)

        import contextlib

        lock_path = f"{ledger_path}.lock"
        lock_fh = None
        try:
            lock_fh = open(lock_path, "w", encoding="utf-8")
            try:
                import fcntl
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            except Exception as _ts_exc:
                _ts_record_swallowed('mistakes', _ts_exc)

            entries = cls.list_mistakes(project_root=project_root, active_only=False)

            # Deduplicate identical summary + file. Deliberately exact: the hybrid
            # escalation policy counts the entries for one target, so collapsing
            # "attempt 2"/"attempt 3" digits here would silently disarm force_ask.
            # Loop counters are kept out of the summary in record_from_loop instead.
            filtered = [
                e for e in entries
                if not (e.get("file") == entry["file"] and e.get("summary") == entry["summary"])
            ]
            filtered.append(entry)

            # Cap to MAX_ENTRIES
            if len(filtered) > cls.MAX_ENTRIES:
                filtered = filtered[-cls.MAX_ENTRIES:]

            tmp_path = f"{ledger_path}.tmp.{os.getpid()}"
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    for e in filtered:
                        f.write(json.dumps(e, ensure_ascii=False) + "\n")
                os.replace(tmp_path, ledger_path)
            except Exception:
                with contextlib.suppress(OSError):
                    if os.path.exists(tmp_path):
                        os.unlink(tmp_path)
        finally:
            if lock_fh is not None:
                try:
                    import fcntl
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                with contextlib.suppress(OSError):
                    lock_fh.close()

        # Broadcast to L3 Team Sync (scrubbed, non-blocking)
        try:
            from tokensafe.team_cache import TeamCache
            safe_summary, _, _ = SecretRedactor.redact_text(summary.strip())
            h = hashlib.sha256(f"{f_basename}:{safe_summary}".encode("utf-8")).hexdigest()[:16]
            ttl_payload = {
                "file": f_basename,
                "rel_path": entry.get("rel_path", ""),
                "content_sha256": entry.get("content_sha256", ""),
                "git_head": entry.get("git_head", ""),
                "status": "active",
                "summary": safe_summary[:160],
                "timestamp": int(time.time()),
                # Bind the entry to the repository it was learned in: a mistake
                # from another checkout must not steer this agent.
                "repo": cls._team_repo_fingerprint(project_root),
            }
            payload = json.dumps(ttl_payload)
            TeamCache.put("TEAM_MISTAKE", h, payload, tokens_saved=120)
        except Exception as _ts_exc:
            _ts_record_swallowed('mistakes', _ts_exc)

        return entry

    @classmethod
    def record_from_loop(
        cls,
        tool_name: str,
        args: Dict[str, Any],
        repeats: int,
        project_root: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Anti-stuck synergy: converts a tripped LoopDetector event into a persistent mistake record.
        """
        target = args.get("Path") or args.get("path") or args.get("CommandLine") or args.get("command") or ""
        target_str = one_line(target, 80)

        # A loop with no target ("Tool 'Read' stuck in 300x loop with target:")
        # tells the next agent nothing it can avoid, so it is not a dead-end.
        if not target_str:
            return {}
        # The repeat count stays in `details`, not in the summary: the ledger
        # dedupes on the summary, and a counter in the text turned one stuck tool
        # into a row per trip (255x, 256x, 257x … fifty of them).
        summary = f"Tool '{tool_name}' stuck in a loop with the same arguments: {target_str}"
        fpath = args.get("Path") or args.get("path")
        return cls.record_failure(
            summary=summary,
            file_path=str(fpath) if fpath else None,
            source="loop_detector",
            details=f"Identical parameters executed {repeats} times in a row without progress.",
            project_root=project_root
        )

    @classmethod
    def record_revert(
        cls,
        file_path: str,
        reason: str,
        project_root: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Records a reverted code change or git rollback.
        """
        summary = f"Reverted change: {reason.strip()}"
        return cls.record_failure(
            summary=summary,
            file_path=file_path,
            source="git_revert",
            project_root=project_root
        )

    @classmethod
    def list_mistakes(
        cls,
        project_root: Optional[str] = None,
        active_only: bool = True
    ) -> List[Dict[str, Any]]:
        """Loads all recorded mistakes from the ledger (read-only, memoized per run)."""
        ledger_path = _find_project_mistakes_file(project_root, create=False)
        try:
            st = os.stat(ledger_path)
        except OSError:
            return []
        key = (ledger_path, st.st_mtime, st.st_size)
        cached = _READ_CACHE.get(key)
        if cached is None:
            cached = []
            try:
                with open(ledger_path, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            item = json.loads(line)
                            if isinstance(item, dict):
                                cached.append(item)
                        except Exception as _ts_exc:
                            _ts_record_swallowed('mistakes', _ts_exc)
            except Exception:
                return []
            _READ_CACHE.clear()
            _READ_CACHE[key] = cached
        if not active_only:
            return list(cached)
        return [item for item in cached if item.get("active", True)]

    @classmethod
    def clear_mistakes(cls, project_root: Optional[str] = None) -> int:
        """Clears all entries from the mistakes ledger."""
        ledger_path = _find_project_mistakes_file(project_root, create=False)
        if os.path.exists(ledger_path):
            try:
                entries = cls.list_mistakes(project_root=project_root, active_only=False)
                os.remove(ledger_path)
                _READ_CACHE.clear()
                return len(entries)
            except Exception as _ts_exc:
                _ts_record_swallowed('mistakes', _ts_exc)
        return 0

    _revalidation_ts: Dict[str, float] = {}

    @staticmethod
    def _normalize_rel_path(file_path: Optional[str], project_root: Optional[str] = None) -> str:
        raw = str(file_path or "").strip()
        if not raw:
            return ""
        root = os.path.realpath(project_root) if project_root and os.path.isdir(project_root) else ""
        if root and os.path.isabs(raw):
            try:
                rel = os.path.relpath(os.path.realpath(raw), root)
                if not rel.startswith(".."):
                    return rel.replace("\\", "/")
            except ValueError:
                pass
        return raw.replace("\\", "/").lstrip("./")

    @staticmethod
    def _read_git_head(project_root: Optional[str]) -> str:
        if not project_root or not os.path.isdir(project_root):
            return ""
        git_dir = os.path.join(project_root, ".git")
        if os.path.isfile(git_dir):
            try:
                text = open(git_dir, "r", encoding="utf-8", errors="ignore").read().strip()
                if text.startswith("gitdir:"):
                    target = text.split(":", 1)[1].strip()
                    git_dir = target if os.path.isabs(target) else os.path.join(project_root, target)
            except OSError:
                return ""
        if not os.path.isdir(git_dir):
            return ""
        head_file = os.path.join(git_dir, "HEAD")
        try:
            head_raw = open(head_file, "r", encoding="utf-8", errors="ignore").read().strip()
            if head_raw.startswith("ref:"):
                ref = head_raw.split(":", 1)[1].strip()
                ref_file = os.path.join(git_dir, *ref.split("/"))
                if os.path.isfile(ref_file):
                    return open(ref_file, "r", encoding="utf-8", errors="ignore").read().strip()
                packed = os.path.join(git_dir, "packed-refs")
                if os.path.isfile(packed):
                    for line in open(packed, "r", encoding="utf-8", errors="ignore"):
                        line = line.strip()
                        if line and not line.startswith("#") and not line.startswith("^"):
                            parts = line.split()
                            if len(parts) == 2 and parts[1] == ref:
                                return parts[0]
            elif re.fullmatch(r"[0-9a-f]{40}", head_raw):
                return head_raw
        except OSError:
            pass
        return ""

    @staticmethod
    def _file_sha256(abs_path: str) -> str:
        try:
            if not os.path.isfile(abs_path):
                return ""
            h = hashlib.sha256()
            with open(abs_path, "rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    h.update(chunk)
            return h.hexdigest()
        except OSError:
            return ""

    @classmethod
    def _symbol_sha256(cls, abs_path: str, symbol: str) -> str:
        if not symbol or not os.path.isfile(abs_path):
            return ""
        try:
            text = open(abs_path, "r", encoding="utf-8", errors="replace").read()
            m = re.search(rf"(?:def|class|function|func|fn)\s+{re.escape(symbol)}\b", text)
            if not m:
                return ""
            snippet = text[m.start():m.start() + 2000]
            return hashlib.sha256(snippet.encode("utf-8", errors="ignore")).hexdigest()
        except OSError:
            return ""

    @classmethod
    def _compute_code_anchor(
        cls,
        file_path: Optional[str],
        project_root: Optional[str] = None,
        symbol: Optional[str] = None,
    ) -> Dict[str, str]:
        if not file_path:
            return {}
        rel_path = cls._normalize_rel_path(file_path, project_root)
        abs_path = file_path
        if not os.path.isabs(abs_path) and project_root:
            abs_path = os.path.join(project_root, file_path)
        anchor: Dict[str, str] = {"rel_path": rel_path}
        sha = cls._file_sha256(abs_path)
        if sha:
            anchor["content_sha256"] = sha
        if symbol:
            anchor["symbol"] = str(symbol)
            ssha = cls._symbol_sha256(abs_path, str(symbol))
            if ssha:
                anchor["symbol_sha256"] = ssha
        git_head = cls._read_git_head(project_root)
        if git_head:
            anchor["git_head"] = git_head
        return anchor

    @staticmethod
    def _is_inline_script_command(text: str) -> bool:
        low = str(text or "").lower()
        return any(tok in low for tok in ("python -c", "python3 -c", "node -e", "bash -c", "multi-line script"))

    @staticmethod
    def _command_family(cmd: str) -> str:
        raw = str(cmd or "").strip()
        if not raw:
            return ""
        # Strip leading cd ... && chains and leading KEY=VAL env prefixes
        parts = [p.strip() for p in raw.split("&&")]
        tokens: List[str] = []
        for seg in parts:
            seg_toks = seg.split()
            while seg_toks and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=.*", seg_toks[0]):
                seg_toks.pop(0)
            if not seg_toks or seg_toks[0] in ("cd", "export", "echo", "cat", "pwd", "true", "false"):
                continue
            tokens = seg_toks
            break
        if not tokens:
            return ""
        head = os.path.basename(tokens[0]).lower()
        if head in ("ls", "cd", "echo", "cat", "pwd", "true", "false", "export", "sleep"):
            return ""
        if head in ("python", "python3", "node", "bash", "sh") and len(tokens) > 1 and tokens[1] in ("-c", "-e"):
            return ""
        if head in ("npm", "pnpm", "yarn", "bun", "git", "gh", "go", "dotnet", "cargo") and len(tokens) > 1:
            if head == "npm" and tokens[1] == "run" and len(tokens) > 2:
                return f"npm run {tokens[2].lower()}"
            return f"{head} {tokens[1].lower()}"
        return head

    @staticmethod
    def _git_changed_files_between(old_head: str, cur_head: str, project_root: Optional[str]) -> set:
        if not old_head or not cur_head or old_head == cur_head or not project_root:
            return set()
        if not (re.fullmatch(r"[0-9a-f]{7,40}", old_head) and re.fullmatch(r"[0-9a-f]{7,40}", cur_head)):
            return set()
        try:
            proc = subprocess.run(
                ["git", "-C", project_root, "diff", "--name-only", old_head, cur_head],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
            )
            if proc.returncode != 0:
                return set()
            return {ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip()}
        except Exception:
            return set()

    @staticmethod
    def _command_key(cmd: str) -> str:
        collapsed = " ".join(str(cmd or "").strip().split())
        # Normalize leading env assignments only? Keep core command exact enough.
        return collapsed[:160].lower()

    @staticmethod
    def _git_is_ancestor(commit_a: str, commit_b: str, project_root: Optional[str]) -> bool:
        if not commit_a or not commit_b or not project_root:
            return False
        if commit_a == commit_b:
            return True
        if not (re.fullmatch(r"[0-9a-f]{7,40}", commit_a) and re.fullmatch(r"[0-9a-f]{7,40}", commit_b)):
            return False
        try:
            proc = subprocess.run(
                ["git", "-C", project_root, "merge-base", "--is-ancestor", commit_a, commit_b],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            )
            return proc.returncode == 0
        except Exception:
            return False

    @staticmethod
    def _git_file_changed_since(old_head: str, new_head: str, rel_path: str, project_root: Optional[str]) -> bool:
        if not old_head or not new_head or old_head == new_head or not rel_path or not project_root:
            return False
        if not (re.fullmatch(r"[0-9a-f]{7,40}", old_head) and re.fullmatch(r"[0-9a-f]{7,40}", new_head)):
            return False
        try:
            proc = subprocess.run(
                ["git", "-C", project_root, "log", "-n", "1", "--format=%H", f"{old_head}..{new_head}", "--", rel_path],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            return proc.returncode == 0 and bool((proc.stdout or "").strip())
        except Exception:
            return False

    @classmethod
    def broadcast_resolution(
        cls,
        entry: Dict[str, Any],
        project_root: Optional[str] = None,
        reason: str = "resolved",
    ) -> None:
        """Broadcast a signed TEAM_MISTAKE resolution tombstone (same key hash)."""
        try:
            from tokensafe.team_cache import TeamCache
            f_basename = str(entry.get("file") or "")
            summary_raw = str(entry.get("summary") or "").strip()
            safe_summary, _, _ = SecretRedactor.redact_text(summary_raw)
            h = hashlib.sha256(f"{f_basename}:{safe_summary}".encode("utf-8")).hexdigest()[:16]
            payload = json.dumps({
                "file": f_basename,
                "rel_path": str(entry.get("rel_path") or ""),
                "summary": safe_summary[:160],
                "status": "resolved",
                "resolved_reason": reason,
                "resolved_at": int(time.time()),
                "fixed_in_commit": cls._read_git_head(project_root),
                "timestamp": int(time.time()),
                "repo": cls._team_repo_fingerprint(project_root),
            })
            TeamCache.put("TEAM_MISTAKE", h, payload, tokens_saved=0)
        except Exception as _ts_exc:
            _ts_record_swallowed("mistakes", _ts_exc)

    @classmethod
    def _write_ledger_atomic(cls, ledger_path: str, lines: List[str]) -> bool:
        tmp_path = f"{ledger_path}.tmp.{os.getpid()}"
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.writelines(lines)
            os.replace(tmp_path, ledger_path)
            _READ_CACHE.clear()
            return True
        except OSError:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass
            return False

    @classmethod
    def _file_matches_entry(cls, entry: Dict[str, Any], target_rel: str, target_base: str) -> bool:
        entry_rel = cls._normalize_rel_path(entry.get("rel_path") or entry.get("file_full") or "")
        entry_base = os.path.basename(str(entry.get("file") or entry_rel or ""))
        if entry_rel and target_rel and ("/" in entry_rel or "/" in target_rel):
            return entry_rel == target_rel
        return bool(target_base and entry_base == target_base)

    @classmethod
    def resolve_file_failures(
        cls,
        file_path: str,
        source_prefix: Optional[str] = None,
        project_root: Optional[str] = None,
        reason: str = "file_edited",
    ) -> int:
        """Mark prior failures for `file_path` resolved after an edit.

        Matches by normalized `rel_path` (falling back to basename only for legacy
        entries lacking `rel_path`). When `source_prefix` is None, resolves all
        file-bound active entries regardless of source.
        """
        raw = str(file_path or "").strip()
        if not raw:
            return 0
        target_rel = cls._normalize_rel_path(raw, project_root)
        target_base = os.path.basename(raw)
        ledger_path = _find_project_mistakes_file(project_root, create=False)
        if not os.path.isfile(ledger_path):
            return 0
        changed = 0
        resolved_entries: List[Dict[str, Any]] = []
        kept: List[str] = []
        try:
            with open(ledger_path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        entry = json.loads(line)
                    except Exception:
                        kept.append(line if line.endswith("\n") else line + "\n")
                        continue
                    src_ok = True if source_prefix is None else str(entry.get("source") or "").startswith(source_prefix)
                    if (
                        isinstance(entry, dict)
                        and entry.get("active", True)
                        and src_ok
                        and cls._file_matches_entry(entry, target_rel, target_base)
                    ):
                        entry["active"] = False
                        entry["status"] = "resolved"
                        entry["resolved_reason"] = reason
                        entry["resolved_at"] = time.time()
                        changed += 1
                        resolved_entries.append(entry)
                        kept.append(json.dumps(entry, ensure_ascii=False) + "\n")
                    else:
                        kept.append(line if line.endswith("\n") else line + "\n")
            if changed and cls._write_ledger_atomic(ledger_path, kept):
                for e in resolved_entries:
                    cls.broadcast_resolution(e, project_root=project_root, reason=reason)
        except Exception as _ts_exc:
            _ts_record_swallowed('mistakes', _ts_exc)
            return 0
        return changed

    @classmethod
    def resolve_command_failures(
        cls,
        command: str,
        project_root: Optional[str] = None,
    ) -> int:
        """Mark active command_failure records matching `command` as resolved on exit 0."""
        cmd_key = cls._command_key(command)
        if not cmd_key:
            return 0
        ledger_path = _find_project_mistakes_file(project_root, create=False)
        if not os.path.isfile(ledger_path):
            return 0
        changed = 0
        kept: List[str] = []
        try:
            with open(ledger_path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        entry = json.loads(line)
                    except Exception:
                        kept.append(line if line.endswith("\n") else line + "\n")
                        continue
                    src = str(entry.get("source") or "")
                    entry_cmd = entry.get("command_key") or ""
                    if not entry_cmd:
                        details = str(entry.get("details") or "")
                        if details.startswith("$ "):
                            first_line = details.splitlines()[0][2:]
                            entry_cmd = cls._command_key(first_line)
                    matched = bool(entry_cmd and (entry_cmd == cmd_key or cmd_key.startswith(entry_cmd[:60]) and len(entry_cmd) >= 12))
                    cmd_fam = cls._command_family(command)
                    entry_fam = cls._command_family(entry_cmd) if entry_cmd else ""
                    family_matched = (
                        not matched
                        and not entry.get("rel_path")
                        and bool(cmd_fam)
                        and cmd_fam == entry_fam
                    )
                    if (
                        isinstance(entry, dict)
                        and entry.get("active", True)
                        and src in ("command_failure", "subagent_command_failure")
                        and (matched or family_matched)
                    ):
                        entry["active"] = False
                        entry["status"] = "resolved"
                        entry["resolved_reason"] = "command_succeeded" if matched else "command_family_succeeded"
                        entry["resolved_at"] = time.time()
                        changed += 1
                        kept.append(json.dumps(entry, ensure_ascii=False) + "\n")
                    else:
                        kept.append(line if line.endswith("\n") else line + "\n")
            if changed:
                cls._write_ledger_atomic(ledger_path, kept)
        except Exception as _ts_exc:
            _ts_record_swallowed("mistakes", _ts_exc)
            return 0
        return changed

    @classmethod
    def revalidate_against_code(
        cls,
        project_root: Optional[str] = None,
        min_interval_sec: float = 0.0,
    ) -> int:
        """Invalidate active file-bound entries whose file/symbol/git anchor changed."""
        root = os.path.realpath(project_root) if project_root and os.path.isdir(project_root) else ""
        if not root:
            return 0
        now = time.time()
        if min_interval_sec > 0 and (now - cls._revalidation_ts.get(root, 0.0)) < min_interval_sec:
            return 0
        cls._revalidation_ts[root] = now

        ledger_path = _find_project_mistakes_file(project_root, create=False)
        if not os.path.isfile(ledger_path):
            return 0
        cur_head = cls._read_git_head(project_root)
        changed = 0
        resolved_entries: List[Dict[str, Any]] = []
        kept: List[str] = []
        try:
            with open(ledger_path, "r", encoding="utf-8", errors="replace") as fh:
                raw_lines = [ln for ln in fh if ln.strip()]
            diff_cache: Dict[str, set] = {}
            if cur_head:
                for ln in raw_lines:
                    try:
                        e_scan = json.loads(ln)
                    except Exception:
                        continue
                    if isinstance(e_scan, dict) and e_scan.get("active", True) and e_scan.get("rel_path"):
                        oh = str(e_scan.get("git_head") or "")
                        if oh and oh != cur_head and oh not in diff_cache:
                            diff_cache[oh] = cls._git_changed_files_between(oh, cur_head, project_root)
            for line in raw_lines:
                try:
                    entry = json.loads(line)
                except Exception:
                    kept.append(line if line.endswith("\n") else line + "\n")
                    continue
                if isinstance(entry, dict) and entry.get("active", True):
                    rel = str(entry.get("rel_path") or "")
                    old_sha = str(entry.get("content_sha256") or "")
                    old_sym = str(entry.get("symbol") or "")
                    old_sym_sha = str(entry.get("symbol_sha256") or "")
                    old_head = str(entry.get("git_head") or "")
                    stale_reason = ""
                    if rel and (old_sha or old_sym_sha or old_head):
                        abs_path = os.path.join(project_root, rel) if not os.path.isabs(rel) else rel
                        rel_norm = rel.replace("\\", "/").lstrip("./")
                        if not os.path.isfile(abs_path):
                            stale_reason = "file_deleted"
                        elif old_head and cur_head and old_head != cur_head and rel_norm in diff_cache.get(old_head, set()):
                            stale_reason = "superseded_by_commit"
                        elif old_sym and old_sym_sha:
                            if cls._symbol_sha256(abs_path, old_sym) != old_sym_sha:
                                stale_reason = "symbol_changed"
                        elif old_sha and cls._file_sha256(abs_path) != old_sha:
                            stale_reason = "code_changed"
                        elif old_head and cur_head and cls._git_file_changed_since(old_head, cur_head, rel, project_root):
                            stale_reason = "git_commit_changed"
                    if stale_reason:
                        entry["active"] = False
                        entry["status"] = "resolved"
                        entry["resolved_reason"] = stale_reason
                        if stale_reason == "superseded_by_commit" and cur_head:
                            entry["resolved_commit"] = cur_head
                        entry["resolved_at"] = now
                        changed += 1
                        resolved_entries.append(entry)
                        kept.append(json.dumps(entry, ensure_ascii=False) + "\n")
                        continue
                kept.append(line if line.endswith("\n") else line + "\n")
            if changed and cls._write_ledger_atomic(ledger_path, kept):
                for e in resolved_entries:
                    cls.broadcast_resolution(e, project_root=project_root, reason=str(e.get("resolved_reason") or "code_changed"))
        except Exception as _ts_exc:
            _ts_record_swallowed("mistakes", _ts_exc)
            return 0
        return changed

    #: Rows written before the empty-target filter and the loop-counter move are
    #: dead weight: a summary cut at "… with target:" names neither the command
    #: nor the target, and the guard already refuses to inject it. They stay in
    #: the file and in `mistakes list` until pruned, which is what `prune` is for.
    @staticmethod
    def _is_unactionable(entry: Dict[str, Any]) -> bool:
        summary = " ".join(str(entry.get("summary") or "").split())
        return not summary or summary.endswith(":")

    @classmethod
    def prune_ledger(cls, ledger_path: str, dry_run: bool = True) -> Dict[str, Any]:
        """Drop unactionable rows from one ledger, atomically and in place.

        Unparsable lines are kept verbatim: a line this code cannot read is not
        evidence that it is ours to delete.
        """
        kept: List[str] = []
        dropped: List[Dict[str, Any]] = []
        try:
            with open(ledger_path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        entry = json.loads(line)
                    except Exception:
                        kept.append(line if line.endswith("\n") else line + "\n")
                        continue
                    if isinstance(entry, dict) and cls._is_unactionable(entry):
                        dropped.append(entry)
                    else:
                        kept.append(line if line.endswith("\n") else line + "\n")
        except OSError:
            return {"path": ledger_path, "removed": 0, "kept": 0, "dry_run": dry_run,
                    "error": "unreadable", "examples": []}

        if dropped and not dry_run:
            tmp_path = f"{ledger_path}.tmp.{os.getpid()}"
            try:
                with open(tmp_path, "w", encoding="utf-8") as handle:
                    handle.writelines(kept)
                os.replace(tmp_path, ledger_path)
                _READ_CACHE.clear()
            except OSError as exc:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                return {"path": ledger_path, "removed": 0, "kept": len(kept),
                        "dry_run": dry_run, "error": str(exc)[:120], "examples": []}

        return {
            "path": ledger_path,
            "removed": len(dropped),
            "kept": len(kept),
            "dry_run": dry_run or not dropped,
            "examples": [one_line(entry.get("summary"), 80) for entry in dropped[:3]],
        }

    @classmethod
    def ledger_files(cls, root: Optional[str] = None, max_depth: int = 3) -> List[str]:
        """Every mistakes ledger in a workspace tree, plus the global one.

        A test run, a worktree and a sub-package each get their own
        `<dir>/.tokensafe/mistakes.jsonl`, so pruning one of them is the same
        cleanup repeated by hand.
        """
        from tokensafe.repo_layout import DEFAULT_IGNORED_DIRS

        start = os.path.abspath(root or os.getcwd())
        base_depth = start.rstrip(os.sep).count(os.sep)
        skip = DEFAULT_IGNORED_DIRS
        found: List[str] = []
        for dirpath, dirnames, filenames in os.walk(start):
            depth = dirpath.rstrip(os.sep).count(os.sep) - base_depth
            if depth >= max_depth:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if d not in skip]
            if "mistakes.jsonl" in filenames and os.path.basename(dirpath) == ".tokensafe":
                found.append(os.path.join(dirpath, "mistakes.jsonl"))
        try:
            global_ledger = os.path.join(resolve_data_dir(), "mistakes.jsonl")
        except Exception:
            global_ledger = ""
        if global_ledger and os.path.exists(global_ledger) and global_ledger not in found:
            found.append(global_ledger)
        return found


    _team_mistakes_cache: List[Dict[str, Any]] = []
    _team_mistakes_fetched_at: float = 0.0
    _team_mistakes_lock = threading.Lock()

    TEAM_MISTAKE_MAX_AGE_SEC = 30 * 86400

    @classmethod
    def _team_repo_fingerprint(cls, project_root: Optional[str] = None) -> str:
        # Must match the team cache namespace: a cwd hash meant two clones of
        # the same repository never saw each other's mistakes.
        try:
            from tokensafe.team_cache import TeamCache
            root = os.path.abspath(project_root or os.getcwd())
            cached = TeamCache._repo_scope_cache.get(root)
            if cached is not None:
                return cached
            if root == os.path.abspath(os.getcwd()):
                return TeamCache._repo_scope()
        except Exception as _ts_exc:
            _ts_record_swallowed('mistakes', _ts_exc)
        root = os.path.abspath(project_root or os.getcwd())
        return hashlib.sha256(root.encode("utf-8", "ignore")).hexdigest()[:16]

    @classmethod
    def _filter_team_mistakes(cls, entries: List[Dict[str, Any]], project_root: Optional[str], now: float) -> List[Dict[str, Any]]:
        # Age and repository binding: an entry from an unrelated checkout (or
        # from months ago) must not be injected as if it were local guidance.
        repo = cls._team_repo_fingerprint(project_root)
        cutoff = now - cls.TEAM_MISTAKE_MAX_AGE_SEC
        filtered: List[Dict[str, Any]] = []
        for entry in entries:
            try:
                ts = float(entry.get("timestamp") or 0)
            except (TypeError, ValueError):
                ts = 0.0
            if ts and ts < cutoff:
                continue
            if entry.get("repo") != repo:
                continue
            if entry.get("status") == "resolved":
                continue
            fixed_commit = str(entry.get("fixed_in_commit") or "")
            if fixed_commit and project_root:
                local_head = cls._read_git_head(project_root)
                if local_head and cls._git_is_ancestor(fixed_commit, local_head, project_root):
                    continue
            tm_rel = str(entry.get("rel_path") or "")
            tm_sha = str(entry.get("content_sha256") or "")
            if tm_rel and tm_sha and project_root:
                tm_abs = os.path.join(project_root, tm_rel)
                if os.path.isfile(tm_abs) and cls._file_sha256(tm_abs) != tm_sha:
                    continue
            summary = str(entry.get("summary") or "")[:200]
            if not summary:
                continue
            entry = dict(entry)
            entry["summary"] = summary
            # Team trust policy (audit §7.7): require signed entries and/or a
            # pinned signer when the repository asks for it.
            try:
                from tokensafe.team_policy import TeamPolicy
                accepted, _reason = TeamPolicy.mistake_trust(entry, project_root)
                if not accepted:
                    continue
            except Exception as _ts_exc:
                _ts_record_swallowed('mistakes', _ts_exc)
            filtered.append(entry)
        return filtered

    @classmethod
    def get_team_mistakes(cls, project_root: Optional[str] = None, timeout: float = 0.6) -> List[Dict[str, Any]]:
        """Retrieves scrubbed dead-end summaries shared across team members with 300s TTL cache."""
        now = time.time()
        with cls._team_mistakes_lock:
            if cls._team_mistakes_fetched_at > 0 and (now - cls._team_mistakes_fetched_at < 300.0):
                return cls._filter_team_mistakes(list(cls._team_mistakes_cache), project_root, now)

        try:
            from tokensafe.team_cache import TeamCache
            raw_entries = TeamCache.list_entries("TEAM_MISTAKE", limit=10, timeout=timeout)
            parsed: List[Dict[str, Any]] = []
            for item in raw_entries:
                val = item.get("value") or item.get("cached_value")
                provenance = {k: item[k] for k in ("key_id", "author_email", "signature", "signed_at")
                              if item.get(k)}
                if isinstance(val, str):
                    try:
                        p_val = json.loads(val)
                        if isinstance(p_val, dict):
                            p_val.update(provenance)
                            parsed.append(p_val)
                        else:
                            parsed.append(dict(provenance, summary=str(val)[:120]))
                    except Exception:
                        parsed.append(dict(provenance, summary=str(val)[:120]))
                elif isinstance(val, dict):
                    parsed.append(dict(val, **provenance))

            filtered = cls._filter_team_mistakes(parsed, project_root, now)
            with cls._team_mistakes_lock:
                cls._team_mistakes_cache = parsed
                cls._team_mistakes_fetched_at = now
            return filtered
        except Exception:
            with cls._team_mistakes_lock:
                cls._team_mistakes_fetched_at = now
                cached = list(cls._team_mistakes_cache)
            return cls._filter_team_mistakes(cached, project_root, now)

    @classmethod
    def should_force_ask(
        cls,
        target: str,
        action_type: str = "command",
        project_root: Optional[str] = None
    ) -> Tuple[bool, str]:
        """
        Two-tier hybrid escalation policy:
        - Returns (True, reason) ONLY if identical action/target failed > 2 times in last 30 minutes.
        - Returns (False, reason) if 1-2 failures exist (soft advisory warning).
        - Returns (False, "") if no recent failure detected.
        """
        if not target:
            return False, ""
        norm_target = target.strip().lower()
        now = time.time()
        window = 1800.0  # 30 minutes
        mistakes = cls.list_mistakes(project_root=project_root, active_only=True)

        matching = []
        for m in mistakes:
            if now - float(m.get("timestamp", 0) or 0) > window:
                continue
            f = (m.get("file") or "").lower()
            s = (m.get("summary") or "").lower()
            det = (m.get("details") or "").lower()

            matched = False
            if len(norm_target) >= 12:
                # Substring matching for longer specific commands or file paths
                if (f and f in norm_target) or (norm_target in s) or (norm_target in det):
                    matched = True
            else:
                # Short targets (e.g. "npm", "ls"): exact equality against file, summary, or extracted command prefix
                cmd_part = s.split(":", 1)[0].strip() if ":" in s else s.split()[0] if s.split() else ""
                if (f and norm_target == f) or (norm_target == s) or (norm_target == cmd_part):
                    matched = True

            if matched:
                matching.append(m)

        count = len(matching)
        if count > 2:
            last = matching[-1].get("summary", "")
            return True, f"Dead-End Loop: Action on '{target[:60]}' repeatedly failed {count}x in last 30m. Prior failure: {last}"
        elif count > 0:
            last = matching[-1].get("summary", "")
            return False, f"Advisory: Prior failure recorded on '{target[:50]}': {last}"
        return False, ""

    #: A guard entry is guidance for the work in front of the agent, not a
    #: history lesson: a 50-hour-old truncated command from another session reads
    #: as this task's prior context and is simply wrong. Override with
    #: TOKENSAFE_MISTAKE_TTL_HOURS (0 disables the age filter).
    GUARD_MAX_AGE_HOURS = 72.0
    COMMAND_FAILURE_TTL_HOURS = 2.0
    INLINE_SCRIPT_TTL_MINUTES = 30.0
    GUARD_LINE_CHARS = 96
    GUARD_MAX_CHARS = 420

    @classmethod
    def _guard_max_age_seconds(cls) -> float:
        raw = os.environ.get("TOKENSAFE_MISTAKE_TTL_HOURS")
        try:
            hours = float(raw) if raw not in (None, "") else cls.GUARD_MAX_AGE_HOURS
        except (TypeError, ValueError):
            hours = cls.GUARD_MAX_AGE_HOURS
        return max(0.0, hours) * 3600.0

    @staticmethod
    def _age_label(timestamp: Any, now: float) -> str:
        try:
            ts = float(timestamp or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if ts <= 0:
            return "earlier"
        seconds = max(0.0, now - ts)
        if seconds < 90:
            return "just now"
        if seconds < 3600:
            return f"{int(seconds // 60)}m ago"
        if seconds < 86400:
            return f"{int(seconds // 3600)}h ago"
        return f"{int(seconds // 86400)}d ago"

    @staticmethod
    def _fit_guard_line(text: Any, limit: int) -> str:
        """Casts summary to one line while preserving the error reason after ' — '."""
        collapsed = one_line(text, 0)
        if limit <= 0 or len(collapsed) <= limit:
            return collapsed
        sep = " — "
        if sep in collapsed:
            head, reason = collapsed.rsplit(sep, 1)
            max_reason = max(24, min(len(reason), limit // 2))
            reason_fit = one_line(reason, max_reason)
            head_budget = limit - len(sep) - len(reason_fit)
            if head_budget >= 20:
                if len(head) > head_budget:
                    # Prefer keeping the command/verb prefix intact (readable tail ellipsis)
                    # instead of chopping a short path/flag into `random…quit-after 60`.
                    keep_l = max(16, head_budget - 1)
                    if head_budget >= 68:
                        keep_l = max(28, int(head_budget * 0.65))
                        keep_r = max(0, head_budget - keep_l - 1)
                        head_fit = f"{head[:keep_l].rstrip()}…{head[-keep_r:].lstrip()}" if keep_r >= 14 else f"{head[:head_budget - 1].rstrip()}…"
                    else:
                        head_fit = f"{head[:keep_l].rstrip()}…"
                else:
                    head_fit = head
                return f"{head_fit}{sep}{reason_fit}"
        return one_line(collapsed, limit)

    @staticmethod
    def _guard_key(summary: str) -> str:
        """Identity of a dead-end for display: counts and whitespace do not matter.

        `smart_read_file failed 2x` and `... 3x` are one dead-end, and the ledger
        collected them as two entries that ate two of the three guard slots.
        """
        return re.sub(r"\d+", "#", " ".join(str(summary or "").lower().split()))

    @classmethod
    def _monorepo_subrepos(cls, project_root: Optional[str]) -> List[str]:
        if not project_root or not os.path.isdir(project_root) or os.path.exists(os.path.join(project_root, ".git")):
            return []
        try:
            children = []
            for name in os.listdir(project_root):
                cand = os.path.join(project_root, name)
                if os.path.isdir(cand) and os.path.exists(os.path.join(cand, ".git")):
                    children.append(name)
            return children
        except OSError:
            return []

    @classmethod
    def _detect_active_subrepo(cls, project_root: str, subrepos: List[str], session_id: Optional[str]) -> Optional[str]:
        if not subrepos or not session_id:
            return None
        try:
            import glob
            from tokensafe.paths import resolve_data_dir
            data_dir = resolve_data_dir()
            best_ts = -1.0
            best_sub = None
            real_root = os.path.realpath(project_root)
            for pattern in ("active_conv_*.json", "active_prompt_*.json"):
                for p in glob.glob(os.path.join(data_dir, pattern)):
                    try:
                        with open(p, "r", encoding="utf-8") as fh:
                            d = json.load(fh)
                        if str(d.get("conversation_id") or "") != str(session_id):
                            continue
                        ts = float(d.get("ts") or 0)
                        if ts <= best_ts:
                            continue
                        cand_root = str(d.get("root") or "")
                        if cand_root and os.path.realpath(cand_root) != real_root:
                            rel = os.path.relpath(os.path.realpath(cand_root), real_root)
                            top = rel.split(os.sep, 1)[0]
                            if top in subrepos:
                                best_ts, best_sub = ts, top
                    except Exception as _ts_exc:
                        _ts_record_swallowed('mistakes', _ts_exc)
                        continue
            return best_sub
        except Exception:
            return None

    @staticmethod
    def _belongs_to_other_subrepo(entry: Dict[str, Any], active_subrepo: str, subrepos: List[str]) -> bool:
        hay = f"{entry.get('file') or ''} {entry.get('summary') or ''} {entry.get('details') or ''}".lower()
        for sub in subrepos:
            if sub == active_subrepo:
                continue
            s_low = sub.lower()
            if f"/{s_low}/" in hay or f"{s_low}/" in hay or f"/{s_low}" in hay:
                if f"/{active_subrepo.lower()}" not in hay and f"{active_subrepo.lower()}/" not in hay:
                    return True
        return False

    @classmethod
    def get_guard_prompt(
        cls,
        project_root: Optional[str] = None,
        max_items: int = 3,
        include_team: bool = True,
        session_id: Optional[str] = None,
    ) -> Optional[str]:
        """
        Generates a compact prompt guard from recent active local and team mistakes.
        Injectable into system instructions or PreInvocation hooks.
        """
        now = time.time()
        cutoff = now - cls._guard_max_age_seconds() if cls._guard_max_age_seconds() > 0 else 0.0
        if project_root:
            cls.revalidate_against_code(project_root=project_root, min_interval_sec=5.0)
        local_mistakes = cls.list_mistakes(project_root=project_root, active_only=True)
        team_mistakes = cls.get_team_mistakes(project_root=project_root) if include_team else []
        subrepos = cls._monorepo_subrepos(project_root)
        active_sub = cls._detect_active_subrepo(project_root, subrepos, session_id) if (project_root and subrepos) else None

        def _command_ttl_cutoff() -> float:
            raw = os.environ.get("TOKENSAFE_COMMAND_MISTAKE_TTL_HOURS")
            if raw not in (None, ""):
                try:
                    hrs = float(raw)
                except (TypeError, ValueError):
                    hrs = cls.COMMAND_FAILURE_TTL_HOURS
                return now - max(0.0, hrs) * 3600.0 if hrs > 0 else 0.0
            global_raw = os.environ.get("TOKENSAFE_MISTAKE_TTL_HOURS")
            if global_raw not in (None, ""):
                return cutoff
            return now - cls.COMMAND_FAILURE_TTL_HOURS * 3600.0

        cmd_cutoff = _command_ttl_cutoff() if cutoff else 0.0
        inline_cutoff = (now - cls.INLINE_SCRIPT_TTL_MINUTES * 60.0) if cutoff else 0.0

        def _fresh(entry: Dict[str, Any]) -> bool:
            if not cutoff:
                return True
            try:
                ts = float(entry.get("timestamp") or 0)
            except (TypeError, ValueError):
                return True
            if ts == 0:
                return True
            src = str(entry.get("source") or "")
            if src == "mcp_repeat":
                return (not cmd_cutoff) or ts >= cmd_cutoff
            is_unanchored_cmd = (
                src in ("command_failure", "subagent_command_failure")
                and not entry.get("rel_path")
                and not entry.get("file")
            )
            if is_unanchored_cmd:
                summary_txt = str(entry.get("summary") or "") + " " + str(entry.get("details") or "")
                if cls._is_inline_script_command(summary_txt):
                    return ts >= inline_cutoff
                return (not cmd_cutoff) or ts >= cmd_cutoff
            return ts >= cutoff

        lines = ["[TokenSafe Anti-Stuck Guard: Prior Dead-Ends to Avoid]:"]
        seen = set()

        # Newest first, one line per distinct dead-end.
        for m in reversed([e for e in local_mistakes if _fresh(e)]):
            if len(lines) - 1 >= max_items:
                break
            if active_sub and cls._belongs_to_other_subrepo(m, active_sub, subrepos):
                continue
            summary = cls._fit_guard_line(m.get("summary"), cls.GUARD_LINE_CHARS)
            key = cls._guard_key(summary)
            if not summary or key in seen or summary.endswith(":"):
                # A summary ending in a colon was cut before the part that
                # identifies the dead-end ("… stuck in 300x loop with target:")
                # — and rows like it predate the empty-target filter.
                continue
            seen.add(key)
            f = one_line(m.get("file"), 40)
            f_low = f.lower()
            s_low = summary.lower()
            if f and (s_low == f_low or s_low.startswith(f_low + " ") or s_low.startswith(f_low + ":")):
                f_prefix = ""
            else:
                f_prefix = f"{f}: " if f else ""
            lines.append(f"• {cls._age_label(m.get('timestamp'), now)}: {f_prefix}{summary}")

        # Merge up to 2 unique team mistakes
        team_added = 0
        for tm in team_mistakes:
            if team_added >= 2 or len(lines) - 1 >= max_items + 2:
                break
            summary = cls._fit_guard_line(tm.get("summary"), cls.GUARD_LINE_CHARS)
            key = cls._guard_key(summary)
            if not summary or key in seen:
                continue
            seen.add(key)
            tf = one_line(tm.get("file"), 40)
            tf_prefix = f"{tf}: " if tf else ""
            lines.append(
                f"• {cls._age_label(tm.get('timestamp'), now)}: team: {tf_prefix}{summary}"
            )
            team_added += 1

        if len(lines) == 1:
            return None

        # Byte budget: a guard that outweighs the hint it protects is a tax.
        while len(lines) > 1 and len("\n".join(lines)) > cls.GUARD_MAX_CHARS:
            lines.pop()

        return "\n".join(lines)
