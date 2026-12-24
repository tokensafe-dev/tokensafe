"""Project memory that survives sessions — machine-local, never in the repo.

`mistakes.jsonl` already remembers dead ends per project; this module adds the
three kinds of memory an agent cannot re-derive cheaply: decisions (why a shape
was chosen), known-good commands (what actually passed here), and free-form
notes/preferences.

Storage: ``~/.tokensafe/data/projects/<sha256(realpath(root))[:16]>/memory.json``
Written atomically (``tokensafe.atomic_io``) and redacted through ``secret_redactor``
before it touches disk. Nothing is ever written into the workspace, so memory
cannot leak into a public repository through a commit.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import hashlib
import json
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional

from typing import Any, Dict, List, Optional, Sequence

from tokensafe.atomic_io import write_text_atomic
from tokensafe.paths import resolve_data_dir, resolve_git_common_dir

MEMORY_SCHEMA_VERSION = 3
MAX_DECISIONS = 100
MAX_AUTO_DECISIONS = 30
MAX_SUPERSEDED = 50
MAX_NOTES = 100
MAX_COMMANDS = 50
MAX_TEXT_CHARS = 2000
MAX_COMMAND_CHARS = 200
MAX_PENDING = 5
PENDING_TTL_DAYS = 7

_KINDS = ("decision", "note", "preference")
_SOURCES = ("manual", "auto_stop", "tool", "subagent", "ci", "runtime")
_AUTHORS = ("user", "agent", "tool")
_STAT_KEYS = ("constraints", "confirmed", "dropped", "repeats", "superseded", "trust_blocked", "zero_injects")
# Shapes the keyword extractor used to store: marketing prose, browser
# accessibility snapshots, step metadata, and the agent's own sentences
# about the memory tool. They are rejected on write and hidden on read.
_NOISE_TOKENS = (
    "[ref=",
    "[expanded]",
    "[cursor=",
    "system-reminder",
    "task-notification",
    "local-command-caveat",
    "file://",
    "artifact uri",
    "session_context(",
    'action="',
    "action='",
)
_META_PREFIXES = ("created at:", "completed at:", "step_index", "[{", "comments on ")
MAX_NOISE_FREE_CHARS = 600

def _legacy_project_key(root: str) -> str:
    return hashlib.sha256(os.path.realpath(os.path.abspath(root or ".")).encode("utf-8")).hexdigest()[:16]


def project_key(root: str) -> str:
    common = resolve_git_common_dir(root)
    target = common if common else os.path.realpath(os.path.abspath(root or "."))
    return hashlib.sha256(target.encode("utf-8")).hexdigest()[:16]


def _legacy_memory_path(root: str) -> str:
    return os.path.join(resolve_data_dir(), "projects", _legacy_project_key(root), "memory.json")


def memory_path(root: str) -> str:
    return os.path.join(resolve_data_dir(), "projects", project_key(root), "memory.json")


def _entry_trust_ring(entry: Dict[str, Any]) -> str:
    from tokensafe.memory_guard import TRUST_RING_ORDER, resolve_trust_ring

    existing = str(entry.get("trust_ring") or "").strip().upper()
    if existing in TRUST_RING_ORDER:
        return existing
    return resolve_trust_ring(str(entry.get("author") or ""), str(entry.get("source") or ""))
def _empty() -> Dict[str, Any]:
    return {
        "version": MEMORY_SCHEMA_VERSION,
        "updated_at": 0.0,
        "decisions": [],
        "notes": [],
        "pending": [],
        "preferences": {},
        "commands": [],
        "stats": {key: 0 for key in _STAT_KEYS},
    }


def _redact(text: str) -> str:
    try:
        from tokensafe.secret_redactor import SecretRedactor

        cleaned, _count, _kinds = SecretRedactor.redact_text(text)
        return cleaned
    except Exception:
        return text


def is_noise_text(text: str) -> bool:
    """True when text is a fragment, metadata, or machine output — never a decision.

    Applied on write (auto extraction) and on read (``visible_entries``), so rows
    stored by older versions stop reaching the brief without deleting data.
    """
    clean = " ".join(str(text or "").split()).strip()
    if len(clean.split()) < 5:
        return True
    lowered = clean.lower()
    if lowered.startswith("..."):
        return True
    if any(token in lowered for token in _NOISE_TOKENS):
        return True
    if lowered[:40].startswith(_META_PREFIXES) or clean[:1] in "{<[":
        return True
    if len(clean) > MAX_NOISE_FREE_CHARS and not any(ch in clean for ch in ".!?"):
        return True
    return False


def _normalize_files(root: str, files: Optional[List[str]]) -> List[str]:
    """Relative paths for everything inside the workspace, basenames outside.

    An absolute path from another machine breaks staleness checks and would be
    meaningless after a memory sync, so it never reaches the store.
    """
    out: List[str] = []
    root_real = os.path.realpath(str(root or "."))
    for raw in files or []:
        rel = str(raw or "").strip()
        if not rel:
            continue
        if os.path.isabs(rel):
            real = os.path.realpath(rel)
            try:
                inside = os.path.commonpath([root_real, real]) == root_real
            except ValueError:
                inside = False
            rel = os.path.relpath(real, root_real) if inside else os.path.basename(real)
        # Forward slashes keep a synced path readable on the other OS.
        out.append(rel.replace(os.sep, "/")[:200])
    return out[:20]


# Commands are classified by the program that actually runs, per shell segment:
# a substring check saw "unittest discover" inside `ps aux | grep ...` and filed
# a process listing as a known-good test command (2026-12-18 transcript).
_SHELL_WRAPPERS = frozenset({"sudo", "time", "nohup", "exec", "command", "env"})
_RUNNER_WRAPPERS = frozenset({"npx", "bunx", "pnpx"})
_VIEWER_PROGRAMS = frozenset({
    "ps", "grep", "egrep", "fgrep", "rg", "ag", "ack", "head", "tail", "cat", "ls",
    "find", "sed", "awk", "gawk", "wc", "sort", "uniq", "cut", "tr", "echo", "printf",
    "true", "false", "which", "type", "file", "stat", "du", "df", "date", "sleep",
    "kill", "pkill", "pgrep", "pwd", "tree", "less", "more", "top", "lsof", "netstat",
    "xargs", "set", "export", "cd", "pushd", "popd", "id", "whoami", "uname", "open",
})
_TEST_PROGRAMS = frozenset({
    "pytest", "py.test", "vitest", "jest", "phpunit", "rspec", "tox", "nosetests",
    "ava", "mocha", "ctest", "playwright",
})
_LINT_PROGRAMS = frozenset({
    "eslint", "ruff", "flake8", "mypy", "pyright", "biome", "stylelint",
    "golangci-lint", "prettier",
})
_BUILD_PROGRAMS = frozenset({"tsc", "webpack", "esbuild", "rollup", "parcel", "swc"})
_DEV_PROGRAMS = frozenset({
    "vite", "nodemon", "uvicorn", "gunicorn", "flask", "streamlit", "hugo", "jekyll",
})
_SCRIPT_TOKENS = (
    ("test", ("test", "pytest", "unittest", "vitest", "jest", "spec")),
    ("build", ("build", "compile", "bundle")),
    ("lint", ("lint", "ruff", "eslint", "flake8", "mypy", "typecheck")),
    ("dev", ("dev", "serve", "start", "watch")),
    ("install", ("install", "add")),
)


def _script_kind(script: str) -> str:
    lowered = str(script or "").lower()
    if not lowered:
        return ""
    for kind, tokens in _SCRIPT_TOKENS:
        if any(token in lowered for token in tokens):
            return kind
    return ""


def _first_positional(rest: List[str]) -> str:
    for word in rest:
        if not word.startswith("-"):
            return word
    return ""


def _runner_kind(prog: str, rest: List[str]) -> str:
    pos = _first_positional(rest)
    if prog in _TEST_PROGRAMS:
        return "test"
    if prog in ("python", "python3", "py", "node") and "-m" in rest:
        idx = rest.index("-m")
        module = rest[idx + 1] if idx + 1 < len(rest) else ""
        return "test" if module in ("pytest", "unittest", "nose", "tox") else ""
    if prog in ("go", "cargo", "dotnet", "mvn", "mvnw", "gradle", "gradlew", "mix", "rake", "swift", "zig", "deno"):
        if pos == "test":
            return "test"
        if pos in ("build", "b"):
            return "build"
        if prog == "cargo" and pos == "clippy":
            return "lint"
        if pos in ("install", "add", "get", "fetch"):
            return "install"
        return ""
    if prog in ("npm", "pnpm", "yarn", "bun"):
        if not pos:
            return ""
        if pos in ("test", "t"):
            return "test"
        if pos in ("install", "i", "ci", "add", "uninstall", "remove", "update", "up"):
            return "install"
        if pos in ("exec", "dlx", "x"):
            idx = rest.index(pos)
            tail = rest[idx + 1:]
            return _runner_kind(os.path.basename(tail[0]).lower(), tail[1:]) if tail else ""
        if pos == "run":
            script = next((w for w in rest[rest.index("run") + 1:] if not w.startswith("-")), "")
            return _script_kind(script)
        return _script_kind(pos)
    if prog in ("make", "just"):
        return _script_kind(pos)
    if prog in _BUILD_PROGRAMS:
        if prog == "tsc" and "--noemit" in rest:
            return "lint"
        return "build"
    if prog in _LINT_PROGRAMS:
        return "lint"
    if prog in _DEV_PROGRAMS:
        if prog == "vite":
            return "build" if pos == "build" else "dev"
        return "dev"
    if prog == "next":
        return "build" if pos == "build" else ("lint" if pos == "lint" else "dev")
    if prog in ("pip", "pip3", "poetry", "uv"):
        return "install" if pos in ("install", "add", "sync") else ""
    if prog in ("brew", "apt", "apt-get", "gem"):
        return "install" if pos == "install" else ""
    if prog in ("git", "gh"):
        return "git"
    return ""


def _command_kind(cmd: str) -> str:
    """Classify by the program that actually runs, segment by segment."""
    for segment in re.split(r"\s*(?:&&|\|\||;|\|)\s*", str(cmd or "")):
        words = segment.strip().split()
        while words:
            head = words[0]
            if head in _SHELL_WRAPPERS:
                words.pop(0)
                continue
            if "=" in head and not head.startswith("-") and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", head):
                words.pop(0)
                continue
            break
        if not words:
            continue
        prog = os.path.basename(words[0]).lower()
        rest = [word.lower() for word in words[1:]]
        while prog in _RUNNER_WRAPPERS and rest:
            prog = os.path.basename(rest.pop(0)).lower()
        if prog in _VIEWER_PROGRAMS:
            continue
        kind = _runner_kind(prog, rest)
        if kind:
            return kind
    return "other"

def _prune_data(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Drop noise rows and expired candidates in place; return what was dropped."""
    dropped: List[Dict[str, Any]] = []
    for bucket in ("decisions", "notes"):
        keep: List[Dict[str, Any]] = []
        for entry in data.get(bucket) or []:
            if isinstance(entry, dict) and is_noise_text(entry.get("text", "")):
                dropped.append(entry)
            else:
                keep.append(entry)
        data[bucket] = keep
    cutoff = time.time() - PENDING_TTL_DAYS * 86400
    pending: List[Dict[str, Any]] = []
    for entry in data.get("pending") or []:
        if isinstance(entry, dict) and float(entry.get("ts") or 0.0) < cutoff:
            dropped.append(entry)
        else:
            pending.append(entry)
    data["pending"] = pending
    return dropped


