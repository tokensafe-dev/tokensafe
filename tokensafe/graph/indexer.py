"""Core CodeGraph scan/index coordinator and multi-project GraphEngine manager."""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import ast
import hashlib
import os
import re
import stat
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from tokensafe.call_context import check_cancelled
from tokensafe.context_index import ContextIndex
from tokensafe.paths import resolve_data_dir
from tokensafe.repo_layout import DEFAULT_FIXTURE_DIRS, DEFAULT_IGNORED_DIRS, load_graph_excludes

from tokensafe.graph.cache import (
    CodeSymbol,
    _CACHE_SCHEMA_VERSION,
    _GRAPH_STATE_FIELDS,
    _GraphCacheMixin,
    _GraphState,
    _graph_state_property,
    _reads_snapshot,
)
from tokensafe.graph.parsers import IGNORED_DIRS, SUPPORTED_EXTS, _SNAPSHOT_DIRS, _GraphParsersMixin, _is_generated_asset
from tokensafe.graph.routes import _GraphRoutesMixin, _changed_edge_sources
from tokensafe.graph.slicer import _GraphSlicerMixin, _SymbolNameIndex

def _is_unbounded_root(path: str) -> bool:
    """True for a directory that is never a project: the OS scratch dir itself,
    the user's home, or a filesystem/system root. find_project_root falls back to
    a marker-less file's own directory, and a recursive walk of e.g. the macOS
    temp dir (tens of thousands of entries) or ~ ran for many minutes."""
    try:
        from tokensafe.win_paths import is_system_root, transient_roots
        real = os.path.realpath(path)
        if is_system_root(real):
            return True
        return any(real == os.path.realpath(r) for r in transient_roots())
    except Exception:
        return False

_PROJECT_MARKERS = (".git", "package.json", "pyproject.toml", "go.mod", "Cargo.toml", "requirements.txt")

IGNORED_DIRS = set(DEFAULT_IGNORED_DIRS)


