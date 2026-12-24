"""Corpus census and fixture hygiene for TokenSafe's graph engine.

Read-only analysis that classifies repository files into ``code``, ``test``,
``fixture``, and ``generated`` roles, recommends exclude patterns for fixture
trees (which poison symbol resolution and God Node centrality), keeps real test
files in the graph (so "who tests X" still works), and lists compiler-exact
SCIP indexers available for the repository's languages.

The optional committed config lives at ``.tokensafe/graph.json`` and NEVER
stores cloud coordinates, credentials, or secrets.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from tokensafe.repo_layout import DEFAULT_IGNORED_DIRS

FIXTURE_DIR_SEGMENTS: Tuple[Tuple[str, str, bool], ...] = (
    ("testdata", "**/testData/", True),
    ("__fixtures__", "**/__fixtures__/", False),
    ("__snapshots__", "**/__snapshots__/", False),
    ("__mocks__", "**/__mocks__/", False),
    ("fixtures", "**/fixtures/", False),
    ("testfixtures", "**/testFixtures/", True),
)

_EXT_TO_LANGUAGE: Dict[str, str] = {
    ".py": "python",
    ".pyw": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".cs": "csharp",
    ".rb": "ruby",
    ".php": "php",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".swift": "swift",
    ".vue": "vue",
    ".svelte": "svelte",
}

SCIP_ADVICE: Dict[str, Tuple[str, str]] = {
    "typescript": ("scip-typescript", "compiler-verified across modules"),
    "javascript": ("scip-typescript", "compiler-verified across modules"),
    "python": ("scip-python", "compiler-verified imports and calls"),
    "go": ("scip-go", "compiler-verified call/reference edges"),
    "rust": ("rust-analyzer (scip)", "compiler-verified via rust-analyzer"),
    "java": ("scip-java", "compiler-verified call/reference edges"),
    "kotlin": ("scip-kotlin", "compiler-verified (check Kotlin version)"),
    "csharp": ("scip-dotnet", "compiler-verified call/reference edges"),
    "ruby": ("scip-ruby", "compiler-verified where types are known"),
    "c": ("scip-clang", "compiler-verified (requires compile_commands.json)"),
    "cpp": ("scip-clang", "compiler-verified (requires compile_commands.json)"),
}

_TEST_FILE_RES: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\.(test|spec)\.[a-z0-9]+$", re.IGNORECASE),
    re.compile(r"^test_[^/]+\.py$", re.IGNORECASE),
    re.compile(r"_test\.py$", re.IGNORECASE),
    re.compile(r"_test\.go$", re.IGNORECASE),
    re.compile(r"Test\.(java|kt|cs)$"),
    re.compile(r"_spec\.rb$", re.IGNORECASE),
)

_GENERATED_RE = re.compile(
    r"(\.min\.(js|css)$|\.bundle\.js$|\.map$|\.d\.ts$|\.pb\.go$|"
    r"_pb2\.py$|\.generated\.|\.g\.dart$|\.gen\.go$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FileClassification:
    """Role assignment for a single repo-relative path."""

    role: str  # "code" | "test" | "fixture" | "generated"
    fixture_pattern: Optional[str] = None
    language: Optional[str] = None


@dataclass
class CensusReport:
    """Aggregated corpus statistics for one repository."""

    root: str
    repo_id: str
    total_files: int = 0
    counts_by_role: Dict[str, int] = field(default_factory=dict)
    counts_by_language: Dict[str, int] = field(default_factory=dict)
    recommended_excludes: Dict[str, int] = field(default_factory=dict)
    top_dirs: List[Tuple[str, int]] = field(default_factory=list)
    scip_advice: List[Dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "root": self.root,
            "repo_id": self.repo_id,
            "total_files": self.total_files,
            "counts_by_role": dict(self.counts_by_role),
            "counts_by_language": dict(self.counts_by_language),
            "recommended_excludes": dict(self.recommended_excludes),
            "top_dirs": [{"dir": d, "files": n} for d, n in self.top_dirs],
            "scip_advice": list(self.scip_advice),
        }

    def format_text(self) -> str:
        roles = self.counts_by_role
        lines = [
            f"Census — {self.repo_id} ({self.root})",
            f"  {self.total_files} indexable files · "
            f"{roles.get('code', 0)} code · "
            f"{roles.get('test', 0)} tests (kept) · "
            f"{roles.get('fixture', 0)} fixtures · "
            f"{roles.get('generated', 0)} generated",
        ]
        if self.counts_by_language:
            lines.append("")
            lines.append("  Languages:")
            advice_map = {a["language"]: a["tool"] for a in self.scip_advice}
            for lang, cnt in sorted(self.counts_by_language.items(), key=lambda kv: -kv[1])[:12]:
                tool = advice_map.get(lang)
                suffix = f"  → {tool}" if tool else "  (heuristic)"
                lines.append(f"    {lang:<12} {cnt:>6}{suffix}")
        if self.recommended_excludes:
            lines.append("")
            lines.append("  Recommended excludes (fixtures — poison name resolution):")
            for pat, cnt in sorted(self.recommended_excludes.items(), key=lambda kv: -kv[1]):
                lines.append(f"    {pat:<26} −{cnt}")
        if self.top_dirs:
            lines.append("")
            lines.append("  Top directories (code + tests):")
            for d, cnt in self.top_dirs[:5]:
                lines.append(f"    {d:<26} {cnt:>6}")
        return "\n".join(lines)


def _default_is_generated(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    return bool(_GENERATED_RE.search(norm))


def language_for_path(rel_path: str) -> Optional[str]:
    _, ext = os.path.splitext(rel_path)
    return _EXT_TO_LANGUAGE.get(ext.lower())


def classify_file(
    rel_path: str,
    generated_fn: Optional[Callable[[str], bool]] = None,
) -> FileClassification:
    """Classify one repo-relative path.

    Precedence: fixture > generated > test > code.
    Real test files (``*.test.ts``, ``test_*.py``, ``*_test.go``, ``*Test.java``)
    are assigned role ``"test"`` so they remain indexed in the graph.
    """
    norm = rel_path.replace("\\", "/")
    segs = [s for s in norm.split("/") if s]
    lower_segs = [s.lower() for s in segs]
    lang = language_for_path(norm)
    for seg_name, pattern, case_insensitive in FIXTURE_DIR_SEGMENTS:
        if case_insensitive:
            if seg_name in lower_segs:
                return FileClassification("fixture", fixture_pattern=pattern, language=lang)
        else:
            if seg_name in segs:
                return FileClassification("fixture", fixture_pattern=pattern, language=lang)
    is_gen = generated_fn or _default_is_generated
    if is_gen(norm):
        return FileClassification("generated", language=lang)
    basename = segs[-1] if segs else norm
    for rx in _TEST_FILE_RES:
        if rx.search(basename):
            return FileClassification("test", language=lang)
    return FileClassification("code", language=lang)


def scip_advice_for(languages: List[str]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for lang in languages:
        entry = SCIP_ADVICE.get(lang)
        if entry:
            out.append({"language": lang, "tool": entry[0], "note": entry[1]})
    return out


def default_repo_id(root: str) -> str:
    """Derive a stable slug from git origin (fallback: directory basename)."""
    abs_root = os.path.abspath(root)
    try:
        import subprocess
        proc = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            cwd=abs_root,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        url = (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except (OSError, Exception):
        url = ""
    if url:
        cleaned = re.sub(r"\.git$", "", url)
        m = re.search(r"[:/]([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)$", cleaned)
        if m:
            return m.group(1)
    return os.path.basename(abs_root) or "repo"


def run_census(
    root: str,
    generated_fn: Optional[Callable[[str], bool]] = None,
) -> CensusReport:
    """Walk ``root`` read-only and return a corpus ``CensusReport``."""
    abs_root = os.path.abspath(root)
    role_counts: Counter[str] = Counter()
    lang_counts: Counter[str] = Counter()
    exclude_counts: Counter[str] = Counter()
    dir_counts: Counter[str] = Counter()
    total = 0

    _extra_ignored = {
        ".bun-cache", ".worktrees", "graphify-out", ".vite", ".zcode",
        "backups", "live-backup", "latest-backup", "database-backup",
    }
    for dirpath, dirnames, filenames in os.walk(abs_root):
        in_claude = os.path.basename(dirpath) == ".claude"
        dirnames[:] = [
            d for d in dirnames
            if d not in DEFAULT_IGNORED_DIRS
            and d not in _extra_ignored
            and not d.startswith(".git")
            and not (in_claude and d == "worktrees")
        ]
        for fname in filenames:
            lang = language_for_path(fname)
            if not lang:
                continue
            full = os.path.join(dirpath, fname)
            rel = os.path.relpath(full, abs_root).replace("\\", "/")
            cls = classify_file(rel, generated_fn=generated_fn)
            total += 1
            role_counts[cls.role] += 1
            lang_counts[lang] += 1
            if cls.role == "fixture" and cls.fixture_pattern:
                exclude_counts[cls.fixture_pattern] += 1
            elif cls.role in ("code", "test"):
                top = rel.split("/", 1)[0] if "/" in rel else "."
                dir_counts[top] += 1

    for dname, dcount in dir_counts.items():
        if dname in ("scratch", "backups") and dcount > 0:
            exclude_counts[f"{dname}/**"] = dcount
        elif dname == "scripts" and dcount > 200:
            exclude_counts["scripts/**"] = dcount
    sorted_langs = [lang for lang, _ in lang_counts.most_common()]
    cfg = load_repo_graph_config(abs_root)
    repo_id = str(cfg.get("repo_id") or default_repo_id(abs_root))
    return CensusReport(
        root=abs_root,
        repo_id=repo_id,
        total_files=total,
        counts_by_role=dict(role_counts),
        counts_by_language=dict(lang_counts),
        recommended_excludes=dict(exclude_counts),
        top_dirs=dir_counts.most_common(8),
        scip_advice=scip_advice_for(sorted_langs),
    )


def graph_config_path(root: str) -> str:
    return os.path.join(os.path.abspath(root), ".tokensafe", "graph.json")


def load_repo_graph_config(root: str) -> Dict[str, Any]:
    path = graph_config_path(root)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_repo_graph_config(root: str, report: CensusReport) -> str:
    """Write ``.tokensafe/graph.json`` with repo_id and excludes only (never secrets)."""
    path = graph_config_path(root)
    existing = load_repo_graph_config(root)
    excludes = list(existing.get("exclude") or [])
    for pat in sorted(report.recommended_excludes):
        if pat not in excludes:
            excludes.append(pat)
    payload: Dict[str, Any] = {
        "repo_id": str(existing.get("repo_id") or report.repo_id),
        "exclude": excludes,
        "include_fixtures": bool(existing.get("include_fixtures", False)),
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return path
