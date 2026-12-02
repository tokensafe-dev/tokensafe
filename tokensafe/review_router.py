"""Deterministic Risk Router for TokenSafe Review Gatekeeper.

Maps AST-sliced git diff hunks onto GraphEngine centrality (God Nodes),
static blast radius (importers & callers), RouteIndex endpoints, and
critical-path patterns to classify changes into:
  - tier_0: Auto-merge eligible (leaf/tests/docs, unchanged contracts, green gate)
  - tier_1: Fast-track review (moderate blast radius, 1-screen brief)
  - tier_2: Deep human review (God Nodes, public routes/contracts, critical paths,
            migrations/schemas, or any deterministic gate failure)
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from tokensafe.diff_slicer import DiffSlicer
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
_SCHEMA_EXTS = (".sql", ".prisma", ".proto", ".graphql", ".gql")
_SCHEMA_FILES = ("openapi.json", "openapi.yaml", "openapi.yml", "swagger.json", "swagger.yaml")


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
    ignored_asset: bool = False
    is_test: bool = False
    is_doc: bool = False
    is_schema: bool = False
    is_god_node: bool = False
    centrality: int = 0
    importers_count: int = 0
    callers_count: int = 0
    importers_sample: List[str] = field(default_factory=list)
    callers_sample: List[str] = field(default_factory=list)
    endpoints_count: int = 0
    critical_matches: List[str] = field(default_factory=list)
    hunks: List[ChangedHunk] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "ignored_asset": self.ignored_asset,
            "is_test": self.is_test,
            "is_doc": self.is_doc,
            "is_schema": self.is_schema,
            "is_god_node": self.is_god_node,
            "centrality": self.centrality,
            "importers_count": self.importers_count,
            "callers_count": self.callers_count,
            "importers_sample": self.importers_sample,
            "callers_sample": self.callers_sample,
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
        }


def _run_git(workspace: str, args: Sequence[str], timeout: float = 10.0) -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", workspace, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def _resolve_base_ref(workspace: str, preferred: str) -> str:
    candidates = [preferred] if preferred else []
    for fallback in ("origin/main", "main", "origin/master", "master", "HEAD~1"):
        if fallback not in candidates:
            candidates.append(fallback)
    for ref in candidates:
        rc, _ = _run_git(workspace, ["rev-parse", "--verify", "--quiet", ref])
        if rc == 0:
            return ref
    return "HEAD"


def collect_git_diff(
    workspace: str,
    base: Optional[str] = None,
    head: Optional[str] = None,
    staged: bool = False,
) -> Tuple[str, str, str]:
    """Collect unified diff (-U2) for staged, branch range, or working tree."""
    ws = os.path.abspath(workspace or ".")
    if staged:
        rc, out = _run_git(ws, ["diff", "--cached", "-U2"])
        return (out if rc == 0 else ""), "INDEX", "STAGED"

    if base or head:
        b_ref = _resolve_base_ref(ws, base or "main")
        h_ref = head or "HEAD"
        if b_ref == h_ref:
            rc, out = _run_git(ws, ["diff", "-U2", "HEAD"])
            return (out if rc == 0 else ""), "HEAD", "WORKING"
        rc, out = _run_git(ws, ["diff", "-U2", f"{b_ref}...{h_ref}"])
        if rc != 0 or not out.strip():
            rc, out = _run_git(ws, ["diff", "-U2", b_ref, h_ref])
        return (out if rc == 0 else ""), b_ref, h_ref

    # Default local pre-PR flow: working tree vs HEAD if dirty, else branch vs base
    rc_wt, out_wt = _run_git(ws, ["diff", "-U2", "HEAD"])
    if rc_wt == 0 and out_wt.strip():
        return out_wt, "HEAD", "WORKING"

    cfg = load_config(ws)
    b_ref = _resolve_base_ref(ws, str(cfg.get("base_branch") or "main"))
    if b_ref != "HEAD":
        rc, out = _run_git(ws, ["diff", "-U2", f"{b_ref}...HEAD"])
        if rc == 0 and out.strip():
            return out, b_ref, "HEAD"
    return "", b_ref, "HEAD"


def parse_unified_diff(raw_diff: str) -> List[ChangedFile]:
    """Parse git unified diff into ChangedFile & ChangedHunk structures."""
    files: List[ChangedFile] = []
    cur_file: Optional[ChangedFile] = None
    cur_hunk: Optional[ChangedHunk] = None
    cur_new_line = 0

    for line in (raw_diff or "").splitlines():
        if line.startswith("diff --git "):
            m = re.match(r'^diff --git\s+"?(?:a/)?(.+?)"?\s+"?(?:b/)?(.+?)"?\s*$', line)
            rel = (m.group(2) if m else line.split(" ")[-1].strip('"')).replace("\\", "/")
            if rel.startswith("b/"):
                rel = rel[2:]
            is_ignored = any(p in rel for p in DiffSlicer.IGNORED_DIFF_PATTERNS) or rel.endswith(
                (".lock", ".lockb", ".sum", ".map", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".woff2")
            )
            lower = rel.lower()
            cur_file = ChangedFile(
                path=rel,
                ignored_asset=is_ignored,
                is_test=TokenSafeGuard.is_test_file(rel),
                is_doc=TokenSafeGuard.is_doc_file(rel),
                is_schema=lower.endswith(_SCHEMA_EXTS) or os.path.basename(lower) in _SCHEMA_FILES,
            )
            files.append(cur_file)
            cur_hunk = None
            continue

        if cur_file is None or cur_file.ignored_asset:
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


def _is_critical_path(rel_path: str, patterns: Sequence[str]) -> List[str]:
    low = rel_path.lower().replace("\\", "/")
    hits: List[str] = []
    for pat in patterns:
        p = str(pat or "").strip().lower()
        if not p:
            continue
        if p in low:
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


def _find_routes_for_files(workspace: str, graph: Any, rel_paths: Sequence[str]) -> List[Dict[str, Any]]:
    routes: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str, int]] = set()
    for rel in rel_paths:
        for ep in graph.file_endpoints.get(rel, []) or []:
            if isinstance(ep, dict):
                verb = str(ep.get("verb") or ep.get("method") or "ANY")
                path = str(ep.get("route") or ep.get("path") or "")
                line = int(ep.get("line") or 0)
            else:
                verb, path, line = "ROUTE", str(ep), 0
            key = (rel, path, line)
            if key not in seen:
                seen.add(key)
                routes.append({"file": rel, "verb": verb, "route": path, "line": line})

    # Fallback check with route_index on code files that had no cached file_endpoints
    try:
        from tokensafe.route_index import find_registrations
        abs_targets = [
            os.path.join(workspace, rel)
            for rel in rel_paths
            if not graph.file_endpoints.get(rel) and os.path.isfile(os.path.join(workspace, rel))
        ]
        if abs_targets:
            hits, _ = find_registrations(workspace, "", "", files=abs_targets, max_hits=12)
            for h in hits:
                rel = os.path.relpath(h.file, workspace).replace("\\", "/")
                key = (rel, h.route, h.line)
                if key not in seen:
                    seen.add(key)
                    routes.append({
                        "file": rel,
                        "verb": h.verb,
                        "route": h.route,
                        "line": h.line,
                        "handler": h.handler,
                    })
    except Exception:
        pass
    return routes


def assess_risk(
    workspace: str,
    *,
    raw_diff: Optional[str] = None,
    base: Optional[str] = None,
    head: Optional[str] = None,
    staged: bool = False,
    config: Optional[Dict[str, Any]] = None,
) -> RiskAssessment:
    """Assess deterministic PR/diff risk against GraphEngine and RouteIndex."""
    ws = os.path.abspath(workspace or ".")
    cfg = config if isinstance(config, dict) else load_config(ws)

    if raw_diff is None:
        raw_diff, base_ref, head_ref = collect_git_diff(ws, base=base, head=head, staged=staged)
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
        )

    from tokensafe.graph_engine import GraphEngine

    graph = GraphEngine.get_instance(ws)
    graph.scan()

    critical_patterns = cfg.get("critical_paths") or []
    god_top_n = int(cfg.get("god_node_top_n") or 10)

    god_nodes_hit: List[Dict[str, Any]] = []
    blast_radius_set: Set[str] = set()
    contract_changes: List[Dict[str, Any]] = []
    critical_paths_hit: List[str] = []
    hotspots: List[ChangedHunk] = []
    mechanical_summary = {"tests": 0, "docs": 0, "assets": 0, "leaf_hunks": 0}
    code_rel_paths: List[str] = []

    with graph.snapshot():
        god_list = graph.get_god_nodes(top_n=god_top_n)
        god_map = {str(g.get("file") or ""): g for g in god_list}

        for cf in changed_files:
            if cf.ignored_asset:
                mechanical_summary["assets"] += 1
                continue
            if cf.is_doc:
                mechanical_summary["docs"] += len(cf.hunks) or 1
                continue
            if cf.is_test:
                mechanical_summary["tests"] += len(cf.hunks) or 1
                continue

            code_rel_paths.append(cf.path)
            cf.critical_matches = _is_critical_path(cf.path, critical_patterns)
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

            god_entry = god_map.get(cf.path)
            is_real_hub = bool(god_entry and (int(god_entry.get("dependents") or 0) >= 2 or int(god_entry.get("centrality") or 0) >= 4))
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

            for hunk in cf.hunks:
                syms, sig_changed = _hunk_symbols(graph, cf.path, hunk)
                hunk.symbols = syms
                hunk.signature_changed = sig_changed

                h_reasons: List[str] = []
                if cf.critical_matches:
                    h_reasons.append(f"critical path ({', '.join(cf.critical_matches)})")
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

    # Compute deterministic risk score (0..100) + hard escalators
    score = 0
    reasons: List[str] = []
    escalated_by: List[str] = []

    if god_nodes_hit:
        score += min(35, 15 + 10 * len(god_nodes_hit))
        reasons.append(f"Touched {len(god_nodes_hit)} architectural God Node(s).")
    if blast_radius_set:
        score += min(20, len(blast_radius_set) * 2)
        reasons.append(f"Blast radius spans {len(blast_radius_set)} dependent file(s).")
    if contract_changes:
        score += min(25, 12 + 5 * len(contract_changes))
        reasons.append(f"Modified {len(contract_changes)} public signature/contract(s).")
    if routes_affected:
        score += min(25, 15 + 5 * len(routes_affected))
        reasons.append(f"Impacts {len(routes_affected)} API route registration(s).")
    if any(cf.is_schema for cf in changed_files):
        score += 35
        escalated_by.append("schema_or_migration_change")
        reasons.append("Modifies schema or migration definition.")
    if critical_paths_hit:
        score += 40
        escalated_by.append("critical_path_touched")
        reasons.append(f"Touches critical path(s): {', '.join(critical_paths_hit[:4])}.")

    # Isolated production edit without high centrality still gets a small base score
    prod_code_files = [cf for cf in changed_files if not cf.ignored_asset and not cf.is_test and not cf.is_doc]
    if prod_code_files and score == 0:
        total_changed_lines = sum(len(h.added_lines) + len(h.removed_lines) for cf in prod_code_files for h in cf.hunks)
        score = min(15, max(4, total_changed_lines // 8))
        reasons.append("Isolated leaf code change with low dependency fan-in.")
    elif not prod_code_files:
        reasons.append("Only tests, docs, or ignored assets modified.")

    score = min(100, score)

    t0_max = int(cfg.get("tier0_max_score") or 20)
    t1_max = int(cfg.get("tier1_max_score") or 55)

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
    )
