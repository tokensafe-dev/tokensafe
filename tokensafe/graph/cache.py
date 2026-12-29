"""Persistent SQLite cache, fork/adopt concurrency, and snapshot state for CodeGraph."""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import copy
import hashlib
import json
import os
import sqlite3
import stat
import threading
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple, cast

from tokensafe.call_context import check_cancelled
from tokensafe.context_index import ContextIndex, index_db_path, legacy_graph_db_path
from tokensafe.paths import resolve_data_dir
from tokensafe.repo_layout import CACHE_SCHEMA_VERSION

if TYPE_CHECKING:
    from tokensafe.graph._types import _CodeGraphHost as _GraphMixinBase
    from tokensafe.graph.indexer import CodeGraph
else:
    _GraphMixinBase = object

_CACHE_SCHEMA_VERSION = CACHE_SCHEMA_VERSION

class CodeSymbol:
    """Represents a structural code entity (file, class, or function)."""
    __slots__ = ("name", "kind", "file_path", "line_start", "line_end", "signature", "body")

    def __init__(
        self,
        name: str,
        kind: str,
        file_path: str,
        line_start: int = 0,
        line_end: int = 0,
        signature: str = "",
        body: str = ""
    ):
        self.name = name
        self.kind = kind
        self.file_path = file_path
        self.line_start = line_start
        self.line_end = line_end
        self.signature = signature
        self.body = body

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "file_path": self.file_path,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "signature": self.signature
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CodeSymbol":
        return cls(
            name=data.get("name", ""),
            kind=data.get("kind", "function"),
            file_path=data.get("file_path", ""),
            line_start=int(data.get("line_start", 0)),
            line_end=int(data.get("line_end", 0)),
            signature=data.get("signature", ""),
        )


_GRAPH_STATE_FIELDS = (
    "symbols", "file_symbols", "edges", "rev_edges", "file_mtimes", "file_stats",
    "file_hashes", "scip_doc_hashes", "edge_provenance",
    "file_imports", "glob_imports", "file_endpoints", "file_api_calls",
    "file_mounts", "api_links",
)

class _GraphState:
    """One graph version: every container a reader may combine.

    A published version is never mutated again. Holding all containers in one
    object makes publishing a single attribute store (see CodeGraph._adopt), so
    a reader that pins a version sees `symbols`, `file_symbols`, `edges`, ...
    from the same scan, never `file_symbols` of the new version with
    `symbols` of the old one (a renamed function's key then raised KeyError).
    """
    __slots__ = _GRAPH_STATE_FIELDS
    if TYPE_CHECKING:
        symbols: Dict[str, CodeSymbol]
        file_symbols: Dict[str, List[str]]
        edges: Dict[str, Set[str]]
        rev_edges: Dict[str, Set[str]]
        file_mtimes: Dict[str, float]
        file_stats: Dict[str, Tuple[float, int]]
        file_hashes: Dict[str, str]
        scip_doc_hashes: Dict[str, str]
        edge_provenance: Dict[Tuple[str, str], str]
        file_imports: Dict[str, Set[str]]
        glob_imports: Dict[str, Set[str]]
        file_endpoints: Dict[str, List[Tuple[str, Optional[str], Optional[str]]]]
        file_api_calls: Dict[str, List[Tuple[str, Optional[str], Optional[str]]]]
        file_mounts: Dict[str, List[Tuple[str, str, str]]]
        api_links: List[Dict[str, Any]]


def _graph_state_property(name: str) -> property:
    def fget(self):
        pinned = getattr(self._pin, "state", None)
        return getattr(pinned if pinned is not None else self._state, name)

    def fset(self, value):
        # Writers only build unpublished versions (construction, or a fork).
        setattr(self._state, name, value)

    return property(fget, fset, doc=f"`{name}` of the pinned (else current) graph version.")


def _reads_snapshot(fn):
    """Runs a reader against one pinned graph version (reentrant, per thread)."""
    import functools

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        pin = self._pin
        if getattr(pin, "state", None) is not None:
            return fn(self, *args, **kwargs)
        pin.state = self._state
        try:
            return fn(self, *args, **kwargs)
        finally:
            pin.state = None

    setattr(wrapper, "__tokensafe_snapshot__", True)
    return wrapper



