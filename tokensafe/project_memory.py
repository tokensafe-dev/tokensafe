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

import hashlib
import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional

from tokensafe.atomic_io import write_text_atomic
from tokensafe.paths import resolve_data_dir

MEMORY_SCHEMA_VERSION = 1
MAX_DECISIONS = 100
MAX_NOTES = 100
MAX_COMMANDS = 50
MAX_TEXT_CHARS = 2000
MAX_COMMAND_CHARS = 200

_KINDS = ("decision", "note", "preference")


def project_key(root: str) -> str:
    return hashlib.sha256(os.path.realpath(os.path.abspath(root)).encode("utf-8")).hexdigest()[:16]


def memory_path(root: str) -> str:
    return os.path.join(resolve_data_dir(), "projects", project_key(root), "memory.json")


def _empty() -> Dict[str, Any]:
    return {
        "version": MEMORY_SCHEMA_VERSION,
        "updated_at": 0.0,
        "decisions": [],
        "notes": [],
        "preferences": {},
        "commands": [],
    }


def _redact(text: str) -> str:
    try:
        from tokensafe.secret_redactor import SecretRedactor

        cleaned, _count, _kinds = SecretRedactor.redact_text(text)
        return cleaned
    except Exception:
        return text


def _command_kind(cmd: str) -> str:
    lowered = cmd.lower()
    if any(token in lowered for token in ("test", "pytest", "unittest", "vitest", "jest", "go test", "cargo test")):
        return "test"
    if any(token in lowered for token in ("build", "compile", "bundle", "tsc", "go build", "cargo build", "make")):
        return "build"
    if any(token in lowered for token in ("lint", "ruff", "eslint", "flake8", "mypy", "typecheck")):
        return "lint"
    if any(token in lowered for token in ("dev", "serve", "start", "watch")):
        return "dev"
    if any(token in lowered for token in ("install", "npm i", "npm ci", "pip install", "bun add", "pnpm add")):
        return "install"
    if lowered.startswith(("git ", "gh ")):
        return "git"
    return "other"


