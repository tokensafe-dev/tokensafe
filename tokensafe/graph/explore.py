"""Composite one-shot codebase exploration (Read-equivalent context).

Combines query-term extraction, multi-signal corroboration ranking (symbol
index + FTS5 + graph degree), bounded BFS call paths between matched endpoints,
query-time dynamic-dispatch boundary detection, compact blast radius, and
budget-capped verbatim line-numbered source (``L<n>\\t<line>``) resolved via
``HybridSourceProvider`` so callers can go straight to ``apply_edits`` without
a redundant grep/map/read loop.
"""

from __future__ import annotations

import os
import re
from collections import deque
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from tokensafe.graph.dynamic_boundaries import scan_dynamic_dispatch
from tokensafe.source_provider import HybridSourceProvider

_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "about", "what",
    "where", "when", "which", "how", "does", "make", "made", "work", "works",
    "code", "file", "files", "function", "method", "class", "show", "find",
    "get", "all", "are", "was", "were", "have", "has", "had", "not", "but",
    "can", "could", "should", "would", "will", "there", "their", "them", "then",
    "than", "also", "just", "like", "use", "used", "using", "call", "calls",
    "called", "reach", "reaches", "flow", "path", "paths", "between", "through",
    "over", "under", "after", "before", "why", "who", "its", "our", "your",
})

_CAMEL_RE = re.compile(r"\b(?:[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+|[a-z][a-z0-9]*(?:[A-Z][a-z0-9]*)+)\b")
_SNAKE_RE = re.compile(r"\b[a-zA-Z][a-zA-Z0-9]*(?:_[a-zA-Z0-9]+)+\b")
_PATH_RE = re.compile(r"(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+|\b[A-Za-z0-9_-]+\.[a-zA-Z0-9]{1,8}\b")
_WORD_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b")


def extract_query_terms(query: str) -> Dict[str, List[str]]:
    """Extract identifiers, file paths, and non-stopword tokens from ``query``."""
    raw = (query or "").strip()
    symbols: List[str] = []
    paths: List[str] = []
    tokens: List[str] = []
    seen_s: Set[str] = set()
    seen_p: Set[str] = set()
    seen_t: Set[str] = set()

    for m in _PATH_RE.findall(raw):
        ml = m.lower()
        if ml not in seen_p:
            seen_p.add(ml)
            paths.append(m)
    for rx in (_CAMEL_RE, _SNAKE_RE):
        for m in rx.findall(raw):
            ml = m.lower()
            if ml not in seen_s and ml not in _STOPWORDS:
                seen_s.add(ml)
                symbols.append(m)
    for m in _WORD_RE.findall(raw):
        ml = m.lower()
        if ml in _STOPWORDS:
            continue
        if ml not in seen_t:
            seen_t.add(ml)
            tokens.append(m)
        if ml not in seen_s and (any(c.isupper() for c in m[1:]) or "_" in m):
            seen_s.add(ml)
            symbols.append(m)
    # Single-identifier queries should always count as a symbol term.
    if not symbols and tokens:
        for tok in tokens:
            tl = tok.lower()
            if tl not in seen_s:
                seen_s.add(tl)
                symbols.append(tok)
    return {"symbols": symbols, "paths": paths, "tokens": tokens}


def _is_test_path(rel_path: str) -> bool:
    low = rel_path.replace("\\", "/").lower()
    parts = low.split("/")
    base = parts[-1] if parts else low
    return (
        "tests" in parts
        or "test" in parts
        or "__tests__" in parts
        or base.startswith("test_")
        or base.endswith(("_test.py", "_test.go", "_spec.rb"))
        or ".test." in base
        or ".spec." in base
    )


