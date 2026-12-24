"""Zero-dependency proto3 SCIP overlay for TokenSafe's CodeGraph.

Design boundary:
- Tree-sitter / stdlib AST remains the sole producer of ``CodeSymbol`` nodes
  and their line ranges.
- For files covered by a ``.scip`` index artifact, SCIP provides compiler-exact
  cross-file edges (``provenance='scip'``).
- Caller/definition attribution maps each 0-based SCIP occurrence line to the
  innermost ``CodeSymbol`` whose 1-based ``[line_start, line_end]`` contains it
  (does NOT depend on optional ``enclosing_range``, so it works across all SCIP
  emitters including ``scip-clang``).
- Uncovered files keep their existing heuristic edges untouched.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

# SCIP proto3 field numbers (from sourcegraph/scip scip.proto):
# Index: field 2 = repeated Document documents
# Document: field 1 = relative_path, field 2 = repeated Occurrence occurrences, field 4 = language
# Occurrence: field 1 = repeated int32 range (packed or unpacked), field 2 = symbol, field 3 = symbol_roles
_ROLE_DEFINITION = 0x1


class WireReader:
    """Minimal zero-dependency protobuf proto3 wire decoder."""

    __slots__ = ("buf", "pos", "end")

    def __init__(self, buf: bytes, pos: int = 0, end: Optional[int] = None):
        self.buf = buf
        self.pos = pos
        self.end = len(buf) if end is None else end

    @property
    def done(self) -> bool:
        return self.pos >= self.end

    def varint(self) -> int:
        result = 0
        shift = 0
        while self.pos < self.end:
            b = self.buf[self.pos]
            self.pos += 1
            result |= (b & 0x7F) << shift
            if not (b & 0x80):
                return result
            shift += 7
            if shift > 70:
                raise ValueError("protobuf varint overflow")
        raise ValueError("truncated protobuf varint")

    def tag(self) -> Tuple[int, int]:
        t = self.varint()
        return (t >> 3, t & 0x7)

    def raw_bytes(self) -> bytes:
        length = self.varint()
        end = self.pos + length
        if end > self.end:
            raise ValueError("truncated protobuf length-delimited field")
        out = self.buf[self.pos:end]
        self.pos = end
        return out

    def string(self) -> str:
        return self.raw_bytes().decode("utf-8", errors="replace")

    def sub(self) -> "WireReader":
        length = self.varint()
        end = self.pos + length
        if end > self.end:
            raise ValueError("truncated protobuf submessage")
        r = WireReader(self.buf, self.pos, end)
        self.pos = end
        return r

    def packed_varints(self) -> List[int]:
        sub = self.sub()
        vals: List[int] = []
        while not sub.done:
            vals.append(sub.varint())
        return vals

    def skip(self, wire_type: int) -> None:
        if wire_type == 0:
            self.varint()
        elif wire_type == 1:
            self.pos = min(self.end, self.pos + 8)
        elif wire_type == 2:
            length = self.varint()
            self.pos = min(self.end, self.pos + length)
        elif wire_type == 5:
            self.pos = min(self.end, self.pos + 4)
        else:
            raise ValueError(f"unsupported protobuf wire type: {wire_type}")


def _decode_occurrence(r: WireReader) -> Tuple[int, str, int]:
    """Decode one SCIP Occurrence -> (start_line_0based, symbol, symbol_roles)."""
    rng: List[int] = []
    symbol = ""
    roles = 0
    while not r.done:
        field_no, wtype = r.tag()
        if field_no == 1:
            if wtype == 2:
                rng.extend(r.packed_varints())
            elif wtype == 0:
                rng.append(r.varint())
            else:
                r.skip(wtype)
        elif field_no == 2 and wtype == 2:
            symbol = r.string()
        elif field_no == 3 and wtype == 0:
            roles = r.varint()
        else:
            r.skip(wtype)
    start_line = rng[0] if rng else 0
    return (start_line, symbol, roles)


def _decode_document(r: WireReader) -> Dict[str, Any]:
    rel_path = ""
    language = ""
    occurrences: List[Tuple[int, str, int]] = []
    while not r.done:
        field_no, wtype = r.tag()
        if field_no == 1 and wtype == 2:
            rel_path = r.string().replace("\\", "/").lstrip("./")
        elif field_no == 2 and wtype == 2:
            occurrences.append(_decode_occurrence(r.sub()))
        elif field_no == 4 and wtype == 2:
            language = r.string()
        else:
            r.skip(wtype)
    return {
        "relative_path": rel_path,
        "language": language,
        "occurrences": occurrences,
    }


def decode_scip_index(data: bytes) -> List[Dict[str, Any]]:
    """Decode a binary ``.scip`` protobuf payload into a list of document dicts."""
    docs: List[Dict[str, Any]] = []
    r = WireReader(data)
    while not r.done:
        field_no, wtype = r.tag()
        if field_no == 2 and wtype == 2:
            sub = r.sub()
            raw_doc = data[sub.pos:sub.end]
            doc = _decode_document(sub)
            if doc["relative_path"]:
                doc["doc_hash"] = hashlib.sha256(raw_doc).hexdigest()
                docs.append(doc)
        else:
            r.skip(wtype)
    return docs


def _collect_scip_files(scip_paths: Sequence[str]) -> List[str]:
    found: List[str] = []
    for raw in scip_paths:
        p = os.path.abspath(raw)
        if os.path.isfile(p):
            found.append(p)
        elif os.path.isdir(p):
            for entry in sorted(os.listdir(p)):
                if entry.endswith(".scip"):
                    full = os.path.join(p, entry)
                    if os.path.isfile(full):
                        found.append(full)
    return found


def _innermost_symbol(graph: Any, rel_path: str, line_1based: int) -> Optional[str]:
    sym_keys = graph.file_symbols.get(rel_path) or []
    best_key: Optional[str] = None
    best_span: Optional[int] = None
    for sk in sym_keys:
        sym = graph.symbols.get(sk)
        if sym is None:
            continue
        if sym.line_start <= line_1based <= sym.line_end:
            span = sym.line_end - sym.line_start
            if best_span is None or span < best_span:
                best_span = span
                best_key = sk
    return best_key


def apply_scip_overlay(graph: Any, scip_paths: Sequence[str]) -> Dict[str, Any]:
    """Overlay compiler-exact SCIP edges onto an already-scanned ``CodeGraph``.

    Returns summary counts and persists updated ``provenance='scip'`` edges
    when ``graph.use_disk_cache`` is enabled.
    """
    files = _collect_scip_files(scip_paths)
    docs: List[Dict[str, Any]] = []
    for fp in files:
        with open(fp, "rb") as f:
            docs.extend(decode_scip_index(f.read()))

    if not docs:
        return {
            "scip_artifacts": len(files),
            "scip_files_covered": 0,
            "scip_defs": 0,
            "scip_edges_added": 0,
        }

    # Pass 1: map SCIP symbol strings to innermost CodeGraph symbols.
    scip_defs: Dict[str, str] = {}
    covered_files: Set[str] = set()
    known_files = set(graph.file_symbols.keys()) | set(graph.file_stats.keys())

    for doc in docs:
        rel = doc["relative_path"]
        if rel not in known_files:
            continue
        covered_files.add(rel)
        graph.scip_doc_hashes[rel] = doc.get("doc_hash", "")
        for start_line_0, sym_id, roles in doc["occurrences"]:
            if not sym_id or sym_id.startswith("local "):
                continue
            if roles & _ROLE_DEFINITION:
                node_key = _innermost_symbol(graph, rel, start_line_0 + 1)
                if node_key:
                    scip_defs[sym_id] = node_key

    # Pass 2: attribute non-definition references to caller nodes and emit SCIP edges.
    edges_added = 0
    touched_sources: Set[str] = set()
    for doc in docs:
        rel = doc["relative_path"]
        if rel not in covered_files:
            continue
        file_node = f"file:{rel}"
        for start_line_0, sym_id, roles in doc["occurrences"]:
            if not sym_id or (roles & _ROLE_DEFINITION):
                continue
            target_key = scip_defs.get(sym_id)
            if not target_key:
                continue
            caller_key = _innermost_symbol(graph, rel, start_line_0 + 1) or file_node
            if caller_key == target_key:
                continue
            # Remove superseded heuristic `call:<name>` edge for the same symbol name.
            target_sym = graph.symbols.get(target_key)
            if target_sym:
                heur = f"call:{target_sym.name}"
                if heur in graph.edges.get(caller_key, ()):
                    graph._remove_edge(caller_key, heur)
            already_scip = graph.edge_provenance.get((caller_key, target_key)) == "scip"
            graph.add_edge(caller_key, target_key, provenance="scip")
            touched_sources.add(caller_key)
            if not already_scip:
                edges_added += 1

    if touched_sources or covered_files:
        if graph._dirty_edge_sources is not None:
            graph._dirty_edge_sources |= touched_sources
        graph._dirty_files |= covered_files
        if getattr(graph, "use_disk_cache", False) and hasattr(graph, "_save_disk_cache"):
            graph._save_disk_cache()

    return {
        "scip_artifacts": len(files),
        "scip_files_covered": len(covered_files),
        "scip_defs": len(scip_defs),
        "scip_edges_added": edges_added,
    }
