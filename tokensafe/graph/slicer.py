"""Graph queries: skeletonization, fast large-file slicing, god nodes, API surface, impact, and flow."""

from __future__ import annotations

import hashlib
import os
import re
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple

from tokensafe.call_context import check_cancelled
from tokensafe.graph.cache import CodeSymbol
from tokensafe.graph.parsers import (
    SUPPORTED_EXTS,
    _abs_to_repo_rel,
    _decorated_start,
    _is_generated_asset,
    _is_generated_file,
    _is_test_file,
    _line_at,
    _newline_offsets,
    _repo_rel_join,
)
from tokensafe.graph.routes import _STATIC_FLOW_NOISE
from tokensafe.repo_layout import split_lines

class _SymbolNameIndex:
    """Short-name and `::`-suffix lookups over one `CodeGraph.symbols` dict.

    Immutable once built: a graph version replaces it instead of editing it,
    so a fork (which shallow-copies attributes) can never corrupt the index a
    reader of the published version is using.
    """
    __slots__ = ("source", "size", "order", "by_name", "by_suffix")

    def __init__(self, symbols: Dict[str, "CodeSymbol"]):
        self.source = symbols
        self.size = len(symbols)
        self.order: Dict[str, int] = {}
        self.by_name: Dict[str, List[str]] = {}
        self.by_suffix: Dict[str, List[str]] = {}
        for idx, (k, sym) in enumerate(symbols.items()):
            self.order[k] = idx
            self.by_name.setdefault(sym.name, []).append(k)
            # Every (possibly overlapping) "::" occurrence: k.endswith("::" + t)
            # holds exactly when t is one of these suffixes.
            p = k.find("::")
            while p != -1:
                self.by_suffix.setdefault(k[p + 2:], []).append(k)
                p = k.find("::", p + 1)

    def candidates(self, *names: str) -> List[str]:
        """Keys whose short name or `::` suffix is one of `names`, in dict order."""
        seen: Set[str] = set()
        for name in names:
            seen.update(self.by_name.get(name, ()))
            seen.update(self.by_suffix.get(name, ()))
        order = self.order
        return sorted(seen, key=order.__getitem__)



if TYPE_CHECKING:
    from tokensafe.graph._types import _CodeGraphHost as _GraphMixinBase
else:
    _GraphMixinBase = object