def _stats_from_data(data: Dict[str, Any], days: int) -> Dict[str, Any]:
    """Corpus size, acceptance and repeats — the numbers a sync must move."""
    cutoff = time.time() - max(1, int(days or 30)) * 86400
    pending_cutoff = time.time() - PENDING_TTL_DAYS * 86400

    def _visible_recent(rows: Any) -> List[Dict[str, Any]]:
        return [
            entry for entry in rows or []
            if isinstance(entry, dict)
            and float(entry.get("ts") or 0.0) >= cutoff
            and not is_noise_text(entry.get("text", ""))
        ]

    decisions = _visible_recent(data.get("decisions"))
    counters = data.get("stats") if isinstance(data.get("stats"), dict) else {}
    confirmed = int(counters.get("confirmed") or 0)
    dropped = int(counters.get("dropped") or 0)
    decided = confirmed + dropped
    pending = [
        entry for entry in data.get("pending") or []
        if isinstance(entry, dict) and float(entry.get("ts") or 0.0) >= pending_cutoff
    ]
    return {
        "constraints": sum(1 for entry in decisions if entry.get("author") == "user"),
        "agent_decisions": sum(1 for entry in decisions if entry.get("author") != "user"),
        "pending": len(pending),
        "confirmed": confirmed,
        "dropped": dropped,
        "acceptance_pct": round(100.0 * confirmed / decided) if decided else None,
        "repeats": int(counters.get("repeats") or 0),
        "superseded": int(counters.get("superseded") or 0),
        "trust_blocked": int(counters.get("trust_blocked") or 0),
        "zero_injects": int(counters.get("zero_injects") or 0),
        "noise_hidden": sum(
            1 for entry in data.get("decisions") or []
            if isinstance(entry, dict) and is_noise_text(entry.get("text", ""))
        ),
    }
