"""Composite one-shot codebase exploration (Read-equivalent context).

Supports both:
- Direct reading (``path`` + optional ``start_line``/``end_line``/``query``)
- Hybrid discovery (AST ``CodeGraph.symbols`` + ``ScopedSearch`` FTS5/text
  windows for module-level constants, dicts, configs, and non-code files)

Emits budget-capped verbatim line-numbered source (``<n>\\t<line>``) resolved
via ``HybridSourceProvider`` so callers can go straight to ``apply_edits``
without a redundant grep/map/read loop.
"""

from __future__ import annotations

import os
import re
from collections import deque
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from tokensafe.graph.dynamic_boundaries import scan_dynamic_dispatch
from tokensafe.repo_layout import split_lines
from tokensafe.source_provider import HybridSourceProvider

DEFAULT_EXPLORE_BUDGET_BYTES = 3_600
_SYMBOL_LINE_CAP = 30
_FTS_WINDOW_PAD = 4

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
_SNAKE_RE = re.compile(r"\b[a-zA-Z_][a-zA-Z0-9]*(?:_[a-zA-Z0-9]+)+\b")
_SCREAMING_RE = re.compile(r"\b[A-Z_][A-Z0-9_]{2,}\b")
_PATH_RE = re.compile(r"(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+|\b[A-Za-z0-9_-]+\.[a-zA-Z0-9]{1,8}\b")
_WORD_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b")


def extract_query_terms(query: str) -> Dict[str, List[str]]:
    """Extract identifiers, constants, file paths, and non-stopword tokens from ``query``."""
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
    for rx in (_CAMEL_RE, _SNAKE_RE, _SCREAMING_RE):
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


def _merge_windows(line_numbers: Sequence[int], total_lines: int, pad: int = _FTS_WINDOW_PAD) -> List[Tuple[int, int]]:
    if not line_numbers or total_lines <= 0:
        return []
    spans = sorted((max(1, ln - pad), min(total_lines, ln + pad)) for ln in line_numbers if ln >= 1)
    merged: List[Tuple[int, int]] = []
    for lo, hi in spans:
        if merged and lo <= merged[-1][1] + 2:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def _number_lines(lines: Sequence[str], start_line: int, end_line: int) -> str:
    out: List[str] = []
    lo = max(1, start_line)
    hi = min(len(lines), end_line)
    for ln in range(lo, hi + 1):
        out.append(f"{ln}\t{lines[ln - 1]}")
    return "\n".join(out)


def _run_text_hits(
    abs_root: str,
    raw_query: str,
    terms: Dict[str, List[str]],
    *,
    target_file: Optional[str] = None,
    max_results: int = 12,
    want_tests: bool = False,
) -> Dict[str, List[int]]:
    """Run bounded ScopedSearch queries and group matching line numbers by rel_path."""
    from tokensafe.scoped_search import ScopedSearch

    queries: List[str] = []
    rq = (raw_query or "").strip()
    if target_file and rq:
        queries.append(rq)
    else:
        if rq and (len(rq.split()) <= 2 or "_" in rq or any(c.isupper() for c in rq)):
            queries.append(rq)
        for s in terms.get("symbols") or []:
            if s not in queries and len(s) >= 3:
                queries.append(s)
            if len(queries) >= 4:
                break
        if len(queries) < 3:
            for tok in terms.get("tokens") or []:
                if tok not in queries and len(tok) >= 4:
                    queries.append(tok)
                if len(queries) >= 3:
                    break

    by_file: Dict[str, List[int]] = {}
    for q in queries[:4]:
        try:
            res = ScopedSearch.search(
                q,
                project_path=abs_root,
                target_file=target_file,
                max_results=max_results,
                timeout_seconds=1.5,
            )
        except Exception:
            continue
        for m in res.get("matches") or []:
            rel = str(m.get("file") or "").replace("\\", "/")
            if not rel:
                continue
            if not target_file and not want_tests and _is_test_path(rel):
                continue
            ln = int(m.get("line") or 0)
            if ln > 0:
                hits = by_file.setdefault(rel, [])
                if ln not in hits:
                    hits.append(ln)
    return by_file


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
            if hits >= 2:
                score += hits * 3.0
            if not want_tests and _is_test_path(sym.file_path):
                score *= 0.45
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


