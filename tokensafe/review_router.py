"""Deterministic Risk Router for TokenSafe Review Gatekeeper.

Maps AST-sliced git diff hunks onto GraphEngine centrality (God Nodes),
static blast radius (importers & callers), RouteIndex endpoints, and
critical-path patterns to classify changes into:
  - tier_0: Auto-merge eligible (leaf/docs, unchanged contracts, green gate);
            test files start at tier_1, test config is tier_2
  - tier_1: Fast-track review (moderate blast radius, 1-screen brief)
  - tier_2: Deep human review (God Nodes, public routes/contracts, critical paths,
            migrations/schemas, or any deterministic gate failure)
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from tokensafe.diff_slicer import DiffSlicer
from tokensafe.file_kinds import is_doc_like, is_infra_like, is_policy_file, is_test_config
from tokensafe.guard import TokenSafeGuard
from tokensafe.review_policy import load_config

_HUNK_RANGE_RE = re.compile(
    r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@(.*)$"
)
_SIGNATURE_LINE_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?(?:async\s+)?(?:function|class|interface|type|const|enum)|"
    r"(?:async\s+)?def\s+\w+|class\s+\w+|func\s+|pub\s+(?:fn|struct|enum|trait)|"
    r"public\s+(?:class|interface|record|enum|static)|"
    r"@(?:app|router|bp|api)\.(?:get|post|put|patch|delete|route|api_route)\b)",
    re.IGNORECASE,
)
_SYMBOL_NAME_RE = re.compile(
    r"(?:def|class|func|fn|interface|type|enum|struct|trait|const|let|var)\s+([A-Za-z_$][\w$]*)"
)
_SCHEMA_EXTS = (".sql", ".prisma", ".proto", ".graphql", ".gql")
_SCHEMA_FILES = ("openapi.json", "openapi.yaml", "openapi.yml", "swagger.json", "swagger.yaml")
_TEST_ASSERT_RE = re.compile(r"(?i)\b(?:assert\w*|expect\s*\(|should\b|pytest\.raises|self\.assert\w+)")
_TEST_DEF_RE = re.compile(r"(?i)^\s*(?:async\s+)?def\s+test_|^\s*(?:it|test)\s*\(")
_TEST_SKIP_RE = re.compile(r"(?i)(?:\.only\s*\(|\.skip\s*\(|\bxit\s*\(|\bxdescribe\s*\(|@pytest\.mark\.(?:skip|xfail)|pytest\.skip\s*\(|test\.skip\s*\(|describe\.skip\s*\()")
_MAX_PREIMAGE_BYTES = 2 * 1024 * 1024


@dataclass
class ChangedHunk:
    file: str
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    header_context: str = ""
    added_lines: List[Tuple[int, str]] = field(default_factory=list)
    removed_lines: List[str] = field(default_factory=list)
    symbols: List[Dict[str, Any]] = field(default_factory=list)
    signature_changed: bool = False
    is_hotspot: bool = False
    hotspot_reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "file": self.file,
            "new_start": self.new_start,
            "new_count": self.new_count,
            "header_context": self.header_context,
            "added_count": len(self.added_lines),
            "removed_count": len(self.removed_lines),
            "symbols": self.symbols,
            "signature_changed": self.signature_changed,
            "is_hotspot": self.is_hotspot,
            "hotspot_reasons": self.hotspot_reasons,
        }


@dataclass
class ChangedFile:
    path: str
    old_path: str = ""
    status: str = "modified"  # modified | added | deleted | renamed
    is_binary: bool = False
    ignored_asset: bool = False
    is_test: bool = False
    is_doc: bool = False
    is_schema: bool = False
    is_infra: bool = False
    is_policy: bool = False
    is_god_node: bool = False
    centrality: int = 0
    importers_count: int = 0
    callers_count: int = 0
    verified_callers_count: int = 0
    heuristic_callers_count: int = 0
    importers_sample: List[str] = field(default_factory=list)
    callers_sample: List[str] = field(default_factory=list)
    text_refs: int = 0
    endpoints_count: int = 0
    critical_matches: List[str] = field(default_factory=list)
    hunks: List[ChangedHunk] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "old_path": self.old_path,
            "status": self.status,
            "is_binary": self.is_binary,
            "ignored_asset": self.ignored_asset,
            "is_test": self.is_test,
            "is_doc": self.is_doc,
            "is_schema": self.is_schema,
            "is_infra": self.is_infra,
            "is_policy": self.is_policy,
            "is_god_node": self.is_god_node,
            "centrality": self.centrality,
            "importers_count": self.importers_count,
            "callers_count": self.callers_count,
            "verified_callers_count": self.verified_callers_count,
            "heuristic_callers_count": self.heuristic_callers_count,
            "importers_sample": self.importers_sample,
            "callers_sample": self.callers_sample,
            "text_refs": self.text_refs,
            "endpoints_count": self.endpoints_count,
            "critical_matches": self.critical_matches,
            "hunks_count": len(self.hunks),
        }


@dataclass
class RiskAssessment:
    tier: str
    score: int
    diff_hash: str
    base_ref: str
    head_ref: str
    reasons: List[str]
    escalated_by: List[str]
    files: List[ChangedFile]
    hotspots: List[ChangedHunk]
    god_nodes_hit: List[Dict[str, Any]]
    routes_affected: List[Dict[str, Any]]
    blast_radius_files: List[str]
    contract_changes: List[Dict[str, Any]]
    critical_paths_hit: List[str]
    mechanical_summary: Dict[str, int]
    orig_diff_tokens: int
    sliced_diff: str
    sliced_diff_tokens: int
    file_operations: List[Dict[str, Any]] = field(default_factory=list)
    score_breakdown: Dict[str, int] = field(default_factory=dict)
    graph_provenance: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tier": self.tier,
            "score": self.score,
            "diff_hash": self.diff_hash,
            "base_ref": self.base_ref,
            "head_ref": self.head_ref,
            "reasons": self.reasons,
            "escalated_by": self.escalated_by,
            "files": [f.to_dict() for f in self.files],
            "hotspots": [h.to_dict() for h in self.hotspots],
            "god_nodes_hit": self.god_nodes_hit,
            "routes_affected": self.routes_affected,
            "blast_radius_files": self.blast_radius_files,
            "contract_changes": self.contract_changes,
            "critical_paths_hit": self.critical_paths_hit,
            "mechanical_summary": self.mechanical_summary,
            "orig_diff_tokens": self.orig_diff_tokens,
            "sliced_diff_tokens": self.sliced_diff_tokens,
            "file_operations": self.file_operations,
            "score_breakdown": self.score_breakdown,
            "graph_provenance": self.graph_provenance,
        }


def _test_integrity_reasons(cf: ChangedFile) -> List[str]:
    """Deterministic evidence that a test diff weakened the gate."""
    reasons: List[str] = []
    for hunk in cf.hunks:
        removed_asserts = sum(1 for line in hunk.removed_lines if _TEST_ASSERT_RE.search(line))
        removed_tests = sum(1 for line in hunk.removed_lines if _TEST_DEF_RE.search(line))
        added_lines = [line for _, line in hunk.added_lines]
        added_skips = sum(1 for line in added_lines if _TEST_SKIP_RE.search(line))
        if removed_asserts:
            reasons.append(f"removed {removed_asserts} assertion(s)")
        if removed_tests:
            reasons.append(f"removed {removed_tests} test definition(s)")
        if added_skips:
            reasons.append(f"added {added_skips} skip/only marker(s)")
    return list(dict.fromkeys(reasons))


def _is_test_config_change(cf: ChangedFile) -> bool:
    """Test-runner config, including pyproject changes that touch [tool.pytest]."""
    if is_test_config(cf.path) or (bool(cf.old_path) and is_test_config(cf.old_path)):
        return True
    if os.path.basename(cf.path).lower() == "pyproject.toml":
        for hunk in cf.hunks:
            lines = [line for _, line in hunk.added_lines] + list(hunk.removed_lines)
            if any("[tool.pytest" in line.lower() or "[tool:pytest" in line.lower() for line in lines):
                return True
    return False


def _run_git(workspace: str, args: Sequence[str], timeout: float = 10.0) -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", workspace, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def resolve_workspace(workspace: str) -> str:
    """Resolve the git toplevel so subdirectory callers still see the whole repo."""
    ws = os.path.abspath(workspace or ".")
    try:
        if not os.path.isdir(ws):
            return ws
    except OSError:
        return ws
    rc, out = _run_git(ws, ["rev-parse", "--show-toplevel"])
    top = (out or "").strip()
    if rc == 0 and top and os.path.isdir(top):
        return os.path.abspath(top)
    return ws


def _resolve_base_ref(workspace: str, preferred: str) -> str:
    from tokensafe.review_safety import validate_git_ref

    candidates: List[str] = []
    if preferred:
        try:
            candidates.append(validate_git_ref(preferred))
        except ValueError:
            pass
    for fallback in ("origin/main", "main", "origin/master", "master", "HEAD~1"):
        if fallback not in candidates:
            candidates.append(fallback)
    for ref in candidates:
        rc, _ = _run_git(workspace, ["rev-parse", "--verify", "--quiet", "--end-of-options", ref])
        if rc == 0:
            return ref
    return "HEAD"


def _push_base_ref(workspace: str, cfg: Dict[str, Any]) -> Tuple[str, bool]:
    """Resolve the ref a `git push` is compared against.

    Returns (base_ref, has_upstream). `has_upstream=False` means the branch was
    never pushed, so the safe fallback is the last commit.
    """
    rc, branch_out = _run_git(workspace, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = (branch_out or "").strip() if rc == 0 else ""
    if branch and branch != "HEAD":
        for upstream_args in (["@{push}"], ["@{upstream}"]):
            rc, out = _run_git(
                workspace,
                ["rev-parse", "--abbrev-ref", "--symbolic-full-name", *upstream_args],
            )
            ref = (out or "").strip()
            if rc == 0 and ref and ref not in ("@{push}", "@{upstream}"):
                return ref, True
    configured = str(cfg.get("base_branch") or "main")
    candidates = []
    if branch and branch != "HEAD":
        candidates.append(f"origin/{branch}")
    candidates.append(f"origin/{configured}")
    for ref in candidates:
        rc, _ = _run_git(workspace, ["rev-parse", "--verify", "--quiet", ref])
        if rc == 0:
            return ref, True
    # A local base branch is not an upstream: on a direct push HEAD *is* that
    # branch, so comparing against it would hide every commit.
    rc, _ = _run_git(workspace, ["rev-parse", "--verify", "--quiet", configured])
    if rc == 0:
        return configured, False
    if branch and branch != "HEAD":
        return "HEAD~1", False
    return _resolve_base_ref(workspace, configured), False


def collect_git_diff(
    workspace: str,
    base: Optional[str] = None,
    head: Optional[str] = None,
    staged: bool = False,
    for_push: bool = False,
) -> Tuple[str, str, str]:
    """Collect unified diff (-U2) for staged, branch range, push or working tree.

    `for_push=True` is the pre-PR hook path: it must review the commits being
    pushed, never the dirty working tree (which an agent can leave behind).
    """
    ws = resolve_workspace(workspace)
    rc, out = _run_git(ws, ["-c", "core.quotepath=false", "diff", "--cached", "-U2"])
    if staged:
        return (out if rc == 0 else ""), "INDEX", "STAGED"

    if base or head:
        from tokensafe.review_safety import validate_git_ref

        b_ref = _resolve_base_ref(ws, base or "main")
        h_ref = validate_git_ref(head) if head else "HEAD"
        if b_ref == h_ref:
            rc, out = _run_git(ws, ["-c", "core.quotepath=false", "diff", "-U2", "HEAD", "--"])
            return (out if rc == 0 else ""), "HEAD", "WORKING"
        rc, out = _run_git(ws, ["-c", "core.quotepath=false", "diff", "-U2", f"{b_ref}...{h_ref}", "--"])
        if rc != 0 or not out.strip():
            rc, out = _run_git(ws, ["-c", "core.quotepath=false", "diff", "-U2", b_ref, h_ref, "--"])
        return (out if rc == 0 else ""), b_ref, h_ref

    cfg = load_config(ws)
    if for_push:
        b_ref, has_upstream = _push_base_ref(ws, cfg)
        if b_ref and b_ref != "HEAD":
            rc, out = _run_git(ws, ["-c", "core.quotepath=false", "diff", "-U2", f"{b_ref}...HEAD"])
            if rc != 0 or not out.strip():
                rc, out = _run_git(ws, ["-c", "core.quotepath=false", "diff", "-U2", b_ref, "HEAD"])
            if out.strip():
                return out, b_ref, "HEAD"
            if has_upstream:
                # Nothing to push: do not fabricate a range from the last commit.
                return "", b_ref, "HEAD"
        if b_ref == "HEAD~1" or not has_upstream:
            rc, out = _run_git(ws, ["-c", "core.quotepath=false", "diff", "-U2", "HEAD~1", "HEAD"])
            return (out if rc == 0 else ""), "HEAD~1", "HEAD"
        return "", b_ref, "HEAD"

    # Default local pre-PR flow: working tree vs HEAD if dirty, else branch vs base
    rc_wt, out_wt = _run_git(ws, ["-c", "core.quotepath=false", "diff", "-U2", "HEAD"])
    if rc_wt == 0 and out_wt.strip():
        return out_wt, "HEAD", "WORKING"

    b_ref = _resolve_base_ref(ws, str(cfg.get("base_branch") or "main"))
    if b_ref != "HEAD":
        rc, out = _run_git(ws, ["-c", "core.quotepath=false", "diff", "-U2", f"{b_ref}...HEAD"])
        if rc == 0 and out.strip():
            return out, b_ref, "HEAD"
    return "", b_ref, "HEAD"


def _decode_git_path(raw: str) -> str:
    path = (raw or "").strip()
    if len(path) >= 2 and path[0] == '"' and path[-1] == '"':
        path = path[1:-1]
        path = path.replace('\\"', '"').replace("\\t", "\t").replace("\\\\", "\\")
    return path.replace("\\", "/")


_IGNORED_EXTS = (".lock", ".lockb", ".sum", ".map", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".woff2")
_IGNORED_BASENAMES = frozenset(p.lower() for p in DiffSlicer.IGNORED_DIFF_PATTERNS if not p.startswith("."))
_IGNORED_SUFFIXES = tuple(p.lower() for p in DiffSlicer.IGNORED_DIFF_PATTERNS if p.startswith(".")) + _IGNORED_EXTS


def _is_ignored_diff_path(rel_path: str) -> bool:
    """Match ignored asset/lockfile patterns by basename or exact suffix (never substring)."""
    low = str(rel_path or "").replace("\\", "/").strip().lower()
    if not low:
        return False
    base = low.rsplit("/", 1)[-1]
    return base in _IGNORED_BASENAMES or base.endswith(_IGNORED_SUFFIXES)


def _diff_git_paths(line: str) -> Tuple[str, str]:
    """Return (a_path, b_path) from `diff --git a/... b/...` (rename-aware)."""
    body = line[len("diff --git ") :].strip()
    if body.startswith('"'):
        parts = re.findall(r'"((?:\\.|[^"])*)"', body)
        if len(parts) >= 2:
            a_raw, b_raw = parts[0], parts[1]
        else:
            a_raw = b_raw = body
    else:
        # Try symmetric split first when paths match (handles names containing ' b/').
        a_raw = b_raw = ""
        if body.startswith("a/"):
            idx = body.find(" b/")
            while idx != -1:
                cand_a = body[2:idx]
                cand_b = body[idx + 3 :]
                if cand_a == cand_b:
                    a_raw, b_raw = "a/" + cand_a, "b/" + cand_b
                    break
                idx = body.find(" b/", idx + 1)
        if not a_raw:
            a_part, sep, b_part = body.rpartition(" b/")
            if sep:
                a_raw, b_raw = a_part, "b/" + b_part
            else:
                a_raw = b_raw = body
    a_path = _decode_git_path(a_raw)
    b_path = _decode_git_path(b_raw)
    if a_path.startswith("a/"):
        a_path = a_path[2:]
    if b_path.startswith("b/"):
        b_path = b_path[2:]
    return a_path, b_path


def _apply_path_flags(cf: ChangedFile, rel: str, *, keep_unignored: bool = False) -> None:
    lower = rel.lower()
    cf.ignored_asset = False if keep_unignored else _is_ignored_diff_path(rel)
    cf.is_test = TokenSafeGuard.is_test_file(rel)
    cf.is_doc = is_doc_like(rel)
    cf.is_schema = lower.endswith(_SCHEMA_EXTS) or os.path.basename(lower) in _SCHEMA_FILES


def parse_unified_diff(raw_diff: str) -> List[ChangedFile]:
    """Parse git unified diff into ChangedFile & ChangedHunk structures."""
    files: List[ChangedFile] = []
    cur_file: Optional[ChangedFile] = None
    cur_hunk: Optional[ChangedHunk] = None
    cur_new_line = 0

    for line in (raw_diff or "").splitlines():
        if line.startswith("diff --git "):
            a_path, b_path = _diff_git_paths(line)
            rel = b_path or a_path
            cur_file = ChangedFile(path=rel, old_path="")
            _apply_path_flags(cur_file, rel)
            files.append(cur_file)
            cur_hunk = None
            continue

        if cur_file is None:
            continue

        if line.startswith("rename from "):
            cur_file.old_path = _decode_git_path(line[len("rename from ") :])
            cur_file.status = "renamed"
            # Do not stay skipped if renaming FROM non-ignored source TO an ignored ext (e.g. auth.py -> auth.lock).
            if cur_file.ignored_asset and not _is_ignored_diff_path(cur_file.old_path):
                cur_file.ignored_asset = False
            continue
        if line.startswith("rename to "):
            new_path = _decode_git_path(line[len("rename to ") :]) or cur_file.path
            cur_file.path = new_path
            cur_file.status = "renamed"
            keep_unignored = bool(cur_file.old_path) and not _is_ignored_diff_path(cur_file.old_path)
            _apply_path_flags(cur_file, new_path, keep_unignored=keep_unignored)
            continue
        if cur_file.ignored_asset:
            continue
        if line.startswith("similarity index") or line.startswith("index "):
            continue
        if line.startswith("Binary files "):
            cur_file.is_binary = True
            continue
        if line.startswith("--- ") and line[4:].strip() == "/dev/null":
            cur_file.status = "added"
            continue
        if line.startswith("+++ ") and line[4:].strip() == "/dev/null":
            cur_file.status = "deleted"
            continue

        if line.startswith("@@ "):
            m = _HUNK_RANGE_RE.match(line)
            if m:
                old_s = int(m.group(1))
                old_c = int(m.group(2) or 1)
                new_s = int(m.group(3))
                new_c = int(m.group(4) or 1)
                ctx = (m.group(5) or "").strip()
                cur_hunk = ChangedHunk(
                    file=cur_file.path,
                    old_start=old_s,
                    old_count=old_c,
                    new_start=new_s,
                    new_count=new_c,
                    header_context=ctx,
                )
                cur_file.hunks.append(cur_hunk)
                cur_new_line = new_s
            continue

        if cur_hunk is None:
            continue

        if line.startswith("+") and not line.startswith("+++"):
            cur_hunk.added_lines.append((cur_new_line, line[1:]))
            cur_new_line += 1
        elif line.startswith("-") and not line.startswith("---"):
            cur_hunk.removed_lines.append(line[1:])
        elif line.startswith(" "):
            cur_new_line += 1

    return files


_CAMEL_SPLIT_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_SPLIT_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_TOKEN_SEP_RE = re.compile(r"[_\-.]+")


def _segment_tokens(segment: str) -> List[str]:
    """Split a path segment on _, -, ., digits/camelCase and include adjacent camel pairs."""
    decamel = _CAMEL_SPLIT_2.sub(r"\1_\2", _CAMEL_SPLIT_1.sub(r"\1_\2", segment))
    raw_parts = [p.lower() for p in _TOKEN_SEP_RE.split(decamel) if p]
    tokens = list(raw_parts)
    for i in range(len(raw_parts) - 1):
        tokens.append(raw_parts[i] + raw_parts[i + 1])
    return tokens


def _match_glob_pattern(rel_low: str, pat_low: str) -> bool:
    import fnmatch

    if "**" not in pat_low:
        base = rel_low.rsplit("/", 1)[-1]
        if "/" in pat_low:
            return fnmatch.fnmatchcase(rel_low, pat_low.lstrip("/"))
        return fnmatch.fnmatchcase(base, pat_low) or fnmatch.fnmatchcase(rel_low, pat_low)
    # Translate recursive ** glob to regex
    regex_parts: List[str] = ["^"]
    i = 0
    n = len(pat_low)
    while i < n:
        ch = pat_low[i]
        if ch == "*" and i + 1 < n and pat_low[i + 1] == "*":
            if i + 2 < n and pat_low[i + 2] == "/":
                regex_parts.append("(?:.*/)?")
                i += 3
            else:
                regex_parts.append(".*")
                i += 2
        elif ch == "*":
            regex_parts.append("[^/]*")
            i += 1
        elif ch == "?":
            regex_parts.append("[^/]")
            i += 1
        else:
            regex_parts.append(re.escape(ch))
            i += 1
    regex_parts.append("$")
    return bool(re.match("".join(regex_parts), rel_low))


def _is_critical_path(rel_path: str, patterns: Sequence[str]) -> List[str]:
    norm_orig = str(rel_path or "").replace("\\", "/").strip("/")
    while norm_orig.startswith("./"):
        norm_orig = norm_orig[2:]
    low = norm_orig.lower()
    segments_orig = [s for s in norm_orig.split("/") if s]
    segments_low = [s.lower() for s in segments_orig]
    base_low = segments_low[-1] if segments_low else ""
    stem_low = base_low.rsplit(".", 1)[0] if "." in base_low else base_low

    seg_tokens: List[List[str]] = [_segment_tokens(seg) for seg in segments_orig]

    hits: List[str] = []
    for raw_pat in patterns:
        p = str(raw_pat or "").strip().lower().replace("\\", "/")
        if not p:
            continue
        matched = False
        if any(ch in p for ch in ("*", "?", "[")):
            matched = _match_glob_pattern(low, p)
        elif "/" in p:
            clean_p = p.strip("/")
            matched = bool(clean_p and (f"/{clean_p}/" in f"/{low}/"))
        else:
            if p in segments_low or p == base_low or p == stem_low:
                matched = True
            else:
                for idx, seg in enumerate(segments_low):
                    if seg == p + "s" or seg == p + "es":
                        matched = True
                        break
                    for tok in seg_tokens[idx]:
                        if tok == p or tok == p + "s" or tok == p + "es":
                            matched = True
                            break
                    if matched:
                        break
        if matched and p not in hits:
            hits.append(p)
    return hits


def _hunk_symbols(graph: Any, rel_path: str, hunk: ChangedHunk) -> Tuple[List[Dict[str, Any]], bool]:
    """Map changed hunk lines to enclosing AST CodeSymbols and detect signature edits."""
    sym_keys = graph.file_symbols.get(rel_path, [])
    hunk_start = max(1, hunk.new_start)
    hunk_end = max(hunk_start, hunk.new_start + max(1, hunk.new_count) - 1)
    changed_line_nums = {ln for ln, _ in hunk.added_lines}

    matched: List[Dict[str, Any]] = []
    seen_names: Set[str] = set()
    sig_changed = False

    for key in sym_keys:
        sym = graph.symbols.get(key)
        if not sym:
            continue
        s_start = int(getattr(sym, "line_start", 0) or 0)
        s_end = int(getattr(sym, "line_end", 0) or s_start)
        if s_start <= 0:
            continue
        if s_end < hunk_start or s_start > hunk_end:
            continue
        name = str(getattr(sym, "name", "") or key.split("::")[-1])
        if name not in seen_names:
            seen_names.add(name)
            matched.append({
                "name": name,
                "kind": str(getattr(sym, "kind", "symbol")),
                "line_start": s_start,
                "line_end": s_end,
                "signature": str(getattr(sym, "signature", "") or "")[:160],
            })
        if s_start in changed_line_nums:
            sig_changed = True

    if not sig_changed:
        for _, txt in hunk.added_lines:
            if _SIGNATURE_LINE_RE.match(txt):
                sig_changed = True
                break
        if not sig_changed:
            for txt in hunk.removed_lines:
                if _SIGNATURE_LINE_RE.match(txt):
                    sig_changed = True
                    break

    return matched, sig_changed


def _is_public_symbol(name: str) -> bool:
    base = (name or "").strip()
    return bool(base) and not base.startswith("_")


def _symbol_name_from_line(line: str) -> str:
    m = _SYMBOL_NAME_RE.search(line or "")
    return m.group(1) if m else ""


def _hunk_removed_symbols(cf: ChangedFile) -> List[str]:
    """Fallback symbol list from the removed lines when the pre-image is unavailable."""
    names: List[str] = []
    for hunk in cf.hunks:
        for line in hunk.removed_lines:
            if _SIGNATURE_LINE_RE.match(line):
                name = _symbol_name_from_line(line)
                if name and name not in names:
                    names.append(name)
        for sym in hunk.symbols:
            name = str(sym.get("name") or "")
            if name and name not in names:
                names.append(name)
    return names


def _base_file_text(workspace: str, ref: str, rel_path: str) -> str:
    if not ref or not rel_path:
        return ""
    rc, out = _run_git(workspace, ["show", f"{ref}:{rel_path}"], timeout=15.0)
    if rc != 0 or not out:
        return ""
    if len(out.encode("utf-8", "ignore")) > _MAX_PREIMAGE_BYTES:
        return ""
    return out


def _base_symbols(workspace: str, ref: str, rel_path: str) -> List[str]:
    """Names declared in the pre-image of a deleted/renamed file."""
    text = _base_file_text(workspace, ref, rel_path)
    if not text:
        return []
    ext = os.path.splitext(rel_path)[1].lower()
    names: List[str] = []
    try:
        from tokensafe.treesitter_backend import TreeSitterBackend

        data = TreeSitterBackend.extract_graph_data(text, ext, rel_path)
        for sym in (data or {}).get("symbols") or []:
            name = str(sym.get("name") or "").strip()
            if name and name not in names:
                names.append(name)
    except Exception:
        names = []
    if not names:
        for line in text.splitlines():
            if _SIGNATURE_LINE_RE.match(line):
                name = _symbol_name_from_line(line)
                if name and name not in names:
                    names.append(name)
    return names


def _missing_file_impact(graph: Any, rel_path: str, *, exclude_file: str = "") -> Tuple[int, int]:
    """Estimate dependents of a path that no longer exists in the graph.

    A post-change scan purges the file node and its incoming edges, so
    `get_file_impact_summary` returns zeros. `get_static_impact` still runs the
    bounded text-level reference scan, which is the only honest signal left.
    """
    try:
        res = graph.get_static_impact(rel_path, max_depth=1)
    except Exception:
        return 0, 0
    if not isinstance(res, dict):
        return 0, 0
    direct_entries = [d for d in (res.get("directDependents") or []) if isinstance(d, dict)]
    direct = len({str(d.get("file") or d.get("name") or "") for d in direct_entries})
    refs = [r for r in (res.get("textLevelReferences") or []) if isinstance(r, dict)]
    refs = [r for r in refs if str(r.get("file") or "") != exclude_file]
    text = max(len(refs), int((res.get("counts") or {}).get("textLevel") or 0))
    return direct, text


def _find_routes_for_files(workspace: str, graph: Any, rel_paths: Sequence[str]) -> List[Dict[str, Any]]:
    routes: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str, str, int]] = set()
    for rel in rel_paths:
        for ep in graph.file_endpoints.get(rel, []) or []:
            line = 0
            handler = ""
            if isinstance(ep, dict):
                verb = str(ep.get("verb") or ep.get("method") or "ANY")
                path = str(ep.get("route") or ep.get("path") or "")
                line = int(ep.get("line") or 0)
                handler = str(ep.get("handler") or "")
            elif isinstance(ep, (tuple, list)) and len(ep) >= 3:
                # GraphEngine stores (norm_route, sym_key, http_method).
                path = str(ep[0] or "")
                handler = str(ep[1] or "")
                verb = str(ep[2] or "ANY")
            else:
                verb, path = "ROUTE", str(ep)
            key = (rel, verb, path, line)
            if key not in seen:
                seen.add(key)
                routes.append({"file": rel, "verb": verb, "route": path, "line": line, "handler": handler})

    # Fallback for code files the graph has no cached endpoints for.
    try:
        from tokensafe.route_index import find_registrations

        rel_targets = [
            rel
            for rel in rel_paths
            if not graph.file_endpoints.get(rel) and os.path.isfile(os.path.join(workspace, rel))
        ]
        if rel_targets:
            hits, _ = find_registrations(
                workspace, "", "", files=rel_targets, max_hits=12, match_all=True
            )
            for h in hits:
                rel = os.path.relpath(h.file, workspace).replace("\\", "/") if os.path.isabs(h.file) else h.file
                key = (rel, h.verb, h.route, int(h.line or 0))
                if key not in seen:
                    seen.add(key)
                    routes.append({
                        "file": rel,
                        "verb": h.verb,
                        "route": h.route,
                        "line": h.line,
                        "handler": h.handler,
                    })
    except Exception as _ts_exc:
        _ts_record_swallowed('review_router', _ts_exc)
    return routes


def assess_risk(
    workspace: str,
    *,
    raw_diff: Optional[str] = None,
    base: Optional[str] = None,
    head: Optional[str] = None,
    staged: bool = False,
    config: Optional[Dict[str, Any]] = None,
    for_push: bool = False,
) -> RiskAssessment:
    """Assess deterministic PR/diff risk against GraphEngine and RouteIndex."""
    ws = resolve_workspace(workspace)
    cfg = config if isinstance(config, dict) else load_config(ws)

    if raw_diff is None:
        raw_diff, base_ref, head_ref = collect_git_diff(
            ws, base=base, head=head, staged=staged, for_push=for_push
        )
    else:
        base_ref = base or str(cfg.get("base_branch") or "main")
        head_ref = head or "HEAD"

    diff_hash = hashlib.sha256((raw_diff or "").encode("utf-8", "ignore")).hexdigest()[:16]
    sliced_diff, orig_tokens, sliced_tokens = DiffSlicer.slice_diff(raw_diff or "", max_context_lines=2)
    changed_files = parse_unified_diff(raw_diff or "")

    if not changed_files:
        return RiskAssessment(
            tier="tier_0",
            score=0,
            diff_hash=diff_hash,
            base_ref=base_ref,
            head_ref=head_ref,
            reasons=["No changed files detected."],
            escalated_by=[],
            files=[],
            hotspots=[],
            god_nodes_hit=[],
            routes_affected=[],
            blast_radius_files=[],
            contract_changes=[],
            critical_paths_hit=[],
            mechanical_summary={"tests": 0, "docs": 0, "assets": 0, "leaf_hunks": 0},
            orig_diff_tokens=orig_tokens,
            sliced_diff=sliced_diff,
            sliced_diff_tokens=sliced_tokens,
            file_operations=[],
        )

    from tokensafe.graph_engine import GraphEngine

    graph = GraphEngine.get_instance(ws)
    if graph.file_stats:
        graph.update_files([cf.path for cf in changed_files])
    else:
        graph.scan()

    critical_patterns = cfg.get("critical_paths") or []
    god_top_n = int(cfg.get("god_node_top_n") or 10)

    god_nodes_hit: List[Dict[str, Any]] = []
    blast_radius_set: Set[str] = set()
    contract_changes: List[Dict[str, Any]] = []
    critical_paths_hit: List[str] = []
    hotspots: List[ChangedHunk] = []
    file_operations: List[Dict[str, Any]] = []
    structural: List[str] = []
    verified_removed_notes: List[str] = []
    mechanical_summary = {"tests": 0, "docs": 0, "assets": 0, "leaf_hunks": 0}
    test_files_changed = False
    test_integrity: List[str] = []
    test_config_hits: List[str] = []
    code_rel_paths: List[str] = []

    with graph.snapshot():
        god_list = graph.get_god_nodes(top_n=god_top_n)
        god_map = {str(g.get("file") or ""): g for g in god_list}

        for cf in changed_files:
            if cf.ignored_asset:
                mechanical_summary["assets"] += 1
                continue

            cf.is_infra = is_infra_like(cf.path) or (bool(cf.old_path) and is_infra_like(cf.old_path))
            cf.is_policy = is_policy_file(cf.path) or (bool(cf.old_path) and is_policy_file(cf.old_path))
            if cf.is_infra and "infra_change" not in structural:
                structural.append("infra_change")
            if cf.is_policy and "policy_file_modified" not in structural:
                structural.append("policy_file_modified")
            if cf.is_binary and not cf.is_test and not cf.is_doc and "binary_change" not in structural:
                structural.append("binary_change")

            # Test-runner config controls what the gate collects: it is a control
            # file, not a mechanical test edit.
            if _is_test_config_change(cf):
                test_config_hits.append(cf.path)
                if "test_config_change" not in structural:
                    structural.append("test_config_change")
                continue

            # Documentation stays mechanical; tests are not T0 anymore. A test
            # diff can remove an assertion, add .only/.skip, or change an expected
            # value and still come out green because the gate itself got weaker.
            if cf.is_test and not cf.is_infra:
                test_files_changed = True
                for reason in _test_integrity_reasons(cf):
                    if reason not in test_integrity:
                        test_integrity.append(reason)
                mechanical_summary["tests"] += len(cf.hunks) or 1
                continue

            # Documentation stays mechanical; .yml/.json are infrastructure, not docs.
            if cf.is_doc and not cf.is_infra:
                mechanical_summary["docs"] += len(cf.hunks) or 1
                continue

            code_rel_paths.append(cf.path)
            cf.critical_matches = _is_critical_path(cf.path, critical_patterns)
            if cf.old_path:
                for m in _is_critical_path(cf.old_path, critical_patterns):
                    if m not in cf.critical_matches:
                        cf.critical_matches.append(m)
            for m in cf.critical_matches:
                if f"{cf.path} ({m})" not in critical_paths_hit:
                    critical_paths_hit.append(f"{cf.path} ({m})")

            impact = graph.get_file_impact_summary(cf.path, limit=10)
            counts = impact.get("counts") or {}
            cf.importers_count = int(counts.get("importers") or 0)
            cf.callers_count = int(counts.get("callers") or 0)
            cf.importers_sample = list(impact.get("importers") or [])
            cf.callers_sample = list(impact.get("callers") or [])
            cf.endpoints_count = int(impact.get("endpoints") or 0)
            blast_radius_set.update(cf.importers_sample)
            blast_radius_set.update(cf.callers_sample)
            prov_map = getattr(graph, "edge_provenance", None) or {}
            scip_caller_files: Set[str] = set()
            heur_caller_files: Set[str] = set()
            for sym_key in graph.file_symbols.get(cf.path, ()):
                for caller_key in graph.rev_edges.get(sym_key, ()):
                    caller_sym = graph.symbols.get(caller_key)
                    if caller_sym is None or caller_sym.file_path == cf.path:
                        continue
                    if prov_map.get((caller_key, sym_key)) == "scip":
                        scip_caller_files.add(caller_sym.file_path)
                    else:
                        heur_caller_files.add(caller_sym.file_path)
            cf.verified_callers_count = len(scip_caller_files)
            cf.heuristic_callers_count = len(heur_caller_files - scip_caller_files)
            blast_radius_set.update(scip_caller_files)
            removed_names = _hunk_removed_symbols(cf)
            if removed_names and prov_map:
                sym_by_name = {
                    graph.symbols[sk].name: sk
                    for sk in graph.file_symbols.get(cf.path, ())
                    if sk in graph.symbols
                }
                for rname in removed_names:
                    if not _is_public_symbol(rname):
                        continue
                    rkey = sym_by_name.get(rname)
                    if not rkey:
                        continue
                    v_callers = {
                        graph.symbols[c].file_path
                        for c in graph.rev_edges.get(rkey, ())
                        if c in graph.symbols
                        and graph.symbols[c].file_path != cf.path
                        and prov_map.get((c, rkey)) == "scip"
                    }
                    if v_callers and "removed_public_symbol_with_verified_callers" not in structural:
                        structural.append("removed_public_symbol_with_verified_callers")
                        verified_removed_notes.append(f"{rname} ({len(v_callers)} verified caller file(s))")

            god_entry = god_map.get(cf.path)
            is_real_hub = bool(
                god_entry
                and (
                    int(god_entry.get("dependents") or 0) >= 2
                    or int(god_entry.get("centrality") or 0) >= 4
                )
            )
            if is_real_hub or cf.importers_count >= 5:
                cf.is_god_node = True
                g_info = god_entry or {
                    "file": cf.path,
                    "centrality": cf.importers_count * 2 + cf.callers_count,
                    "dependents": cf.importers_count,
                    "dependencies": 0,
                    "symbols_count": len(graph.file_symbols.get(cf.path, [])),
                }
                cf.centrality = int(g_info.get("centrality") or 0)
                god_nodes_hit.append(g_info)

            if cf.status in ("deleted", "renamed"):
                old_path = cf.old_path or cf.path
                base_names = _base_symbols(ws, base_ref, old_path) or _hunk_removed_symbols(cf)
                public_names = [n for n in base_names if _is_public_symbol(n)]
                direct, text_refs = _missing_file_impact(graph, old_path, exclude_file=cf.path)
                cf.text_refs = text_refs
                file_operations.append(
                    {
                        "path": cf.path,
                        "old_path": old_path,
                        "status": cf.status,
                        "removed_symbols": base_names[:20],
                        "public_symbols": public_names[:20],
                        "direct_dependents": direct,
                        "text_refs": text_refs,
                    }
                )
                hub = bool(public_names) or direct >= 1 or text_refs >= 3
                if cf.is_policy or cf.is_infra or cf.critical_matches or hub:
                    marker = "deleted_hub" if cf.status == "deleted" else "renamed_hub"
                    if marker not in structural:
                        structural.append(marker)
                cf.is_god_node = cf.is_god_node or hub

            for hunk in cf.hunks:
                syms, sig_changed = _hunk_symbols(graph, cf.path, hunk)
                hunk.symbols = syms
                hunk.signature_changed = sig_changed

                h_reasons: List[str] = []
                if cf.status == "deleted":
                    h_reasons.append("file deleted")
                elif cf.status == "renamed":
                    h_reasons.append("file renamed")
                if cf.critical_matches:
                    h_reasons.append(f"critical path ({', '.join(cf.critical_matches)})")
                if cf.is_policy:
                    h_reasons.append("review policy file")
                if cf.is_infra:
                    h_reasons.append("CI/CD or infrastructure")
                if cf.is_schema:
                    h_reasons.append("schema/migration edit")
                if cf.is_god_node:
                    h_reasons.append(f"God Node ({cf.importers_count} importers)")
                if cf.endpoints_count > 0:
                    h_reasons.append(f"{cf.endpoints_count} API endpoint(s)")
                if sig_changed:
                    h_reasons.append("signature/contract changed")
                    contract_changes.append({
                        "file": cf.path,
                        "symbols": [s["name"] for s in syms] or [hunk.header_context or f"L{hunk.new_start}"],
                        "line": hunk.new_start,
                    })
                elif cf.callers_count >= 3:
                    h_reasons.append(f"{cf.callers_count} caller files")

                if h_reasons:
                    hunk.is_hotspot = True
                    hunk.hotspot_reasons = h_reasons
                    hotspots.append(hunk)
                else:
                    mechanical_summary["leaf_hunks"] += 1

        routes_affected = _find_routes_for_files(ws, graph, code_rel_paths)
        scip_hashes = getattr(graph, "scip_doc_hashes", None) or {}
        scip_covered = sum(1 for rp in code_rel_paths if scip_hashes.get(rp))
        total_code = len(code_rel_paths)
        if total_code > 0 and scip_covered == total_code:
            prov_mode = "scip"
        elif scip_covered > 0:
            prov_mode = "hybrid"
        else:
            prov_mode = "heuristic"
        graph_provenance = {
            "mode": prov_mode,
            "scip_covered_files": scip_covered,
            "total_changed_files": total_code,
        }

    # Compute deterministic risk score (0..100) + hard escalators
    score = 0
    score_breakdown: Dict[str, int] = {}
    reasons: List[str] = []
    escalated_by: List[str] = []

    if god_nodes_hit:
        pts = min(35, 15 + 10 * len(god_nodes_hit))
        score += pts
        score_breakdown["god_nodes"] = pts
        reasons.append(f"Touched {len(god_nodes_hit)} architectural God Node(s).")
    if blast_radius_set:
        pts = min(20, len(blast_radius_set) * 2)
        score += pts
        score_breakdown["blast_radius"] = pts
        reasons.append(f"Blast radius spans {len(blast_radius_set)} dependent file(s).")
    if contract_changes:
        pts = min(25, 12 + 5 * len(contract_changes))
        score += pts
        score_breakdown["contract_changes"] = pts
        reasons.append(f"Modified {len(contract_changes)} public signature/contract(s).")
    if routes_affected:
        pts = min(25, 15 + 5 * len(routes_affected))
        score += pts
        score_breakdown["routes_affected"] = pts
        reasons.append(f"Impacts {len(routes_affected)} API route registration(s).")
    if any(cf.is_schema for cf in changed_files):
        score += 35
        score_breakdown["schema_or_migration"] = 35
        escalated_by.append("schema_or_migration_change")
        reasons.append("Modifies schema or migration definition.")
    if critical_paths_hit:
        score += 40
        score_breakdown["critical_paths"] = 40
        escalated_by.append("critical_path_touched")
        reasons.append(f"Touches critical path(s): {', '.join(critical_paths_hit[:4])}.")
    if file_operations:
        pts = min(30, 15 + 5 * len(file_operations))
        score += pts
        score_breakdown["file_operations"] = pts
        reasons.append(
            "Deletes or renames "
            + ", ".join(f"{op['status']} `{op['old_path']}`" for op in file_operations[:3])
            + "."
        )

    for marker in structural:
        if marker not in escalated_by:
            escalated_by.append(marker)
    if verified_removed_notes:
        reasons.append(
            "Removed public symbol(s) with SCIP-verified callers: "
            + ", ".join(verified_removed_notes[:4])
            + "."
        )

    # Isolated production edit without high centrality still gets a small base score
    prod_code_files = [cf for cf in changed_files if not cf.ignored_asset and not cf.is_test and not cf.is_doc]
    if prod_code_files and score == 0:
        total_changed_lines = sum(len(h.added_lines) + len(h.removed_lines) for cf in prod_code_files for h in cf.hunks)
        score = min(15, max(4, total_changed_lines // 8))
        score_breakdown["isolated_leaf"] = score
        reasons.append("Isolated leaf code change with low dependency fan-in.")
    elif not prod_code_files:
        reasons.append("Only tests, docs, or ignored assets modified.")

    score = min(100, score)

    t0_raw = cfg.get("tier0_max_score")
    t1_raw = cfg.get("tier1_max_score")
    t0_max = int(t0_raw) if t0_raw is not None else 20
    t1_max = int(t1_raw) if t1_raw is not None else 55

    # Hard escalation rules -> fail-closed Tier 2
    if escalated_by or (god_nodes_hit and contract_changes) or (routes_affected and contract_changes):
        tier = "tier_2"
        if not escalated_by:
            escalated_by.append("contract_change_on_hub_or_route")
    elif score <= t0_max:
        tier = "tier_0"
    elif score <= t1_max:
        tier = "tier_1"
    else:
        tier = "tier_2"

    if test_files_changed and tier == "tier_0":
        tier = "tier_1"
        reasons.append("Test files changed — auto-merge disabled; test integrity is not assumed.")
    if test_integrity:
        if tier == "tier_0":
            tier = "tier_1"
        reasons.append("Test integrity: " + ", ".join(test_integrity[:4]) + ".")
    if test_config_hits:
        reasons.append("Test configuration changed: " + ", ".join(test_config_hits[:3]) + ".")

    if "binary_change" in structural:
        reasons.append("Modifies an opaque binary file that cannot be reviewed statically.")

    # A config/manifest/script change without indexed symbols (package.json,
    # tsconfig, shell scripts, stray YAML) is not leaf source code: it must not
    # auto-merge on a clean score alone.
    opaque_changes = [
        cf
        for cf in changed_files
        if not cf.ignored_asset
        and not cf.is_doc
        and not cf.is_test
        and not cf.is_infra
        and not cf.is_policy
        and not cf.is_binary
        and cf.status not in ("deleted", "renamed")
        and not any(h.symbols for h in cf.hunks)
    ]

    # Tier 0 is reserved for genuinely mechanical work. A hotspot (route handler,
    # contract edge, God Node) or a structural edit is never auto-merge eligible.
    if tier == "tier_0" and (hotspots or file_operations):
        tier = "tier_1"
        reasons.append("Hotspot or structural edit present — auto-merge disabled.")
    elif tier == "tier_0" and opaque_changes:
        tier = "tier_1"
        reasons.append(
            "Configuration/script change without indexed symbols — auto-merge disabled."
        )

    # Keep hotspots ordered by risk severity (critical/schema/contract/God Node first)
    hotspots.sort(key=lambda h: (h.signature_changed, len(h.hotspot_reasons), len(h.added_lines)), reverse=True)

    return RiskAssessment(
        tier=tier,
        score=score,
        diff_hash=diff_hash,
        base_ref=base_ref,
        head_ref=head_ref,
        reasons=reasons,
        escalated_by=escalated_by,
        files=changed_files,
        hotspots=hotspots,
        god_nodes_hit=god_nodes_hit,
        routes_affected=routes_affected,
        blast_radius_files=sorted(blast_radius_set),
        contract_changes=contract_changes,
        critical_paths_hit=critical_paths_hit,
        mechanical_summary=mechanical_summary,
        orig_diff_tokens=orig_tokens,
        sliced_diff=sliced_diff,
        sliced_diff_tokens=sliced_tokens,
        file_operations=file_operations,
        score_breakdown=score_breakdown,
        graph_provenance=graph_provenance,
    )