class ProjectMemory:
    """Read-modify-write memory for one workspace root."""

    def __init__(self, root: str = "."):
        self.root = os.path.realpath(os.path.abspath(root or "."))
        self.path = memory_path(self.root)

    # ------------------------------------------------------------------ io
    def _normalize_loaded(self, data: Dict[str, Any]) -> Dict[str, Any]:
        base = _empty()
        for key, value in data.items():
            if key in base or key == "migrated_from":
                base[key] = value
        for key in ("decisions", "notes", "commands", "pending"):
            if not isinstance(base[key], list):
                base[key] = []
        if not isinstance(base["preferences"], dict):
            base["preferences"] = {}
        for bucket in ("decisions", "notes", "pending"):
            for entry in base[bucket]:
                if not isinstance(entry, dict):
                    continue
                if entry.get("author") not in _AUTHORS:
                    entry["author"] = "agent"
                entry["trust_ring"] = _entry_trust_ring(entry)
                if bucket in ("decisions", "notes") and not entry.get("status"):
                    entry["status"] = "active"
        raw_stats = data.get("stats")
        stats = {key: 0 for key in _STAT_KEYS}
        if isinstance(raw_stats, dict):
            for key in _STAT_KEYS:
                try:
                    stats[key] = int(raw_stats.get(key) or 0)
                except (TypeError, ValueError):
                    pass
        base["stats"] = stats
        return base

    def load(self) -> Dict[str, Any]:
        read_path = self.path
        migrated_from = ""
        if not os.path.isfile(read_path):
            legacy = _legacy_memory_path(self.root)
            if legacy != read_path and os.path.isfile(legacy):
                read_path = legacy
                migrated_from = _legacy_project_key(self.root)
        try:
            with open(read_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                return _empty()
        except (OSError, ValueError):
            return _empty()
        base = self._normalize_loaded(data)
        if migrated_from:
            base["migrated_from"] = migrated_from
            try:
                self._save(base)
            except OSError as _ts_exc:
                _ts_record_swallowed('project_memory', _ts_exc)
        return base

    def _save(self, data: Dict[str, Any]) -> None:
        data["version"] = MEMORY_SCHEMA_VERSION
        data["updated_at"] = time.time()
        write_text_atomic(self.path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        data["version"] = MEMORY_SCHEMA_VERSION
        data["updated_at"] = time.time()
        write_text_atomic(self.path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

    # -------------------------------------------------------------- writes
    def remember(
        self,
        kind: str,
        text: str,
        files: Optional[List[str]] = None,
        source: str = "manual",
        author: str = "agent",
        why: str = "",
        confirmed_from: str = "",
        supersedes: str = "",
        topic: str = "",
        source_texts: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        from tokensafe.memory_guard import TRUST_RING_ORDER, can_mutate_ring, resolve_trust_ring

        kind = (kind or "decision").strip().lower()
        if kind not in _KINDS:
            kind = "note"
        src = (source or "manual").strip().lower()
        if src not in _SOURCES:
            src = "manual"
        who = (author or "agent").strip().lower()
        if who not in _AUTHORS:
            who = "agent"
        actor_ring = resolve_trust_ring(who, src)
        cleaned = _redact(str(text or "").strip())[:MAX_TEXT_CHARS]
        if not cleaned:
            raise ValueError("memory text is empty")
        reason = _redact(str(why or "").strip())[:600]
        norm_topic = " ".join(str(topic or "").strip().lower().split())[:64]
        target_sup_id = str(supersedes or "").strip()
        # Memory poisoning & literal provenance: anything the user did not write
        # and a human did not add by hand, is screened before it becomes durable.
        if kind != "preference" and who != "user" and src != "manual":
            try:
                from tokensafe import memory_guard as _memory_guard
                verdict = _memory_guard.screen_entry(
                    cleaned, source=src, author=who, source_texts=source_texts,
                )
            except Exception:
                verdict = {"suspect": False, "reasons": []}
            if verdict.get("suspect"):
                queued = self.add_pending(cleaned, files=files, reason="screened", source=src if src in _SOURCES else "auto_stop")
                try:
                    _memory_guard.record_quarantined(
                        {"kind": kind, "text": cleaned, "source": src, "author": who,
                         "trust_ring": actor_ring, "reasons": verdict.get("reasons", [])},
                        root=self.root,
                    )
                except Exception as _ts_exc:
                    _ts_record_swallowed('project_memory', _ts_exc)
                return {
                    "id": (queued or {}).get("id", ""),
                    "kind": kind,
                    "trust_ring": actor_ring,
                    "quarantined": True,
                    "reasons": verdict.get("reasons", []),
                }
        data = self.load()
        now = time.time()
        if kind == "preference":
            key_part, _, value_part = cleaned.partition("=")
            key = key_part.strip().lower().replace(" ", "_")[:64]
            value = (value_part or cleaned).strip()[:200]
            data["preferences"][key or "note"] = value
            self._save(data)
            return {"id": f"pref:{key}", "kind": "preference", "key": key, "value": value, "trust_ring": actor_ring}

        bucket = "decisions" if kind == "decision" else "notes"
        normalized = " ".join(cleaned.split()).lower()
        normalized_files = _normalize_files(self.root, files)

        # Identify explicit SUPERSEDE or same-topic replacement targets among active entries.
        sup_targets: List[Dict[str, Any]] = []
        if target_sup_id:
            sup_targets = [
                e for e in data[bucket]
                if isinstance(e, dict)
                and str(e.get("id") or "") == target_sup_id
                and e.get("status", "active") != "superseded"
            ]
        elif norm_topic:
            sup_targets = [
                e for e in data[bucket]
                if isinstance(e, dict)
                and str(e.get("topic") or "").strip().lower() == norm_topic
                and e.get("status", "active") != "superseded"
            ]

        # Trust Ring write invariant: lower rings (T/A) can never overwrite/supersede U (or A -> T).
        for target in sup_targets:
            target_ring = _entry_trust_ring(target)
            if not can_mutate_ring(actor_ring, target_ring):
                data["stats"]["trust_blocked"] = int(data["stats"].get("trust_blocked") or 0) + 1
                self._save(data)
                queued = self.add_pending(cleaned, files=files, reason="trust_ring_blocked", source=src)
                return {
                    "id": (queued or {}).get("id", ""),
                    "kind": kind,
                    "blocked_by_trust_ring": True,
                    "actor_ring": actor_ring,
                    "target_ring": target_ring,
                    "target_id": str(target.get("id") or ""),
                    "quarantined": False,
                }

        # Exact-text dedup only against active entries; never downgrade trust_ring.
        for entry in data[bucket]:
            if not isinstance(entry, dict) or entry.get("status", "active") == "superseded":
                continue
            if " ".join(str(entry.get("text", "")).split()).lower() == normalized:
                existing_ring = _entry_trust_ring(entry)
                entry["ts"] = now
                if TRUST_RING_ORDER.get(actor_ring, 1) > TRUST_RING_ORDER.get(existing_ring, 1):
                    entry["trust_ring"] = actor_ring
                    entry["author"] = who
                    entry["source"] = src
                else:
                    entry["trust_ring"] = existing_ring
                if normalized_files and not entry.get("files"):
                    entry["files"] = normalized_files
                if reason and not entry.get("why"):
                    entry["why"] = reason
                if norm_topic and not entry.get("topic"):
                    entry["topic"] = norm_topic
                if who == "user" and kind == "decision":
                    data["stats"]["repeats"] += 1
                self._save(data)
                return entry

        new_id = uuid.uuid4().hex[:12]
        entry: Dict[str, Any] = {
            "id": new_id,
            "kind": kind,
            "source": src,
            "author": who,
            "trust_ring": actor_ring,
            "status": "active",
            "text": cleaned,
            "files": normalized_files,
            "ts": now,
        }
        if reason:
            entry["why"] = reason
        if norm_topic:
            entry["topic"] = norm_topic
        if confirmed_from:
            entry["confirmed_from"] = str(confirmed_from)[:16]
        if sup_targets:
            entry["supersedes"] = str(sup_targets[0].get("id") or "")
            for target in sup_targets:
                target["status"] = "superseded"
                target["superseded_by"] = new_id
                target["superseded_at"] = now
                data["stats"]["superseded"] = int(data["stats"].get("superseded") or 0) + 1
        if who == "user" and kind == "decision":
            data["stats"]["constraints"] += 1
        data[bucket].insert(0, entry)
        if kind == "decision":
            active = [e for e in data[bucket] if e.get("status", "active") != "superseded"]
            superseded = [e for e in data[bucket] if e.get("status", "active") == "superseded"]
            manual_entries = [e for e in active if e.get("source", "manual") != "auto_stop"][:MAX_DECISIONS]
            auto_entries = [e for e in active if e.get("source", "manual") == "auto_stop"][:MAX_AUTO_DECISIONS]
            superseded.sort(key=lambda e: float(e.get("superseded_at") or e.get("ts") or 0.0), reverse=True)
            combined = manual_entries + auto_entries + superseded[:MAX_SUPERSEDED]
            combined.sort(key=lambda e: float(e.get("ts") or 0.0), reverse=True)
            data[bucket] = combined
        else:
            active_notes = [e for e in data[bucket] if e.get("status", "active") != "superseded"][:MAX_NOTES]
            sup_notes = [e for e in data[bucket] if e.get("status", "active") == "superseded"][:MAX_SUPERSEDED]
            data[bucket] = active_notes + sup_notes
        self._save(data)
        return entry
        self._save(data)
        return entry

    def add_pending(
        self,
        text: str,
        files: Optional[List[str]] = None,
        reason: str = "agent",
        source: str = "auto_stop",
    ) -> Optional[Dict[str, Any]]:
        """Queue a guess for the human; it never becomes a decision silently."""
        cleaned = _redact(str(text or "").strip())[:MAX_TEXT_CHARS]
        if is_noise_text(cleaned):
            return None
        data = self.load()
        normalized = " ".join(cleaned.split()).lower()
        for entry in data["decisions"]:
            if " ".join(str(entry.get("text", "")).split()).lower() == normalized:
                return None
        for entry in data["pending"]:
            if " ".join(str(entry.get("text", "")).split()).lower() == normalized:
                entry["ts"] = time.time()
                self._save(data)
                return entry
        now = time.time()
        cutoff = now - PENDING_TTL_DAYS * 86400
        kept = [e for e in data["pending"] if float(e.get("ts") or 0.0) >= cutoff]
        entry: Dict[str, Any] = {
            "id": uuid.uuid4().hex[:8],
            "kind": "decision",
            "source": source if source in _SOURCES else "auto_stop",
            "author": "agent",
            "reason": str(reason or "agent")[:32],
            "text": cleaned,
            "files": _normalize_files(self.root, files),
            "ts": now,
        }
        kept.insert(0, entry)
        data["pending"] = kept[:MAX_PENDING]
        self._save(data)
        return entry

    def pending(self) -> List[Dict[str, Any]]:
        """Non-expired candidates, newest first."""
        cutoff = time.time() - PENDING_TTL_DAYS * 86400
        return [dict(e) for e in self.load()["pending"] if float(e.get("ts") or 0.0) >= cutoff]

    def confirm(self, entry_id: str) -> Optional[Dict[str, Any]]:
        """Promote a candidate after the human said yes."""
        target = str(entry_id or "").strip()
        if not target:
            return None
        data = self.load()
        chosen = next((e for e in data["pending"] if str(e.get("id")) == target), None)
        if not chosen:
            return None
        data["pending"] = [e for e in data["pending"] if str(e.get("id")) != target]
        data["stats"]["confirmed"] += 1
        self._save(data)
        return self.remember(
            "decision",
            str(chosen.get("text") or ""),
            files=chosen.get("files"),
            source="manual",
            author="agent",
            confirmed_from="pending",
        )

    def drop(self, entry_id: str) -> bool:
        target = str(entry_id or "").strip()
        if not target:
            return False
        data = self.load()
        kept = [e for e in data["pending"] if str(e.get("id")) != target]
        if len(kept) == len(data["pending"]):
            return False
        data["pending"] = kept
        data["stats"]["dropped"] += 1
        self._save(data)
        return True

    def visible_entries(self, bucket: str = "decisions", *, include_superseded: bool = False) -> List[Dict[str, Any]]:
        """Stored rows minus noise fragments (and superseded rows unless requested)."""
        data = self.load()
        return [
            e for e in data.get(bucket) or []
            if isinstance(e, dict)
            and not is_noise_text(e.get("text", ""))
            and (include_superseded or e.get("status", "active") != "superseded")
        ]
    def stats(self, days: int = 30) -> Dict[str, Any]:
        """Corpus and acceptance numbers for this project (read-only)."""
        return _stats_from_data(self.load(), days)

    def record_command(
        self,
        cmd: str,
        cwd: str = "",
        exit_code: int = 0,
        error_class: str = "",
        blocked: bool = False,
    ) -> Optional[Dict[str, Any]]:
        cleaned = _redact(" ".join(str(cmd or "").split()))[:MAX_COMMAND_CHARS]
        if not cleaned:
            return None
        kind = _command_kind(cleaned)
        if kind == "other":
            # Known-good commands are the point; ls/cd/git noise is not.
            return None
        data = self.load()
        success = int(exit_code) == 0 and not blocked
        err_cls = str(error_class or "").strip()[:64]
        for entry in data["commands"]:
            if entry.get("cmd") == cleaned:
                entry["ok" if success else "fail"] = int(entry.get("ok" if success else "fail", 0)) + 1
                entry["last_ts"] = time.time()
                if cwd:
                    entry["cwd"] = cwd[:400]
                if err_cls:
                    entry["error_class"] = err_cls
                if blocked:
                    entry["blocked"] = True
                self._save(data)
                return entry
        entry: Dict[str, Any] = {
            "cmd": cleaned,
            "kind": kind,
            "cwd": str(cwd or "")[:400],
            "ok": 1 if success else 0,
            "fail": 0 if success else 1,
            "last_ts": time.time(),
        }
        if err_cls:
            entry["error_class"] = err_cls
        if blocked:
            entry["blocked"] = True
        data["commands"].insert(0, entry)
        data["commands"].sort(key=lambda item: (item.get("ok", 0), item.get("last_ts", 0)), reverse=True)
        del data["commands"][MAX_COMMANDS:]
        self._save(data)
        return entry

    def forget(self, entry_id: str) -> bool:
        target = str(entry_id or "").strip()
        if not target:
            return False
        data = self.load()
        removed = False
        for bucket in ("decisions", "notes", "pending"):
            kept = [entry for entry in data[bucket] if str(entry.get("id")) != target]
            removed = removed or len(kept) != len(data[bucket])
            data[bucket] = kept
        if target.startswith("pref:"):
            removed = data["preferences"].pop(target[5:], None) is not None or removed
        if removed:
            self._save(data)
        return removed

    # --------------------------------------------------------------- reads
    def is_stale(self, entry: Dict[str, Any], max_age_days: int = 30) -> bool:
        """True if referenced files were modified after the entry or entry aged out."""
        ts = float(entry.get("ts") or 0.0)
        if ts and (time.time() - ts) > max_age_days * 86400:
            return True
        for raw_path in entry.get("files") or []:
            rel = str(raw_path or "").strip()
            if not rel:
                continue
            full = rel if os.path.isabs(rel) else os.path.join(self.root, rel)
            try:
                if ts and os.path.getmtime(full) > ts + 1.0:
                    return True
            except OSError:
                continue
        return False

    def recall(
        self,
        query: str = "",
        limit: int = 10,
        *,
        min_score: Optional[float] = None,
        include_superseded: bool = False,
    ) -> Dict[str, Any]:
        from tokensafe.memory_guard import TRUST_RING_ORDER
        from tokensafe.memory_ranker import (
            apply_anti_crowding,
            bm25f_score,
            diversify_greedy,
            get_memory_min_score,
            tokenize_query,
        )

        data = self.load()
        limit = max(1, min(int(limit or 10), 50))
        threshold = get_memory_min_score(min_score)
        q_text = str(query or "").strip()

        def _candidates(bucket: str) -> List[Dict[str, Any]]:
            rows = []
            for entry in data.get(bucket) or []:
                if not isinstance(entry, dict):
                    continue
                if is_noise_text(entry.get("text", "")):
                    continue
                if not include_superseded and entry.get("status", "active") == "superseded":
                    continue
                row = dict(entry)
                row["trust_ring"] = _entry_trust_ring(row)
                row["status"] = str(row.get("status") or "active")
                rows.append(row)
            return rows

        decisions_pool = _candidates("decisions")
        notes_pool = _candidates("notes")

        def _ring_key(entry: Dict[str, Any]) -> str:
            return _entry_trust_ring(entry)

        def _group_key(entry: Dict[str, Any]) -> str:
            topic = str(entry.get("topic") or "").strip().lower()
            if topic:
                return f"topic:{topic}"
            files = entry.get("files") or []
            if files:
                return f"file:{str(files[0]).strip().lower()}"
            return ""

        def _doc_fields(entry: Dict[str, Any]) -> Dict[str, Any]:
            return {
                "topic": entry.get("topic") or "",
                "files": entry.get("files") or [],
                "text": entry.get("text") or "",
                "why": entry.get("why") or "",
            }

        def _doc_tokens(entry: Dict[str, Any]) -> set:
            return set(tokenize_query(
                f"{entry.get('topic', '')} {entry.get('text', '')} {' '.join(entry.get('files') or [])}"
            ))

        zero_inject = False
        gate_score: Optional[float] = None

        if not q_text:
            def _unqueried_key(entry: Dict[str, Any]) -> tuple:
                ring_rank = TRUST_RING_ORDER.get(_entry_trust_ring(entry), 1)
                manual_rank = 1 if entry.get("source", "manual") != "auto_stop" else 0
                fresh_rank = 0 if self.is_stale(entry) else 1
                return (ring_rank, manual_rank, fresh_rank, float(entry.get("ts") or 0.0))

            decisions = apply_anti_crowding(
                sorted(decisions_pool, key=_unqueried_key, reverse=True),
                limit=limit,
                ring_fn=_ring_key,
            )
            notes = apply_anti_crowding(
                sorted(notes_pool, key=_unqueried_key, reverse=True),
                limit=limit,
                ring_fn=_ring_key,
            )
        else:
            q_tokens = tokenize_query(q_text)
            if not q_tokens:
                decisions = []
                notes = []
                zero_inject = True
                gate_score = 0.0
            else:
                combined_pool = [("decision", e) for e in decisions_pool] + [("note", e) for e in notes_pool]
                raw_scores = bm25f_score(q_tokens, [_doc_fields(e) for _, e in combined_pool])
                scored_decisions: List[tuple] = []
                scored_notes: List[tuple] = []
                max_score = 0.0
                for (bucket_kind, entry), base_score in zip(combined_pool, raw_scores):
                    if base_score <= 0.0:
                        continue
                    ring = _entry_trust_ring(entry)
                    ring_boost = 1.15 if ring == "U" else (1.0 if ring == "T" else 0.90)
                    fresh_boost = 0.80 if self.is_stale(entry) else 1.0
                    final_score = base_score * ring_boost * fresh_boost
                    if final_score > max_score:
                        max_score = final_score
                    if bucket_kind == "decision":
                        scored_decisions.append((final_score, entry))
                    else:
                        scored_notes.append((final_score, entry))
                gate_score = round(max_score, 4)
                if max_score < threshold:
                    decisions = []
                    notes = []
                    zero_inject = True
                else:
                    div_dec = diversify_greedy(
                        scored_decisions,
                        limit=max(limit * 2, limit),
                        group_fn=_group_key,
                        tokens_fn=_doc_tokens,
                    )
                    div_notes = diversify_greedy(
                        scored_notes,
                        limit=max(limit * 2, limit),
                        group_fn=_group_key,
                        tokens_fn=_doc_tokens,
                    )
                    decisions = apply_anti_crowding(
                        [e for _, e in div_dec], limit=limit, ring_fn=_ring_key,
                    )
                    notes = apply_anti_crowding(
                        [e for _, e in div_notes], limit=limit, ring_fn=_ring_key,
                    )

        for entry in decisions:
            if self.is_stale(entry):
                entry["stale"] = True
        for entry in notes:
            if self.is_stale(entry):
                entry["stale"] = True
        return {
            "root": self.root,
            "path": self.path,
            "query": query,
            "decisions": decisions,
            "notes": notes,
            "pending": self.pending(),
            "preferences": data["preferences"],
            "commands": data["commands"][:limit],
            "zero_inject": zero_inject,
            "gate_score": gate_score,
            "gate_threshold": threshold,
            "preferred": {
                kind: self.preferred_command(kind, data=data)
                for kind in ("test", "build", "lint", "dev")
            },
        }

    def preferred_command(self, kind: str = "test", data: Optional[Dict[str, Any]] = None) -> Optional[str]:
        data = data or self.load()
        candidates = [entry for entry in data["commands"] if entry.get("kind") == kind]
        if not candidates:
            return None
        candidates.sort(key=lambda entry: (entry.get("ok", 0) - entry.get("fail", 0), entry.get("last_ts", 0)), reverse=True)
        best = candidates[0]
        return str(best.get("cmd")) if best.get("ok", 0) else None

    def prune_noise(self, dry_run: bool = False) -> Dict[str, Any]:
        """Drop rows the noise predicate rejects, plus expired candidates."""
        data = self.load()
        dropped = _prune_data(data)
        if dropped and not dry_run:
            self._save(data)
        return {
            "removed": len(dropped),
            "decisions_kept": len(data["decisions"]),
            "notes_kept": len(data["notes"]),
            "samples": [str(e.get("text", ""))[:160] for e in dropped[:5]],
        }

    def summary(self, max_chars: int = 300) -> str:
        from tokensafe.memory_guard import TRUST_RING_ORDER

        data = self.load()
        decisions = [
            e for e in data["decisions"]
            if isinstance(e, dict)
            and not is_noise_text(e.get("text", ""))
            and e.get("status", "active") != "superseded"
        ]
        notes = [
            e for e in data["notes"]
            if isinstance(e, dict)
            and not is_noise_text(e.get("text", ""))
            and e.get("status", "active") != "superseded"
        ]
        pending = self.pending()
        if not decisions and not notes and not data["preferences"] and not data["commands"] and not pending:
            return ""
        parts = []
        if decisions:
            parts.append(f"{len(decisions)} decision(s)")
        if notes:
            parts.append(f"{len(notes)} note(s)")
        test_cmd = self.preferred_command("test", data=data)
        if test_cmd:
            parts.append(f"test: {test_cmd}")
        build_cmd = self.preferred_command("build", data=data)
        if build_cmd:
            parts.append(f"build: {build_cmd}")
        if decisions:
            ordered = sorted(
                decisions,
                key=lambda e: (
                    TRUST_RING_ORDER.get(_entry_trust_ring(e), 1),
                    1 if e.get("source", "manual") != "auto_stop" else 0,
                    float(e.get("ts") or 0.0),
                ),
                reverse=True,
            )
            parts.append(f"latest: {str(ordered[0].get('text', ''))[:80]}")
        if data["preferences"]:
            pref_items = list(data["preferences"].items())[:2]
            parts.append("prefs: " + ", ".join(f"{k}={v}" for k, v in pref_items))
        if pending:
            parts.append(f"{len(pending)} pending")
        text = "Project memory: " + "; ".join(parts)
        return text[:max_chars]


def all_projects_stats(days: int = 30) -> Dict[str, Any]:
    """Aggregate every project's memory counters without touching them."""
    base = os.path.join(resolve_data_dir(), "projects")
    try:
        names = sorted(os.listdir(base))
    except OSError:
        names = []
    projects: Dict[str, Dict[str, Any]] = {}
    for name in names:
        path = os.path.join(base, name, "memory.json")
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        projects[name] = _stats_from_data(data, days)
    keys = ("constraints", "agent_decisions", "pending", "confirmed", "dropped", "repeats", "superseded", "trust_blocked", "zero_injects", "noise_hidden")
    totals = {key: sum(int(row.get(key) or 0) for row in projects.values()) for key in keys}
    decided = totals["confirmed"] + totals["dropped"]
    totals["acceptance_pct"] = round(100.0 * totals["confirmed"] / decided) if decided else None
    return {"days": days, "projects": len(projects), "totals": totals, "by_project": projects}


def prune_all_projects(dry_run: bool = False) -> Dict[str, Any]:
    """Prune every project's memory.json without needing each root path."""
    base = os.path.join(resolve_data_dir(), "projects")
    try:
        names = sorted(os.listdir(base))
    except OSError:
        names = []
    by_project: Dict[str, Dict[str, Any]] = {}
    total = 0
    for name in names:
        path = os.path.join(base, name, "memory.json")
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        dropped = _prune_data(data)
        if dropped and not dry_run:
            write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        if dropped:
            by_project[name] = {
                "removed": len(dropped),
                "samples": [str(e.get("text", ""))[:100] for e in dropped[:2]],
            }
            total += len(dropped)
    return {"dry_run": dry_run, "projects": len(by_project), "removed": total, "by_project": by_project}


def memory_summary(root: str = ".", max_chars: int = 300) -> str:
    """Cheap read for the session brief; never creates the memory file."""
    try:
        return ProjectMemory(root).summary(max_chars=max_chars)
    except Exception:
        return ""