class _GraphSlicerMixin(_GraphMixinBase):
    if TYPE_CHECKING:
        _sym_index: Optional[_SymbolNameIndex]

    def _god_scores(self) -> Dict[str, Dict[str, Any]]:
        """Per-file centrality scores (internal `_rank` included)."""
        has_prod_files = any(not _is_test_file(p) and not _is_generated_file(p) for p in self.file_symbols.keys())
        has_resolved_imports = any(
            t.startswith("file:")
            for src, targets in self.edges.items()
            if src.startswith("file:")
            for t in targets
        )

        # Pre-aggregate caller files per symbol name once (avoids repeated split/set scans).
        call_files_by_name: Dict[str, Dict[str, int]] = {}
        for edge_key, callers in self.rev_edges.items():
            if not edge_key.startswith("call:"):
                continue
            sym_name = edge_key[5:]
            counts: Dict[str, int] = {}
            for caller_key in callers:
                cf = caller_key.split("::", 1)[0]
                counts[cf] = counts.get(cf, 0) + 1
            call_files_by_name[sym_name] = counts

        scores: Dict[str, Dict[str, Any]] = {}

        for rel_path in self.file_symbols.keys():
            file_node = f"file:{rel_path}"
            out_degree = len(self.edges.get(file_node, set()))

            importing_files = {
                s[5:] for s in self.rev_edges.get(file_node, set()) if s.startswith("file:")
            }
            in_degree = len(importing_files)

            for sym_key in self.file_symbols.get(rel_path, []):
                sym = self.symbols.get(sym_key)
                sym_name = sym.name if sym else sym_key.split("::")[-1].split(".")[-1]
                cf_counts = call_files_by_name.get(sym_name)
                if not cf_counts:
                    continue
                if not has_resolved_imports:
                    in_degree += sum(cnt for cf, cnt in cf_counts.items() if cf != rel_path)
                else:
                    for cf in importing_files:
                        if cf != rel_path:
                            in_degree += cf_counts.get(cf, 0)

            raw_centrality = in_degree * 2 + out_degree
            norm_p = rel_path.replace("\\", "/")
            is_script_or_tool = bool(
                norm_p.startswith(("scripts/", "tools/")) or "/scripts/" in norm_p or "/tools/" in norm_p
            )
            if has_prod_files and _is_test_file(rel_path):
                rank_score = raw_centrality * 0.1
            elif has_prod_files and _is_generated_file(rel_path):
                rank_score = raw_centrality * 0.01
            elif has_prod_files and is_script_or_tool:
                rank_score = raw_centrality * 0.05
            elif has_prod_files and in_degree == 0:
                rank_score = raw_centrality * 0.15
            else:
                rank_score = float(in_degree * 4 + out_degree)
            scores[rel_path] = {
                "file": rel_path,
                "centrality": raw_centrality,
                "dependents": in_degree,
                "dependencies": out_degree,
                "symbols_count": len(self.file_symbols.get(rel_path, [])),
                "_rank": rank_score,
            }
        return scores

    def get_god_nodes(self, top_n: int = 5) -> List[Dict[str, Any]]:
        """
        Calculates architectural hub centrality across files.
        Prioritizes resolved file-to-file imports and import-verified symbol calls,
        and downweights test files when production files are present.
        """
        ranked = sorted(self._god_scores().values(), key=lambda x: (x["_rank"], x["centrality"]), reverse=True)
        result = []
        for item in ranked[:top_n]:
            item.pop("_rank", None)
            result.append(item)
        return result

    def get_hub_scores(self) -> Dict[str, float]:
        """Normalized 0..1 hub score per file for search ranking (cached).

        Hub files keep their normalized rank score; files one import hop away
        (importing a hub or imported by it) get half the hub's score, so ranking
        favours both the hub and its neighbours without crawling anything.
        """
        key = (id(self._state), id(self.edges), len(self.symbols), len(self.file_symbols))
        cached = getattr(self, "_hub_scores_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        scores = self._god_scores()
        raw: Dict[str, float] = {}
        for rel_path, info in scores.items():
            raw[rel_path] = float(info.get("_rank") or 0.0)
        spread = dict(raw)
        for rel_path, value in raw.items():
            if value <= 0:
                continue
            file_node = f"file:{rel_path}"
            neighbours: Set[str] = set()
            for src in self.rev_edges.get(file_node, set()):
                if src.startswith("file:"):
                    neighbours.add(src[5:])
            for tgt in self.edges.get(file_node, set()):
                if tgt.startswith("file:"):
                    neighbours.add(tgt[5:])
            for neighbour in neighbours:
                if neighbour in raw and value * 0.5 > spread.get(neighbour, 0.0):
                    spread[neighbour] = value * 0.5
        peak = max(spread.values()) if spread else 0.0
        result = {
            rel: (round(val / peak, 6) if peak > 0 else 0.0)
            for rel, val in spread.items() if val > 0
        }
        self._hub_scores_cache = (key, result)
        return result

    # -------------------------------------------------------------
    # 2. Neighborhood & Graph-Guided Skeletonization
    # -------------------------------------------------------------
    def _symbol_name_index(self) -> Tuple[Dict[str, CodeSymbol], _SymbolNameIndex]:
        """The symbols dict plus a name index that matches it.

        Readers never lock: take one snapshot of `symbols` and reuse the cached
        index only when it was built from that very dict at its current size
        (mutation sites also drop it explicitly).
        """
        symbols = self.symbols
        index = self._sym_index
        if index is None or index.source is not symbols or index.size != len(symbols):
            index = _SymbolNameIndex(symbols)
            self._sym_index = index
        return symbols, index

    def _match_target_keys(self, target_symbol: str, target_file: Optional[str] = None) -> List[str]:
        if target_symbol in self.symbols:
            return [target_symbol]

        norm_target = target_symbol.replace(".", "::")
        symbols, index = self._symbol_name_index()
        candidates = []
        # Same predicate as a full scan, applied to the index hits in dict order.
        for k in index.candidates(target_symbol, norm_target):
            sym = symbols[k]
            if sym.name == target_symbol or k.endswith(f"::{target_symbol}") or k.endswith(f"::{norm_target}"):
                candidates.append(k)

        if target_file:
            in_file = [k for k in candidates if k.startswith(f"{target_file}::")]
            if in_file:
                return in_file
        return candidates

    def _resolve_callee_keys(self, callee_name: str, caller_file: str) -> List[str]:
        imported_files = {
            t[5:] for t in self.edges.get(f"file:{caller_file}", set()) if t.startswith("file:")
        }
        same_file = []
        imported = []
        others = []

        symbols, index = self._symbol_name_index()
        for k in index.candidates(callee_name):
            sym = symbols[k]
            if sym.name == callee_name or k.endswith(f"::{callee_name}"):
                if sym.file_path == caller_file:
                    same_file.append(k)
                elif sym.file_path in imported_files:
                    imported.append(k)
                else:
                    others.append(k)

        if same_file or imported:
            return same_file + imported
        return others if len(others) <= 3 else []

    def get_neighborhood(
        self,
        target_symbol: str,
        target_file: Optional[str] = None,
        include_two_hop: bool = False,
    ) -> Dict[str, Set[str]]:
        """
        Returns 0-hop (`target`), 1-hop (`one_hop`), and optionally 2-hop (`two_hop`) related symbols.
        Prioritizes same-file and imported-file edges to eliminate bare-name collisions.
        """
        target_keys = self._match_target_keys(target_symbol, target_file=target_file)
        one_hop: Set[str] = set()

        def _expand_one(tk: str) -> Set[str]:
            found: Set[str] = set()
            sym = self.symbols.get(tk)
            caller_file = sym.file_path if sym else tk.split("::", 1)[0]
            short_name = sym.name if sym else tk.split("::")[-1].split(".")[-1]

            for callee in self.edges.get(tk, set()):
                if callee.startswith("call:"):
                    found.update(self._resolve_callee_keys(callee[5:], caller_file))
                elif callee in self.symbols:
                    found.add(callee)

            importing_files = {
                s[5:] for s in self.rev_edges.get(f"file:{caller_file}", set()) if s.startswith("file:")
            }
            scoped_callers = []
            fallback_callers = []
            for caller in self.rev_edges.get(f"call:{short_name}", set()):
                if caller not in self.symbols or caller == tk:
                    continue
                cf = self.symbols[caller].file_path
                if cf == caller_file or cf in importing_files:
                    scoped_callers.append(caller)
                else:
                    fallback_callers.append(caller)
            if scoped_callers:
                found.update(scoped_callers)
            elif len(fallback_callers) <= 3:
                found.update(fallback_callers)

            # Direct incoming edges (e.g. cross-boundary API caller symbols)
            for caller in self.rev_edges.get(tk, set()):
                if caller in self.symbols and caller != tk:
                    found.add(caller)

            found.discard(tk)
            return found

        for tk in target_keys:
            one_hop.update(_expand_one(tk))
        one_hop -= set(target_keys)

        result: Dict[str, Set[str]] = {
            "target": set(target_keys),
            "one_hop": one_hop,
        }

        if include_two_hop:
            two_hop: Set[str] = set()
            for ok in one_hop:
                two_hop.update(_expand_one(ok))
            two_hop -= set(target_keys)
            two_hop -= one_hop
            result["two_hop"] = two_hop

        return result

    # Above this a symbol read returns numbered slices instead of a skeleton of
    # every other declaration. Measured on three repositories at 150-400 lines:
    # 45-65% fewer tokens for the same target body, with exact line numbers.
    _FAST_SLICE_MIN_LINES = 150

    def _fast_slice_large_file(
        self,
        lines: List[str],
        ext: str,
        target_rel: str,
        target_syms: List[Any],
        local_deps: List[Any],
        dep_mode: str,
        include_deps: bool,
        collapse_imports: bool,
        external_dep_lines: List[str],
    ) -> Optional[str]:
        """O(target_lines) fast-path for longer files without full-file AST skeletonizing."""
        if not target_syms:
            return None
        comment_prefix = "#" if ext == ".py" else "//"
        parts: List[str] = []

        if external_dep_lines:
            parts.append(
                f"{comment_prefix} 1-hop external dependencies (signatures):\n"
                + "\n".join(external_dep_lines)
            )

        # Compact import summary from top header lines (only up to line 120 or first target)
        import_limit = min(len(lines), 120, min(s.line_start - 1 for s in target_syms))
        imported_mods: List[str] = []
        import_count = 0
        for ln in lines[: max(0, import_limit)]:
            stripped = ln.strip()
            if stripped.startswith(("import ", "from ")):
                import_count += 1
                toks = stripped.split()
                if len(toks) >= 2:
                    imported_mods.append(toks[1].strip(";,"))
        if collapse_imports and import_count > 0:
            preview = ", ".join(dict.fromkeys(imported_mods))[:120]
            parts.append(f"{comment_prefix} [Collapsed {import_count} imports: {preview}]")

        target_spans = [(s.line_start, s.line_end) for s in target_syms]

        def _overlaps_target(sym: Any) -> bool:
            return any(
                not (sym.line_end < ts or sym.line_start > te)
                for ts, te in target_spans
            )

        # Collect enclosing classes when slicing methods
        file_syms = [
            self.symbols[k]
            for k in self.file_symbols.get(target_rel, ())
            if k in self.symbols
        ]
        rendered_classes: Set[int] = set()
        target_id_set = {id(s) for s in target_syms}
        for sym in sorted(target_syms, key=lambda s: s.line_start):
            sym_indent = ""
            if 1 <= sym.line_start <= len(lines):
                raw_first = lines[sym.line_start - 1]
                sym_indent = raw_first[: len(raw_first) - len(raw_first.lstrip())]
            for csym in file_syms:
                if (
                    csym.kind == "class"
                    and csym.line_start < sym.line_start
                    and sym.line_end <= csym.line_end
                    and id(csym) not in target_id_set
                ):
                    if csym.line_start not in rendered_classes:
                        rendered_classes.add(csym.line_start)
                        parts.append(
                            f"{lines[csym.line_start - 1]}\n"
                            f"{sym_indent}{comment_prefix} ... (L{csym.line_start}-L{csym.line_end}; unrelated members omitted)"
                        )
                    break
            parts.append(
                f"{sym_indent}{comment_prefix} --- L{sym.line_start}-L{sym.line_end}\n"
                + "\n".join(lines[sym.line_start - 1 : sym.line_end])
            )

        if include_deps and local_deps:
            dep_lines: List[str] = []
            seen_sig: Set[str] = set()
            dep_omitted = 0
            for dsym in sorted(local_deps, key=lambda s: s.line_start):
                if _overlaps_target(dsym):
                    continue
                if dep_mode == "full":
                    dep_lines.append(
                        f"{comment_prefix} --- dep L{dsym.line_start}-L{dsym.line_end}\n"
                        + "\n".join(lines[dsym.line_start - 1 : dsym.line_end])
                    )
                else:
                    sig_line = f"{comment_prefix}   - L{dsym.line_start}: {dsym.signature}"
                    if sig_line in seen_sig:
                        continue
                    if len(dep_lines) >= 12:
                        dep_omitted += 1
                        continue
                    seen_sig.add(sig_line)
                    dep_lines.append(sig_line)
            if dep_omitted:
                dep_lines.append(f"{comment_prefix}   - ... {dep_omitted} more dependency signature(s) omitted")
            if dep_lines:
                parts.append(
                    f"{comment_prefix} 1-hop local dependencies:\n" + "\n".join(dep_lines)
                )

        others = sum(1 for s in file_syms if not _overlaps_target(s))
        if others:
            parts.append(
                f"{comment_prefix} [{others} other declaration(s) in this file not shown; "
                "a read without `symbol` lists them]"
            )
        return "\n\n".join(parts)

    def graph_guided_skeletonize(
        self,
        full_path: str,
        target_symbol: Optional[str] = None,
        include_deps: bool = True,
        dep_mode: str = "full",
        collapse_imports: bool = False,
        source_code: Optional[str] = None,
        fast_slice: bool = False,
    ) -> str:
        """
        Surgically folds code based on graph connectivity:
        - target_symbol: Retains FULL function body.
        - 1-hop dependencies:
            * include_deps=True, dep_mode='full': retains full 1-hop bodies in file.
            * include_deps=True, dep_mode='signature': folds 1-hop bodies into signatures
              and prepends compact 1-line external dependency signatures.
            * include_deps=False: 0-hop surgical single-symbol isolation.
        - 2-hop / Unrelated functions in the same file: Stripped to AST signatures (ellipsis).
        """
        if source_code is not None:
            code = source_code
        elif not target_symbol:
            try:
                with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                    code = f.read()
            except OSError:
                return ""
        else:
            try:
                rel_check = os.path.relpath(os.path.abspath(full_path), self.root_dir).replace("\\", "/")
            except ValueError:
                rel_check = ""
            ihash = (getattr(self, "file_hashes", None) or {}).get(rel_check, "") if rel_check else ""
            try:
                from tokensafe.source_provider import HybridSourceProvider
                resolved = HybridSourceProvider(self.root_dir).resolve(rel_check or full_path, ihash, abs_path=full_path)
                if resolved.text is None:
                    return ""
                code = resolved.text
                if not resolved.ranges_trustworthy and resolved.from_disk:
                    # Never mutate shared graph state from a reader; fall back to live AST parsing.
                    fast_slice = False
            except OSError:
                return ""

        from tokensafe.skeletonizer import Skeletonizer
        _, ext = os.path.splitext(full_path)
        ext = ext.lower()

        if not target_symbol:
            return Skeletonizer.skeletonize_code(code, ext, collapse_imports=collapse_imports)

        try:
            target_rel = os.path.relpath(os.path.abspath(full_path), self.root_dir).replace("\\", "/")
        except ValueError:
            target_rel = ""

        keep_full_names: Set[str] = {target_symbol}
        neighborhood = self.get_neighborhood(target_symbol, target_file=target_rel or None)
        for tk in neighborhood.get("target", set()):
            qual = tk.split("::", 1)[-1]
            keep_full_names.add(qual)
            keep_full_names.add(qual.replace("::", "."))
            sym = self.symbols.get(tk)
            if sym:
                keep_full_names.add(sym.name)

        external_dep_lines: List[str] = []
        mode = (dep_mode or "full").strip().lower()

        if include_deps:
            one_hop = sorted(neighborhood.get("one_hop", set()))
            if mode == "signature":
                comment_prefix = "#" if ext == ".py" else "//"
                for k in one_hop:
                    sym = self.symbols.get(k)
                    if sym and sym.file_path != target_rel and len(external_dep_lines) < 10:
                        external_dep_lines.append(
                            f"{comment_prefix}   - {sym.file_path} (L{sym.line_start}): {sym.signature}"
                        )
            else:
                for k in one_hop:
                    qual = k.split("::", 1)[-1]
                    keep_full_names.add(qual)
                    keep_full_names.add(qual.replace("::", "."))
                    sym = self.symbols.get(k)
                    if sym:
                        keep_full_names.add(sym.name)

        lines = split_lines(code.lstrip("\ufeff"))
        if fast_slice and len(lines) > self._FAST_SLICE_MIN_LINES and target_rel:
            target_syms = [
                self.symbols[k]
                for k in sorted(neighborhood.get("target", set()))
                if k in self.symbols
                and self.symbols[k].file_path == target_rel
                and 1 <= self.symbols[k].line_start <= self.symbols[k].line_end <= len(lines)
            ]
            local_deps = [
                self.symbols[k]
                for k in sorted(neighborhood.get("one_hop", set()))
                if include_deps
                and k in self.symbols
                and self.symbols[k].file_path == target_rel
                and 1 <= self.symbols[k].line_start <= self.symbols[k].line_end <= len(lines)
            ]
            if target_syms and (mode != "full" or len(local_deps) <= 5):
                fast = self._fast_slice_large_file(
                    lines=lines,
                    ext=ext,
                    target_rel=target_rel,
                    target_syms=target_syms,
                    local_deps=local_deps,
                    dep_mode=mode,
                    include_deps=include_deps,
                    collapse_imports=collapse_imports,
                    external_dep_lines=external_dep_lines,
                )
                if fast:
                    return fast

        skel = Skeletonizer.skeletonize_code(
            code,
            ext,
            keep_symbols=keep_full_names,
            collapse_imports=collapse_imports,
        )
        if external_dep_lines:
            comment_prefix = "#" if ext == ".py" else "//"
            dep_header = f"{comment_prefix} 1-hop external dependencies (signatures):\n" + "\n".join(external_dep_lines)
            return dep_header + "\n\n" + skel
        return skel

    _SURFACE_SKIP_DIR_SEGMENTS = frozenset((
        "tests", "test", "testdata", "test_fixtures", "__tests__", "__mocks__",
        "spec", "specs", "fixtures", "mocks", "examples", "docs", "doc",
        "vendor", "third_party", "thirdparty", "node_modules", "dist", "build",
        "out", "target", "__pycache__", ".venv", "venv", "generated",
    ))
    _SURFACE_SKIP_FILE_PATTERNS = (".min.js", ".min.css", ".bundle.js", ".map", ".d.ts")
    _SURFACE_SIG_MAX = 160
    _SURFACE_BODY_BUDGET = 60_000

    @classmethod
    def _surface_skip_path(cls, rel_path: str) -> bool:
        low = rel_path.lower()
        if any(p in low for p in cls._SURFACE_SKIP_FILE_PATTERNS):
            return True
        if low.endswith((".lock", ".sum", ".lockb")):
            return True
        return any(seg in cls._SURFACE_SKIP_DIR_SEGMENTS
                   for seg in low.replace("\\", "/").split("/")[:-1])

    @classmethod
    def _surface_signature(cls, sig: str) -> str:
        sig = (sig or "").strip()
        if not sig:
            return ""
        # Cut minified/generated one-liners at the declaration boundary: the
        # text right before the first '{' of a function declaration ends with
        # ')' (e.g. 'var X=function(A){'); interior dict literals keep intact.
        cut = re.search(r"[{;]", sig)
        if cut and cut.start() >= 1 and sig[: cut.start()].rstrip().endswith(")"):
            sig = sig[: cut.start()].rstrip()
        if len(sig) > cls._SURFACE_SIG_MAX:
            sig = sig[: cls._SURFACE_SIG_MAX - 3] + "..."
        return sig

    def generate_api_surface(
        self,
        output_path: Optional[str] = None,
        query: Optional[str] = None,
        path_prefix: Optional[str] = None,
        summary_only: bool = False,
    ) -> str:
        """
        Generates a high-density, agent-friendly Markdown map of all classes,
        types, and exported interfaces in the project. Bounded: signatures are
        capped, testdata/vendor/minified paths skipped, whole map capped at
        _SURFACE_BODY_BUDGET chars (~15k tokens) — god-node files listed first.
        Supports optional `query` substring filtering, `path_prefix` scoping, and
        `summary_only=True` (Level-0 directory index, ~400-800 tokens).
        Writes a file ONLY when output_path is passed explicitly (the MCP tool
        and benchmarks consume the returned text; no implicit repo mutation).
        """
        q_low = (query or "").strip().lower()
        p_norm = (path_prefix or "").strip().replace("\\", "/").lstrip("./")
        if p_norm.endswith("/"):
            p_norm = p_norm[:-1]

        god_nodes = self.get_god_nodes(top_n=5)
        god_files = {g["file"] for g in god_nodes}
        lines = [
            "# TokenSafe Architecture & API Surface",
            f"*Generated locally at {time.strftime('%Y-%m-%d %H:%M:%S')} • Zero LLM Cost*",
            "",
            "## Architectural Hubs (God Nodes)",
            "The foundational modules that connect the largest portion of the project:",
            ""
        ]

        for g in god_nodes:
            lines.append(f"- **`{g['file']}`**: {g['dependents']} dependents, {g['dependencies']} dependencies ({g['symbols_count']} exported symbols)")

        sections: List[Tuple[str, List[str]]] = []
        dir_stats: Dict[str, Dict[str, Any]] = {}
        for rel_path, sym_keys in sorted(self.file_symbols.items()):
            check_cancelled()  # cooperative: stops a cancelled/timed-out tools/call
            if not sym_keys or self._surface_skip_path(rel_path):
                continue
            rel_norm = rel_path.replace("\\", "/")
            if p_norm and not (rel_norm == p_norm or rel_norm.startswith(p_norm + "/") or p_norm in rel_norm):
                continue
            sym_lines = []
            sym_names: List[str] = []
            for k in sym_keys:
                sym = self.symbols.get(k)
                if not sym:
                    continue
                sig_str = self._surface_signature(sym.signature)
                if q_low and (q_low not in rel_norm.lower() and q_low not in sym.name.lower() and q_low not in sig_str.lower()):
                    continue
                sym_lines.append(
                    f"- `{sym.kind}` **`{sym.name}`** (line {sym.line_start}): `{sig_str}`"
                )
                if len(sym_names) < 3:
                    sym_names.append(sym.name)
            if sym_lines:
                sections.append((rel_path, sym_lines))
                parts = rel_norm.split("/")
                grp = "/".join(parts[:2]) if len(parts) > 2 else (parts[0] if len(parts) > 1 else ".")
                ds = dir_stats.setdefault(grp, {"files": 0, "symbols": 0, "samples": []})
                ds["files"] += 1
                ds["symbols"] += len(sym_lines)
                for sn in sym_names:
                    if sn not in ds["samples"] and len(ds["samples"]) < 4:
                        ds["samples"].append(sn)

        if summary_only and not q_low and not p_norm:
            lines.extend(["", "## Module Index Summary (Level 0)", ""])
            for grp, ds in sorted(dir_stats.items(), key=lambda kv: -kv[1]["symbols"])[:30]:
                sample = ", ".join(ds["samples"])
                lines.append(f"- **`{grp}`** — {ds['files']} file(s), {ds['symbols']} symbol(s) (e.g. {sample})")
            lines.extend([
                "",
                "*Pass `path='<dir>'` or `query='<term>'` to expand a module, or `verbose=true` for full surface.*",
            ])
            return "\n".join(lines)

        lines.extend([
            "",
            "## Interface Surface Map"
            + (f" (filtered: query={query!r})" if q_low else "")
            + (f" (scoped: path={p_norm!r})" if p_norm else ""),
            ""
        ])

        if not sections:
            lines.append("*(no exported symbols matched the filter)*")

        # God-node files first (highest architectural value), then the rest.
        # God-node files first (highest architectural value), then the rest.
        # Adaptive budget: never let the API surface map exceed the source it summarizes.
        effective_budget = self._SURFACE_BODY_BUDGET
        total_source_bytes = sum(
            sz for _, sz in getattr(self, "file_stats", {}).values() if isinstance(sz, int) and sz > 0
        )
        if total_source_bytes > 0:
            effective_budget = max(1_500, min(effective_budget, int(total_source_bytes * 0.55)))
        ordered = ([s for s in sections if s[0] in god_files]
                   + [s for s in sections if s[0] not in god_files])
        omitted_files = 0
        used = 0
        for rel_path, sym_lines in ordered:
            block = len(rel_path) + sum(len(l) for l in sym_lines)
            if used + block > effective_budget:
                omitted_files += 1
                continue
            used += block
            lines.append(f"### `{rel_path}`")
            lines.extend(sym_lines)
            lines.append("")
        if omitted_files:
            lines.append(f"*+ {omitted_files} more source files omitted (API surface budget)*")

        output_content = "\n".join(lines)

        if output_path:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
                with open(output_path, "w", encoding="utf-8") as f:
                    f.write(output_content)
            except OSError:
                pass

        return output_content

    def format_topology_banner(self) -> str:
        """Creates a compact 1-line prompt injection banner for coding agents."""
        god_nodes = self.get_god_nodes(top_n=6)
        if not god_nodes:
            return ""
        # In multi-file projects, Core Hubs must have incoming dependents (dependents > 0)
        # and are ordered by dependents descending so "(N deps)" matches the hub ranking.
        hubs = sorted(
            (g for g in god_nodes if g.get("dependents", 0) > 0),
            key=lambda g: (g.get("dependents", 0), g.get("centrality", 0)),
            reverse=True,
        )
        nodes_to_show = hubs[:4] if hubs else god_nodes[:4]
        items = [f"{g['file']} ({g['dependents']} deps)" for g in nodes_to_show]
        return f"[TokenSafe Architecture Map | Core Hubs: {', '.join(items)}]"

    def _as_repo_rel(self, target: str) -> str:
        """Normalises a caller-supplied target to a repo-relative path.

        Absolute paths arrive from MCP callers that pass `path=`; a path outside
        this graph keeps only its basename so the candidate lookup can still say
        which file was meant instead of matching nothing.
        """
        t = (target or "").replace("\\", "/").strip()
        if os.path.isabs(t):
            try:
                rel = os.path.relpath(t, self.root_dir).replace("\\", "/")
            except ValueError:
                return os.path.basename(t)
            if rel.startswith("../"):
                return os.path.basename(t)
            t = rel
        root_name = os.path.basename(self.root_dir)
        if root_name and t.startswith(root_name + "/"):
            stripped = t[len(root_name) + 1:]
            # The root directory name can legitimately be the repository's
            # top-level package (repo `tokensafe/` containing `tokensafe/`).
            # Only strip when the untouched path does not resolve.
            stripped_known = stripped in self.file_stats or stripped in self.file_symbols
            untouched_known = t in self.file_stats or t in self.file_symbols
            if stripped_known and not untouched_known:
                t = stripped
        return t

    def _file_facts(self, rel_path: str) -> Dict[str, Any]:
        """Stable facts about an indexed file: symbol count, line count, OCC token."""
        facts: Dict[str, Any] = {
            "path": rel_path,
            "lines": 0,
            "symbols": len(self.file_symbols.get(rel_path, [])),
        }
        try:
            with open(os.path.join(self.root_dir, rel_path), "rb") as fh:
                data = fh.read()
        except OSError:
            return facts
        facts["version"] = "sha256:" + hashlib.sha256(data).hexdigest()
        facts["lines"] = data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
        return facts

    def get_static_oumv_slice(self, level: str = "L0", target: Optional[str] = None) -> Dict[str, Any]:
        """
        Level 1 Static OUMV Inspection:
        Returns statically discoverable components, API endpoints, routes, and call sites
        directly from the AST graph when runtime dev-servers are disconnected.
        """
        evidence = {
            "provenance": "static",
            "sourceAdapter": "tokensafe-graph-engine",
            "confidence": "confirmed",
        }

        lvl = (level or "L0").upper()
        if lvl == "L2" and target:
            # L2 is the flow contract, and it is answerable offline: handler ->
            # callees -> literal client route.
            return self.get_static_flow(target)
        if lvl == "L0":
            god_nodes = self.get_god_nodes(top_n=5)
            endpoints_count = sum(len(eps) for eps in self.file_endpoints.values())
            calls_count = sum(len(c) for c in self.file_api_calls.values())
            pulse: Dict[str, Any] = {
                "level": "L0",
                "mode": "STATIC_OFFLINE_PULSE",
                "status": "OFFLINE_STATIC",
                "summary": f"Indexed {len(self.file_symbols)} files, {len(self.symbols)} symbols, {endpoints_count} API endpoints, {calls_count} client calls, {len(self.api_links)} cross-stack links",
                "totalFiles": len(self.file_symbols),
                "totalSymbols": len(self.symbols),
                "totalEndpoints": endpoints_count,
                "totalClientCalls": calls_count,
                "totalRelationships": len(self.api_links),
                "topGodNodes": [g["file"] for g in god_nodes],
                "evidence": evidence,
            }
            clean = (target or "").strip() or None
            if clean:
                # A target on L0 is not noise: answer for it even at pulse level.
                rel = self._as_repo_rel(clean)
                pulse["target"] = rel
                if rel in self.file_symbols:
                    pulse["targetResolved"] = True
                    pulse["file"] = self._file_facts(rel)
                elif os.path.splitext(clean)[1].lower() in SUPPORTED_EXTS:
                    pulse["targetResolved"] = False
            return pulse

        # L1: Discovered API surface & Routes
        #
        # A file path is a legitimate L1 target: offline, "show me this file's
        # surface" is the question a caller has when the runtime is gone. It used
        # to be impossible — the path was compared as a substring against routes
        # and every file of the repo leaked into the answer.
        clean_target = (target or "").strip() or None
        rel_target = self._as_repo_rel(clean_target) if clean_target else None
        # A *file* target ends with a source extension. A plain path prefix without
        # one (`src/modules/contest`) keeps the old substring behaviour; only a file
        # that cannot be resolved is refused instead of dumping the repository.
        target_ext = os.path.splitext(clean_target)[1].lower() if clean_target else ""
        looks_like_file = bool(clean_target) and target_ext in SUPPORTED_EXTS
        file_target: Optional[str] = None
        file_candidates: List[str] = []
        if rel_target:
            if rel_target in self.file_symbols:
                file_target = rel_target
            elif looks_like_file:
                base = os.path.basename(rel_target).lower()
                file_candidates = sorted(
                    p for p in self.file_symbols
                    if p.lower() == base or p.lower().endswith("/" + base)
                )[:5]
                if len(file_candidates) == 1:
                    file_target = file_candidates[0]
        t = clean_target.lower() if clean_target else ""

        def _matches(rel_path: str, route: Optional[str]) -> bool:
            if not clean_target:
                return True
            if file_target:
                return rel_path == file_target
            return t in (route or "").lower() or t in rel_path.lower()

        endpoints = []
        for rel_path, eps in self.file_endpoints.items():
            for norm_route, sym, method in eps:
                if _matches(rel_path, norm_route):
                    endpoints.append({
                        "route": norm_route,
                        "method": method,
                        "file": rel_path,
                        "symbol": sym,
                        "type": "backend.endpoint",
                    })

        client_calls = []
        for rel_path, calls in self.file_api_calls.items():
            for norm_route, sym, method in calls:
                if _matches(rel_path, norm_route):
                    client_calls.append({
                        "route": norm_route,
                        "method": method,
                        "file": rel_path,
                        "symbol": sym,
                        "type": "frontend.action",
                    })

        # Cross-stack relationships (frontend call -> backend endpoint) with evidence
        relationships = []
        for link in self.api_links:
            if clean_target and not file_target:
                hay = " ".join([
                    link["source"]["route"] or "", link["source"]["file"] or "",
                    link["target"]["route"] or "", link["target"]["file"] or "",
                ]).lower()
                if t not in hay:
                    continue
            elif file_target and not any(
                link[side].get("file") == file_target for side in ("source", "target")
            ):
                continue
            relationships.append({
                "source": link["source"],
                "target": link["target"],
                "evidence": {
                    "provenance": "static",
                    "sourceAdapter": "tokensafe-graph-engine",
                    "confidence": "probable",
                },
            })

        matching_symbols = []
        if clean_target:
            if file_target:
                for sk in self.file_symbols.get(file_target, []):
                    sym_obj = self.symbols.get(sk)
                    if sym_obj:
                        matching_symbols.append({
                            "name": sym_obj.name,
                            "kind": sym_obj.kind,
                            "file": sym_obj.file_path,
                            "lines": [sym_obj.line_start, sym_obj.line_end],
                        })
            else:
                for sk, sym_obj in self.symbols.items():
                    # Match both names and file paths, like get_static_impact: a target
                    # that is a file path ("src/api/wheel.ts") must resolve to that
                    # file's symbols, or every path-shaped target silently matches none.
                    if t in sym_obj.name.lower() or t in sym_obj.file_path.lower():
                        matching_symbols.append({
                            "name": sym_obj.name,
                            "kind": sym_obj.kind,
                            "file": sym_obj.file_path,
                            "lines": [sym_obj.line_start, sym_obj.line_end],
                        })

        result: Dict[str, Any] = {
            "level": "L1",
            "target": rel_target or clean_target,
            "targetKind": "file" if file_target else ("target" if clean_target else "workspace"),
            "mode": "STATIC_SURFACE",
            "endpoints": endpoints[:30],
            "clientCalls": client_calls[:30],
            "relationships": relationships[:30],
            "matchingSymbols": matching_symbols[:20],
            "evidence": evidence,
        }

        if looks_like_file:
            if file_target:
                result["targetResolved"] = True
                facts = self._file_facts(file_target)
                result["file"] = facts
                if facts.get("version"):
                    # Offline mutations are real: the gateway splices the symbol,
                    # enforces this OCC token, runs the syntax guard and keeps a backup.
                    result["mutation"] = {
                        "available": True,
                        "mode": "offline-direct",
                        "expectedVersion": facts["version"],
                        "howTo": (
                            "oumv(action='mutate', path='<file>', symbol='<name>', "
                            "replacement='<new declaration>', expectedVersion='<file.version>'). "
                            "Without a live runtime the gateway performs the same OCC + syntax-guard + backup edit."
                        ),
                    }
            else:
                # A path that resolves to nothing must answer "nothing", never the repo.
                result["targetResolved"] = False
                result["hint"] = (
                    "No static index entry for this path (unsupported extension, generated asset, "
                    "or an ignored directory). L1 only answers for indexed source files; use "
                    "smart_read_file for the content."
                )
                if file_candidates:
                    result["hint"] += " Did you mean one of `suggestions`?"
                    result["suggestions"] = file_candidates
                result["endpoints"] = []
                result["clientCalls"] = []
                result["relationships"] = []
                result["matchingSymbols"] = []
        if lvl != "L1":
            # Asking for L2-L4 offline used to return this L1 payload with
            # confidence "confirmed" and no marker, so callers could not tell a
            # served level from a substituted one.
            result["requestedLevel"] = lvl
            result["degraded"] = True
            result["degradedReason"] = (
                "L2 flow needs a target symbol"
                if lvl == "L2"
                else f"static engine serves L1 surface only; {lvl} requires a live OUMV runtime"
            )
        return result

    def _suggest_targets(self, target: str, limit: int = 5) -> List[str]:
        """Basename candidates for a target that is not in the graph."""
        base = os.path.basename((target or "").replace("\\", "/")).lower()
        if not base:
            return []
        pool = sorted(set(self.file_stats) | set(self.file_symbols))
        exact = [p for p in pool if os.path.basename(p).lower() == base]
        if exact:
            return exact[:limit]
        stem = base.rsplit(".", 1)[0]
        if len(stem) < 3:
            return []
        return [p for p in pool if stem in os.path.basename(p).lower()][:limit]

    def _text_references(
        self,
        name: str,
        target_file: str = "",
        max_files: int = 800,
        deadline_s: float = 3.0,
        max_hits: int = 20,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Bounded grep for a component/symbol name when import edges miss.

        Lazy imports, string-built module paths and JSX-only usage leave no edge
        in the graph; an empty `directDependents` must not read as "no
        consumers". Every hit is labelled probable, never confirmed.
        """
        _generic_stems = frozenset({
            "index", "main", "mod", "init", "server", "store", "room", "api",
            "health", "routes", "router", "app", "utils", "types", "config",
            "client", "styles", "constants", "errors", "setup", "schema",
            "helpers", "common", "base", "middleware", "lib", "core", "service",
        })
        token = os.path.basename((name or "").replace("\\", "/")).rsplit(".", 1)[0]
        token = re.sub(r"[^A-Za-z0-9_$]", "", token)
        norm_target = (target_file or "").replace("\\", "/")
        skip_scripts = norm_target.startswith(("src/", "apps/", "internal/", "packages/", "cmd/"))
        indexed = [
            p
            for p in sorted(set(self.file_stats) | set(self.file_symbols))
            if p != target_file
            and not _is_generated_asset(p, os.path.basename(p))
            and not (skip_scripts and (p.replace("\\", "/").startswith("scripts/") or "/scripts/" in p.replace("\\", "/")))
        ]
        total = len(indexed)
        if len(token) < 4 or token.lower() in _generic_stems or not indexed:
            return [], {"scanned_files": 0, "total_files": total, "partial": False}
        word_re = re.compile(rf"(?<![\w$]){re.escape(token)}(?![\w$])")
        jsx_re = re.compile(rf"<\s*{re.escape(token)}(?=[\s/>])")
        call_re = re.compile(rf"(?<![\w$.]){re.escape(token)}\s*\(")
        target_dir = os.path.dirname(target_file)
        ordered = sorted(
            indexed,
            key=lambda p: (
                0 if target_dir and os.path.dirname(p) == target_dir else 1,
                0 if token.lower() in os.path.basename(p).lower() else 1,
                p,
            ),
        )
        start = time.monotonic()
        hits: List[Dict[str, Any]] = []
        scanned = 0
        for rel in ordered:
            if scanned >= max_files or time.monotonic() - start > deadline_s:
                break
            full = os.path.join(self.root_dir, rel)
            try:
                if os.path.getsize(full) > 1024 * 1024:
                    continue
                with open(full, "r", encoding="utf-8", errors="replace") as fh:
                    lines = fh.readlines()
            except OSError:
                continue
            scanned += 1
            for line_no, line in enumerate(lines, 1):
                stripped = line.lstrip()
                if stripped.startswith(("//", "#", "*", "/*")):
                    continue
                if not word_re.search(line):
                    continue
                if jsx_re.search(line):
                    kind = "jsx"
                elif call_re.search(line):
                    kind = "call"
                else:
                    kind = "identifier"
                hits.append({
                    "file": rel,
                    "line": line_no,
                    "kind": kind,
                    "text": line.strip()[:120],
                    "confidence": "probable",
                })
                if len(hits) >= max_hits:
                    return hits, {"scanned_files": scanned, "total_files": total, "partial": True}
        return hits, {"scanned_files": scanned, "total_files": total, "partial": scanned < total}

    def get_file_impact_summary(self, rel_path: str, limit: int = 5) -> Dict[str, Any]:
        """Cheap post-edit impact: direct importers, static callers, endpoints.

        Pure in-memory lookups; callers must only use a warm graph (never trigger
        a scan for a one-line hint).
        """
        raw = (rel_path or "").strip().replace("\\", "/")
        if not raw:
            return {"file": "", "importers": [], "callers": [], "endpoints": 0,
                    "counts": {"importers": 0, "callers": 0}, "provenance": "static"}
        if os.path.isabs(raw):
            try:
                raw = os.path.relpath(raw, self.root_dir)
            except ValueError:
                pass
        raw = os.path.normpath(raw).replace("\\", "/")
        while raw.startswith("./"):
            raw = raw[2:]
        raw = raw.lstrip("/")

        importers = sorted({
            edge[5:] for edge in self.rev_edges.get(f"file:{raw}", set())
            if isinstance(edge, str) and edge.startswith("file:")
        })
        _TEST_BOILERPLATE = frozenset({
            "setUp", "tearDown", "setUpClass", "tearDownClass", "setUpModule", "tearDownModule",
            "rows", "main", "run", "call", "get", "set", "helper", "read", "write",
        })
        _base = os.path.basename(raw)
        _parts = raw.split("/")[:-1]
        _is_test = (
            _base.startswith("test_")
            or _base.endswith(("_test.py", ".test.ts", ".test.tsx", ".test.js", ".spec.ts", ".spec.js"))
            or any(p in ("tests", "test", "__tests__", "spec", "specs") for p in _parts)
        )
        callers = set()
        for symbol_key in self.file_symbols.get(raw, []):
            name = str(symbol_key).split("::")[-1].split(".")[-1]
            if _is_test and name in _TEST_BOILERPLATE:
                continue
            for caller in self.rev_edges.get(f"call:{name}", set()):
                if isinstance(caller, str) and "::" in caller:
                    callers.add(caller.split("::")[0])
        caller_files = sorted(callers)
        return {
            "file": raw,
            "importers": importers[: max(1, int(limit or 5))],
            "callers": caller_files[: max(1, int(limit or 5))],
            "endpoints": len(self.file_endpoints.get(raw, [])),
            "counts": {"importers": len(importers), "callers": len(caller_files)},
            "provenance": "static",
        }

    def _repo_rel_name(self, rel_path: str) -> str:
        raw = (rel_path or "").strip().replace("\\", "/")
        if os.path.isabs(raw):
            try:
                raw = os.path.relpath(raw, self.root_dir)
            except ValueError:
                pass
        raw = os.path.normpath(raw).replace("\\", "/")
        while raw.startswith("./"):
            raw = raw[2:]
        return raw.lstrip("/")

    def symbol_names(self, rel_path: str) -> set:
        """Bare symbol names declared by one file (warm graph, no scan)."""
        raw = self._repo_rel_name(rel_path)
        return {
            str(key).split("::")[-1].split(".")[-1]
            for key in self.file_symbols.get(raw, [])
        }

    def unreferenced_symbols(self, rel_path: str, before: set) -> List[str]:
        """Names that existed before an edit and have no references left now.

        Called after the edited file is re-indexed: a symbol whose declaration
        disappeared and whose call edges are gone is dead code, which no
        importer/caller count on the file can show.
        """
        raw = self._repo_rel_name(rel_path)
        gone = sorted(set(before or set()) - self.symbol_names(rel_path))
        dead: List[str] = []
        for name in gone:
            external = [
                caller for caller in self.rev_edges.get(f"call:{name}", set())
                if isinstance(caller, str) and caller.split("::")[0] != raw
            ]
            if not external:
                dead.append(name)
        return dead

    def get_import_neighborhood(self, rel_path: str, limit: int = 40) -> Dict[str, Any]:
        """Direct importers and imported files for one file (file-level edges).

        Answers "who breaks if I rename/move this?" without a full impact walk,
        and "what does this file pull in?" without re-reading its imports.
        """
        raw = (rel_path or "").strip().replace("\\", "/")
        if not raw:
            return {"file": "", "importers": [], "imports": [], "counts": {"importers": 0, "imports": 0}}
        if os.path.isabs(raw):
            try:
                raw = os.path.relpath(raw, self.root_dir)
            except ValueError:
                pass
        raw = os.path.normpath(raw).replace("\\", "/")
        while raw.startswith("./"):
            raw = raw[2:]
        raw = raw.lstrip("/")
        key = f"file:{raw}"

        def _files(values: Set[str]) -> List[str]:
            out = []
            for value in values or set():
                if isinstance(value, str) and value.startswith("file:"):
                    out.append(value[5:])
            return sorted(set(out))

        importers = _files(self.rev_edges.get(key, set()))
        imports = _files(self.edges.get(key, set()))

        def _describe(paths: List[str]) -> List[Dict[str, Any]]:
            rows = []
            for path in paths[: max(1, int(limit or 40))]:
                rows.append({
                    "file": path,
                    "symbols": len(self.file_symbols.get(path, [])),
                    "endpoints": len(self.file_endpoints.get(path, [])),
                })
            return rows

        return {
            "file": raw,
            "importers": _describe(importers),
            "imports": _describe(imports),
            "counts": {"importers": len(importers), "imports": len(imports)},
            "provenance": "static",
        }

    def get_static_impact(self, target: str, max_depth: int = 3) -> Dict[str, Any]:
        """
        Static impact analysis over the AST graph: reverse-dependency walk
        ("who depends on the target") plus cross-stack frontend callers of
        matching backend endpoints. Honest about missing runtime evidence.
        """
        evidence = {
            "provenance": "static",
            "sourceAdapter": "tokensafe-graph-engine",
            "confidence": "probable",
        }
        raw = (target or "").strip()
        if not raw:
            return {
                "target": raw,
                "targetResolved": False,
                "mode": "STATIC_IMPACT",
                "error": "target is required",
                "warnings": ["target is required"],
                "directDependents": [],
                "transitiveDependents": [],
                "textLevelReferences": [],
                "counts": {"direct": 0, "transitive": 0, "textLevel": 0},
                "evidence": evidence,
            }

        # `path=` reaches this method absolute (MCP injects the absolute file
        # target); without normalisation no repo-relative node could match and
        # the empty result read as "no consumers".
        t = raw[5:] if raw.startswith("file:") else raw
        t = self._as_repo_rel(t)
        indexed_files = set(self.file_stats) | set(self.file_symbols)

        start_nodes: Set[str] = set()
        if raw.startswith("file:") and t in indexed_files:
            start_nodes.add(f"file:{t}")
        if t in indexed_files:
            start_nodes.add(f"file:{t}")
        for sk, sym in self.symbols.items():
            if t.lower() in sym.name.lower() or t.lower() in sym.file_path.lower():
                start_nodes.add(sk)
        for rel_path in indexed_files:
            if t.lower() in rel_path.lower():
                start_nodes.add(f"file:{rel_path}")

        target_resolved = bool(start_nodes)
        warnings: List[str] = []
        suggestions: List[str] = []
        if not target_resolved:
            suggestions = self._suggest_targets(t)
            warnings.append("target not found in the graph index: no static import edges were walked")

        visited: Dict[str, int] = {}
        frontier = [(n, 0) for n in start_nodes]
        while frontier:
            node, depth = frontier.pop(0)
            if node in visited:
                continue
            visited[node] = depth
            if depth >= max_depth:
                continue
            for dep in self.rev_edges.get(node, ()):
                if dep not in visited:
                    frontier.append((dep, depth + 1))

        def _node_info(node: str) -> Dict[str, Any]:
            if node.startswith("file:"):
                return {"type": "file", "file": node[5:]}
            sym = self.symbols.get(node)
            if sym:
                return {"type": "symbol", "name": sym.name, "kind": sym.kind, "file": sym.file_path}
            return {"type": "node", "id": node}

        direct_all = [_node_info(n) for n, d in visited.items() if d == 1 and n not in start_nodes]
        transitive_all = [_node_info(n) for n, d in visited.items() if d > 1]
        if len(direct_all) > 20:
            warnings.append(f"directDependents truncated at 20 of {len(direct_all)}")
        if len(transitive_all) > 20:
            warnings.append(f"transitiveDependents truncated at 20 of {len(transitive_all)}")

        text_refs, text_cov = self._text_references(
            t, target_file=t if t in indexed_files else ""
        )
        if not direct_all and not transitive_all and text_refs:
            warnings.append(
                f"no static import edge reaches this target; {len(text_refs)} probable "
                "text-level reference(s) found (lazy import, dynamic path or JSX-only usage)"
            )
        if text_cov.get("partial"):
            warnings.append(
                "text-level reference scan was bounded "
                f"({text_cov.get('scanned_files')}/{text_cov.get('total_files')} files)"
            )

        frontend_callers = []
        for link in self.api_links:
            hay = " ".join([link["target"]["route"] or "", link["target"]["file"] or ""])
            if t.lower() in hay.lower():
                frontend_callers.append({
                    "source": link["source"],
                    "target": link["target"],
                    "evidence": {
                        "provenance": "static",
                        "sourceAdapter": "tokensafe-graph-engine",
                        "confidence": "probable",
                    },
                })

        return {
            "target": t,
            "targetRequested": raw,
            "targetResolved": target_resolved,
            "mode": "STATIC_IMPACT",
            "directDependents": direct_all[:20],
            "transitiveDependents": transitive_all[:20],
            "textLevelReferences": text_refs[:20],
            "counts": {
                "direct": len(direct_all),
                "transitive": len(transitive_all),
                "textLevel": len(text_refs),
            },
            "truncated": {
                "direct": len(direct_all) > 20,
                "transitive": len(transitive_all) > 20,
                "textLevel": len(text_refs) > 20,
            },
            "textLevelCoverage": text_cov,
            "warnings": warnings,
            "suggestions": suggestions,
            "crossStack": {
                "frontendCallers": frontend_callers[:20],
                "count": len(frontend_callers),
            },
            "evidence": evidence,
            "missingEvidence": [
                "Runtime-confirmed dependencies are not included while dev-servers are offline.",
            ],
        }

    def get_static_flow(self, target: str, max_depth: int = 3) -> Dict[str, Any]:
        """Static L2 flow: handler -> callee symbols -> literal client route.

        Answers "what does this handler reach", not "what does it do": the walk is
        the forward call graph (handler, local helpers, imported functions) and the
        API call sites declared in the reached symbols. Dynamic dispatch, call
        order and runtime values stay out — the evidence says so.
        """
        evidence = {
            "provenance": "static",
            "sourceAdapter": "tokensafe-graph-engine",
            "confidence": "probable",
        }
        t = (target or "").strip()
        if not t:
            return {"target": t, "mode": "STATIC_FLOW", "error": "target is required", "evidence": evidence}

        name_to_syms: Dict[str, List[str]] = {}
        for sk, sym in self.symbols.items():
            name_to_syms.setdefault(sym.name, []).append(sk)

        start: Set[str] = set()
        exact: Set[str] = set()
        for sk, sym in self.symbols.items():
            if sym.name.lower() == t.lower():
                exact.add(sk)
            elif t.lower() in sym.name.lower() or t.lower() in sym.file_path.lower():
                start.add(sk)
        # An exact symbol name beats substring hits: `spinWheel` must not pull in
        # SpinWheelRequestProtoDto and everything else that merely contains it.
        start = exact or start
        if not start:
            return {
                "target": t,
                "mode": "STATIC_FLOW",
                "error": "NO_MATCHING_SYMBOL",
                "matchedSymbols": [],
                "hint": "Pass a symbol or file name (e.g. 'spinWheel', 'src/api/wheel.ts'), not a prose question.",
                "evidence": evidence,
            }

        depth_of: Dict[str, int] = {sk: 0 for sk in start}
        frontier = list(start)
        unresolved: Set[str] = set()
        truncated = False

        def _pick(name: str, caller_file: Optional[str]) -> Tuple[List[str], bool]:
            """Callee candidates scoped like a compiler would: same file first, then
            files the caller imports, and only then a globally unique name.

            Name-only resolution used to drop every edge to a helper whose name
            recurs (four `loadStatus` closures in one app), which cut the flow at
            exactly the local-closure hop it was supposed to follow.
            """
            targets = name_to_syms.get(name) or []
            if not targets:
                return [], False
            if len(targets) == 1:
                return targets, False
            if caller_file:
                same = [tk for tk in targets if self.symbols[tk].file_path == caller_file]
                if same:
                    return same, False
                imported: Set[str] = set()
                for spec in self.file_imports.get(caller_file, set()):
                    resolved = self._resolve_relative_module(caller_file, spec)
                    if resolved:
                        imported.add(resolved)
                near = [tk for tk in targets if self.symbols[tk].file_path in imported]
                if near:
                    return near, False
            return [], True

        while frontier:
            node = frontier.pop(0)
            d = depth_of[node]
            caller_sym = self.symbols.get(node)
            caller_file = caller_sym.file_path if caller_sym else None
            for nxt in self.edges.get(node, ()):
                if nxt.startswith("call:"):
                    callee_name = nxt[5:]
                    # Language builtins are not code this graph could resolve.
                    if callee_name in _STATIC_FLOW_NOISE or callee_name[:1].isupper():
                        continue
                    targets, ambiguous = _pick(callee_name, caller_file)
                    if ambiguous:
                        unresolved.add(callee_name + " (ambiguous)")
                        continue
                    if not targets:
                        unresolved.add(callee_name)
                        continue
                elif nxt.startswith("sym:"):
                    targets, _ambiguous = _pick(nxt[4:], caller_file)
                    if not targets:
                        continue
                elif nxt.startswith(("file:", "mod:")):
                    continue
                elif nxt in self.symbols:
                    targets = [nxt]
                else:
                    continue
                for tk in targets:
                    if tk in depth_of or tk in start:
                        continue
                    if d >= max_depth:
                        truncated = True
                        continue
                    depth_of[tk] = d + 1
                    frontier.append(tk)

        def _sym_info(sk: str) -> Dict[str, Any]:
            sym = self.symbols[sk]
            return {
                "name": sym.name,
                "kind": sym.kind,
                "file": sym.file_path,
                "lines": [sym.line_start, sym.line_end],
                "depth": depth_of[sk],
            }

        callees = sorted(
            (_sym_info(sk) for sk in depth_of if depth_of[sk] > 0),
            key=lambda item: (item["depth"], item["file"], item["name"]),
        )

        # Client route literals reached by the walk: the handler itself or any
        # callee that declares the call. Declared routes of the start symbol's own
        # file are included only when that symbol declares them.
        routes: List[Dict[str, Any]] = []
        seen_routes = set()
        for rel_path, calls in self.file_api_calls.items():
            for norm_route, caller_sym_key, method in calls:
                if not norm_route:
                    continue
                if caller_sym_key is not None and caller_sym_key not in depth_of:
                    continue
                if caller_sym_key is None and rel_path != self.symbols[next(iter(start))].file_path:
                    continue
                key = (norm_route, method, rel_path, caller_sym_key)
                if key in seen_routes:
                    continue
                seen_routes.add(key)
                routes.append({
                    "route": norm_route,
                    "method": method,
                    "file": rel_path,
                    "via": self.symbols[caller_sym_key].name if caller_sym_key else None,
                })

        dynamic_boundaries: List[Dict[str, Any]] = []
        missing_evidence = [
            "Runtime-confirmed call order and dynamic dispatch are not included while dev-servers are offline.",
        ]
        if unresolved or not callees:
            try:
                from tokensafe.graph.dynamic_boundaries import scan_dynamic_dispatch
                from tokensafe.source_provider import HybridSourceProvider
                _prov = HybridSourceProvider(getattr(self, "root_dir", None))
                for sk in sorted(start)[:4]:
                    sym_entry = self.symbols.get(sk)
                    if not sym_entry:
                        continue
                    _ih = (getattr(self, "file_hashes", None) or {}).get(sym_entry.file_path, "")
                    _res = _prov.resolve(sym_entry.file_path, _ih)
                    if not _res.text:
                        continue
                    _lines = split_lines(_res.text)
                    _body = "\n".join(_lines[max(0, sym_entry.line_start - 1):sym_entry.line_end])
                    for _bm in scan_dynamic_dispatch(_body, file_path=sym_entry.file_path, start_line=max(1, sym_entry.line_start), limit=4):
                        dynamic_boundaries.append(_bm.to_dict())
                        if len(dynamic_boundaries) >= 8:
                            break
                    if len(dynamic_boundaries) >= 8:
                        break
                if dynamic_boundaries:
                    _first = dynamic_boundaries[0]
                    missing_evidence.append(
                        f"Static flow stops at dynamic dispatch in {_first['file']}:{_first['line']} "
                        f"({_first['label']}). Attach live OUMV runtime "
                        "(oumv action='understand', query='causality') to observe actual target."
                    )
            except Exception:
                pass

        return {
            "target": t,
            "level": "L2",
            "mode": "STATIC_FLOW",
            "matchedSymbols": [
                {"name": self.symbols[sk].name, "file": self.symbols[sk].file_path}
                for sk in sorted(start)
            ][:10],
            "callees": callees[:40],
            "clientCalls": routes[:20],
            "unresolvedCalls": sorted(unresolved)[:20],
            "dynamicBoundaries": dynamic_boundaries,
            "truncated": truncated,
            "evidence": evidence,
            "missingEvidence": missing_evidence,
        }


