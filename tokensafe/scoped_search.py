"""
TokenSafe Scoped Search Engine.
High-efficiency, token-bounded symbol and text search across codebases.
Replaces uncontrolled grep/find commands with bounded, clean, token-efficient results.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
import itertools
import os
import re
import stat
import time
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple
from tokensafe import regex_guard
from tokensafe.call_context import check_cancelled
from tokensafe.globmatch import GlobPatternError, compile_patterns, matches_any, validate as validate_glob
from tokensafe.repo_layout import DEFAULT_IGNORED_DIRS, IGNORED_EXTS as _BASE_IGNORED_EXTS

IGNORED_DIRS = set(DEFAULT_IGNORED_DIRS)

# Dot-directories that hold real project configuration. They are searched by
# text/regex and, since 5.10.12, by glob/fuzzy/batch too: `.github/workflows/
# deploy.yml` was invisible to `*deploy*` while repo_map found it.
ALLOWED_DOT_DIRS = frozenset({".github", ".gitlab", ".claude", ".agents"})

IGNORED_EXTENSIONS = set(_BASE_IGNORED_EXTS)

# Obvious regex syntax in a query sent as a literal: an unescaped '|', a
# backslash class or escaped metachar (\b \d \w \s \( \. ...), or '.*' / '.+'.
_REGEX_SYNTAX_HINT = re.compile(r"(?<!\\)\||\\[dwsbDWSB().\[\]{}+*?^$]|\.[*+]")

# Ignored by default because they usually hold dependencies or generated output,
# but often real source too (`src/data/`): a zero-hit answer names the ones it
# skipped, so "no matches" is never read as "not in the repository".
_AMBIGUOUS_IGNORED_DIRS = frozenset({
    "data", "vendor", "build", "target", "out", "tmp", "Library", "Downloads",
}) & IGNORED_DIRS

# One line this long is generated output. A literal is still looked up in it;
# a regex is not, because its worst case grows with the line.
_LONG_LINE_CHARS = 8192

# A file named explicitly is read past the tree walk's 1 MiB ceiling, up to this.
_SINGLE_FILE_MAX_BYTES = 64 * 1024 * 1024

LOCKFILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
    "Pipfile.lock", "composer.lock", "Cargo.lock", "flake.lock"
}

CODE_EXTENSIONS = {
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".py", ".pyw", ".go", ".rs", ".java", ".cpp", ".cc", ".c", ".h", ".hpp",
    ".php", ".rb", ".vue", ".svelte", ".swift", ".kt", ".kts", ".cs", ".scala",
    ".sh", ".bash", ".zsh"
}

CONFIG_EXTENSIONS = {
    ".json", ".toml", ".yaml", ".yml", ".ini", ".conf", ".cfg", ".xml"
}

CONFIG_FILENAMES = {
    "package.json", "pyproject.toml", "plugin.json", "tsconfig.json",
    "dockerfile", "dockerfile.cloud", "docker-compose.yml", ".env.example",
    "vite.config.ts", "vite.config.js", "next.config.js", "webpack.config.js"
}

# File-name shapes: a query that names a file leads with path hits instead of
# lines whose text merely contains the name (a filename is not line content).
PATH_LIKE_EXTENSIONS = CODE_EXTENSIONS | CONFIG_EXTENSIONS | {
    ".md", ".markdown", ".txt", ".rst", ".html", ".htm", ".css", ".scss",
    ".less", ".sql", ".proto", ".graphql", ".lock", ".csv", ".svg",
}

PATH_LIKE_FILENAMES = {
    "dockerfile", "makefile", "license", "licence", "readme", "gemfile",
    "rakefile", "procfile", "jenkinsfile", "vagrantfile", "brewfile",
    "justfile", "codeowners",
}


class ScopedSearch:
    """Safe, bounded search engine replacing terminal grep/find."""

    _GITIGNORE_CACHE: Dict[str, Tuple[Any, set]] = {}
    _GITIGNORE_TTL_S = 60.0

    @classmethod
    def _gitignored(cls, root_dir: str, timeout: float = 1.0) -> set:
        """Relative paths git reports as ignored (one `git ls-files` per root).

        The Python walkers honoured only the hardcoded IGNORED_DIRS list, so a
        `.gitignore`d file was still searched (2026-12-11 audit) while the
        ripgrep path, which honours it natively, was not — two answers for the
        same query. Works from a subdirectory and in a linked worktree, where
        `.git` is a file. Best effort: no git, no repo or a timeout means an
        empty set and the old behaviour.
        """
        key = os.path.abspath(root_dir)

        def _mtime(path: str) -> float:
            try:
                return os.stat(path).st_mtime
            except OSError:
                return 0.0

        # The TTL covers what the two mtimes cannot: a new ignored file in a
        # subdirectory, a nested .gitignore, a probe that timed out.
        now = time.monotonic()
        stamp = (_mtime(key), _mtime(os.path.join(key, ".gitignore")))
        cached = cls._GITIGNORE_CACHE.get(key)
        if cached and cached[0][0] == stamp and now - cached[0][1] < cls._GITIGNORE_TTL_S:
            return cached[1]
        ignored: set = set()
        try:
            import shutil
            import subprocess
            git = shutil.which("git")
            probe = key
            while True:
                marker = os.path.join(probe, ".git")
                in_repo = os.path.isdir(marker) or os.path.isfile(marker)
                parent = os.path.dirname(probe)
                if in_repo or parent == probe:
                    break
                probe = parent
            if git and in_repo:
                proc = subprocess.run(
                    [git, "-C", key, "ls-files", "-z", "--others", "--ignored",
                     "--exclude-standard", "--directory"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=max(0.2, min(4.0, float(timeout))),
                )
                if proc.returncode == 0:
                    ignored = {line.rstrip("/").replace("\\", "/")
                               for line in proc.stdout.split("\0") if line}
        except Exception:
            ignored = set()
        if len(cls._GITIGNORE_CACHE) > 32:
            cls._GITIGNORE_CACHE.clear()
        cls._GITIGNORE_CACHE[key] = ((stamp, now), ignored)
        return ignored

    @classmethod
    def _is_gitignored(cls, rel_path: str, ignored: set) -> bool:
        """True when git reports this relative path (or a parent) as ignored."""
        if not ignored:
            return False
        parts = rel_path.split("/")
        for depth in range(1, len(parts) + 1):
            if "/".join(parts[:depth]) in ignored:
                return True
        return False

    @classmethod
    def is_match_file(cls, filename: str, rel_path: str, scope: str) -> bool:
        """Determines if a file matches the target search scope."""
        basename = os.path.basename(filename)
        lower_base = basename.lower()
        ext = os.path.splitext(filename)[1].lower()

        # Reject binary / lockfiles
        if ext in IGNORED_EXTENSIONS or lower_base in LOCKFILES:
            return False

        if scope == "code":
            return ext in CODE_EXTENSIONS
        elif scope == "config":
            return lower_base in CONFIG_FILENAMES or ext in CONFIG_EXTENSIONS
        elif scope == "all":
            return True
        elif scope == "ext":
            # Named scopes used to fall through to the extension rule below, so
            # "ext" meant the literal extension ".ext" and "subfolder" meant
            # ".subfolder": both scanned nothing and reported a clean zero
            # (2026-12-11 audit).
            return ext in CODE_EXTENSIONS
        elif scope == "subfolder":
            # "the directory asked for, not its parents": every file the walker
            # reaches under that path already satisfies it.
            return True
        elif any(ch in scope for ch in "*?{["):
            try:
                patterns = compile_patterns(scope)
            except GlobPatternError:
                return False
            return matches_any(patterns, rel_path.lower(), lower_base)
        elif scope.startswith("."):
            return ext == scope.lower()
        elif re.fullmatch(r"[a-z0-9]{1,10}", scope):
            return ext == f".{scope}"
        return False

    @staticmethod
    def _clip(line: str, pattern: Any, width: int = 100) -> str:
        """One compact hit line that always shows the match itself."""
        text = line.strip()
        if len(text) <= width:
            return text
        found = pattern.search(text)
        if found is None or found.end() <= width - 3:
            return text[:width - 3] + "..."
        start = max(0, min(found.start() - width // 3, len(text) - width))
        tail = "..." if start + width < len(text) else ""
        return "..." + text[start:start + width] + tail

    @staticmethod
    def _current_declaration_line(
        root_dir: str, rel: str, line: int, name: str, signature: str,
        indexed_stat: Optional[Tuple[float, int]],
    ) -> Optional[int]:
        """Where an indexed declaration is now; None when it is gone.

        The symbol table is refreshed by graph scans, not by edits made outside
        them, so its line numbers are trusted only for an unchanged file.
        """
        path = os.path.join(root_dir, rel)
        try:
            st = os.stat(path)
            if indexed_stat and abs(indexed_stat[0] - st.st_mtime) < 0.001 and indexed_stat[1] == st.st_size:
                return line
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.read().split("\n")
        except OSError:
            return None
        head = str(signature or "").strip().split("\n")[0].rstrip(" .…{:")
        needle = head if name in head else name
        found = [i for i, text in enumerate(lines, 1) if needle in text]
        if not found and needle != name:
            word = re.compile(rf"(?:def|class|function|func|fn|const|let|var|type|interface|struct|enum)\s+{re.escape(name)}\b")
            found = [i for i, text in enumerate(lines, 1) if word.search(text)]
        return min(found, key=lambda i: abs(i - line)) if found else None

    @classmethod
    def _looks_like_regex(cls, query: str) -> bool:
        """Conservative auto-detection for use_regex=None (omitted): only
        unambiguous regex constructs switch the mode — alternation pipes and
        backslash character classes. Plain dots/brackets stay literal."""
        # A pipe is alternation only when it is not escaped: a shell-glued
        # "a\\|b" (or a Windows path) is three literal characters, and treating
        # it as one big regex forced a partial scan and an 8 s timeout.
        if re.search(r"(?<!\\)\|", query):
            return True
        if re.search(r"\\[dwsbDWSB]", query):
            return True
        if query.startswith("^") and len(query) > 1 and not query.startswith("^ "):
            return True
        if re.search(r"[^\s\\]\$$", query) and not query.startswith("$"):
            return True
        return False
    @classmethod
    def _looks_like_path_query(cls, query: str) -> bool:
        """True when the query names a file path rather than file content.

        `OumvSandbox.php`, `php/laravel/OumvSandbox.php`, `package.json`,
        `Dockerfile` -> path lookup first. `OumvSandbox`, `config.get`,
        `process charge` -> content search: a dotted access is not a file name
        because its suffix is not a known file extension.
        """
        q = (query or "").strip().replace("\\", "/")
        if not q or any(ch.isspace() for ch in q):
            return False
        if "/" in q:
            return True
        base = q.lower()
        if base in PATH_LIKE_FILENAMES or base in {n.lower() for n in CONFIG_FILENAMES}:
            return True
        ext = os.path.splitext(base)[1]
        return bool(ext) and ext in PATH_LIKE_EXTENSIONS

    @classmethod
    def _fts_path_hits(cls, fts: Any, query: str, scope: str, max_results: int) -> List[str]:
        """Scope-filtered file paths matching a query, exact path/basename first."""
        try:
            raw = fts.search_paths(query, limit=min(200, max(max_results * 4, 50)))
        except Exception:
            return []
        want = query.strip().replace("\\", "/").lower()
        best = want.rsplit("/", 1)[-1]
        out: List[str] = []
        seen = set()
        for item in raw:
            rel = str(item).replace("\\", "/")
            if rel in seen:
                continue
            if not cls.is_match_file(os.path.basename(rel), rel, scope):
                continue
            seen.add(rel)
            out.append(rel)

        def _rank(rel: str) -> Tuple[int, int, str]:
            low = rel.lower()
            if low == want:
                return (0, len(rel), rel)
            if low.endswith("/" + want):
                return (1, len(rel), rel)
            if os.path.basename(low) == best:
                return (1, len(rel), rel)
            if best in os.path.basename(low):
                return (2, len(rel), rel)
            return (3, len(rel), rel)

        out.sort(key=_rank)
        return out

    @classmethod
    def _resolve_per_file(cls, per_file: int, max_results: int) -> int:
        """Hits kept per file. One hot file must not eat the whole result budget:
        a 20-hit query used to render 2 KB of near-identical lines from 2 files.
        The cap is what the model actually pays for, so it is set to the number
        of hits a caller can still act on (4-8), not to the result budget."""
        try:
            per_file = int(per_file or 0)
        except (TypeError, ValueError):
            per_file = 0
        if per_file > 0:
            return per_file
        return max(4, min(8, max_results // 3))

    @classmethod
    def _symbol_lookup(
        cls,
        query: str,
        root_dir: str,
        scope: str,
        max_results: int,
        per_file: int,
        graph_boost: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """One symbol-index answer, or None when the corpus must be asked.

        Runs for identifier-shaped queries before the FTS corpus, so a graph
        written moments ago cannot be shadowed by a text generation that is a
        scan behind. ``index_age_s``/``stale`` keep the answer honest about how
        old the index it came from is.
        """
        if not re.fullmatch(r"[A-Za-z_$][\w$]{2,}", query or ""):
            return None
        graph = cls._graph_symbol_index(root_dir)
        matches = cls._symbol_matches(query, root_dir, scope, max_results, per_file, graph=graph)
        if matches is None:
            return None
        matches = cls._apply_symbol_boost(matches, root_dir, graph_boost)
        hit_files = {m["file"] for m in matches}
        indexed = 0
        try:
            indexed = len(set(graph.file_stats) | set(graph.file_symbols)) if graph else 0
        except Exception:
            indexed = 0
        age: Optional[float] = None
        if graph is not None and getattr(graph, "last_scanned", 0):
            age = max(0.0, time.time() - float(graph.last_scanned))
        try:
            ttl = float(os.environ.get("TOKENSAFE_GRAPH_TTL", "60.0"))
        except ValueError:
            ttl = 60.0
        stale = bool(age is not None and age > ttl)
        stopped = "index_stale" if stale else "index_only"
        markdown = cls._render_markdown(
            query, matches, indexed or len(hit_files), False, max_results,
            hit_files=hit_files, scope=scope, root_dir=root_dir,
            total_files=indexed or len(hit_files),
            stopped_reason=stopped,
            coverage_complete=False,
            coverage_source="graph_symbol_index",
        )
        if indexed:
            age_note = f", index age {int(age)}s" if age is not None else ""
            if stale:
                age_note += " — stale, refresh with any graph tool"
            markdown += (
                f"\n_Answered from the AST symbol index ({indexed} indexed files{age_note}): "
                f"declarations only, source files covered._"
            )
        return {
            "success": True,
            "query": query,
            "scope": scope,
            "source": "graph_symbol_index",
            "path_is_file": False,
            "files_matched": len(hit_files),
            "scanned_files": indexed or len(hit_files),
            "total_files": indexed or len(hit_files),
            "total_matches": len(matches),
            "overflow_matches": 0,
            "per_file_cap": cls._resolve_per_file(per_file, max_results),
            "timed_out": False,
            "partial": False,
            "truncated": len(matches) >= max_results,
            "index_age_s": None if age is None else round(age, 3),
            "stale": stale,
            "coverage": {
                "complete": False,
                "stopped_reason": stopped,
                "source": "graph_symbol_index",
                "index_only": True,
                "indexed_files": indexed,
                "index_age_s": None if age is None else round(age, 3),
                "stale": stale,
            },
            "matches": matches,
            "graph_boosted": bool(graph_boost and cls._hub_scores(root_dir)),
            "markdown": markdown,
        }

    @classmethod
    def _graph_symbol_index(cls, root_dir: str):
        """Cache-only view of the AST symbol index; never starts a repository crawl.

        Uses the warm GraphEngine instance when one exists (``oumv index`` /
        ``observe`` / ``status`` warm it) and the on-disk cache otherwise.
        """
        try:
            from tokensafe.graph_engine import GraphEngine
            return GraphEngine.get_cached(root_dir)
        except Exception:
            return None

    @classmethod
    def _symbol_matches(
        cls,
        query: str,
        root_dir: str,
        scope: str,
        max_results: int,
        per_file: int,
        graph,
    ) -> Optional[List[Dict[str, Any]]]:
        """Exact declaration lookup across every indexed file.

        An identifier query is a lookup, not a grep: the disk walk stops at a file
        budget (2,500 by default) and therefore never reaches later packages, which
        is why a symbol declared in `paidz-workers` answered "0 matches" while the
        graph index held it. Returns None when this is not a symbol-shaped query or
        no cache exists — the caller then falls back to the bounded disk scan.

        The SQL `symbols` table answers first when the index exists; the in-memory
        graph scan stays as the fallback for caches without the index DB.
        """
        if not re.fullmatch(r"[A-Za-z_$][\w$]{2,}", query or ""):
            return None
        sql_matches = cls._symbol_rows_sql(
            query, root_dir, scope, max_results, per_file, mode="identifier"
        )
        if sql_matches is not None:
            return sql_matches or None
        if graph is None:
            return None
        matches = cls._symbol_scan(
            graph, query, scope, max_results, per_file, mode="identifier"
        )
        return matches or None

    @classmethod
    def _symbol_rows_sql(
        cls,
        query: str,
        root_dir: str,
        scope: str,
        max_results: int,
        per_file: int,
        kind: Optional[str] = None,
        mode: str = "auto",
    ) -> Optional[List[Dict[str, Any]]]:
        """Symbol matches from the `symbols` table; None when no index DB exists."""
        try:
            from tokensafe.context_index import ContextIndex, index_db_path
            db_path = index_db_path(root_dir)
            if not os.path.isfile(db_path):
                return None
            index = ContextIndex(root_dir, db_path=db_path)
            rows = index.find_symbols(
                query, limit=max(200, max_results * 8), kind=kind, mode=mode
            )
            stats = index.file_stats({str(row.get("file") or "") for row in rows})
        except Exception:
            return None
        per_file_cap = cls._resolve_per_file(per_file, max_results)
        counts: Dict[str, int] = {}
        matches: List[Dict[str, Any]] = []
        for row in rows:
            rel = str(row.get("file") or "")
            if not rel or not cls.is_match_file(os.path.basename(rel), rel, scope):
                continue
            if len(matches) >= max_results:
                break
            seen = counts.get(rel, 0)
            if seen >= per_file_cap:
                continue
            line = cls._current_declaration_line(
                root_dir, rel, int(row.get("line_start") or 0), str(row.get("name") or ""),
                str(row.get("signature") or ""), stats.get(rel),
            )
            if line is None:
                continue
            counts[rel] = seen + 1
            text = f"{row.get('kind') or 'symbol'} {row.get('name') or ''}".strip()
            signature = row.get("signature")
            if signature:
                text += f" — {signature}"
            if len(text) > 100:
                text = text[:97] + "..."
            matches.append({"file": rel, "line": line, "text": text})
        return matches

    @classmethod
    def _symbol_scan(
        cls,
        graph,
        query: str,
        scope: str,
        max_results: int,
        per_file: int,
        mode: str = "identifier",
        kind: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """In-memory symbol lookup, used when the SQL index is unavailable."""
        q = query.lower()
        suffix_ok = any(ch.isupper() for ch in query) or "_" in query
        want_kind = str(kind or "").strip().lower()
        hits = []
        for sym in graph.symbols.values():
            name = sym.name.lower()
            if mode == "identifier":
                if name == q:
                    rank = 0
                elif suffix_ok and name.endswith(q):
                    rank = 1
                else:
                    continue
            else:
                if name == q:
                    rank = 0
                elif name.startswith(q):
                    rank = 2
                elif suffix_ok and name.endswith(q):
                    rank = 3
                elif q in name:
                    rank = 4
                else:
                    continue
            if want_kind and str(getattr(sym, "kind", "") or "").lower() != want_kind:
                continue
            if not cls.is_match_file(os.path.basename(sym.file_path), sym.file_path, scope):
                continue
            hits.append((rank, sym))
        if not hits:
            return []
        hits.sort(key=lambda item: (item[0], item[1].file_path, item[1].line_start))
        per_file_cap = cls._resolve_per_file(per_file, max_results)
        per_file_counts: Dict[str, int] = {}
        matches: List[Dict[str, Any]] = []
        for _, sym in hits:
            if len(matches) >= max_results:
                break
            seen = per_file_counts.get(sym.file_path, 0)
            if seen >= per_file_cap:
                continue
            line = cls._current_declaration_line(
                graph.root_dir, sym.file_path, sym.line_start, sym.name, sym.signature,
                graph.file_stats.get(sym.file_path),
            )
            if line is None:
                continue
            per_file_counts[sym.file_path] = seen + 1
            text = f"{sym.kind} {sym.name}"
            if sym.signature:
                text += f" — {sym.signature}"
            if len(text) > 100:
                text = text[:97] + "..."
            matches.append({"file": sym.file_path, "line": line, "text": text})
        return matches

    @classmethod
    def symbol_search(
        cls,
        query: str,
        project_path: Optional[str] = None,
        scope: str = "all",
        max_results: int = 25,
        per_file: int = 0,
        kind: Optional[str] = None,
        graph_boost: bool = True,
    ) -> Dict[str, Any]:
        """Explicit symbol search over the `symbols` table (mode='symbol')."""
        query = str(query or "").strip()
        if not query:
            return {
                "success": False,
                "error": "Query string cannot be empty",
                "matches": [],
                "total_matches": 0,
                "markdown": "No search query provided."
            }
        root_dir = os.path.abspath(project_path or os.getcwd())
        if not os.path.isdir(root_dir):
            return {
                "success": False,
                "error": f"Invalid project path: {root_dir}",
                "matches": [],
                "total_matches": 0,
                "markdown": f"Invalid project path: {root_dir}"
            }
        scope = (scope or "all").lower().strip()
        if max_results is None or isinstance(max_results, bool):
            max_results = 25
        else:
            try:
                max_results = min(100, max(1, int(max_results)))
            except (TypeError, ValueError):
                max_results = 25
        kind_filter = str(kind).strip() if kind not in (None, "") else None

        matches = cls._symbol_rows_sql(
            query, root_dir, scope, max_results, per_file, kind=kind_filter, mode="auto"
        )
        source = "symbol_index"
        if matches is None:
            graph = cls._graph_symbol_index(root_dir)
            if graph is not None:
                matches = cls._symbol_scan(
                    graph, query, scope, max_results, per_file, mode="auto", kind=kind_filter
                )
            else:
                matches = []
        matches = cls._apply_symbol_boost(matches, root_dir, graph_boost)

        graph = cls._graph_symbol_index(root_dir)
        indexed = 0
        age: Optional[float] = None
        if graph is not None:
            try:
                indexed = len(set(graph.file_stats) | set(graph.file_symbols))
            except Exception:
                indexed = 0
            if getattr(graph, "last_scanned", 0):
                age = max(0.0, time.time() - float(graph.last_scanned))
        try:
            ttl = float(os.environ.get("TOKENSAFE_GRAPH_TTL", "60.0"))
        except ValueError:
            ttl = 60.0
        stale = bool(age is not None and age > ttl)
        stopped = "index_stale" if stale else "index_only"
        hit_files = {m["file"] for m in matches}
        markdown = cls._render_markdown(
            query, matches, indexed or len(hit_files), False, max_results,
            hit_files=hit_files, scope=scope, root_dir=root_dir,
            total_files=indexed or len(hit_files),
            stopped_reason=stopped,
            coverage_complete=False,
            coverage_source=source,
        )
        if not matches:
            markdown += f"\n_No symbol matched '{query}' in the index."
        if indexed:
            age_note = f", index age {int(age)}s" if age is not None else ""
            if stale:
                age_note += " — stale, refresh with any graph tool"
            markdown += f"\n_Answered from the symbol table ({indexed} indexed files{age_note})._"
        return {
            "success": True,
            "query": query,
            "scope": scope,
            "source": source,
            "path_is_file": False,
            "files_matched": len(hit_files),
            "scanned_files": indexed or len(hit_files),
            "total_files": indexed or len(hit_files),
            "total_matches": len(matches),
            "overflow_matches": 0,
            "per_file_cap": cls._resolve_per_file(per_file, max_results),
            "timed_out": False,
            "partial": False,
            "truncated": len(matches) >= max_results,
            "index_age_s": None if age is None else round(age, 3),
            "stale": stale,
            "coverage": {
                "complete": False,
                "stopped_reason": stopped,
                "source": source,
                "index_only": True,
                "indexed_files": indexed,
                "index_age_s": None if age is None else round(age, 3),
                "stale": stale,
            },
            "matches": matches,
            "graph_boosted": bool(graph_boost and cls._hub_scores(root_dir)),
            "markdown": markdown,
        }

    @classmethod
    def _apply_symbol_boost(
        cls, matches: List[Dict[str, Any]], root_dir: str, graph_boost: bool
    ) -> List[Dict[str, Any]]:
        """Stable reorder of symbol matches by graph hub centrality (item 3)."""
        if not matches or not graph_boost:
            return matches
        hubs = cls._hub_scores(root_dir)
        if not hubs:
            return matches
        indexed = list(enumerate(matches))
        indexed.sort(key=lambda pair: (-hubs.get(str(pair[1].get("file") or ""), 0.0), pair[0]))
        return [m for _, m in indexed]

    @classmethod
    def _hub_scores(cls, root_dir: str) -> Dict[str, float]:
        """Cache-only file hub scores; {} when the graph cache is absent."""
        try:
            from tokensafe.graph_engine import GraphEngine
            graph = GraphEngine.get_cached(root_dir)
            if graph is None:
                return {}
            getter = getattr(graph, "get_hub_scores", None)
            return getter() if callable(getter) else {}
        except Exception:
            return {}

    @classmethod
    def _boost_text_candidates(
        cls, candidates: List[Dict[str, Any]], hubs: Dict[str, float]
    ) -> List[Dict[str, Any]]:
        """Rank-fusion reorder: 0.75 * normalized BM25 position + 0.25 * hub score."""
        total = len(candidates)
        if total <= 1:
            return candidates

        def _score(pair: Tuple[int, Dict[str, Any]]) -> Tuple[float, int]:
            idx, row = pair
            bm25_pos = 1.0 - (idx / (total - 1))
            hub = hubs.get(str(row.get("file") or ""), 0.0)
            return (0.75 * bm25_pos + 0.25 * hub, -idx)

        ranked = sorted(enumerate(candidates), key=_score, reverse=True)
        return [row for _, row in ranked]

    @classmethod
    def search(
        cls,
        query: str,
        project_path: Optional[str] = None,
        scope: str = "all",
        max_results: int = 25,
        case_sensitive: bool = False,
        use_regex: Optional[bool] = None,
        per_file: int = 0,
        target_file: Optional[str] = None,
        timeout_seconds: float = 4.0,
        mode: Optional[str] = None,
        kind: Optional[str] = None,
        graph_boost: bool = True,
    ) -> Dict[str, Any]:
        """Executes a bounded code/config search.

        `timeout_seconds` is the budget for the *whole* call, not per stage: the
        gitignore probe, the text walk, the symbol lookup and the optional regex
        retry all draw from it. Before this, one call could spend 4 s on git,
        4 s on the walk and 1.5 s on the coverage count, and the MCP transport
        cut it at 8 s with no answer at all.
        """
        started = time.monotonic()

        def _left() -> float:
            return max(0.0, timeout_seconds - (time.monotonic() - started))

        if not query or not query.strip():
            return {
                "success": False,
                "error": "Query string cannot be empty",
                "matches": [],
                "total_matches": 0,
                "markdown": "No search query provided."
            }

        root_dir = os.path.abspath(project_path or os.getcwd())
        system_roots = {"/", "/Users", "/home", "/root", os.path.expanduser("~")}
        if root_dir in system_roots:
            return {
                "success": False,
                "error": f"Refusing to search system root or home directory ({root_dir}). Please provide an explicit project directory.",
                "matches": [],
                "total_matches": 0,
                "markdown": f"Search aborted: '{root_dir}' is a system root. Please specify an explicit project directory path."
            }

        if not os.path.isdir(root_dir):
            return {
                "success": False,
                "error": f"Invalid project path: {root_dir}",
                "matches": [],
                "total_matches": 0,
                "markdown": f"Invalid project path: {root_dir}"
            }

        query = query.strip()
        scope = (scope or "all").lower().strip()
        if any(ch in scope for ch in "*?[{"):
            # A malformed glob matches nothing; "0 matches, complete" would hide it.
            try:
                validate_glob(scope)
            except GlobPatternError as exc:
                return {
                    "success": False,
                    "error": f"Invalid glob: {exc}",
                    "matches": [],
                    "total_matches": 0,
                    "markdown": f"Invalid glob: {exc}",
                }
        # use_regex=None (omitted) -> auto-detect; explicit False forces literal, True forces regex
        auto_regex = use_regex is None and cls._looks_like_regex(query)
        regex_mode = bool(use_regex) if use_regex is not None else auto_regex
        if max_results is None or isinstance(max_results, bool):
            max_results = 25
        else:
            try:
                max_results = min(100, max(1, int(max_results)))
            except (TypeError, ValueError):
                max_results = 25

        if str(mode or "").strip().lower() == "symbol":
            return cls.symbol_search(
                query, project_path=root_dir, scope=scope, max_results=max_results,
                per_file=per_file, kind=kind, graph_boost=graph_boost,
            )

        # Compile search pattern
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            if regex_mode:
                pattern = regex_guard.compile_guarded(query, flags, _left())
            else:
                pattern = re.compile(re.escape(query), flags)
        except Exception as e:
            if regex_mode and use_regex is None:
                # Malformed auto-detected regex: degrade to literal instead of failing
                regex_mode = False
                auto_regex = False
                pattern = re.compile(re.escape(query), flags)
            else:
                return {
                    "success": False,
                    "error": f"Invalid regex pattern: {str(e)}",
                    "matches": [],
                    "total_matches": 0,
                    "markdown": f"Regex compilation error: {str(e)}"
                }

        try:
            res = cls._dispatch(
                query, root_dir, scope, pattern, regex_mode, auto_regex,
                case_sensitive, max_results, per_file, target_file,
                timeout_seconds=max(0.5, _left()),
                graph_boost=graph_boost,
            )
        finally:
            regex_guard.close(pattern)
        # A literal pass that found nothing for a pattern written in regex
        # syntax ('A|B', '\bfoo', 'a.*b') almost always meant the regex: retry
        # once as regex and label it, instead of a silent "0 matches". An
        # explicit use_regex=False keeps its literal contract and gets a hint.
        if (
            not regex_mode
            and res.get("success", True)
            and not res.get("total_matches")
            and not res.get("partial")
            and cls.looks_like_intended_regex(query)
        ):
            if use_regex is False:
                res["markdown"] = (
                    str(res.get("markdown") or "")
                    + f"\n_0 matches for literal '{query}'; pass use_regex=true "
                    "(mode='regex') for alternation/regex syntax._"
                )
                return res
            if _left() < 1.0:
                # No budget left for a second pass: report the literal answer
                # instead of overrunning the transport and returning nothing.
                res["markdown"] = (
                    str(res.get("markdown") or "")
                    + f"\n_0 matches for literal '{query}'; the time budget ended "
                    "before the regex retry — re-run with mode='regex'._"
                )
                return res
            retry_pattern = regex_guard.compile_guarded(query, flags, _left())
            try:
                retry = cls._dispatch(
                    query, root_dir, scope, retry_pattern, True, False,
                    case_sensitive, max_results, per_file, target_file,
                    timeout_seconds=max(0.5, _left()),
                    graph_boost=graph_boost,
                )
            finally:
                regex_guard.close(retry_pattern)
            if retry.get("partial") and not retry.get("total_matches"):
                res["partial"] = True
                res["markdown"] = (
                    str(res.get("markdown") or "")
                    + f"\n_0 matches for literal '{query}'; the regex retry did not finish._\n"
                    + str(retry.get("regex_note") or "")
                ).rstrip()
                return res
            if retry.get("success", True) and retry.get("total_matches"):
                retry["retried_as_regex"] = True
                retry["markdown"] = (
                    f"_[auto-retried as regex: literal '{query}' had 0 matches]_\n"
                    + str(retry.get("markdown") or "")
                )
                return retry
            res["markdown"] = (
                str(res.get("markdown") or "")
                + f"\n_0 matches for '{query}' as literal and as regex._"
            )
        return res

    @classmethod
    def looks_like_intended_regex(cls, query: str) -> bool:
        """True when a literal query is written in obvious regex syntax and
        compiles: an unescaped '|', a backslash class/escape (\\b, \\d, \\(, \\.),
        or a quantified dot ('.*', '.+'). Used only after a literal pass found
        nothing, so a literal that genuinely occurs is never reinterpreted."""
        if not query or not _REGEX_SYNTAX_HINT.search(query):
            return False
        try:
            re.compile(query)
        except re.error:
            return False
        return True

    @classmethod
    def _dispatch(
        cls,
        query: str,
        root_dir: str,
        scope: str,
        pattern: Any,
        regex_mode: bool,
        auto_regex: bool,
        case_sensitive: bool,
        max_results: int,
        per_file: int,
        target_file: Optional[str],
        timeout_seconds: float = 4.0,
        graph_boost: bool = True,
    ) -> Dict[str, Any]:
        """Runs one compiled pattern: single file, symbol index + text, or text."""
        # `path` pointing at a file must search that file, never its parent
        # directory: the old dirname fallback returned sibling hits as if they
        # matched the requested file.
        if target_file:
            return cls._search_single_file(
                query=query,
                target_file=os.path.abspath(target_file),
                root_dir=root_dir,
                scope=scope,
                pattern=pattern,
                regex_mode=regex_mode,
                auto_regex=auto_regex,
                max_results=max_results,
                per_file=per_file,
                timeout_seconds=timeout_seconds,
            )

        # Identifier queries are lookups: ask the AST index before the text
        # corpus, so a graph written moments ago cannot be shadowed by an FTS
        # generation that is a scan behind. The declaration leads the answer,
        # but usages and string mentions still follow it (see _merge_symbol_text).
        symbol_result = None
        if not regex_mode and not case_sensitive:
            symbol_result = cls._symbol_lookup(query, root_dir, scope, max_results, per_file, graph_boost=graph_boost)
        if symbol_result is None:
            return cls._text_search(
                query, root_dir, scope, pattern, regex_mode, auto_regex,
                case_sensitive, max_results, per_file,
                timeout_seconds=timeout_seconds,
                graph_boost=graph_boost,
            )
        if len(symbol_result["matches"]) >= max_results:
            return symbol_result
        # The declaration already answers the lookup, so the text pass gets a
        # slice of what is left, not a fresh 2.5 s on top of it.
        text_result = cls._text_search(
            query, root_dir, scope, pattern, regex_mode, auto_regex,
            case_sensitive, max_results, per_file,
            timeout_seconds=max(0.5, timeout_seconds * 0.6),
            graph_boost=graph_boost,
        )
        return cls._merge_symbol_text(symbol_result, text_result, root_dir, scope, max_results, per_file)

    @classmethod
    def _text_search(
        cls,
        query: str,
        root_dir: str,
        scope: str,
        pattern: Any,
        regex_mode: bool,
        auto_regex: bool,
        case_sensitive: bool,
        max_results: int,
        per_file: int,
        timeout_seconds: float = 4.0,
        graph_boost: bool = True,
    ) -> Dict[str, Any]:
        """Plain-text answer: the FTS trigram index first, then the bounded disk walk."""
        path_like = cls._looks_like_path_query(query)
        word_index: Any = None
        # Fast-path: SQLite FTS5 trigram BM25 search for plain case-insensitive queries
        if not regex_mode and not case_sensitive and len(query) >= 3 and not any(c in query for c in "*?[]{}()^$+\\|"):
            try:
                from tokensafe.fts_index import CodeFTSIndex
                fts = CodeFTSIndex(root_dir)
                # An index that cannot be brought up to date (never built, a
                # branch switch, a locked database) leaves the answer to the disk.
                fresh = fts.refresh()
                if fresh and " " in query:
                    word_index = fts
                path_rels = cls._fts_path_hits(fts, query, scope, max_results) if fresh else []
                fts_results = fts.search(
                    query, limit=min(1000, max(max_results * 8, 100)), loose=False
                ) if fresh else []
                per_file_cap = cls._resolve_per_file(per_file, max_results)
                per_file_counts: Dict[str, int] = {}
                overflow: Dict[str, int] = {}
                # A filename query leads with its path hits; those occupy the
                # first per-file slot so the cap still bounds what one file costs.
                include_paths = path_like and bool(path_rels)
                if include_paths:
                    for rel in path_rels[:max_results]:
                        per_file_counts[rel] = per_file_counts.get(rel, 0) + 1
                content_matches: List[Dict[str, Any]] = []
                candidates = [
                    r for r in fts_results
                    if cls.is_match_file(os.path.basename(r["file"]), r["file"], scope)
                ]
                hubs = cls._hub_scores(root_dir) if graph_boost else {}
                if hubs and candidates:
                    candidates = cls._boost_text_candidates(candidates, hubs)
                for r in candidates:
                    f_rel = r["file"]
                    if len(content_matches) >= max_results:
                        break
                    seen = per_file_counts.get(f_rel, 0)
                    if seen >= per_file_cap:
                        overflow[f_rel] = overflow.get(f_rel, 0) + 1
                        continue
                    clean_line = cls._clip(str(r.get("content") or ""), pattern)
                    per_file_counts[f_rel] = seen + 1
                    content_matches.append({
                        "file": f_rel,
                        "line": r["line"],
                        "text": clean_line
                    })
                # A bare filename that has no content mentions still answers
                # from the path index instead of falling through to a 0-hit walk.
                if not include_paths and path_rels and not content_matches:
                    include_paths = True
                fts_matches: List[Dict[str, Any]] = []
                fts_hit_files = set()
                if include_paths:
                    for rel in path_rels[:max_results]:
                        fts_matches.append({
                            "file": rel,
                            "line": 1,
                            "text": "file path match",
                            "path_match": True,
                        })
                        fts_hit_files.add(rel)
                room = max_results - len(fts_matches)
                for m in content_matches[:max(room, 0)]:
                    fts_matches.append(m)
                    fts_hit_files.add(m["file"])
                dropped = content_matches[max(room, 0):]
                for m in dropped:
                    overflow[m["file"]] = overflow.get(m["file"], 0) + 1
                if fts_matches:
                    try:
                        indexed_count = int(fts.indexed_file_count() or 0)
                    except Exception:
                        indexed_count = 0
                    coverage_files = indexed_count or len(fts_hit_files)
                    return {
                        "success": True,
                        "query": query,
                        "scope": scope,
                        "source": "fts_trigram",
                        "path_is_file": False,
                        "graph_boosted": bool(hubs),
                        "files_matched": len(fts_hit_files),
                        "scanned_files": coverage_files,
                        "total_files": coverage_files,
                        "total_matches": len(fts_matches),
                        "overflow_matches": sum(overflow.values()),
                        "overflow_by_file": dict(overflow),
                        "per_file_cap": per_file_cap,
                        "timed_out": False,
                        "partial": False,
                        "truncated": len(fts_matches) >= max_results,
                        "coverage": {
                            "complete": False,
                            "stopped_reason": "index_only",
                            "source": "fts_trigram",
                            "index_only": True,
                            "indexed_files": indexed_count,
                        },
                        "matches": fts_matches,
                        "markdown": cls._render_markdown(
                            query, fts_matches, coverage_files, False, max_results,
                            hit_files=fts_hit_files, scope=scope, root_dir=root_dir,
                            overflow=overflow, per_file_cap=per_file_cap,
                            total_files=coverage_files,
                            stopped_reason="index_only",
                            coverage_complete=False,
                            coverage_source="fts_trigram",
                        ),
                    }
            except Exception as _ts_exc:
                _ts_record_swallowed('scoped_search', _ts_exc)  # Seamless fallback to disk scan

        # Identifiers were answered from the AST symbol index before the text
        # corpus; prose that found no declaration continues to the disk walk.

        matches: List[Dict[str, Any]] = []
        path_matches: List[Dict[str, Any]] = []
        seen_path_rels = set()
        oversized: List[str] = []  # matching files too large to scan; reported, never silent
        long_lines: List[str] = []  # files with lines a regex was not run on
        skipped_dirs: List[str] = []
        total_scanned_files = 0
        hit_files = set()
        per_file_cap = cls._resolve_per_file(per_file, max_results)
        per_file_counts: Dict[str, int] = {}
        overflow: Dict[str, int] = {}
        start_time = time.monotonic()
        max_scanned_files = 2500
        timed_out = False
        regex_note = ""
        stopped_reason = "complete"
        # `git ls-files` used to add a silent 4 s on top of the scan budget;
        # it now shares the call's budget and is skipped when little is left.
        ignored_paths = (
            cls._gitignored(root_dir, timeout=min(1.0, timeout_seconds))
            if timeout_seconds >= 0.8 else set()
        )

        for dirpath, dirnames, filenames in os.walk(root_dir):
            check_cancelled()  # cooperative: stops a cancelled/timed-out tools/call
            if time.monotonic() - start_time > timeout_seconds:
                timed_out = True
                stopped_reason = "time_budget"
                break
            if total_scanned_files >= max_scanned_files:
                stopped_reason = "file_budget"
                break

            # Prune ignored directories in-place (allow safe dot-config dirs like .github/.claude)
            _in_claude = os.path.basename(dirpath) == ".claude"
            rel_dir = os.path.relpath(dirpath, root_dir).replace("\\", "/")
            prefix = "" if rel_dir == "." else rel_dir + "/"
            if ignored_paths:
                dirnames[:] = [d for d in dirnames if prefix + d not in ignored_paths]
            skipped_dirs.extend(prefix + d + "/" for d in sorted(dirnames) if d in _AMBIGUOUS_IGNORED_DIRS)
            dirnames[:] = [
                d for d in sorted(dirnames)
                if d not in IGNORED_DIRS
                and (not d.startswith(".") or d in ALLOWED_DOT_DIRS)
                and not (_in_claude and d == "worktrees")
            ]

            manifest_priority = {"package.json", "pyproject.toml", "cargo.toml", "go.mod"}
            for fname in sorted(filenames, key=lambda s: (0 if s.lower() in manifest_priority else 1, s.lower())):
                if time.monotonic() - start_time > timeout_seconds:
                    timed_out = True
                    stopped_reason = "time_budget"
                    break
                if total_scanned_files >= max_scanned_files:
                    stopped_reason = "file_budget"
                    break
                full_path = os.path.join(dirpath, fname)
                rel_path = os.path.relpath(full_path, root_dir).replace("\\", "/")

                if not cls.is_match_file(fname, rel_path, scope):
                    continue
                if ignored_paths and cls._is_gitignored(rel_path, ignored_paths):
                    continue
                try:
                    path_hit = rel_path not in seen_path_rels and pattern.search(rel_path)
                except regex_guard.RegexStopped as stopped:
                    timed_out, stopped_reason = True, "time_budget"
                    regex_note = regex_guard.stopped_note(stopped, rel_path)
                    break
                if path_hit:
                    seen_path_rels.add(rel_path)
                    path_matches.append({
                        "file": rel_path,
                        "line": 1,
                        "text": "file path match",
                        "path_match": True,
                    })

                # Skip non-regular files (FIFOs/pipes/devices), >1MB files, and binary files (NUL byte probe)
                try:
                    st = os.stat(full_path)
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    if st.st_size > 1024 * 1024:
                        oversized.append(rel_path)
                        continue
                    with open(full_path, "rb") as bf:
                        if b"\x00" in bf.read(2048):
                            continue
                except OSError:
                    continue

                total_scanned_files += 1

                try:
                    with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                        lines = f.readlines()
                        regex_guard.prefetch(pattern, [ln for ln in lines if len(ln) <= _LONG_LINE_CHARS])
                        for line_idx, line in enumerate(lines, 1):
                            # Every 512 lines: a cancelled call and an expired
                            # budget both stop here. pattern.search() itself is
                            # not interruptible, so the check has to surround it.
                            if line_idx % 512 == 0:
                                check_cancelled()
                                if time.monotonic() - start_time > timeout_seconds:
                                    timed_out = True
                                    stopped_reason = "time_budget"
                                    break
                            if regex_mode and len(line) > _LONG_LINE_CHARS:
                                if rel_path not in long_lines:
                                    long_lines.append(rel_path)
                                continue
                            if pattern.search(line):
                                clean_line = cls._clip(line, pattern)
                                seen_in_file = per_file_counts.get(rel_path, 0)
                                if seen_in_file >= per_file_cap:
                                    overflow[rel_path] = overflow.get(rel_path, 0) + 1
                                    continue
                                per_file_counts[rel_path] = seen_in_file + 1
                                matches.append({
                                    "file": rel_path,
                                    "line": line_idx,
                                    "text": clean_line
                                })
                                hit_files.add(rel_path)

                                if len(matches) >= max_results:
                                    stopped_reason = "max_results"
                                    break
                except regex_guard.RegexStopped as stopped:
                    timed_out, stopped_reason = True, "time_budget"
                    regex_note = regex_guard.stopped_note(stopped, rel_path)
                    break
                except Exception as _ts_exc:
                    _ts_record_swallowed('scoped_search', _ts_exc)
                    continue

                if stopped_reason == "time_budget" or len(matches) >= max_results:
                    if len(matches) >= max_results and stopped_reason == "complete":
                        stopped_reason = "max_results"
                    break
            if stopped_reason != "complete":
                break

        # A result cap or a search budget stops the walk before the tree ends;
        # count the remaining candidates with a name-only pass so coverage says
        # "240/1,940" instead of presenting 240 as the whole repository.
        if stopped_reason == "complete":
            total_candidate_files: Optional[int] = total_scanned_files
            coverage_complete = True
        else:
            remaining = timeout_seconds - (time.monotonic() - start_time)
            if remaining < 0.5:
                # Second walk over the whole tree: on a spent budget it only
                # buys another overrun. Say "unknown" instead of paying for it.
                total_candidate_files, counted = None, False
            else:
                total_candidate_files, counted = cls._count_candidate_files(
                    root_dir, scope, budget_s=min(1.5, remaining)
                )
            coverage_complete = counted
        partial = stopped_reason in ("file_budget", "time_budget")
        coverage_complete = (not partial) and coverage_complete
        truncated = stopped_reason == "max_results"

        # A query shaped like a file name leads with the files whose path it
        # names; a bare path match also rescues a query with zero content hits.
        include_paths = bool(path_matches) and (path_like or not matches)
        if include_paths:
            if path_like:
                combined = list(path_matches[:max_results])
                merged_counts = {m["file"]: 1 for m in combined}
                for m in matches:
                    if len(combined) >= max_results:
                        overflow[m["file"]] = overflow.get(m["file"], 0) + 1
                        continue
                    if merged_counts.get(m["file"], 0) >= per_file_cap:
                        overflow[m["file"]] = overflow.get(m["file"], 0) + 1
                        continue
                    merged_counts[m["file"]] = merged_counts.get(m["file"], 0) + 1
                    combined.append(m)
                matches = combined
            else:
                matches = list(path_matches[:max_results])
            hit_files.update(m["file"] for m in matches)
            if len(matches) >= max_results:
                truncated = True

        # No line has the phrase: lines holding every word of it are still worth
        # showing, as long as they are not presented as the phrase itself.
        loose_note = ""
        if not matches and word_index is not None:
            for row in word_index.search(query, limit=max_results * 4):
                rel = str(row["file"]).replace("\\", "/")
                if len(matches) >= max_results:
                    break
                if per_file_counts.get(rel, 0) >= per_file_cap or not cls.is_match_file(os.path.basename(rel), rel, scope):
                    continue
                per_file_counts[rel] = per_file_counts.get(rel, 0) + 1
                matches.append({"file": rel, "line": row["line"], "text": cls._clip(str(row["content"]), pattern)})
                hit_files.add(rel)
            if matches:
                loose_note = "_No line contains the exact phrase; these lines contain all of its words._\n"

        markdown = loose_note + cls._render_markdown(
            query,
            matches,
            total_scanned_files,
            timed_out,
            max_results,
            hit_files=hit_files,
            scope=scope,
            root_dir=root_dir,
            auto_regex=auto_regex,
            regex_mode=regex_mode,
            timeout_seconds=timeout_seconds,
            max_scanned_files=max_scanned_files,
            overflow=overflow,
            per_file_cap=per_file_cap,
            total_files=total_candidate_files,
            stopped_reason=stopped_reason,
            coverage_complete=coverage_complete,
            skipped_note="large files not searched" if oversized else "",
        )
        if regex_note:
            markdown += "\n" + regex_note
        if long_lines:
            markdown += cls._long_line_note(long_lines)
        if skipped_dirs and not matches:
            named = ", ".join(f"`{name}`" for name in skipped_dirs[:6])
            more = f" and {len(skipped_dirs) - 6} more" if len(skipped_dirs) > 6 else ""
            markdown += f"\n_Folders skipped by default: {named}{more}. Pass one as `path` to search it._"
        if oversized:
            named = ", ".join(f"`{name}`" for name in oversized[:5])
            more = f" and {len(oversized) - 5} more" if len(oversized) > 5 else ""
            markdown += f"\n_Not searched (over 1 MB): {named}{more}. Search one directly with `path`._"

        if partial and not matches:
            markdown += (
                "\n_Scan stopped at its safety budget, so coverage was partial: the match may live "
                "in a file that was not reached. Narrow 'path'/'project_path' for an exhaustive scan._"
            )
            if re.fullmatch(r"[A-Za-z_$][\w$]{2,}", query or ""):
                markdown += (
                    f"\n_Declaration lookup: `oumv(action='index', query='{query}')` searches the complete "
                    "AST symbol index instead of the bounded disk walk._"
                )

        return {
            "success": True,
            "query": query,
            "scope": scope,
            "source": "disk_scan",
            "path_is_file": False,
            "total_matches": len(matches),
            "overflow_matches": sum(overflow.values()),
            "overflow_by_file": dict(overflow),
            "per_file_cap": per_file_cap,
            "files_matched": len(hit_files),
            "scanned_files": total_scanned_files,
            "total_files": total_candidate_files,
            "timed_out": timed_out,
            "partial": partial,
            "regex_note": regex_note,
            "truncated": truncated,
            "coverage": {
                "complete": coverage_complete and not oversized and not long_lines,
                "skipped_large_files": oversized[:20],
                "stopped_reason": stopped_reason,
                "source": "disk_scan",
                "file_budget": max_scanned_files,
                "time_budget_seconds": timeout_seconds,
            },
            "matches": matches,
            "markdown": markdown,
        }

    @classmethod
    def _merge_symbol_text(
        cls,
        symbol_result: Dict[str, Any],
        text_result: Dict[str, Any],
        root_dir: str,
        scope: str,
        max_results: int,
        per_file: int,
    ) -> Dict[str, Any]:
        """Declarations first, then the remaining plain-text matches.

        A found declaration used to hide every usage and string mention. Now the
        text hits follow it: hits on a declaration line are dropped (they would
        repeat it), and the rest share max_results and the per-file cap with
        the declarations. Keeps `source` = graph_symbol_index for callers.
        """
        def _key(rel: str, line: Any) -> Tuple[str, int]:
            path = rel if os.path.isabs(rel) else os.path.join(root_dir, rel)
            try:
                line_no = int(line or 0)
            except (TypeError, ValueError):
                line_no = 0
            return os.path.normcase(os.path.normpath(path)), line_no

        def _posix(path: str) -> str:
            return str(path or "").replace("\\", "/")

        per_file_cap = cls._resolve_per_file(per_file, max_results)
        decls = [dict(m, file=_posix(m.get("file", "")), declaration=True) for m in symbol_result.get("matches") or []]
        decl_lines = {_key(m["file"], m.get("line")) for m in decls}
        counts: Dict[str, int] = {}
        for m in decls:
            fkey = _key(m["file"], 0)[0]
            counts[fkey] = counts.get(fkey, 0) + 1

        merged: List[Dict[str, Any]] = list(decls)
        overflow: Dict[str, int] = {}
        for _of, _oc in (text_result.get("overflow_by_file") or {}).items():
            _op = _posix(_of)
            overflow[_op] = overflow.get(_op, 0) + _oc
        dropped = 0
        for m in text_result.get("matches") or []:
            m_norm = dict(m, file=_posix(m.get("file", "")))
            key = _key(m_norm["file"], m_norm.get("line"))
            if key in decl_lines:
                continue
            if len(merged) >= max_results:
                dropped += 1
                continue
            seen = counts.get(key[0], 0)
            if seen >= per_file_cap:
                overflow[m_norm["file"]] = overflow.get(m_norm["file"], 0) + 1
                continue
            counts[key[0]] = seen + 1
            merged.append(m_norm)

        text_source = str(text_result.get("source") or "disk_scan")
        text_cov = text_result.get("coverage") or {}
        hit_files = {m["file"] for m in merged}
        n_text = len(merged) - len(decls)
        coverage = dict(symbol_result.get("coverage") or {})
        coverage["index_only"] = text_source != "disk_scan"
        coverage["text"] = {
            "source": text_source,
            "complete": bool(text_cov.get("complete")),
            "stopped_reason": text_cov.get("stopped_reason"),
            "scanned_files": text_result.get("scanned_files"),
            "total_files": text_result.get("total_files"),
        }

        scanned = int(text_result.get("scanned_files") or 0)
        total_files = text_result.get("total_files")
        markdown = cls._render_markdown(
            symbol_result.get("query", ""), merged, scanned,
            bool(text_result.get("timed_out")), max_results,
            hit_files=hit_files, scope=scope, root_dir=root_dir,
            overflow=overflow, per_file_cap=per_file_cap,
            total_files=total_files,
            stopped_reason=str(text_cov.get("stopped_reason") or "complete"),
            coverage_complete=bool(text_cov.get("complete")),
            coverage_source="graph_symbol_index" if text_source != "disk_scan" else "graph_symbol_index+disk_scan",
        )
        indexed = int(coverage.get("indexed_files") or 0)
        age = symbol_result.get("index_age_s")
        age_note = f", index age {int(age)}s" if age is not None else ""
        if symbol_result.get("stale"):
            age_note += " — stale, refresh with any graph tool"
        markdown += (
            f"\n_{len(decls)} declaration(s) first, from the AST symbol index"
            f"{f' ({indexed} indexed files{age_note})' if indexed else ''}; "
            f"then {n_text} text match(es)._"
        )

        result = dict(symbol_result)
        result.update({
            "matches": merged,
            "total_matches": len(merged),
            "declaration_matches": len(decls),
            "text_matches": n_text,
            "text_source": text_source,
            "files_matched": len(hit_files),
            "scanned_files": scanned or symbol_result.get("scanned_files"),
            "total_files": total_files if total_files is not None else symbol_result.get("total_files"),
            "overflow_matches": sum(overflow.values()),
            "overflow_by_file": overflow,
            "per_file_cap": per_file_cap,
            "timed_out": bool(text_result.get("timed_out")),
            "partial": bool(text_result.get("partial")),
            "truncated": len(merged) >= max_results or bool(dropped) or bool(text_result.get("truncated")),
            "coverage": coverage,
            "markdown": markdown,
        })
        return result

    @classmethod
    def _search_single_file(
        cls,
        query: str,
        target_file: str,
        root_dir: str,
        scope: str,
        pattern: Any,
        regex_mode: bool,
        auto_regex: bool,
        max_results: int,
        per_file: int,
        timeout_seconds: float = 4.0,
    ) -> Dict[str, Any]:
        """Searches exactly the requested file, never its parent directory."""
        if not os.path.isfile(target_file):
            return {
                "success": False,
                "error": f"target file not found: {target_file}",
                "matches": [],
                "total_matches": 0,
                "markdown": f"Target file not found: {target_file}",
            }
        rel = os.path.relpath(target_file, root_dir).replace("\\", "/")
        per_file_cap = cls._resolve_per_file(per_file, max_results)
        matches: List[Dict[str, Any]] = []
        overflow = 0
        long_lines = 0
        lines_read = 0
        started = time.monotonic()
        timed_out = False
        regex_note = ""
        try:
            # The tree walk skips files over 1 MiB and tells the caller to name
            # one directly, so this path has to accept them; the time budget
            # bounds the work and the cap bounds memory for one-line files.
            cap_mib = _SINGLE_FILE_MAX_BYTES // (1024 * 1024)
            if os.path.getsize(target_file) > _SINGLE_FILE_MAX_BYTES:
                return {
                    "success": False,
                    "error": f"target file is over the {cap_mib} MiB search cap: {target_file}",
                    "matches": [],
                    "total_matches": 0,
                    "markdown": f"Target file too large to search (over {cap_mib} MiB): {target_file}",
                }
            with open(target_file, "r", encoding="utf-8", errors="replace") as f:
                for line_idx, line in enumerate(cls._prefetched(f, pattern), 1):
                    if line_idx % 512 == 0:
                        check_cancelled()
                        if time.monotonic() - started > timeout_seconds:
                            timed_out = True
                            break
                    lines_read = line_idx
                    if regex_mode and len(line) > _LONG_LINE_CHARS:
                        long_lines += 1
                        continue
                    if not pattern.search(line):
                        continue
                    if len(matches) >= max_results:
                        overflow += 1
                        continue
                    matches.append({"file": rel, "line": line_idx, "text": cls._clip(line, pattern)})
        except regex_guard.RegexStopped as stopped:
            timed_out = True
            regex_note = regex_guard.stopped_note(stopped, f"{rel}:{lines_read + 1}")
        except OSError as e:
            return {
                "success": False,
                "error": f"cannot read target file: {e}",
                "matches": [],
                "total_matches": 0,
                "markdown": f"Cannot read target file: {e}",
            }
        stopped_reason = "time_budget" if timed_out else ("max_results" if overflow else "complete")
        markdown = cls._render_markdown(
            query, matches, 1, timed_out, max_results,
            hit_files={rel} if matches else set(), scope=scope, root_dir=root_dir,
            auto_regex=auto_regex, regex_mode=regex_mode,
            overflow={rel: overflow} if overflow else None,
            per_file_cap=per_file_cap,
            total_files=1,
            stopped_reason=stopped_reason,
            coverage_complete=not timed_out,
            coverage_source="file_scan",
            path_is_file=True,
            query_path=rel,
            lines_read=lines_read,
        )
        if regex_note:
            markdown += "\n" + regex_note
        if long_lines:
            markdown += cls._long_line_note([rel])
        return {
            "success": True,
            "query": query,
            "scope": scope,
            "source": "file_scan",
            "path_is_file": True,
            "path_file": rel,
            "files_matched": 1 if matches else 0,
            "scanned_files": 1,
            "total_files": 1,
            "total_matches": len(matches),
            "overflow_matches": overflow,
            "per_file_cap": per_file_cap,
            "timed_out": timed_out,
            "partial": timed_out,
            "regex_note": regex_note,
            "truncated": bool(overflow),
            "coverage": {
                "complete": not timed_out and not long_lines,
                "stopped_reason": stopped_reason,
                "source": "file_scan",
                "file": rel,
            },
            "matches": matches,
            "markdown": markdown,
        }

    @staticmethod
    def _prefetched(lines: Iterable[str], pattern: Any) -> Iterator[str]:
        """The same lines, matched in blocks when the pattern runs in its own process."""
        source = iter(lines)
        while True:
            block = list(itertools.islice(source, 2000))
            if not block:
                return
            regex_guard.prefetch(pattern, [ln for ln in block if len(ln) <= _LONG_LINE_CHARS])
            yield from block

    @staticmethod
    def _long_line_note(files: List[str]) -> str:
        named = ", ".join(f"`{name}`" for name in files[:5])
        more = f" and {len(files) - 5} more" if len(files) > 5 else ""
        return (
            f"\n_Lines over {_LONG_LINE_CHARS:,} characters were not checked against the regex in "
            f"{named}{more}; a literal query (use_regex=false) covers them._"
        )

    @classmethod
    def _count_candidate_files(cls, root_dir: str, scope: str, budget_s: float = 1.5) -> Tuple[Optional[int], bool]:
        """Name-only walk that counts the files the scan would consider.

        Runs only when the search stopped early, so coverage can say
        "scanned 240/1,940" instead of presenting 240 as the whole repo.
        Returns (count, complete); count is None when the budget cut the walk.
        """
        start = time.monotonic()
        count = 0
        ignored = cls._gitignored(root_dir, timeout=min(1.0, budget_s))
        for dirpath, dirnames, filenames in os.walk(root_dir):
            if time.monotonic() - start > budget_s:
                return None, False
            _in_claude = os.path.basename(dirpath) == ".claude"
            rel_dir = os.path.relpath(dirpath, root_dir).replace("\\", "/")
            prefix = "" if rel_dir == "." else rel_dir + "/"
            dirnames[:] = [
                d for d in sorted(dirnames)
                if d not in IGNORED_DIRS and prefix + d not in ignored
                and (not d.startswith(".") or d in ALLOWED_DOT_DIRS)
                and not (_in_claude and d == "worktrees")
            ]
            for fname in sorted(filenames):
                if time.monotonic() - start > budget_s:
                    return None, False
                full_path = os.path.join(dirpath, fname)
                rel_path = os.path.relpath(full_path, root_dir).replace("\\", "/")
                if rel_path in ignored or not cls.is_match_file(fname, rel_path, scope):
                    continue
                try:
                    st = os.stat(full_path)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_size > 1024 * 1024:
                    continue
                count += 1
        return count, True

    @classmethod
    def _render_markdown(
        cls,
        query: str,
        matches: List[Dict[str, Any]],
        total_scanned_files: int,
        timed_out: bool,
        max_results: int,
        hit_files: Optional[set] = None,
        scope: str = "all",
        root_dir: str = "",
        auto_regex: bool = False,
        regex_mode: bool = False,
        timeout_seconds: float = 4.0,
        max_scanned_files: int = 2500,
        overflow: Optional[Dict[str, int]] = None,
        per_file_cap: int = 0,
        total_files: Optional[int] = None,
        stopped_reason: str = "complete",
        coverage_complete: bool = True,
        coverage_source: str = "disk_scan",
        path_is_file: bool = False,
        query_path: str = "",
        skipped_note: str = "",
        lines_read: int = 0,
    ) -> str:
        """Generates compact bounded Markdown output for both FTS5 and disk search paths.

        Hits are grouped per file: the path is printed once per file instead of on
        every line, which keeps a 20-hit query near 1 KB instead of 2 KB.
        """
        if hit_files is None:
            hit_files = {m["file"] for m in matches if "file" in m}
        overflow = overflow or {}
        display_root = os.path.basename(root_dir) or root_dir or "."
        mode_suffix = ", auto-regex" if auto_regex and regex_mode else ""
        more_hidden = sum(overflow.values())
        count_label = f"{len(matches)} match{'es' if len(matches) != 1 else ''}"
        if more_hidden:
            # A walk that stopped early has only counted the files it reached.
            at_least = "+" if stopped_reason in ("max_results", "file_budget", "time_budget") and not path_is_file else ""
            count_label = f"{len(matches)} shown, {more_hidden}{at_least} more"
        if path_is_file:
            target_label = f"file: `{query_path}`"
        else:
            target_label = f"dir: `{display_root}`"
        lines = [
            f"### TokenSafe Scoped Search: '{query}' ({count_label} in {len(hit_files)} file{'s' if len(hit_files) != 1 else ''}, {target_label}, scope: {scope}{mode_suffix})"
        ]
        # Put the coverage warning BEFORE the hits: a partial scan can miss the
        # one file the agent needs, and the old tail-only note was easy to read
        # past (the 2,500-file budget cut a large monorepo search in half).
        if not path_is_file and (
            timed_out or total_scanned_files >= max_scanned_files or not coverage_complete
        ) and not (
            stopped_reason == "index_only"
            and total_files is not None
            and total_scanned_files == total_files
        ):
            total_label = f"{total_files:,}" if total_files is not None else "unknown"
            reason = stopped_reason or (
                "file_budget" if total_scanned_files >= max_scanned_files
                else "time_budget" if timed_out else "partial"
            )
            lines.append(
                f"_⚠️ Partial scan: {total_scanned_files:,}/{total_label} files ({reason}). "
                f"Re-run with a narrower `project_path` before concluding._"
            )
        if not matches:
            where = f"file `{query_path}`" if path_is_file else f"{total_scanned_files} scanned files in `{root_dir}`"
            lines.append(f"_No matches found in {where}._")
            if auto_regex and regex_mode:
                lines.append("_Auto-regex mode found nothing; pass use_regex=false to force a literal search._")
        else:
            by_file: Dict[str, List[Dict[str, Any]]] = {}
            for m in matches:
                by_file.setdefault(m.get("file", ""), []).append(m)
            multi_file = len(by_file) > 1
            for fpath, file_matches in by_file.items():
                if multi_file:
                    lines.append(f"**{fpath}**")
                for m in file_matches:
                    if m.get("path_match"):
                        if multi_file:
                            lines.append("  - file path match")
                        else:
                            lines.append(f"- `{fpath}` (file path match)")
                        continue
                    txt = m.get("text") if "text" in m else m.get("content", "")
                    if multi_file:
                        lines.append(f"  - L{m['line']}: `{txt}`")
                    else:
                        lines.append(f"- `{fpath}:{m['line']}`: `{txt}`")
                hidden = overflow.get(fpath, 0)
                if hidden:
                    lines.append(f"  … +{hidden} more in this file")
            if any(m.get("path_match") for m in matches):
                lines.append("_Path match: open the file with `smart_read_file(path=...)` or pass it as `path` with a content query._")

        if len(matches) >= max_results:
            lines.append(f"_Results capped at {max_results} matches._")
        elif more_hidden:
            lines.append(f"_Kept at most {per_file_cap} hits per file; raise `per_file` for every occurrence._")
        elif timed_out:
            lines.append(f"_Search bounded at {timeout_seconds}s safety limit ({total_scanned_files} files scanned). Narrow 'project_path' for exhaustive scan._")
        elif total_scanned_files >= max_scanned_files:
            lines.append(f"_Scan bounded at {max_scanned_files} files limit. Narrow 'project_path' if needed._")

        source_suffix = "" if coverage_source == "disk_scan" else f" · source: {coverage_source}"
        if path_is_file and timed_out:
            lines.append(
                f"_coverage: file `{query_path}`, PARTIAL: time budget ended at line {lines_read:,}; "
                "later lines were not searched._"
            )
        elif path_is_file:
            lines.append(f"_coverage: file `{query_path}`, complete._")
        elif total_files is None:
            lines.append(
                f"_coverage: scanned {total_scanned_files:,} files, total unknown "
                f"({stopped_reason}){source_suffix}._"
            )
        elif coverage_complete and stopped_reason == "max_results" and total_scanned_files < total_files:
            lines.append(
                f"_coverage: stopped at the result cap; scanned {total_scanned_files:,}/"
                f"{total_files:,} files ({total_files - total_scanned_files:,} not scanned){source_suffix}._"
            )
        elif coverage_complete:
            state = skipped_note or "complete"
            lines.append(f"_coverage: scanned {total_scanned_files:,}/{total_files:,} files, {state}{source_suffix}._")
        else:
            label = "index-only" if stopped_reason == "index_only" else "partial"
            lines.append(
                f"_coverage: scanned {total_scanned_files:,}/{total_files:,} files, "
                f"{label}: {stopped_reason}{source_suffix}._"
            )
        if coverage_source in ("fts_trigram", "graph_symbol_index"):
            lines[-1] = lines[-1][:-2] + (
                ". Index-only answer: .html/.css/.txt and files over 512 KB are not in it; "
                "`use_regex=true` scans the disk._"
            )

        return "\n".join(lines)