def _rank_candidates(graph: Any, terms: Dict[str, List[str]], raw_query: str) -> List[Tuple[float, str, int]]:
    """Score graph symbols using multi-term corroboration and role weighting."""
    want_tests = "test" in raw_query.lower() or "spec" in raw_query.lower()
    sym_terms = [t.lower() for t in terms["symbols"]]
    path_terms = [p.lower() for p in terms["paths"]]
    word_terms = [t.lower() for t in terms["tokens"]]
    all_terms = list(dict.fromkeys(sym_terms + word_terms))
    if not all_terms and not path_terms:
        return []

    scored: List[Tuple[float, str, int]] = []
    with graph.snapshot():
        for sk, sym in graph.symbols.items():
            name_l = sym.name.lower()
            sig_l = (sym.signature or "").lower()
            file_l = sym.file_path.lower()
            score = 0.0
            hits = 0
            for t in all_terms:
                if name_l == t:
                    score += 12.0
                    hits += 1
                elif name_l.startswith(t) or t in name_l:
                    score += 6.0 if len(t) >= 4 else 3.0
                    hits += 1
                elif t in sig_l:
                    score += 2.5
                    hits += 1
                elif t in file_l:
                    score += 2.0
                    hits += 1
            for p in path_terms:
                pl = p.replace("\\", "/")
                if file_l == pl or file_l.endswith("/" + pl):
                    score += 10.0
                    hits += 1
                elif pl in file_l:
                    score += 5.0
                    hits += 1
            if score <= 0.0:
                continue
            # Corroboration bonus when multiple query terms match one symbol.
            if hits >= 2:
                score += hits * 3.0
            # Prefer real implementation over tests unless the user asked about tests.
            if not want_tests and _is_test_path(sym.file_path):
                score *= 0.45
            # Mild centrality tie-breaker.
            fan_in = len(graph.rev_edges.get(sk, ()))
            if fan_in:
                score += min(fan_in * 0.25, 2.5)
            scored.append((score, sk, hits))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return scored


def _resolve_call_targets(graph: Any, edge_target: str, caller_file: str, by_name: Dict[str, List[str]]) -> List[str]:
    if edge_target in graph.symbols:
        return [edge_target]
    if edge_target.startswith("call:"):
        callee = edge_target[5:]
    elif edge_target.startswith("sym:"):
        callee = edge_target[4:]
    else:
        return []
    cands = by_name.get(callee) or []
    if not cands:
        return []
    if len(cands) == 1:
        return cands
    same = [k for k in cands if graph.symbols[k].file_path == caller_file]
    return same if same else cands[:2]


def _find_call_paths(
    graph: Any,
    endpoints: Sequence[str],
    *,
    max_depth: int = 4,
    max_paths: int = 3,
) -> List[List[str]]:
    """Bounded BFS between distinct matched endpoint symbols."""
    if len(endpoints) < 2:
        return []
    paths: List[List[str]] = []
    with graph.snapshot():
        by_name: Dict[str, List[str]] = {}
        for sk, sym in graph.symbols.items():
            by_name.setdefault(sym.name, []).append(sk)

        for i in range(min(len(endpoints), 4)):
            src = endpoints[i]
            targets = {endpoints[j] for j in range(min(len(endpoints), 5)) if j != i}
            if not targets or src not in graph.symbols:
                continue
            q: deque = deque([(src, [src])])
            visited: Set[str] = {src}
            while q and len(paths) < max_paths:
                cur, trail = q.popleft()
                if len(trail) - 1 >= max_depth:
                    continue
                cur_file = graph.symbols[cur].file_path if cur in graph.symbols else ""
                for nxt_raw in graph.edges.get(cur, ()):
                    for nxt in _resolve_call_targets(graph, nxt_raw, cur_file, by_name):
                        if nxt in targets:
                            paths.append(trail + [nxt])
                            if len(paths) >= max_paths:
                                break
                        elif nxt not in visited:
                            visited.add(nxt)
                            q.append((nxt, trail + [nxt]))
                    if len(paths) >= max_paths:
                        break
    return paths


def _blast_radius(graph: Any, sym_key: str, *, limit: int = 5) -> Dict[str, Any]:
    with graph.snapshot():
        sym = graph.symbols.get(sym_key)
        if not sym:
            return {"callers_count": 0, "importers_count": 0, "callers": [], "verified_callers": 0}
        file_node = f"file:{sym.file_path}"
        prov_map = getattr(graph, "edge_provenance", None) or {}
        callers: List[str] = []
        verified = 0
        for s in sorted(graph.rev_edges.get(sym_key, ())):
            if s in graph.symbols and graph.symbols[s].file_path != sym.file_path:
                callers.append(f"{graph.symbols[s].file_path}::{graph.symbols[s].name}")
                if prov_map.get((s, sym_key)) == "scip":
                    verified += 1
        importers = [
            s[5:] for s in sorted(graph.rev_edges.get(file_node, ()))
            if s.startswith("file:") and s[5:] != sym.file_path
        ]
    return {
        "callers_count": len(callers),
        "verified_callers": verified,
        "importers_count": len(importers),
        "callers": callers[:limit],
        "importers": importers[:limit],
    }