def _explore_direct_path(
    abs_root: str,
    raw_path: str,
    query: str,
    *,
    start_line: Optional[int],
    end_line: Optional[int],
    budget_bytes: int,
) -> Dict[str, Any]:
    abs_path = raw_path if os.path.isabs(raw_path) else os.path.join(abs_root, raw_path)
    abs_path = os.path.abspath(abs_path)
    try:
        rel = os.path.relpath(abs_path, abs_root).replace("\\", "/")
    except ValueError:
        rel = raw_path
    if not os.path.isfile(abs_path):
        return {"found": False, "query": query, "path": rel, "text": "", "files": [], "symbols": [],
                "call_paths": [], "dynamic_boundaries": [], "blast_radius": {}, "delivered_windows": [],
                "provenance": "local"}
    try:
        with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return {"found": False, "query": query, "path": rel, "text": "", "files": [], "symbols": [],
                "call_paths": [], "dynamic_boundaries": [], "blast_radius": {}, "delivered_windows": [],
                "provenance": "local"}

    lines = split_lines(text)
    total = len(lines)
    delivered: List[Tuple[str, int, int]] = []
    out_parts: List[str] = [f"# Explore: `{rel}` ({total} lines)"]
    used = len(out_parts[0].encode("utf-8")) + 2

    if start_line is not None or end_line is not None:
        lo = max(1, int(start_line or 1))
        hi = min(total, int(end_line or min(total, lo + 79)))
        body = _number_lines(lines, lo, hi)
        if len(body.encode("utf-8")) > max(200, budget_bytes - used):
            clipped = []
            for ln in range(lo, hi + 1):
                line_s = f"{ln}\t{lines[ln - 1]}"
                lb = len(line_s.encode("utf-8")) + 1
                if used + lb > budget_bytes - 80:
                    hi = ln - 1
                    clipped.append(f"... (budget reached; continue with start_line={ln})")
                    break
                clipped.append(line_s)
                used += lb
            body = "\n".join(clipped)
        out_parts.append(f"## L{lo}-{max(lo, hi)}\n{body}")
        if hi >= lo:
            delivered.append((abs_path, lo, hi))
    elif query:
        terms = extract_query_terms(query)
        hits = _run_text_hits(abs_root, query, terms, target_file=abs_path, max_results=16, want_tests=True)
        line_nums = hits.get(rel) or hits.get(raw_path.replace("\\", "/")) or []
        if not line_nums:
            ql = query.lower()
            line_nums = [i + 1 for i, ln in enumerate(lines) if ql in ln.lower()][:16]
        if not line_nums:
            return {"found": False, "query": query, "path": rel, "text": "", "files": [], "symbols": [],
                    "call_paths": [], "dynamic_boundaries": [], "blast_radius": {}, "delivered_windows": [],
                    "provenance": "local"}
        for lo, hi in _merge_windows(line_nums, total, pad=_FTS_WINDOW_PAD):
            chunk = f"## L{lo}-{hi}\n{_number_lines(lines, lo, hi)}"
            cb = len(chunk.encode("utf-8")) + 2
            if used + cb > budget_bytes:
                out_parts.append(f"... (budget reached; pass start_line={lo}, end_line={hi})")
                break
            out_parts.append(chunk)
            used += cb
            delivered.append((abs_path, lo, hi))
    elif total <= 80:
        body = _number_lines(lines, 1, total)
        if len(body.encode("utf-8")) <= max(200, budget_bytes - used):
            out_parts.append(body)
            delivered.append((abs_path, 1, total))
        else:
            out_parts.append(body[: max(200, budget_bytes - used - 80)] + "\n... (pass start_line/end_line)")
    else:
        from tokensafe.graph.routes import format_file_route_banner
        from tokensafe.skeletonizer import Skeletonizer
        ext = os.path.splitext(rel)[1].lower()
        route_banner = ""
        if len(text) <= 512 * 1024:
            try:
                route_banner = format_file_route_banner(text, rel)
            except Exception:
                route_banner = ""
        skel = Skeletonizer.skeletonize_code(text, ext, collapse_imports=True)
        if len(skel.encode("utf-8")) > max(200, budget_bytes - used - 120):
            skel = skel[: max(200, budget_bytes - used - 120)] + "\n... (truncated; pass start_line/end_line)"
        if route_banner:
            out_parts.append(route_banner)
        out_parts.append(skel)
        out_parts.append(f"\n(skeleton; pass path='{rel}', start_line=..., end_line=... for exact lines)")

    return {
        "found": True,
        "query": query,
        "path": rel,
        "terms": extract_query_terms(query),
        "text": "\n".join(out_parts),
        "files": [rel],
        "symbols": [],
        "call_paths": [],
        "dynamic_boundaries": [],
        "blast_radius": {},
        "delivered_windows": delivered,
        "provenance": "local",
    }