class _GraphCacheMixin(_GraphMixinBase):
    if TYPE_CHECKING:
        _ctx_index: Optional[ContextIndex]
        _dirty_edge_sources: Optional[Set[str]]

    @staticmethod
    def _detect_backend() -> str:
        try:
            from tokensafe.treesitter_backend import TreeSitterBackend
            if TreeSitterBackend.is_available():
                return "treesitter"
        except Exception as _ts_exc:
            _ts_record_swallowed('graph.cache', _ts_exc)
        return "stdlib"

    def _cache_path(self) -> str:
        # One index per workspace: graph rows and the line corpus share it.
        return index_db_path(self.root_dir)

    def _legacy_json_cache_path(self) -> str:
        cache_dir = os.path.join(resolve_data_dir(), "graph_cache")
        key = hashlib.md5(self.root_dir.encode("utf-8")).hexdigest()[:12]
        return os.path.join(cache_dir, f"{key}.json")

    def _clear_graph_state(self) -> None:
        self.symbols.clear()
        self._sym_index = None
        self._dirty_edge_sources = None
        self.file_symbols.clear()
        self.edges.clear()
        self.rev_edges.clear()
        self.file_stats.clear()
        self.file_mtimes.clear()
        self.file_hashes.clear()
        self.scip_doc_hashes.clear()
        self.edge_provenance.clear()
        self.file_imports.clear()
        self.glob_imports.clear()
        self.file_endpoints.clear()
        self.file_api_calls.clear()
        self.file_mounts.clear()
        self.api_links.clear()

    def _load_disk_cache(self) -> bool:
        path = self._cache_path()
        if not os.path.exists(path):
            # The unified index is new: import a pre-kernel graph cache once.
            try:
                if os.path.exists(legacy_graph_db_path(self.root_dir)):
                    ContextIndex(self.root_dir)
            except Exception as _ts_exc:
                _ts_record_swallowed('graph.cache', _ts_exc)
        if os.path.exists(path):
            try:
                con = sqlite3.connect(path, timeout=5.0)
                try:
                    cur = con.cursor()
                    meta = dict(cur.execute("SELECT key, val FROM graph_meta").fetchall())
                    if (
                        int(meta.get("version", 0)) != _CACHE_SCHEMA_VERSION
                        or meta.get("root_dir") != self.root_dir
                        or meta.get("backend") != self.backend
                    ):
                        return False

                    self.symbols = {}
                    self._sym_index = None
                    for row in cur.execute("SELECT sym_key, rel_path, name, kind, line_start, line_end, signature FROM symbols").fetchall():
                        self.symbols[row[0]] = CodeSymbol(
                            name=row[2],
                            kind=row[3],
                            file_path=row[1],
                            line_start=int(row[4]),
                            line_end=int(row[5]),
                            signature=row[6],
                        )

                    self.file_symbols = {}
                    for row in cur.execute("SELECT rel_path, sym_key FROM file_symbols ORDER BY rel_path, idx").fetchall():
                        self.file_symbols.setdefault(row[0], []).append(row[1])

                    self.file_stats = {}
                    self.file_hashes = {}
                    self.scip_doc_hashes = {}
                    try:
                        fs_rows = cur.execute(
                            "SELECT rel_path, mtime, size, content_hash, scip_doc_hash FROM file_stats"
                        ).fetchall()
                        for row in fs_rows:
                            self.file_stats[row[0]] = (float(row[1]), int(row[2]))
                            if row[3]:
                                self.file_hashes[row[0]] = str(row[3])
                            if row[4]:
                                self.scip_doc_hashes[row[0]] = str(row[4])
                    except sqlite3.OperationalError:
                        self.file_stats = {
                            row[0]: (float(row[1]), int(row[2]))
                            for row in cur.execute("SELECT rel_path, mtime, size FROM file_stats").fetchall()
                        }
                    self.file_mtimes = {k: v[0] for k, v in self.file_stats.items()}

                    self.file_imports = {}
                    for row in cur.execute("SELECT rel_path, imported FROM file_imports").fetchall():
                        self.file_imports.setdefault(row[0], set()).add(row[1])

                    self.glob_imports = {}
                    try:
                        for row in cur.execute("SELECT rel_path, pattern FROM glob_imports").fetchall():
                            self.glob_imports.setdefault(row[0], set()).add(row[1])
                    except sqlite3.OperationalError:
                        pass

                    self.edges = {}
                    self.rev_edges = {}
                    self.edge_provenance = {}
                    try:
                        ed_rows = cur.execute("SELECT source, target, provenance FROM edges").fetchall()
                        for row in ed_rows:
                            s, t = row[0], row[1]
                            prov = str(row[2] or "heuristic")
                            self.edges.setdefault(s, set()).add(t)
                            self.rev_edges.setdefault(t, set()).add(s)
                            if prov != "heuristic":
                                self.edge_provenance[(s, t)] = prov
                    except sqlite3.OperationalError:
                        for row in cur.execute("SELECT source, target FROM edges").fetchall():
                            s, t = row[0], row[1]
                            self.edges.setdefault(s, set()).add(t)
                            self.rev_edges.setdefault(t, set()).add(s)

                    self.file_endpoints = {}
                    try:
                        for row in cur.execute("SELECT rel_path, route, sym_key, method FROM api_endpoints").fetchall():
                            method = row[3] if len(row) > 3 else None
                            self.file_endpoints.setdefault(row[0], []).append((row[1], row[2], method))
                    except sqlite3.OperationalError:
                        pass

                    self.file_api_calls = {}
                    try:
                        for row in cur.execute("SELECT rel_path, route, sym_key, method FROM api_calls").fetchall():
                            method = row[3] if len(row) > 3 else None
                            self.file_api_calls.setdefault(row[0], []).append((row[1], row[2], method))
                    except sqlite3.OperationalError:
                        pass

                    self.file_mounts = {}
                    try:
                        for row in cur.execute("SELECT rel_path, prefix, ident, module FROM file_mounts").fetchall():
                            self.file_mounts.setdefault(row[0], []).append((row[1], row[2], row[3] or ""))
                    except sqlite3.OperationalError:
                        pass

                    self.api_links = []
                    try:
                        for row in cur.execute("SELECT link_json FROM api_links").fetchall():
                            link_obj = json.loads(row[0])
                            if isinstance(link_obj, dict):
                                self.api_links.append(link_obj)
                    except Exception as _ts_exc:
                        _ts_record_swallowed('graph.cache', _ts_exc)

                    self.last_scanned = float(meta.get("last_scanned", 0.0))
                    # Memory now mirrors the persisted edges row for row.
                    self._dirty_edge_sources = set()
                    return True
                finally:
                    con.close()
            except Exception:
                self._clear_graph_state()
                return False

        # Fallback to legacy JSON cache if present
        legacy_path = self._legacy_json_cache_path()
        if os.path.exists(legacy_path):
            try:
                with open(legacy_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if (
                    data.get("root_dir") == self.root_dir
                    and data.get("backend") == self.backend
                ):
                    self.symbols = {k: CodeSymbol.from_dict(v) for k, v in data.get("symbols", {}).items()}
                    self._sym_index = None
                    self.file_symbols = {k: list(v) for k, v in data.get("file_symbols", {}).items()}
                    self.edges = {k: set(v) for k, v in data.get("edges", {}).items()}
                    self.rev_edges = {k: set(v) for k, v in data.get("rev_edges", {}).items()}
                    self.file_stats = {
                        k: (float(v[0]), int(v[1]))
                        for k, v in data.get("file_stats", {}).items()
                        if isinstance(v, (list, tuple)) and len(v) == 2
                    }
                    self.file_mtimes = {k: v[0] for k, v in self.file_stats.items()}
                    self.file_imports = {k: set(v) for k, v in data.get("file_imports", {}).items()}
                    self.glob_imports = {k: set(v) for k, v in data.get("glob_imports", {}).items()}
                    self.last_scanned = float(data.get("last_scanned", 0.0))
                    # Migrate to SQLite format
                    self._save_disk_cache()
                    try:
                        os.remove(legacy_path)
                    except OSError:
                        pass
                    return True
            except Exception:
                self._clear_graph_state()
                return False

        return False


    def _context_index(self) -> ContextIndex:
        if self._ctx_index is None:
            self._ctx_index = ContextIndex(self.root_dir)
        return self._ctx_index

    def _save_disk_cache(self) -> None:
        """Writes only what the last scan touched; global tables are rebuilt."""
        if not self.use_disk_cache or os.environ.get("TOKENSAFE_GRAPH_DISK_CACHE", "1") == "0":
            return
        dirty = set(self._dirty_files)
        deleted = set(self._deleted_files)
        self._dirty_files.clear()
        self._deleted_files.clear()
        changed: Optional[Set[str]] = dirty if (dirty or deleted) else None
        edge_sources = self._dirty_edge_sources
        self._dirty_edge_sources = set()
        try:
            index = self._context_index()
            try:
                index.save_graph(
                    self,
                    changed=changed,
                    deleted=deleted,
                    edge_sources=None if edge_sources is None else set(edge_sources),
                )
            except Exception:
                # Unknown persisted state: the next save rewrites every edge.
                self._dirty_edge_sources = None
                raise
            if changed is None:
                index.sync_text(list(self.file_stats.keys()))
            else:
                index.sync_text(dirty, deleted)
            ContextIndex.prune(keep_path=index.db_path)
        except Exception as _ts_exc:
            # Restore dirty/deleted sets so a transient SQLite lock never drops updates.
            self._dirty_files.update(dirty)
            self._deleted_files.update(deleted)
            _ts_record_swallowed('graph.cache', _ts_exc)

    def add_edge(self, source: str, target: str, provenance: str = "heuristic"):
        if not source or not target or source == target:
            return
        if source not in self.edges:
            self.edges[source] = set()
        self.edges[source].add(target)

        if target not in self.rev_edges:
            self.rev_edges[target] = set()
        self.rev_edges[target].add(source)
        if provenance and provenance != "heuristic":
            self.edge_provenance[(source, target)] = provenance

    def _remove_edge(self, source: str, target: str):
        if source in self.edges:
            self.edges[source].discard(target)
        if target in self.rev_edges:
            self.rev_edges[target].discard(source)
        self.edge_provenance.pop((source, target), None)

    # Containers that together form one graph version. A rescan builds the next
    # version in copies of these and swaps them in at once (see `scan`).
    _GRAPH_STATE_ATTRS = _GRAPH_STATE_FIELDS

    @contextmanager
    def snapshot(self):
        """Pins the current graph version for this thread (reentrant).

        Public readers pin automatically. Code outside this class that combines
        several containers (e.g. `file_symbols` keys looked up in `symbols`)
        wraps the sequence in `with graph.snapshot():` so a concurrent rescan
        cannot swap the version between two reads.
        """
        pin = self._pin
        if getattr(pin, "state", None) is not None:
            yield self
            return
        pin.state = self._state
        try:
            yield self
        finally:
            pin.state = None

    def _fork(self) -> "CodeGraph":
        """A private copy of the graph state that a rescan may mutate freely.

        Symbols are shared: a rescan never mutates an existing CodeSymbol, it
        replaces the entries of re-indexed files with new objects.
        """
        current = self._state
        work = copy.copy(self)
        # Own version and own pin: copy.copy shares both with `self`, and the
        # setters below would otherwise write into the published version.
        work._state = _GraphState()
        work._pin = threading.local()
        work.symbols = dict(current.symbols)
        work._sym_index = None
        work.file_symbols = {k: list(v) for k, v in current.file_symbols.items()}
        work.edges = {k: set(v) for k, v in current.edges.items()}
        work.rev_edges = {k: set(v) for k, v in current.rev_edges.items()}
        work.file_mtimes = dict(current.file_mtimes)
        work.file_stats = dict(current.file_stats)
        work.file_hashes = dict(current.file_hashes)
        work.scip_doc_hashes = dict(current.scip_doc_hashes)
        work.edge_provenance = dict(current.edge_provenance)
        work.file_imports = {k: set(v) for k, v in current.file_imports.items()}
        work.glob_imports = {k: set(v) for k, v in current.glob_imports.items()}
        work.file_endpoints = {k: list(v) for k, v in current.file_endpoints.items()}
        work.file_api_calls = {k: list(v) for k, v in current.file_api_calls.items()}
        work.file_mounts = {k: list(v) for k, v in current.file_mounts.items()}
        work.api_links = list(current.api_links)
        work._dirty_files = set(self._dirty_files)
        work._deleted_files = set(self._deleted_files)
        work._dirty_edge_sources = (
            None if self._dirty_edge_sources is None else set(self._dirty_edge_sources)
        )
        return cast("CodeGraph", work)

    def _adopt(self, work: "CodeGraph") -> None:
        """Publishes a forked graph version in one step.

        Every container moves in one `_state` store, so a reader pinned to a
        version (public readers pin per call, see `snapshot`) keeps combining
        containers of that one version until it returns; the old version is
        never mutated again. The bookkeeping attributes are only read by the
        scan itself, under `_scan_mutex`.
        """
        state = dict(
            _state=work._state,
            backend=work.backend,
            last_scanned=work.last_scanned,
            _dirty_files=work._dirty_files,
            _deleted_files=work._deleted_files,
            _dirty_edge_sources=work._dirty_edge_sources,
            _walked_files=work._walked_files,
            # Built against work.symbols (or None): stays valid once adopted.
            _sym_index=work._sym_index,
        )
        self.__dict__.update(state)