def _number_lines(lines: Sequence[str], start_line: int, end_line: int) -> str:
    out: List[str] = []
    lo = max(1, start_line)
    hi = min(len(lines), end_line)
    for ln in range(lo, hi + 1):
        out.append(f"{ln}\t{lines[ln - 1]}")
    return "\n".join(out)


def explore_codebase(
    root: str,
    query: str,
    *,
    graph: Any = None,
    max_files: int = 8,
    budget_bytes: int = 24_000,
    remote_bodies: Optional[Dict[str, str]] = None,
    metadata_only: bool = False,
    repo_label: Optional[str] = None,
) -> Dict[str, Any]:
    """One-shot Read-equivalent exploration over ``root`` (or an already-loaded ``graph``)."""
    from tokensafe.graph_engine import GraphEngine

    abs_root = os.path.abspath(root) if root else ""
    if graph is None:
        graph = GraphEngine.get_instance(abs_root)

    terms = extract_query_terms(query)
    ranked = _rank_candidates(graph, terms, query)
    if not ranked:
        return {
            "found": False,
            "query": query,
            "terms": terms,
            "text": "",
            "files": [],
            "symbols": [],
            "call_paths": [],
            "dynamic_boundaries": [],
            "blast_radius": {},
            "delivered_windows": [],
            "provenance": "metadata-only" if metadata_only else "local",
        }

    top_keys: List[str] = []
    files_order: List[str] = []
    seen_files: Set[str] = set()
    by_file: Dict[str, List[str]] = {}
    max_f = max(1, min(int(max_files or 8), 20))

    with graph.snapshot():
        for _score, sk, _hits in ranked:
            sym = graph.symbols.get(sk)
            if not sym:
                continue
            rel = sym.file_path
            if rel not in seen_files:
                if len(files_order) >= max_f:
                    continue
                seen_files.add(rel)
                files_order.append(rel)
            by_file.setdefault(rel, [])
            if len(by_file[rel]) < 4:
                by_file[rel].append(sk)
                top_keys.append(sk)

    # Distinct endpoint symbols (one per distinct matched term or top candidates)
    endpoint_keys: List[str] = []
    for sk in top_keys[:6]:
        if sk not in endpoint_keys:
            endpoint_keys.append(sk)
    call_paths = _find_call_paths(graph, endpoint_keys, max_depth=4, max_paths=3)

    # Check dynamic boundaries when multiple symbols were asked but static path didn't connect.
    provider = HybridSourceProvider(root_dir=None if metadata_only else abs_root, remote_bodies=remote_bodies)
    dynamic_boundaries: List[Dict[str, Any]] = []
    if len(endpoint_keys) >= 2 and not call_paths and not metadata_only:
        with graph.snapshot():
            for sk in endpoint_keys[:4]:
                sym = graph.symbols.get(sk)
                if not sym:
                    continue
                ihash = (getattr(graph, "file_hashes", None) or {}).get(sym.file_path, "")
                resolved = provider.resolve(sym.file_path, ihash)
                if not resolved.text:
                    continue
                flines = resolved.text.splitlines()
                body = "\n".join(flines[max(0, sym.line_start - 1):sym.line_end])
                hits = scan_dynamic_dispatch(
                    body,
                    file_path=sym.file_path,
                    start_line=max(1, sym.line_start),
                    limit=3,
                )
                for h in hits:
                    dynamic_boundaries.append(h.to_dict())
                if len(dynamic_boundaries) >= 8:
                    break

    blast: Dict[str, Any] = {}
    for sk in top_keys[:5]:
        blast[sk] = _blast_radius(graph, sk, limit=5)

    # Build budget-capped Read-equivalent output.
    header_lines: List[str] = []
    title = f"# Explore: `{query}`" + (f" ({repo_label})" if repo_label else "")
    if metadata_only:
        title += " [metadata-only remote snapshot, no local checkout]"
    header_lines.append(title)
    if call_paths:
        header_lines.append("## Call paths")
        with graph.snapshot():
            for p in call_paths:
                label = " -> ".join(
                    f"{graph.symbols[k].name} ({graph.symbols[k].file_path}:{graph.symbols[k].line_start})"
                    if k in graph.symbols else k
                    for k in p
                )
                header_lines.append(f"- {label}")
    elif dynamic_boundaries:
        header_lines.append("## Dynamic-dispatch boundaries (static flow stopped here)")
        for b in dynamic_boundaries[:5]:
            k_note = f" key=`{b['key']}`" if b.get("key") else ""
            header_lines.append(f"- {b['file']}:{b['line']} [{b['label']}]{k_note}: `{b['snippet']}`")
        header_lines.append("  Hint: for live targets, call `oumv(action='understand', query='causality')`.")

    used_bytes = len("\n".join(header_lines).encode("utf-8")) + 2
    sections: List[str] = list(header_lines)
    delivered_windows: List[Tuple[str, int, int]] = []
    omitted_files: List[str] = []
    refreshed_files: Set[str] = set()

    for rel in files_order:
        sks = by_file.get(rel, [])
        if not sks:
            continue
        ihash = (getattr(graph, "file_hashes", None) or {}).get(rel, "")
        resolved = provider.resolve(rel, ihash) if not metadata_only else None
        if resolved and not resolved.ranges_trustworthy and resolved.from_disk and rel not in refreshed_files:
            refreshed_files.add(rel)
            try:
                graph.update_files([rel])
            except Exception:
                pass
        file_lines = resolved.text.splitlines() if (resolved and resolved.text is not None) else None
        abs_path = os.path.join(abs_root, rel) if abs_root else rel

        block_lines = [f"\n## `{rel}`"]
        if resolved and resolved.banner:
            block_lines.append(resolved.banner)

        with graph.snapshot():
            # Refresh symbol list after possible single-file update
            available_sks = [k for k in sks if k in graph.symbols]
            if not available_sks and rel in graph.file_symbols:
                available_sks = graph.file_symbols[rel][:3]
            for sk in available_sks:
                sym = graph.symbols[sk]
                br = blast.get(sk) or {}
                meta_bits = []
                if br.get("callers_count"):
                    v_note = f", {br['verified_callers']} scip" if br.get("verified_callers") else ""
                    meta_bits.append(f"{br['callers_count']} caller(s){v_note}")
                if br.get("importers_count"):
                    meta_bits.append(f"{br['importers_count']} importer(s)")
                meta_tail = f" [{'; '.join(meta_bits)}]" if meta_bits else ""

                if file_lines is not None and sym.line_start >= 1 and sym.line_end >= sym.line_start:
                    lo = sym.line_start
                    hi = min(len(file_lines), sym.line_end)
                    body_numbered = _number_lines(file_lines, lo, hi)
                    candidate = f"### {sym.name} (L{lo}-{hi}){meta_tail}\n{body_numbered}"
                    cand_bytes = len(candidate.encode("utf-8")) + 2
                    if used_bytes + cand_bytes <= budget_bytes:
                        block_lines.append(candidate)
                        used_bytes += cand_bytes
                        delivered_windows.append((abs_path, lo, hi))
                    else:
                        sig_line = f"- {sym.name} (L{lo}-{hi}){meta_tail}: `{sym.signature}`"
                        if used_bytes + len(sig_line.encode("utf-8")) + 2 <= budget_bytes:
                            block_lines.append(sig_line)
                            used_bytes += len(sig_line.encode("utf-8")) + 2
                        else:
                            omitted_files.append(rel)
                            break
                else:
                    sig_line = f"- {sym.name} (L{sym.line_start}-{sym.line_end}){meta_tail}: `{sym.signature}`"
                    block_lines.append(sig_line)
                    used_bytes += len(sig_line.encode("utf-8")) + 2

        if len(block_lines) > 1:
            sections.append("\n".join(block_lines))

    if omitted_files:
        sections.append("\n(budget reached; remaining matched files: " + ", ".join(dict.fromkeys(omitted_files)) + ")")

    return {
        "found": True,
        "query": query,
        "terms": terms,
        "text": "\n".join(sections),
        "files": files_order,
        "symbols": top_keys,
        "call_paths": call_paths,
        "dynamic_boundaries": dynamic_boundaries,
        "blast_radius": blast,
        "delivered_windows": delivered_windows,
        "provenance": "metadata-only" if metadata_only else "local",
    }