class CodeGraph(_GraphCacheMixin, _GraphParsersMixin, _GraphRoutesMixin, _GraphSlicerMixin):
    """
    Deterministic In-Memory Knowledge Graph of a software repository.
    Nodes: File (`file:...`), Module (`mod:...`), Symbol (`rel_path::qual_name`), Call (`call:...`).
    Edges: Directed dependencies (`CALLS`, `IMPORTS`, `CONTAINS`, resolved `file -> file`).
    """

    def __init__(self, root_dir: str = ".", use_disk_cache: bool = False):
        self.root_dir = os.path.abspath(root_dir)
        self.use_disk_cache = use_disk_cache
        # Graph containers live in one version object; readers pin it per call.
        self._state = _GraphState()
        self._pin = threading.local()
        self.symbols: Dict[str, CodeSymbol] = {}
        self.file_symbols: Dict[str, List[str]] = {}       # file_rel_path -> [symbol_keys]
        self.edges: Dict[str, Set[str]] = {}               # caller/importer -> set(callees/imported)
        self.rev_edges: Dict[str, Set[str]] = {}           # callee/imported -> set(callers/importers)
        self.file_mtimes: Dict[str, float] = {}            # file_rel_path -> mtime
        self.file_stats: Dict[str, Tuple[float, int]] = {} # file_rel_path -> (mtime, size)
        self.file_hashes: Dict[str, str] = {}              # file_rel_path -> sha256 hex
        self.scip_doc_hashes: Dict[str, str] = {}          # file_rel_path -> scip doc sha256
        self.edge_provenance: Dict[Tuple[str, str], str] = {}  # (src, tgt) -> 'scip' (default 'heuristic')
        self.file_imports: Dict[str, Set[str]] = {}        # file_rel_path -> raw imported modules
        self.glob_imports: Dict[str, Set[str]] = {}        # file_rel_path -> import.meta.glob patterns
        self.file_endpoints: Dict[str, List[Tuple[str, Optional[str], Optional[str]]]] = {}  # rel_path -> [(norm_route, sym_key, http_method)]
        self.file_api_calls: Dict[str, List[Tuple[str, Optional[str], Optional[str]]]] = {}  # rel_path -> [(norm_route, sym_key, http_method)]
        self.file_mounts: Dict[str, List[Tuple[str, str, str]]] = {}  # rel_path -> [(url_prefix, router_ident, module_or_".")]
        self.api_links: List[Dict[str, Any]] = []  # cross-stack edges: frontend call -> backend endpoint
        self.last_scanned: float = 0.0
        self.backend: str = self._detect_backend()
        # Files the last scan touched or dropped, so persistence can write
        # incrementally instead of rebuilding the whole index.
        self._dirty_files: Set[str] = set()
        self._deleted_files: Set[str] = set()
        self._ctx_index: Optional[ContextIndex] = None
        # Serialises rescans of this instance; readers never take it.
        self._scan_mutex = threading.Lock()
        # Files the last walk visited (None until the first scan): lets import
        # resolution tell glob-registered assets from indexed sources.
        self._walked_files: Optional[Set[str]] = None
        # Lazy name/suffix index over `symbols`; rebuilt when stale.
        self._sym_index: Optional[_SymbolNameIndex] = None
        # Edge sources whose outgoing set changed since the persisted index was
        # last in sync with memory; None = unknown, so the next save rewrites
        # the whole `edges` table. Only a successful SQLite load makes it known.
        self._dirty_edge_sources: Optional[Set[str]] = None

        if self.use_disk_cache and os.environ.get("TOKENSAFE_GRAPH_DISK_CACHE", "1") != "0":
            self._load_disk_cache()

    def _drop_file(self, rel_path: str) -> None:
        self._purge_file(rel_path)
        self.file_stats.pop(rel_path, None)
        self.file_mtimes.pop(rel_path, None)
        self.file_hashes.pop(rel_path, None)
        self.scip_doc_hashes.pop(rel_path, None)
        self._deleted_files.add(rel_path)

    def _is_unchanged_unwalked_file(self, rel_path: str) -> bool:
        """True for a file the walk does not visit (an `import.meta.glob` asset
        registered by `_resolve_local_imports`) that is still on disk unchanged.

        Such files were reported as removed on every scan and re-added by the
        import resolution, so every TTL rescan rebuilt the graph and the cache.
        """
        prev = self.file_stats.get(rel_path)
        if prev is None:
            return False
        try:
            st = os.stat(os.path.join(self.root_dir, rel_path))
        except OSError:
            return False
        return stat.S_ISREG(st.st_mode) and (st.st_mtime, st.st_size) == prev

    def _plan_scan(self, force: bool) -> Tuple[Set[str], List[Tuple[str, str, Tuple[float, int]]], List[str]]:
        """Walks the tree without touching graph state.

        Returns (walked files, files to (re)index with their stat signature,
        previously known files that must be dropped).
        """
        current_files: Set[str] = set()
        to_index: List[Tuple[str, str, Tuple[float, int]]] = []
        to_drop: List[str] = []
        known = self.file_stats
        # Marker-less fallback roots (temp dir, ~, /) are indexed one level deep only.
        import tokensafe.graph_engine as _ge_facade
        shallow = _ge_facade._is_unbounded_root(self.root_dir)
        extra_excl_dirs, extra_excl_globs, include_fixtures = load_graph_excludes(self.root_dir)
        skip_fixture_dirs = set() if include_fixtures else {d.lower() for d in DEFAULT_FIXTURE_DIRS}
        skip_fixture_dirs |= extra_excl_dirs
        import fnmatch as _fnmatch
        for dirpath, dirnames, filenames in os.walk(self.root_dir):
            check_cancelled()
            if shallow:
                dirnames[:] = []
            dirnames[:] = [
                d for d in dirnames
                if d not in IGNORED_DIRS
                and d not in _SNAPSHOT_DIRS
                and not d.startswith(".")
                and d.lower() not in skip_fixture_dirs
            ]
            for filename in filenames:
                _, ext = os.path.splitext(filename)
                if ext.lower() not in SUPPORTED_EXTS:
                    continue
                full_path = os.path.join(dirpath, filename)
                rel_path = os.path.relpath(full_path, self.root_dir).replace("\\", "/")
                if extra_excl_globs and any(_fnmatch.fnmatch(rel_path, pat) for pat in extra_excl_globs):
                    if rel_path in self.file_symbols or rel_path in known:
                        to_drop.append(rel_path)
                    continue
                if _is_generated_asset(rel_path, filename):
                    if rel_path in self.file_symbols or rel_path in known:
                        to_drop.append(rel_path)
                    continue
                current_files.add(rel_path)
                try:
                    st = os.stat(full_path)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_size > 2 * 1024 * 1024:
                    if rel_path in self.file_symbols or rel_path in known:
                        to_drop.append(rel_path)
                    continue
                sig = (st.st_mtime, st.st_size)
                prev_sig = known.get(rel_path)
                prev_mtime = self.file_mtimes.get(rel_path)
                if (
                    force
                    or prev_sig is None
                    or prev_sig != sig
                    or prev_mtime is None
                    or prev_mtime < st.st_mtime
                ):
                    to_index.append((full_path, rel_path, sig))
        return current_files, to_index, to_drop

    def scan(self, force: bool = False) -> int:
        """
        Fast incremental scan of the workspace.
        Parses modified files only (checked via `(mtime, size)`); returns number of files re-indexed.

        Readers may run concurrently: the next graph version is built in private
        copies and published atomically, so a reader never sees a half-rebuilt
        graph (empty dependency lists) or a container changing size under it.
        """
        from tokensafe.win_paths import is_system_root

        if is_system_root(self.root_dir):
            return 0

        # A scan reads and publishes the newest version, even when this thread
        # is inside a reader that pinned an older one.
        pin = self._pin
        pinned = getattr(pin, "state", None)
        pin.state = None
        try:
            with self._scan_mutex:
                return self._scan_locked(force)
        finally:
            pin.state = pinned

    def _scan_locked(self, force: bool) -> int:
        backend = self._detect_backend()
        if backend != self.backend:
            force = True

        current_files, to_index, to_drop = self._plan_scan(force)
        dropped = set(to_drop)
        stale = [
            p for p in sorted((set(self.file_stats) | set(self.file_mtimes)) - current_files - dropped)
            if not self._is_unchanged_unwalked_file(p)
        ]

        if not (to_index or to_drop or stale or force):
            self._walked_files = current_files
            self.last_scanned = time.time()
            return 0

        # Cancellation below discards `work` (a private fork): a cancelled scan
        # never publishes a partial version. No check runs after `_adopt`.
        check_cancelled()
        work = self._fork()
        work.backend = backend
        work._walked_files = current_files
        reindexed = 0
        for rel_path in to_drop:
            work._drop_file(rel_path)
            reindexed += 1
        for full_path, rel_path, sig in to_index:
            check_cancelled()
            work._index_file(full_path, rel_path)
            work.file_stats[rel_path] = sig
            work.file_mtimes[rel_path] = sig[0]
            try:
                with open(full_path, "rb") as _hf:
                    work.file_hashes[rel_path] = hashlib.sha256(_hf.read()).hexdigest()
            except OSError:
                work.file_hashes.pop(rel_path, None)
            work._dirty_files.add(rel_path)
            reindexed += 1
        for del_path in stale:
            work._drop_file(del_path)

        if reindexed > 0 or stale or force:
            work._resolve_local_imports()
            check_cancelled()
            work._link_api_routes()
            check_cancelled()

        work.last_scanned = time.time()
        if work._dirty_edge_sources is not None:
            work._dirty_edge_sources |= _changed_edge_sources(self.edges, work.edges)
        self._adopt(work)
        if reindexed > 0 or self._deleted_files:
            self._save_disk_cache()
        return reindexed

    def update_files(self, rel_paths: List[str]) -> int:
        """Incrementally re-index only the specified repository-relative paths."""
        from tokensafe.win_paths import is_system_root

        if is_system_root(self.root_dir) or not rel_paths:
            return 0
        normalized = sorted({
            str(p or "").replace("\\", "/").lstrip("./")
            for p in rel_paths
            if str(p or "").strip()
        })
        if not normalized:
            return 0
        pin = self._pin
        pinned = getattr(pin, "state", None)
        pin.state = None
        try:
            with self._scan_mutex:
                if not self.file_stats and not self.file_mtimes:
                    return self._scan_locked(False)
                work = self._fork()
                reindexed = 0
                for rel_path in normalized:
                    full_path = os.path.join(self.root_dir, rel_path)
                    if not os.path.isfile(full_path):
                        if rel_path in work.file_stats or rel_path in work.file_symbols:
                            work._drop_file(rel_path)
                            reindexed += 1
                        continue
                    _, ext = os.path.splitext(rel_path)
                    if ext.lower() not in SUPPORTED_EXTS:
                        continue
                    try:
                        st = os.stat(full_path)
                        sig = (st.st_mtime, st.st_size)
                    except OSError:
                        continue
                    if work.file_stats.get(rel_path) == sig:
                        continue
                    work._index_file(full_path, rel_path)
                    work.file_stats[rel_path] = sig
                    work.file_mtimes[rel_path] = sig[0]
                    try:
                        with open(full_path, "rb") as _hf:
                            work.file_hashes[rel_path] = hashlib.sha256(_hf.read()).hexdigest()
                    except OSError:
                        work.file_hashes.pop(rel_path, None)
                    work._dirty_files.add(rel_path)
                    if work._walked_files is not None:
                        work._walked_files.add(rel_path)
                    reindexed += 1
                if reindexed > 0:
                    work._resolve_local_imports()
                    work._link_api_routes()
                    work.last_scanned = time.time()
                    if work._dirty_edge_sources is not None:
                        work._dirty_edge_sources |= _changed_edge_sources(self.edges, work.edges)
                    self._adopt(work)
                    self._save_disk_cache()
                return reindexed
        finally:
            pin.state = pinned

    def _purge_file(self, rel_path: str):
        """Removes symbols, imports, and edges belonging to a file."""
        sym_keys = self.file_symbols.pop(rel_path, [])
        self.file_imports.pop(rel_path, None)
        self.glob_imports.pop(rel_path, None)
        self.file_endpoints.pop(rel_path, None)
        self.file_api_calls.pop(rel_path, None)
        self.file_mounts.pop(rel_path, None)
        if sym_keys:
            self._sym_index = None
        for k in sym_keys:
            self.symbols.pop(k, None)
            targets = self.edges.pop(k, set())
            for t in targets:
                if t in self.rev_edges:
                    self.rev_edges[t].discard(k)
                self.edge_provenance.pop((k, t), None)
            sources = self.rev_edges.pop(k, set())
            for s in sources:
                if s in self.edges:
                    self.edges[s].discard(k)
                self.edge_provenance.pop((s, k), None)

        file_node = f"file:{rel_path}"
        for t in self.edges.pop(file_node, set()):
            if t in self.rev_edges:
                self.rev_edges[t].discard(file_node)
            self.edge_provenance.pop((file_node, t), None)
        for s in self.rev_edges.pop(file_node, set()):
            if s in self.edges:
                self.edges[s].discard(file_node)
            self.edge_provenance.pop((s, file_node), None)