class ProjectMemory:
    """Read-modify-write memory for one workspace root."""

    def __init__(self, root: str = "."):
        self.root = os.path.realpath(os.path.abspath(root or "."))
        self.path = memory_path(self.root)

    # ------------------------------------------------------------------ io
    def load(self) -> Dict[str, Any]:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                return _empty()
        except (OSError, ValueError):
            return _empty()
        base = _empty()
        for key, value in data.items():
            if key in base:
                base[key] = value
        for key in ("decisions", "notes", "commands"):
            if not isinstance(base[key], list):
                base[key] = []
        if not isinstance(base["preferences"], dict):
            base["preferences"] = {}
        return base

    def _save(self, data: Dict[str, Any]) -> None:
        data["version"] = MEMORY_SCHEMA_VERSION
        data["updated_at"] = time.time()
        write_text_atomic(self.path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

    # -------------------------------------------------------------- writes
    def remember(self, kind: str, text: str, files: Optional[List[str]] = None) -> Dict[str, Any]:
        kind = (kind or "decision").strip().lower()
        if kind not in _KINDS:
            kind = "note"
        cleaned = _redact(str(text or "").strip())[:MAX_TEXT_CHARS]
        if not cleaned:
            raise ValueError("memory text is empty")
        data = self.load()
        now = time.time()
        if kind == "preference":
            key_part, _, value_part = cleaned.partition("=")
            key = key_part.strip().lower().replace(" ", "_")[:64]
            value = (value_part or cleaned).strip()[:200]
            data["preferences"][key or "note"] = value
            self._save(data)
            return {"id": f"pref:{key}", "kind": "preference", "key": key, "value": value}

        bucket = "decisions" if kind == "decision" else "notes"
        normalized = " ".join(cleaned.split()).lower()
        for entry in data[bucket]:
            if " ".join(str(entry.get("text", "")).split()).lower() == normalized:
                entry["ts"] = now
                self._save(data)
                return entry
        entry = {
            "id": uuid.uuid4().hex[:12],
            "kind": kind,
            "text": cleaned,
            "files": [str(f) for f in (files or [])][:20],
            "ts": now,
        }
        data[bucket].insert(0, entry)
        cap = MAX_DECISIONS if kind == "decision" else MAX_NOTES
        del data[bucket][cap:]
        self._save(data)
        return entry

    def record_command(self, cmd: str, cwd: str = "", exit_code: int = 0) -> Optional[Dict[str, Any]]:
        cleaned = _redact(" ".join(str(cmd or "").split()))[:MAX_COMMAND_CHARS]
        if not cleaned:
            return None
        kind = _command_kind(cleaned)
        if kind == "other":
            # Known-good commands are the point; ls/cd/git noise is not.
            return None
        data = self.load()
        success = int(exit_code) == 0
        for entry in data["commands"]:
            if entry.get("cmd") == cleaned:
                entry["ok" if success else "fail"] = int(entry.get("ok" if success else "fail", 0)) + 1
                entry["last_ts"] = time.time()
                if cwd:
                    entry["cwd"] = cwd[:400]
                self._save(data)
                return entry
        entry = {
            "cmd": cleaned,
            "kind": kind,
            "cwd": str(cwd or "")[:400],
            "ok": 1 if success else 0,
            "fail": 0 if success else 1,
            "last_ts": time.time(),
        }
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
        for bucket in ("decisions", "notes"):
            kept = [entry for entry in data[bucket] if str(entry.get("id")) != target]
            removed = removed or len(kept) != len(data[bucket])
            data[bucket] = kept
        if target.startswith("pref:"):
            removed = data["preferences"].pop(target[5:], None) is not None or removed
        if removed:
            self._save(data)
        return removed

    # --------------------------------------------------------------- reads
    def recall(self, query: str = "", limit: int = 10) -> Dict[str, Any]:
        data = self.load()
        limit = max(1, min(int(limit or 10), 50))
        tokens = [token for token in str(query or "").lower().split() if token]

        def _score(entry: Dict[str, Any]) -> int:
            if not tokens:
                return 0
            haystack = (str(entry.get("text", "")) + " " + " ".join(entry.get("files") or [])).lower()
            return sum(1 for token in tokens if token in haystack)

        decisions = sorted(data["decisions"], key=lambda e: (_score(e), e.get("ts", 0)), reverse=True)
        notes = sorted(data["notes"], key=lambda e: (_score(e), e.get("ts", 0)), reverse=True)
        if tokens:
            decisions = [entry for entry in decisions if _score(entry) > 0]
            notes = [entry for entry in notes if _score(entry) > 0]
        return {
            "root": self.root,
            "path": self.path,
            "query": query,
            "decisions": decisions[:limit],
            "notes": notes[:limit],
            "preferences": data["preferences"],
            "commands": data["commands"][:limit],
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

    def summary(self, max_chars: int = 300) -> str:
        data = self.load()
        if not data["decisions"] and not data["notes"] and not data["commands"]:
            return ""
        parts = []
        if data["decisions"]:
            parts.append(f"{len(data['decisions'])} decision(s)")
        test_cmd = self.preferred_command("test", data=data)
        if test_cmd:
            parts.append(f"test: {test_cmd}")
        build_cmd = self.preferred_command("build", data=data)
        if build_cmd:
            parts.append(f"build: {build_cmd}")
        if data["decisions"]:
            parts.append(f"latest: {str(data['decisions'][0].get('text', ''))[:80]}")
        text = "Project memory: " + "; ".join(parts)
        return text[:max_chars]


def memory_summary(root: str = ".", max_chars: int = 300) -> str:
    """Cheap read for the session brief; never creates the memory file."""
    try:
        return ProjectMemory(root).summary(max_chars=max_chars)
    except Exception:
        return ""