def explore_codebase(
    root: str,
    query: str = "",
    *,
    path: Optional[str] = None,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
    graph: Any = None,
    max_files: int = 3,
    budget_bytes: int = DEFAULT_EXPLORE_BUDGET_BYTES,
    remote_bodies: Optional[Dict[str, str]] = None,
    metadata_only: bool = False,
    repo_label: Optional[str] = None,
) -> Dict[str, Any]:
    """One-shot hybrid explorer: AST symbols + FTS5 constant/config windows + direct path reading."""
    from tokensafe.graph_engine import GraphEngine

    abs_root = os.path.abspath(root) if root else ""
    raw_path = (path or "").strip()
    raw_query = (query or "").strip()

    if raw_path and not metadata_only and abs_root:
        return _explore_direct_path(
            abs_root, raw_path, raw_query,
            start_line=start_line, end_line=end_line, budget_bytes=budget_bytes,
        )

    if raw_query and not metadata_only and abs_root and " " not in raw_query:
        cand_file = os.path.join(abs_root, raw_query)
        if os.path.isfile(cand_file):
            return _explore_direct_path(
                abs_root, raw_query, "",
                start_line=start_line, end_line=end_line, budget_bytes=budget_bytes,
            )

    if graph is None:
        graph = GraphEngine.get_instance(abs_root)

    terms = extract_query_terms(raw_query)
    want_tests = "test" in raw_query.lower() or "spec" in raw_query.lower()
    ranked = _rank_candidates(graph, terms, raw_query)

    text_hits: Dict[str, List[int]] = {}
    if not metadata_only and abs_root and raw_query:
        text_hits = _run_text_hits(abs_root, raw_query, terms, max_results=12, want_tests=want_tests)

    if not ranked and not text_hits:
        return {
            "found": False,
            "query": raw_query,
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
    by_file_syms: Dict[str, List[str]] = {}
    max_f = max(1, min(int(max_files or 3), 12))

    text_ranked_files = sorted(text_hits.keys(), key=lambda r: (-len(text_hits[r]), r))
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
            by_file_syms.setdefault(rel, [])
            if len(by_file_syms[rel]) < 2:
                by_file_syms[rel].append(sk)
                top_keys.append(sk)

    merged_order: List[str] = []
    for rel in text_ranked_files:
        if rel not in merged_order:
            merged_order.append(rel)
        if len(merged_order) >= max_f:
            break
    for rel in files_order:
        if rel not in merged_order:
            merged_order.append(rel)
        if len(merged_order) >= max_f:
            break
    files_order = merged_order

    endpoint_keys = list(dict.fromkeys(top_keys[:6]))
    call_paths = _find_call_paths(graph, endpoint_keys, max_depth=4, max_paths=3)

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
                flines = split_lines(resolved.text)
                body = "\n".join(flines[max(0, sym.line_start - 1):sym.line_end])
                for h in scan_dynamic_dispatch(body, file_path=sym.file_path, start_line=max(1, sym.line_start), limit=3):
                    dynamic_boundaries.append(h.to_dict())
                if len(dynamic_boundaries) >= 8:
                    break

    blast = {sk: _blast_radius(graph, sk, limit=5) for sk in top_keys[:5]}

    header_lines: List[str] = []
    title = f"# Explore: `{raw_query}`" + (f" ({repo_label})" if repo_label else "")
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
        header_lines.append("## Dynamic-dispatch boundaries")
        for b in dynamic_boundaries[:4]:
            k_note = f" key=`{b['key']}`" if b.get("key") else ""
            header_lines.append(f"- {b['file']}:{b['line']} [{b['label']}]{k_note}: `{b['snippet']}`")
        header_lines.append("  Hint: `oumv(action='understand', query='causality')` for live target.")

    used_bytes = len("\n".join(header_lines).encode("utf-8")) + 2
    sections: List[str] = list(header_lines)
    delivered_windows: List[Tuple[str, int, int]] = []
    omitted_files: List[str] = []

    for rel in files_order:
        ihash = (getattr(graph, "file_hashes", None) or {}).get(rel, "")
        resolved_src = provider.resolve(rel, ihash) if not metadata_only else None
        file_lines = split_lines(resolved_src.text) if (resolved_src and resolved_src.text is not None) else None
        abs_path = os.path.join(abs_root, rel) if abs_root else rel
        block_lines = [f"\n## `{rel}`"]
        if resolved_src and resolved_src.banner:
            block_lines.append(resolved_src.banner)

        emitted_ranges: List[Tuple[int, int]] = []
        f_hits = text_hits.get(rel) or []
        if f_hits and by_file_syms.get(rel):
            sym_covered: List[Tuple[int, int]] = []
            with graph.snapshot():
                for sk in by_file_syms.get(rel, []):
                    sym = graph.symbols.get(sk)
                    if sym and sym.line_start >= 1 and sym.line_end >= sym.line_start:
                        sym_covered.append((sym.line_start, min(sym.line_end, sym.line_start + _SYMBOL_LINE_CAP - 1)))
            if sym_covered:
                f_hits = [ln for ln in f_hits if not any(s_lo <= ln <= s_hi for s_lo, s_hi in sym_covered)]
        if f_hits and file_lines is not None:
            for lo, hi in _merge_windows(f_hits, len(file_lines), pad=_FTS_WINDOW_PAD)[:2]:
                candidate = f"### L{lo}-{hi}\n{_number_lines(file_lines, lo, hi)}"
                cb = len(candidate.encode("utf-8")) + 2
                if used_bytes + cb <= budget_bytes:
                    block_lines.append(candidate)
                    used_bytes += cb
                    delivered_windows.append((abs_path, lo, hi))
                    emitted_ranges.append((lo, hi))
                else:
                    omitted_files.append(rel)
                    break

        with graph.snapshot():
            for sk in by_file_syms.get(rel, []):
                if sk not in graph.symbols:
                    continue
                sym = graph.symbols[sk]
                if any(lo <= sym.line_start and sym.line_end <= hi for lo, hi in emitted_ranges):
                    continue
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
                    full_hi = min(len(file_lines), sym.line_end)
                    hi = min(full_hi, lo + _SYMBOL_LINE_CAP - 1)
                    trunc_note = (
                        f"\n... ({full_hi - hi} more lines; pass path='{rel}', start_line={hi + 1}, end_line={full_hi})"
                        if full_hi > hi else ""
                    )
                    candidate = f"### {sym.name} (L{lo}-{full_hi}){meta_tail}\n{_number_lines(file_lines, lo, hi)}{trunc_note}"
                    cb = len(candidate.encode("utf-8")) + 2
                    if used_bytes + cb <= budget_bytes:
                        block_lines.append(candidate)
                        used_bytes += cb
                        delivered_windows.append((abs_path, lo, hi))
                        emitted_ranges.append((lo, hi))
                    else:
                        sig_line = f"- {sym.name} (L{lo}-{full_hi}){meta_tail}: `{sym.signature}`"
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

    extra = [r for r in dict.fromkeys(omitted_files + text_ranked_files[max_f:]) if r not in files_order or r in omitted_files]
    if extra:
        sections.append("\n(more matches — pass path='<file>' or narrower query: " + ", ".join(extra[:6]) + ")")

    return {
        "found": True,
        "query": raw_query,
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