_SNAPSHOT_PRIVATE_READERS = (
    "_as_repo_rel", "_file_facts", "_suggest_targets", "_text_references",
    "_match_target_keys", "_resolve_callee_keys",
)
for _base in list(CodeGraph.__mro__):
    if _base is object:
        continue
    for _name, _member in list(vars(_base).items()):
        if not callable(_member) or isinstance(_member, (staticmethod, classmethod)):
            continue
        if _name.startswith("__"):
            continue
        if _name in ("scan", "add_edge", "snapshot", "update_files") or (
            _name.startswith("_") and _name not in _SNAPSHOT_PRIVATE_READERS
        ):
            continue
        if not getattr(_member, "_reads_snapshot_wrapped", False):
            wrapped = _reads_snapshot(_member)
            wrapped._reads_snapshot_wrapped = True
            setattr(_base, _name, wrapped)
for _name in _GRAPH_STATE_FIELDS:
    setattr(CodeGraph, _name, _graph_state_property(_name))
del _base, _name, _member

class GraphEngine:
    """Multi-Project Manager for automatic background graph execution."""

    _instances: Dict[str, CodeGraph] = {}
    _instances_lock = threading.RLock()
    # One lock per workspace root: a 15 s cold crawl used to hold the global lock,
    # so every other tool call (repo_map, smart_read_file, oumv) timed out at 8 s
    # while it waited for a repo it never asked about.
    _scan_locks: Dict[str, threading.Lock] = {}
    _warming: Set[str] = set()
    # Lone files outside any project (see for_file): one cache per file.
    _single_file_instances: Dict[str, CodeGraph] = {}
    _LONE_DIR_MAX_FILES = int(os.environ.get("TOKENSAFE_LONE_DIR_MAX_FILES", "2000"))
    _LONE_DIR_MAX_SEC = 0.5
    _CACHE_MAX_FILES = int(os.environ.get("TOKENSAFE_GRAPH_CACHE_MAX", "400"))
    _CACHE_MAX_BYTES = int(float(os.environ.get("TOKENSAFE_GRAPH_CACHE_MAX_MB", "2048")) * 1024 * 1024)

    @classmethod
    def find_project_root(cls, start_path: str) -> str:
        """Walks up from start_path to locate project boundary markers."""
        curr = os.path.abspath(start_path)
        if os.path.isfile(curr):
            curr = os.path.dirname(curr)

        root = os.path.abspath(os.sep)
        while curr and curr != root:
            git_marker = os.path.join(curr, ".git")
            if os.path.isfile(git_marker) or os.path.isdir(git_marker):
                return curr
            for marker in _PROJECT_MARKERS:
                if marker == ".git":
                    continue
                if os.path.exists(os.path.join(curr, marker)):
                    return curr
            parent = os.path.dirname(curr)
            if parent == curr:
                break
            curr = parent
        return os.path.abspath(start_path if os.path.isdir(start_path) else os.path.dirname(start_path))

    @classmethod
    def _scan_lock(cls, root_abs: str) -> threading.Lock:
        with cls._instances_lock:
            lock = cls._scan_locks.get(root_abs)
            if lock is None:
                lock = threading.Lock()
                cls._scan_locks[root_abs] = lock
            return lock

    @classmethod
    def is_warm(cls, root_dir: str = ".") -> bool:
        """True when a fresh graph already exists (§6: local beats an L3 lookup)."""
        root_abs = os.path.abspath(root_dir)
        rescan_ttl = float(os.environ.get("TOKENSAFE_GRAPH_TTL", "60.0"))
        with cls._instances_lock:
            graph = cls._instances.get(root_abs)
        return bool(graph and graph.symbols and (time.time() - graph.last_scanned) <= rescan_ttl)

    @classmethod
    def get_instance(cls, root_dir: str = ".") -> CodeGraph:
        root_abs = os.path.abspath(root_dir)
        # Rescans are full AST crawls; a 3s TTL caused near-constant rescans on every
        # smart_read_file(symbol=...) call. 60s keeps graphs fresh without the churn.
        rescan_ttl = float(os.environ.get("TOKENSAFE_GRAPH_TTL", "60.0"))
        with cls._instances_lock:
            graph = cls._instances.get(root_abs)
        if graph is None:
            with cls._scan_lock(root_abs):
                with cls._instances_lock:
                    graph = cls._instances.get(root_abs)
                if graph is None:
                    graph = CodeGraph(root_abs, use_disk_cache=True)
                    graph.scan()
                    with cls._instances_lock:
                        cls._instances[root_abs] = graph
            return graph
        if time.time() - graph.last_scanned > rescan_ttl:
            lock = cls._scan_lock(root_abs)
            if lock.acquire(blocking=False):
                try:
                    if time.time() - graph.last_scanned > rescan_ttl:
                        graph.scan()
                finally:
                    lock.release()
            # Another caller is already refreshing this root: serve the current
            # graph instead of stacking a second crawl behind it.
        return graph

    @classmethod
    def invalidate(cls, root_dir: str = ".") -> None:
        """Mark the warm graph dirty after this process wrote source files.

        The (mtime, size) incremental scan already notices the change, but only
        after TOKENSAFE_GRAPH_TTL; an edit must be visible to the next
        observe/scoped_search call, not up to a minute later.
        """
        root_abs = os.path.abspath(root_dir)
        with cls._instances_lock:
            graph = cls._instances.get(root_abs)
        if graph is not None:
            graph.last_scanned = 0.0

    @classmethod
    def invalidate_paths(cls, root_dir: str = ".", rel_paths: Optional[List[str]] = None) -> None:
        """Re-index only the named files after an in-process write.

        `invalidate()` resets `last_scanned`, so the next observe re-walks the
        whole repository. When the writer knows exactly which files changed
        (`apply_edits`, the OUMV gateway), re-index those paths on a private fork
        and publish it; every other path keeps its warm AST.
        """
        root_abs = os.path.abspath(root_dir)
        with cls._instances_lock:
            graph = cls._instances.get(root_abs)
        if graph is None or not rel_paths:
            return
        changed = [str(p).replace("\\", "/") for p in rel_paths if p]
        if not changed:
            return
        with graph._scan_mutex:
            work = graph._fork()
            work.backend = graph.backend
            work._walked_files = set(getattr(graph, "_walked_files", None) or ())
            reindexed = 0
            for rel_path in changed:
                full_path = os.path.join(root_abs, rel_path)
                try:
                    if os.path.isfile(full_path):
                        work._index_file(full_path, rel_path)
                        st = os.stat(full_path)
                        work.file_stats[rel_path] = (st.st_mtime, st.st_size)
                        work.file_mtimes[rel_path] = st.st_mtime
                        work._dirty_files.add(rel_path)
                        reindexed += 1
                    else:
                        work._drop_file(rel_path)
                except Exception:
                    work._drop_file(rel_path)
            try:
                work._resolve_local_imports()
                work._link_api_routes()
            except Exception as _ts_exc:
                _ts_record_swallowed('graph.indexer', _ts_exc)
            work.last_scanned = time.time()
            if work._dirty_edge_sources is not None:
                work._dirty_edge_sources |= _changed_edge_sources(graph.edges, work.edges)
            graph._adopt(work)
            if reindexed or graph._deleted_files:
                graph._save_disk_cache()

    @classmethod
    def get_cached(cls, root_dir: str = ".") -> Optional[CodeGraph]:
        """Warm instance or the on-disk index — never starts a repository crawl.

        ``scoped_search`` used to deserialize the graph SQLite cache twice per
        identifier query and never saw the instance ``oumv index``/``observe``
        had already warmed. Returns None when no index exists for this root.
        """
        root_abs = os.path.abspath(root_dir)
        with cls._instances_lock:
            graph = cls._instances.get(root_abs)
        if graph is not None:
            return graph
        try:
            graph = CodeGraph(root_abs, use_disk_cache=True)
        except Exception:
            return None
        if not graph.symbols:
            return None
        with cls._instances_lock:
            existing = cls._instances.get(root_abs)
            if existing is not None:
                return existing
            cls._instances[root_abs] = graph
        return graph

    @classmethod
    def warm_async(cls, root_dir: str = ".") -> bool:
        """Starts one background crawl per root so the first graph tool call is warm.

        Returns True when a crawl was started, False when one is already running.
        """
        root_abs = os.path.abspath(root_dir)
        with cls._instances_lock:
            if root_abs in cls._warming:
                return False
            cls._warming.add(root_abs)

        def _run() -> None:
            try:
                cls.get_instance(root_abs)
            except Exception as _ts_exc:
                _ts_record_swallowed('graph.indexer', _ts_exc)
            finally:
                with cls._instances_lock:
                    cls._warming.discard(root_abs)

        threading.Thread(target=_run, name="tokensafe-graph-warm", daemon=True).start()
        return True

    @classmethod
    def _prune_cache(cls, cache_dir: str, keep_path: str, max_age_days: float = 30.0) -> int:
        """Bounds the on-disk graph cache. One .db per root, forever, is a leak:
        a working machine had 4,994 files / 10 GB because nothing evicted them."""
        marker = os.path.join(cache_dir, ".pruned")
        try:
            if time.time() - os.path.getmtime(marker) < 3600:
                return 0
        except OSError:
            pass
        removed = 0
        try:
            keep_abs = os.path.abspath(keep_path)
            now = time.time()
            entries = []
            total = 0
            for name in os.listdir(cache_dir):
                if not name.endswith((".db", ".json")):
                    continue
                path = os.path.join(cache_dir, name)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                entries.append((st.st_mtime, st.st_size, path))
                total += st.st_size
            entries.sort(reverse=True)  # newest first
            for idx, (mtime, size, path) in enumerate(entries):
                if os.path.abspath(path) == keep_abs or (now - mtime) < 3600:
                    continue
                too_old = (now - mtime) > max_age_days * 86400
                over_cap = idx >= cls._CACHE_MAX_FILES
                over_bytes = total > cls._CACHE_MAX_BYTES
                if not (too_old or over_cap or over_bytes):
                    continue
                try:
                    os.unlink(path)
                    total -= size
                    removed += 1
                except OSError:
                    pass
            os.makedirs(cache_dir, exist_ok=True)
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write(str(int(now)))
        except OSError:
            pass
        return removed

    @classmethod
    def _has_project_marker(cls, root: str) -> bool:
        return any(os.path.exists(os.path.join(root, m)) for m in _PROJECT_MARKERS)

    @classmethod
    def _crawl_is_bounded(cls, root: str, max_files: Optional[int] = None, max_sec: Optional[float] = None) -> bool:
        """Whether a marker-less directory is small enough to crawl as a project.

        Counts indexable files the way `_plan_scan` would walk them and stops at
        the first of `_LONE_DIR_MAX_FILES` files or `_LONE_DIR_MAX_SEC` seconds, so
        the check itself stays cheap on a `$TMPDIR` or `~/Downloads` with
        tens of thousands of entries.
        """
        import tokensafe.graph_engine as _ge_facade
        if _ge_facade._is_unbounded_root(root):
            return False
        file_cap = cls._LONE_DIR_MAX_FILES if max_files is None else max_files
        sec_cap = cls._LONE_DIR_MAX_SEC if max_sec is None else max_sec
        deadline = time.monotonic() + sec_cap
        count = 0
        for _dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                d for d in dirnames
                if d not in IGNORED_DIRS and d not in _SNAPSHOT_DIRS and not d.startswith(".")
            ]
            for filename in filenames:
                if os.path.splitext(filename)[1].lower() in SUPPORTED_EXTS:
                    count += 1
                    if count > file_cap:
                        return False
            if time.monotonic() > deadline:
                return False
        return True

    @classmethod
    def _single_file_graph(cls, file_abs: str) -> CodeGraph:
        """A graph of one lone file (no directory crawl, no on-disk index)."""
        with cls._instances_lock:
            graph = cls._single_file_instances.get(file_abs)
            if graph is None:
                graph = _SingleFileGraph(file_abs)
                cls._single_file_instances[file_abs] = graph
                while len(cls._single_file_instances) > 64:
                    cls._single_file_instances.pop(next(iter(cls._single_file_instances)))
        graph.scan()  # one stat + at most one parse
        return graph

    @classmethod
    def for_file_local(cls, file_path: str) -> CodeGraph:
        """A graph of just this file — no directory crawl, no project scan.

        Reads only need the target file's declarations; the owning project graph
        can cost a cold vendor/monorepo crawl (longer than a host tool deadline).
        """
        return cls._single_file_graph(os.path.abspath(file_path))

    @classmethod
    def for_file(cls, file_path: str) -> Tuple[CodeGraph, str]:
        """Resolves the owning project graph and relative file path for any arbitrary file.

        A file with no project marker above it (a scratch file in `$TMPDIR`, a
        download) used to make its whole directory the root: a recursive crawl of
        such a directory ran for 18 minutes. Marker-less directories are crawled
        only when small; otherwise the graph holds just that file.
        """
        file_abs = os.path.abspath(file_path)
        root = cls.find_project_root(file_abs)
        if os.path.isfile(file_abs) and not cls._has_project_marker(root):
            with cls._instances_lock:
                known = root in cls._instances
            if not known and not cls._crawl_is_bounded(root):
                graph = cls._single_file_graph(file_abs)
                return graph, os.path.basename(file_abs)
        graph = cls.get_instance(root)
        rel_path = os.path.relpath(file_abs, root).replace("\\", "/")
        return graph, rel_path


class _SingleFileGraph(CodeGraph):
    """CodeGraph whose walk is a single file: `scan()` never lists the directory."""

    def __init__(self, file_path: str):
        self._only_file = os.path.abspath(file_path)
        super().__init__(os.path.dirname(self._only_file), use_disk_cache=False)

    def _plan_scan(self, force: bool) -> Tuple[Set[str], List[Tuple[str, str, Tuple[float, int]]], List[str]]:
        rel_path = os.path.basename(self._only_file)
        try:
            st = os.stat(self._only_file)
        except OSError:
            return set(), [], [rel_path] if rel_path in self.file_stats else []
        if not stat.S_ISREG(st.st_mode) or st.st_size > 2 * 1024 * 1024:
            return {rel_path}, [], [rel_path] if rel_path in self.file_stats else []
        sig = (st.st_mtime, st.st_size)
        to_index = [] if (not force and self.file_stats.get(rel_path) == sig) else [(self._only_file, rel_path, sig)]
        return {rel_path}, to_index, []


def main():
    import sys
    args = sys.argv[1:]
    cmd = args[0] if args else "graph"

    target_dir = "."
    graph = GraphEngine.get_instance(target_dir)

    if cmd in ("graph", "nodes", "god-nodes"):
        print(f"\n🔍 TokenSafe Graph Engine — Knowledge Graph & Centrality Analysis")
        print(f"   Indexed: {len(graph.file_symbols)} code files, {len(graph.symbols)} symbols\n")
        god_nodes = graph.get_god_nodes(top_n=7)
        print("⚡ Architectural Hubs (God Nodes):")
        for idx, g in enumerate(god_nodes, 1):
            print(f"  {idx}. {g['file']}")
            print(f"     Degree Centrality: {g['centrality']} | Dependents: {g['dependents']} | Dependencies: {g['dependencies']} | Symbols: {g['symbols_count']}")
        print(f"\n💡 Tip: Run 'tokensafe map' to generate tokensafe-out/API_SURFACE.md\n")

    elif cmd in ("map", "surface"):
        out_file = os.path.join(target_dir, "tokensafe-out", "API_SURFACE.md")
        graph.generate_api_surface(out_file)
        print(f"\n✓ Generated API Surface Map: {out_file} ({os.path.getsize(out_file):,} bytes)")
        print(f"  AI agents can read this file in ~1.5k tokens instead of reading the entire repo.\n")

    elif cmd == "skeleton":
        if len(args) < 2:
            print("Usage: tokensafe skeleton <file_path> [target_symbol]")
            sys.exit(1)
        file_path = args[1]
        target_symbol = args[2] if len(args) > 2 else None
        res = graph.graph_guided_skeletonize(file_path, target_symbol)
        print(res)

    else:
        print(f"Unknown command: {cmd}. Available: graph, map, skeleton")

if __name__ == "__main__":
    main()

