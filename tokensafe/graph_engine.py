"""
TokenSafe Graph Engine: Dependency-Aware Graph Analysis & Skeletonization.
Builds a zero-LLM deterministic code graph for Python, TypeScript/JavaScript, Go,
Rust, Java, C#, C/C++, PHP, Kotlin, Ruby, and Swift.

Uses the optional Tree-sitter backend when available (`tokensafe.treesitter_backend`)
and falls back seamlessly to the Python standard library `ast` and `BraceLexer`
state-machine parsers with zero extra required runtime dependencies.

Powers:
1. Graph-Guided Skeletonization (target + 1-hop full/signature, 0-hop isolated).
2. God Nodes Detection (architectural hubs via import- & call-aware centrality).
3. API Surface Map Generation (tokensafe-out/API_SURFACE.md).
4. Incremental `(mtime, size)` scanning & optional persistent disk cache.
"""

import ast
import bisect
import copy
import glob
import hashlib
import json
import os
import posixpath
import re
import sqlite3
import stat
import threading
import time
from contextlib import contextmanager
from typing import Dict, Set, List, Optional, Tuple, Any

from tokensafe.call_context import check_cancelled
from tokensafe.paths import resolve_data_dir
from tokensafe.context_index import ContextIndex, index_db_path, legacy_graph_db_path
from tokensafe.globmatch import GlobPatternError, compile_patterns, matches_any, split_negations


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

IGNORED_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "dist", "build", "venv", ".venv",
    "__pycache__", ".idea", ".vscode", "data", "coverage", ".pytest_cache",
    "Library", "Applications", "Pictures", "Movies", "Music", "Downloads",
    ".cache", ".npm", ".bun", ".rustup", ".cargo", ".local", ".system_generated",
    "target", "tokensafe-out",
}

SUPPORTED_EXTS = {
    ".py", ".ts", ".js", ".tsx", ".jsx", ".mjs", ".cjs", ".mts", ".cts",
    ".go", ".rs", ".java", ".cs",
    ".c", ".cpp", ".cc", ".cxx", ".h", ".hpp",
    ".php", ".kt", ".kts", ".swift", ".rb",
}

_SKIP_CALLS = {
    "if", "else", "for", "while", "do", "switch", "case", "catch", "try",
    "return", "throw", "yield", "await", "sizeof", "typeof", "instanceof",
    "new", "delete", "import", "export", "require", "print", "len", "str",
    "int", "float", "bool", "list", "dict", "set", "tuple", "range",
    "div", "span", "button", "input", "label", "form", "svg", "path",
    "true", "false", "null", "undefined", "None", "True", "False",
}

# v8: JS/TS extraction learned dynamic `import('./X')`, `React.lazy(() => import(...))`
# and literal `import.meta.glob` patterns; v7 caches have neither edge nor glob set.
# v9: Python `from X import name` submodule candidates in file_imports and
# decorator-inclusive symbol ranges; v8 rows of unchanged files lack both.
_CACHE_SCHEMA_VERSION = 9

_STATIC_ASSET_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp",
    ".css", ".scss", ".sass", ".less",
    ".woff", ".woff2", ".ttf", ".eot",
    ".map", ".pdf", ".mp4", ".mp3",
}

# Build output that happens to share a source extension: Vite/webpack bundles
# (`index-otG6xuvO.js`), minified copies, and webview asset trees
# (`android/app/src/main/assets/public/assets/`). Indexing them made L1 report
# frontend.action calls from a compiled bundle instead of the source that produced it.
_BUNDLE_HASH_RE = re.compile(r"^[^/]+-[A-Za-z0-9_-]{8,}\.(?:m?js|cjs|css)$")
# Capacitor/Cordova copy the built web app into the native project; nothing under
# that tree is source. Elsewhere (web `public/`) only hash-named bundles are output.
_GENERATED_ASSET_PARTS = ("android/app/src/main/assets",)

# Directory snapshots and tool output trees: they hold copies of code, not the
# live code, so indexing them doubles the graph and every L1 answer.
_SNAPSHOT_DIRS = {"backups", "graphify-out", "oumv-debug-logs"}


def _is_generated_asset(rel_path: str, filename: str) -> bool:
    """True for compiled/minified artifacts that only look like source files."""
    lower = filename.lower()
    if lower.endswith((".min.js", ".min.css", ".bundle.js", ".chunk.js")):
        return True
    normalized = "/" + rel_path.replace("\\", "/")
    if any(part in normalized for part in _GENERATED_ASSET_PARTS):
        return True
    if not _BUNDLE_HASH_RE.match(filename):
        return False
    return "/public/assets/" in normalized or "/dist/assets/" in normalized


def _balanced_call_args(text: str, open_paren_idx: int) -> str:
    """Text between `(` and its matching `)` (string literals aware)."""
    depth = 0
    quote = ""
    i = open_paren_idx
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ("'", '"', "`"):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_paren_idx + 1:i]
        i += 1
    return text[open_paren_idx + 1:]


def _glob_pattern_to_rel(root_dir: str, src_dir: str, pattern: str) -> str:
    """Resolves a Vite file-relative glob to a repo-relative pattern."""
    p = str(pattern or "").replace("\\", "/").strip()
    if p.startswith("/"):
        return p.lstrip("/")
    base = os.path.join(root_dir, src_dir) if src_dir else root_dir
    joined = os.path.normpath(os.path.join(base, p))
    return os.path.relpath(joined, root_dir).replace("\\", "/")


def _repo_rel_join(base_rel_dir: str, spec: str) -> Optional[str]:
    """Joins a repo-relative directory and a relative specifier.

    Returns None when the result climbs above the repository root: `../../x`
    from a shallow file used to be normalised to `x` and linked to an unrelated
    in-repo file.
    """
    joined = posixpath.normpath(posixpath.join(base_rel_dir or ".", spec.replace("\\", "/")))
    if joined == ".." or joined.startswith("../") or joined.startswith("/"):
        return None
    return "" if joined == "." else joined


def _abs_to_repo_rel(root_dir: str, abs_path: str) -> Optional[str]:
    """Repo-relative form of an absolute path, or None when it lies outside the root."""
    rel = os.path.relpath(os.path.normpath(abs_path), root_dir).replace("\\", "/")
    if rel == ".." or rel.startswith("../") or os.path.isabs(rel):
        return None
    return "" if rel == "." else rel


_JS_TS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
_TS_SOURCE_EXTS = (".ts", ".tsx", ".mts", ".cts")
# TS ESM imports name the emitted file (`./foo.js`) while the source is `foo.ts`.
_JS_TO_TS_SOURCE = {
    ".js": (".ts", ".tsx"),
    ".jsx": (".tsx",),
    ".mjs": (".mts",),
    ".cjs": (".cts",),
}


def _js_ts_candidates(base: str, prefer_ts_source: bool) -> List[str]:
    """Files a JS/TS module specifier (already joined to a repo path) may name."""
    stem, ext = posixpath.splitext(base)
    mapped = [stem + e for e in _JS_TO_TS_SOURCE.get(ext.lower(), ())]
    head = (mapped + [base]) if prefer_ts_source else ([base] + mapped)
    prefix = f"{base}/" if base else ""
    return head + [base + e for e in _JS_TS_EXTS] + [
        f"{prefix}index{e}" for e in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".mts", ".cts")
    ]


_JSONC_COMMENT_RE = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.DOTALL)
_JSONC_TRAILING_COMMA_RE = re.compile(r'"(?:\\.|[^"\\])*"|,(\s*[}\]])')


def _parse_jsonc(text: str) -> Any:
    """json.loads for tsconfig/jsconfig: tolerates comments and trailing commas."""
    text = text.lstrip("\ufeff")
    no_comments = _JSONC_COMMENT_RE.sub(lambda m: m.group(0) if m.group(0).startswith('"') else "", text)
    cleaned = _JSONC_TRAILING_COMMA_RE.sub(
        lambda m: m.group(0) if m.group(0).startswith('"') else m.group(1), no_comments
    )
    return json.loads(cleaned)


class _TsPathResolver:
    """Resolves bare TS/JS specifiers through `compilerOptions.paths`/`baseUrl`.

    The nearest `tsconfig.json` (or `jsconfig.json`) above the importing file wins,
    following relative `extends` and, for solution-style configs, `references`.
    With no config at all, the common `@/` -> `src/` alias is assumed when the
    repository has a `src/` directory.
    """

    _CONFIG_NAMES = ("tsconfig.json", "jsconfig.json")

    def __init__(self, root_dir: str):
        self.root = os.path.abspath(root_dir)
        self._dir_config: Dict[str, Optional[str]] = {}
        self._options: Dict[str, Dict[str, Any]] = {}
        self._has_src = os.path.isdir(os.path.join(self.root, "src"))

    def _config_path(self, rel_dir: str) -> Optional[str]:
        if rel_dir in self._dir_config:
            return self._dir_config[rel_dir]
        found: Optional[str] = None
        abs_dir = os.path.join(self.root, rel_dir) if rel_dir else self.root
        for name in self._CONFIG_NAMES:
            cand = os.path.join(abs_dir, name)
            if os.path.isfile(cand):
                found = cand
                break
        if found is None and rel_dir:
            found = self._config_path(posixpath.dirname(rel_dir))
        self._dir_config[rel_dir] = found
        return found

    @staticmethod
    def _extends_path(cfg_dir: str, spec: str) -> Optional[str]:
        if not isinstance(spec, str) or not spec.strip():
            return None
        spec = spec.strip()
        if not (spec.startswith(".") or os.path.isabs(spec)):
            # `extends: "@tsconfig/node20/tsconfig.json"`: a package specifier is a
            # module lookup, not a repo path.
            return _TsPathResolver._package_extends_path(cfg_dir, spec)
        path = os.path.normpath(os.path.join(cfg_dir, spec))
        if os.path.isdir(path):
            path = os.path.join(path, "tsconfig.json")
        elif not os.path.isfile(path) and not path.endswith(".json"):
            path += ".json"
        return path if os.path.isfile(path) else None

    @staticmethod
    def _package_extends_path(cfg_dir: str, spec: str) -> Optional[str]:
        """A bare `extends` specifier, resolved the way TypeScript resolves it.

        The specifier is a module: `<pkg>/<path>` inside a `node_modules`, or
        `<pkg>/tsconfig.json` when it carries no path, or `<pkg>.json` beside the
        package directory. Walking up from the config is what makes a monorepo
        package inherit the root's toolchain config — the usual reason these
        shared configs exist at all — and the package-based form used to be
        dropped silently, which lost every alias the parent declared.
        """
        parts = spec.split("/")
        pkg_len = 2 if spec.startswith("@") else 1
        if len(parts) < pkg_len or not all(parts[:pkg_len]):
            return None
        package = "/".join(parts[:pkg_len])
        sub = "/".join(parts[pkg_len:])
        directory = os.path.abspath(cfg_dir)
        while True:
            node_modules = os.path.join(directory, "node_modules")
            candidates = []
            if sub:
                candidates.append(os.path.join(node_modules, package, sub))
            else:
                candidates.append(os.path.join(node_modules, package, "tsconfig.json"))
                candidates.append(os.path.normpath(os.path.join(node_modules, package)) + ".json")
            for candidate in candidates:
                if os.path.isdir(candidate):
                    candidate = os.path.join(candidate, "tsconfig.json")
                elif not candidate.endswith(".json") and os.path.isfile(candidate + ".json"):
                    candidate += ".json"
                if os.path.isfile(candidate):
                    return candidate
            parent = os.path.dirname(directory)
            if parent == directory:
                return None
            directory = parent

    @staticmethod
    def _match_path_pattern(pattern: str, spec: str) -> Optional[List[str]]:
        """The parts a `paths` pattern captures from `spec`, or None on no match.

        TypeScript documents one `*` per pattern, but configs built for bundlers
        use several (`@app/*/ui/*`); a pattern we cannot match is an alias the
        build honours and the graph does not. Parts are matched left to right,
        earliest first — the single-star case therefore answers exactly what it
        did before.
        """
        if "*" not in pattern:
            return [] if pattern == spec else None
        segments = pattern.split("*")
        captured: List[str] = []
        cursor = 0
        first = segments[0]
        if first:
            if not spec.startswith(first):
                return None
            cursor = len(first)
        last_index = len(segments) - 1
        for index in range(1, len(segments)):
            segment = segments[index]
            if index == last_index:
                if segment:
                    if len(spec) - cursor < len(segment) or not spec.endswith(segment):
                        return None
                    captured.append(spec[cursor:len(spec) - len(segment)])
                else:
                    captured.append(spec[cursor:])
                cursor = len(spec)
                break
            found = spec.find(segment, cursor) if segment else cursor
            if found < 0:
                return None
            captured.append(spec[cursor:found])
            cursor = found + len(segment)
        if cursor != len(spec):
            return None
        return captured

    @staticmethod
    def _apply_stars(target: str, captured: List[str]) -> str:
        """Fill the target's stars with the captured parts, in order.

        A target with fewer stars than the pattern reuses the first capture, and
        a target with more leaves the extras empty: both are what TypeScript
        does, and both are better than emitting a literal `*` into a path.
        """
        if "*" not in target:
            return target
        chunks = target.split("*")
        out: List[str] = []
        for index, chunk in enumerate(chunks):
            out.append(chunk)
            if index < len(chunks) - 1:
                out.append(captured[index] if index < len(captured) else "")
        return "".join(out)

    def _load(
        self,
        cfg_path: str,
        depth: int = 0,
        follow_refs: bool = True,
        anchor_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Merged compilerOptions for a config, following `extends`.

        `anchor_dir` is where aliases declared in *this* config resolve from. It
        is set when the config was reached through a package specifier: a shared
        config lives in node_modules and cannot name files of the project that
        inherits it, so its `paths` are anchored at the repository root — the
        only frame in which they can refer to real sources.
        """
        key = f"{cfg_path}|{int(follow_refs)}|{anchor_dir or ''}"
        if key in self._options:
            return self._options[key]
        self._options[key] = {}  # cycle guard
        result: Dict[str, Any] = {}
        try:
            with open(cfg_path, "r", encoding="utf-8", errors="replace") as fh:
                data = _parse_jsonc(fh.read())
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            cfg_dir = os.path.dirname(cfg_path)
            anchors_at = anchor_dir or cfg_dir
            parents = data.get("extends")
            if depth < 8:
                for parent in (parents if isinstance(parents, list) else [parents]):
                    parent_path = self._extends_path(cfg_dir, parent) if parent else None
                    if parent_path:
                        from_package = not str(parent).strip().startswith((".", "/"))
                        result.update(self._load(
                            parent_path,
                            depth + 1,
                            follow_refs=False,
                            # A chain that already lives in a package stays
                            # anchored to the repo; a plain relative parent
                            # keeps its own directory.
                            anchor_dir=self.root if (from_package or anchor_dir) else None,
                        ))
            co = data.get("compilerOptions")
            if isinstance(co, dict):
                if isinstance(co.get("baseUrl"), str):
                    result["baseUrl"] = os.path.normpath(os.path.join(anchors_at, co["baseUrl"]))
                if isinstance(co.get("paths"), dict):
                    result["paths"] = co["paths"]
                    result["paths_dir"] = anchors_at
            if "paths" in result:
                # `paths` resolve against the effective baseUrl, else the config
                # that declared them.
                result["paths_base"] = result.get("baseUrl") or result["paths_dir"]
            refs = data.get("references")
            if follow_refs and "paths" not in result and isinstance(refs, list) and depth < 8:
                # Solution-style root config (Vite templates): aliases live in a
                # referenced tsconfig.app.json.
                for ref in refs:
                    ref_spec = ref.get("path") if isinstance(ref, dict) else None
                    ref_path = self._extends_path(cfg_dir, ref_spec) if ref_spec else None
                    if not ref_path:
                        continue
                    ref_opts = self._load(ref_path, depth + 1, follow_refs=False)
                    if "paths" in ref_opts:
                        for name in ("paths", "paths_dir", "paths_base"):
                            result[name] = ref_opts[name]
                        break
        self._options[key] = result
        return result

    def _to_rel(self, abs_path: str) -> Optional[str]:
        return _abs_to_repo_rel(self.root, abs_path)

    def bases(self, rel_dir: str, spec: str) -> List[str]:
        """Repo-relative base paths a bare specifier may refer to (most specific first)."""
        cfg = self._config_path(rel_dir)
        if cfg is None:
            if spec.startswith("@/") and self._has_src:
                rel = _repo_rel_join("src", spec[2:])
                return [rel] if rel else []
            return []
        opts = self._load(cfg)
        out: List[str] = []
        paths = opts.get("paths")
        if isinstance(paths, dict):
            paths_base = opts.get("paths_base") or os.path.dirname(cfg)
            best_targets: Optional[List[Any]] = None
            best_captured: List[str] = []
            best_prefix_len = -1
            for pattern, targets in paths.items():
                if not isinstance(pattern, str) or not isinstance(targets, list):
                    continue
                captured = self._match_path_pattern(pattern, spec)
                if captured is None:
                    continue
                if "*" not in pattern:
                    # An exact pattern wins outright; stars only compete among
                    # themselves, on literal prefix length, as TypeScript does.
                    best_targets, best_captured, best_prefix_len = targets, [], 10 ** 6
                    continue
                prefix_len = len(pattern.split("*")[0])
                if prefix_len > best_prefix_len:
                    best_targets = targets
                    best_captured = captured
                    best_prefix_len = prefix_len
            for target in best_targets or []:
                if not isinstance(target, str):
                    continue
                filled = self._apply_stars(target, best_captured)
                rel = self._to_rel(os.path.join(paths_base, filled))
                if rel is not None:
                    out.append(rel)
        base_url = opts.get("baseUrl")
        if base_url and not out:
            rel = self._to_rel(os.path.join(base_url, spec))
            if rel is not None:
                out.append(rel)
        return out


_PY_FROM_IMPORT_RE = re.compile(
    r"^[ \t]*from[ \t]+(\.+[\w.]*|[A-Za-z_][\w.]*)[ \t]+import[ \t]+(\([^)]*\)|(?:[^\n\\#;]|\\\n)+)",
    re.MULTILINE,
)


def _py_submodule_candidate(module: str, name: str) -> str:
    """`from <module> import <name>` may import the submodule `<module>.<name>`."""
    return f"{module}{name}" if module.endswith(".") else f"{module}.{name}"


def _python_from_import_candidates(code: str) -> Set[str]:
    """Submodule candidates of every `from X import a, b` (text scan, any backend)."""
    out: Set[str] = set()
    for m in _PY_FROM_IMPORT_RE.finditer(code):
        module = m.group(1)
        names = re.sub(r"#[^\n]*", "", m.group(2)).replace("\\\n", " ").strip("()")
        for part in names.split(","):
            tokens = part.split()
            name = tokens[0] if tokens else ""
            if name != "*" and re.fullmatch(r"[A-Za-z_]\w*", name or ""):
                out.add(_py_submodule_candidate(module, name))
    return out


_DECORATOR_EXTS = {".py"} | set(_JS_TS_EXTS)
_DECORATOR_NAME_RE = re.compile(r"@\s*[A-Za-z_$][\w$]*(?:\s*\.\s*[A-Za-z_$][\w$]*)*")
_DECORATOR_ATTR_RE = re.compile(r"\s*\.\s*[A-Za-z_$][\w$]*")
_LINE_STRING_RE = re.compile(r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`(?:\\.|[^`\\\n])*`')


def _strip_line_noise(line: str, ext: str) -> str:
    """One source line with string literals emptied and the trailing comment dropped."""
    s = _LINE_STRING_RE.sub('""', line)
    marker = "#" if ext == ".py" else "//"
    return s.split(marker, 1)[0]


def _bracket_delta(text: str) -> int:
    return sum(text.count(c) for c in "([{") - sum(text.count(c) for c in ")]}")


def _match_bracket(text: str, open_idx: int) -> int:
    depth = 0
    for i in range(open_idx, len(text)):
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _is_decorator_block(text: str) -> bool:
    """True when `text` is nothing but one or more decorators (`@a.b(...)` ...)."""
    i, n, seen = 0, len(text), False
    while i < n:
        if text[i].isspace():
            i += 1
            continue
        m = _DECORATOR_NAME_RE.match(text, i)
        if not m:
            return False
        i, seen = m.end(), True
        while True:
            j = i
            while j < n and text[j] in " \t":
                j += 1
            if j < n and text[j] in "([":
                end = _match_bracket(text, j)
                if end < 0:
                    return False
                i = end + 1
                attr = _DECORATOR_ATTR_RE.match(text, i)
                if attr:
                    i = attr.end()
                continue
            break
    return seen


def _decorated_start(lines: List[str], start: int, ext: str, max_lookback: int = 200) -> int:
    """1-based first line of the decorators attached to the declaration at `start`.

    Only a contiguous run of pure decorator lines counts (comment-only lines may
    sit between them); a decorated *property* such as `@Input() name: string;`
    above a method is not part of that method.
    """
    best = start
    j = start - 2  # 0-based index of the line above the current start
    floor = max(0, start - 1 - max_lookback)
    pending_delta = 0  # bracket balance of the lines between j and best
    while j >= floor:
        raw = lines[j]
        cleaned = _strip_line_noise(raw, ext).strip()
        if not cleaned:
            if raw.strip() or pending_delta < 0:
                j -= 1  # comment-only line, or blank line inside decorator arguments
                continue
            break
        pending_delta += _bracket_delta(cleaned)
        if cleaned.startswith("@"):
            block = "\n".join(_strip_line_noise(l, ext) for l in lines[j:best - 1])
            if pending_delta != 0 or not _is_decorator_block(block):
                break
            best = j + 1
            pending_delta = 0
        elif pending_delta >= 0:
            break  # not inside a multi-line decorator argument list
        j -= 1
    return best


_BACKEND_ROUTE_PATTERNS = [
    # (regex, default_method). Group 1 is always the route literal; the declaring
    # receiver (if any) is read back from the match text with _RECEIVER_RE.
    # Python: @app.get("/users"), @router.post('/login'), @bp.route('/data')
    (re.compile(r'@(?:app|router|api|bp)\.(?:get|post|put|delete|patch|route)\(\s*["\']([^"\']+)["\']', re.IGNORECASE), None),
    # JS/TS: app.get("/users", ...), router.post('/login', ...)
    (re.compile(r'(?<!@)\b(?:app|router|server|fastify)\.(?:get|post|put|delete|patch)\(\s*["\']([^"\']+)["\']', re.IGNORECASE), None),
    # Named routers: usersRouter.get("/users", ...), wheelRoutes.post("/spin", ...).
    # The suffix carries the intent, so a bare `axios.get("/x")` stays a client call.
    (re.compile(r'\b[A-Za-z_$][\w$]*(?:Router|Routes|App|Server)\.(?:get|post|put|delete|patch)\(\s*[`"\'](/[^`"\'?#]*)'), None),
    # Chained builders: Elysia/Fastify `new Elysia().post("/spin", h)` and
    # `router\n  .get("/status", h)`. The verb must be preceded by whitespace or
    # ")" (a chain continuation) and the literal must start with "/", so
    # `axios.get(...)` / `map.get(...)` receivers stay excluded.
    (re.compile(r'(?<![\w$.])\.(?:get|post|put|delete|patch)\(\s*[`"\'](/[^`"\'?#]*)'), None),
    # Java/Kotlin Spring: @GetMapping("/users"), @PostMapping(value = "/login"), @RequestMapping("/api")
    (re.compile(r'@(?:Get|Post|Put|Delete|Patch|Request)Mapping\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']', re.IGNORECASE), None),
    # Go Gin/Echo/Fiber: r.GET("/users", ...), router.POST('/login', ...)
    (re.compile(r'\b(?:r|router|g|e|app)\.(?:GET|POST|PUT|DELETE|PATCH)\(\s*["\']([^"\']+)["\']'), None),
    # Go net/http: http.HandleFunc("/users", ...)
    (re.compile(r'http\.HandleFunc\(\s*["\']([^"\']+)["\']'), None),
    # C# ASP.NET Core: [HttpGet("/users")], [Route("api/users")]
    (re.compile(r'\[(?:Http(?:Get|Post|Put|Delete|Patch)|Route)\(\s*["\']([^"\']+)["\']'), None),
    # PHP Laravel: Route::get('/users', ...), Route::post('/login', ...)
    (re.compile(r'Route::(?:get|post|put|delete|patch)\(\s*["\']([^"\']+)["\']'), None),
]

# Call targets that are language/runtime builtins rather than code this graph
# could resolve: reported as unresolved would drown the real gaps.
_STATIC_FLOW_NOISE = {
    "Boolean", "Number", "String", "Object", "Array", "Date", "Promise", "Map",
    "Set", "JSON", "Math", "Error", "RegExp", "Symbol", "Buffer", "console",
    "process", "require", "setTimeout", "setInterval", "clearTimeout",
    "clearInterval", "requestAnimationFrame", "cancelAnimationFrame",
    "parseInt", "parseFloat", "isNaN", "fetch", "len", "str", "int", "float",
    "list", "dict", "set", "tuple", "range", "print", "open", "super",
    "self", "this", "None", "True", "False",
}

# The object a route is declared on, read from the start of the matched text:
# `app.get(...)` -> "app", `.post(...)` -> None (chained builder).
_RECEIVER_RE = re.compile(r'^\s*([A-Za-z_$][\w$]*)\.')


_FRONTEND_CALL_PATTERNS = [
    # fetch("/api/users") or fetch(`/api/users/${id}`)  (method unknown: depends on init options)
    (re.compile(r'\bfetch\(\s*[`"\']([^`"\'?#]+)'), None),
    # axios.get("/api/users"), api.post(`/api/users/${id}`), client.get, etc.
    (re.compile(r'\b(?:axios|api|client|httpClient|ky)\.(?:get|post|put|delete|patch)\(\s*[`"\']([^`"\'?#]+)'), None),
    # useSWR("/api/users") — semantically always GET
    (re.compile(r'\buseSWR\(\s*[`"\']([^`"\'?#]+)'), "GET"),
    # axios("/api/users")  (method unknown: depends on config)
    (re.compile(r'\baxios\(\s*[`"\']([^`"\'?#]+)'), None),
    # Local HTTP wrappers: request('/wheel/spin') and TypeScript generics
    # (request<SpinWheelResponse>('/wheel/spin', ...)) carrying a literal absolute
    # route were invisible to cross-stack linking. Requiring a leading "/" keeps
    # arg-of-something calls such as request('users') out.
    (re.compile(r'\b(?:request|apiRequest|httpRequest|sendRequest|requestJson|fetchJson)'
                r'(?:\s*<[^<>()]{1,120}>)?\s*\(\s*[`"\'](/[^`"\'?#]*)'), None),
]

# HTTP method extraction from route-declaration / API-call matched text.
# File-level route prefixes declared by the framework constructor, so a route
# literal in that file is not the route clients call: Elysia
# `new Elysia({ prefix: "/wheel" })`, FastAPI/Flask `APIRouter(prefix=...)`,
# `Blueprint(..., url_prefix=...)`, Fastify plugin `{ prefix: "/v1" }`.
_FRAMEWORK_PREFIX_PATTERNS = [
    re.compile(r'\bnew\s+Elysia\s*\([^)]*?\bprefix\s*:\s*[`"\']([^`"\']+)[`"\']'),
    re.compile(r'\b(?:APIRouter|FastAPI|Blueprint|Flask)\s*\([^)]*?\b(?:url_)?prefix\s*=\s*["\']([^"\']+)["\']'),
    re.compile(r'\bregister\s*\(\s*[A-Za-z_$][\w$]*\s*,\s*\{[^}]*?\bprefix\s*:\s*[`"\']([^`"\']+)[`"\']'),
]

# Router mounts: app.use("/wheel", wheelRoutes) / server.register("/v1", routes).
_MOUNT_RE = re.compile(
    r'\b(?:app|server|api|router|fastify|r)\.(?:use|register)\(\s*[`"\'](/[^`"\']*)[`"\']\s*,\s*([A-Za-z_$][\w$]*)'
)

# Where a mounted router identifier comes from: import/require bindings, so the
# mount prefix can be applied to the file that actually declares the routes.
_IMPORT_BINDING_PATTERNS = [
    # import { a, b as c } from "./mod" / import def from "./mod"
    re.compile(r'\bimport\s+(?:\{([^}]*)\}|([A-Za-z_$][\w$]*))\s*from\s*[`"\']([^`"\']+)[`"\']'),
    # const { a, b: c } = require("./mod") / const def = require("./mod")
    re.compile(r'\b(?:const|let|var)\s+(?:\{([^}]*)\}|([A-Za-z_$][\w$]*))\s*=\s*require\(\s*[`"\']([^`"\']+)[`"\']'),
]


def _import_bindings(content: str) -> Dict[str, str]:
    """Maps a local identifier to the module specifier it was imported from."""
    bindings: Dict[str, str] = {}
    for rx in _IMPORT_BINDING_PATTERNS:
        for m in rx.finditer(content):
            names_blob, default_name, module = m.group(1), m.group(2), m.group(3)
            if default_name:
                bindings[default_name] = module
                continue
            for part in (names_blob or "").split(","):
                part = part.strip()
                if not part:
                    continue
                # `a as b` -> local b; `a: b` -> local b
                local = re.split(r'\s+as\s+|:\s*', part)[-1].strip()
                if local:
                    bindings[local] = module
    return bindings


def _join_route(prefix: str, route: str) -> str:
    """Compose a mount/constructor prefix with a declared route, without doubling it."""
    p = (prefix or "").rstrip("/")
    r = route if route.startswith("/") else "/" + route
    if not p or p == "/":
        return r
    if r == p or r.startswith(p + "/"):
        return r
    return p + r


_HTTP_METHOD_ANNOTATION_RE = re.compile(r'(?i)@(get|post|put|delete|patch)mapping\b')
_HTTP_METHOD_BRACKET_RE = re.compile(r'(?i)\[\s*http(get|post|put|delete|patch)\b')
_HTTP_METHOD_CALL_RE = re.compile(r'(?i)(?:\.|::)\s*(get|post|put|delete|patch|head|options)\s*\(')


def _match_http_method(matched_text: str) -> Optional[str]:
    """Extracts the HTTP verb from a matched route-declaration or client-call fragment.

    Searches only the matched fragment (method word always precedes the route string),
    so route segments like `/get-started` never produce a false method.
    """
    if not matched_text:
        return None
    m = _HTTP_METHOD_ANNOTATION_RE.search(matched_text)
    if m:
        return m.group(1).upper()
    m = _HTTP_METHOD_BRACKET_RE.search(matched_text)
    if m:
        return m.group(1).upper()
    m = _HTTP_METHOD_CALL_RE.search(matched_text)
    if m:
        return m.group(1).upper()
    return None

_NEXT_APP_ROUTE_RE = re.compile(r'^(?:src/)?app/(api/.+?)/route\.[a-zA-Z0-9]+$')
_NEXT_PAGES_ROUTE_RE = re.compile(r'^(?:src/)?pages/(api/.+?)\.[a-zA-Z0-9]+$')
_CONTROLLER_PREFIX_RE = re.compile(r'@RequestMapping\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']|\[Route\(\s*["\']([^"\']+)["\']\)', re.IGNORECASE)


def _normalize_route_path(p: str) -> str:
    if not p or not isinstance(p, str):
        return ""
    p = p.strip()
    if not p:
        return ""
    p = re.sub(r'^https?://[^/]+', '', p).strip()
    p = p.split('?')[0].split('#')[0].strip()
    if not p:
        return ""
    if not p.startswith('/'):
        p = '/' + p
    # Replace template expressions ${...} or {param}
    p = re.sub(r'\$?\{[^}]+\}', '*', p)
    # Replace Next.js / bracket params [...param] or [param]
    p = re.sub(r'\[[^]]+\]', '*', p)
    # Replace Express / path params :param
    p = re.sub(r':[a-zA-Z_][a-zA-Z0-9_]*', '*', p)
    # Collapse multiple slashes
    p = re.sub(r'/+', '/', p)
    if len(p) > 1 and p.endswith('/'):
        p = p[:-1]
    _, ext = os.path.splitext(p)
    if ext.lower() in _STATIC_ASSET_EXTS:
        return ""
    if p in ("/", "*", "/*"):
        return ""
    return p


def _is_test_file(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lower()
    base = os.path.basename(norm)
    parts = norm.split("/")
    if any(p in ("test", "tests", "__tests__", "spec", "specs") for p in parts[:-1]):
        return True
    return (
        base.startswith("test_")
        or base.endswith(("_test.py", "_test.go", ".test.ts", ".test.tsx", ".test.js", ".test.jsx", ".spec.ts", ".spec.tsx", ".spec.js"))
    )


def _is_generated_file(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lower()
    base = os.path.basename(norm)
    parts = norm.split("/")
    if any(p in ("generated", "__generated__", ".gen", "gen", "swagger", "openapi") for p in parts[:-1]):
        return True
    if any(p.endswith((".gen", "__generated__")) for p in parts[:-1]):
        return True
    return (
        base.startswith(("swagger", "openapi", "generated"))
        or base.endswith((".swagger.ts", ".swagger.js", ".gen.ts", ".gen.js", ".gen.go", ".pb.go", "_pb2.py"))
        or "swaggerapi" in base
        or "openapi" in base
    )

def _newline_offsets(text: str) -> List[int]:
    """Offsets of every `\\n` in `text`, ascending (for bisect line lookups)."""
    offsets: List[int] = []
    find = text.find
    i = find("\n")
    while i != -1:
        offsets.append(i)
        i = find("\n", i + 1)
    return offsets


def _line_at(offsets: List[int], pos: int) -> int:
    """1-based line of `pos`; equals `text[:pos].count("\\n") + 1`."""
    return bisect.bisect_left(offsets, pos) + 1


def _changed_edge_sources(
    old: Dict[str, Set[str]], new: Dict[str, Set[str]]
) -> Set[str]:
    """Sources whose outgoing edge set differs between two graph versions.

    A missing source and an empty set are equivalent (neither has rows).
    """
    empty: frozenset = frozenset()
    changed = {src for src, tgts in new.items() if tgts != old.get(src, empty)}
    changed.update(src for src in old.keys() - new.keys() if old[src])
    return changed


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

    wrapper.__tokensafe_snapshot__ = True
    return wrapper


class CodeGraph:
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

    @staticmethod
    def _detect_backend() -> str:
        try:
            from tokensafe.treesitter_backend import TreeSitterBackend
            if TreeSitterBackend.is_available():
                return "treesitter"
        except Exception:
            pass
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
            except Exception:
                pass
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
                    except Exception:
                        pass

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
        except Exception:
            # The index is a cache: a failed write must never break the scan.
            pass

    def add_edge(self, source: str, target: str):
        if not source or not target or source == target:
            return
        if source not in self.edges:
            self.edges[source] = set()
        self.edges[source].add(target)

        if target not in self.rev_edges:
            self.rev_edges[target] = set()
        self.rev_edges[target].add(source)

    def _remove_edge(self, source: str, target: str):
        if source in self.edges:
            self.edges[source].discard(target)
        if target in self.rev_edges:
            self.rev_edges[target].discard(source)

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
        return work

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

    def _drop_file(self, rel_path: str) -> None:
        self._purge_file(rel_path)
        self.file_stats.pop(rel_path, None)
        self.file_mtimes.pop(rel_path, None)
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
        shallow = _is_unbounded_root(self.root_dir)
        for dirpath, dirnames, filenames in os.walk(self.root_dir):
            # A cancelled/timed-out tool call stops the crawl here (no-op outside
            # a tools/call); nothing has been published yet.
            check_cancelled()
            if shallow:
                dirnames[:] = []
            dirnames[:] = [
                d for d in dirnames
                if d not in IGNORED_DIRS and d not in _SNAPSHOT_DIRS and not d.startswith(".")
            ]
            for filename in filenames:
                _, ext = os.path.splitext(filename)
                if ext.lower() not in SUPPORTED_EXTS:
                    continue
                full_path = os.path.join(dirpath, filename)
                rel_path = os.path.relpath(full_path, self.root_dir).replace("\\", "/")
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
            sources = self.rev_edges.pop(k, set())
            for s in sources:
                if s in self.edges:
                    self.edges[s].discard(k)

        # File-level node
        file_node = f"file:{rel_path}"
        for t in self.edges.pop(file_node, set()):
            if t in self.rev_edges:
                self.rev_edges[t].discard(file_node)
        for s in self.rev_edges.pop(file_node, set()):
            if s in self.edges:
                self.edges[s].discard(file_node)

    def _index_file(self, full_path: str, rel_path: str):
        """Indexes a single code file using Tree-sitter (if available) or stdlib parsers."""
        self._purge_file(rel_path)
        try:
            st = os.stat(full_path)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 2 * 1024 * 1024:
                return
            with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError:
            return

        file_node = f"file:{rel_path}"
        self.file_symbols[rel_path] = []
        self.file_imports[rel_path] = set()
        self.glob_imports[rel_path] = set()

        _, ext = os.path.splitext(full_path)
        ext = ext.lower()

        try:
            self._index_content(content, rel_path, file_node, ext)
        except Exception:
            # One unparsable file (NUL bytes, pathological nesting, a parser
            # bug) must not abort the scan of the whole repository: keep the
            # file as an empty node and move on.
            self._purge_file(rel_path)
            self.file_symbols[rel_path] = []
            self.file_imports[rel_path] = set()
            self.glob_imports[rel_path] = set()

    def _index_content(self, content: str, rel_path: str, file_node: str, ext: str) -> None:
        if not self._try_index_treesitter(content, rel_path, file_node, ext):
            if ext == ".py":
                self._parse_python(content, rel_path, file_node)
            elif ext == ".rb":
                self._parse_ruby(content, rel_path, file_node)
            elif ext in SUPPORTED_EXTS:
                self._parse_braces(content, rel_path, file_node, ext)
        elif ext == ".py":
            # Tree-sitter reports `from . import utils` as the module `.` only;
            # record the submodule candidates the stdlib parser records too.
            self.file_imports[rel_path].update(_python_from_import_candidates(content))

        if ext in _DECORATOR_EXTS and "@" in content:
            self._extend_decorated_ranges(content, rel_path, ext)

        self._extract_api_routes_and_calls(content, rel_path)

    def _extend_decorated_ranges(self, content: str, rel_path: str, ext: str) -> None:
        """Starts each symbol at its first decorator, so replacing the symbol's
        range (OUMV `mutate`) replaces its decorators instead of duplicating them."""
        lines = content.splitlines()
        for sym_key in self.file_symbols.get(rel_path, []):
            sym = self.symbols.get(sym_key)
            if sym is None or sym.line_start <= 1 or sym.line_start > len(lines):
                continue
            new_start = _decorated_start(lines, sym.line_start, ext)
            if new_start < sym.line_start:
                sym.line_start = new_start

    def _find_enclosing_symbol(self, rel_path: str, line_no: int) -> Optional[str]:
        sym_keys = self.file_symbols.get(rel_path, [])
        if not sym_keys:
            return None
        candidates = []
        for sk in sym_keys:
            s = self.symbols.get(sk)
            if s and s.line_start <= line_no <= s.line_end:
                candidates.append((sk, s))
        if candidates:
            candidates.sort(key=lambda item: (0 if item[1].kind in ("function", "method") else 1, item[1].line_end - item[1].line_start))
            return candidates[0][0]

        for sk in sym_keys:
            s = self.symbols.get(sk)
            if s and 0 <= s.line_start - line_no <= 4:
                return sk
        return None

    def _extract_api_routes_and_calls(self, content: str, rel_path: str) -> None:
        self.file_endpoints[rel_path] = []
        self.file_api_calls[rel_path] = []
        self.file_mounts[rel_path] = []

        norm_rel = rel_path.replace("\\", "/")

        class_prefix = ""
        m_prefix = _CONTROLLER_PREFIX_RE.search(content)
        if m_prefix:
            class_prefix = m_prefix.group(1) or m_prefix.group(2) or ""

        # Framework-level prefix: routes are declared relative to it.
        file_prefix = ""
        for rx in _FRAMEWORK_PREFIX_PATTERNS:
            m = rx.search(content)
            if m:
                file_prefix = (m.group(1) or "").strip()
                break

        # Mounted sub-routers: the prefix lives where the router is mounted,
        # the routes where it is declared, so record the pair plus where the
        # identifier comes from ("." = declared in this same file).
        mount_matches = list(_MOUNT_RE.finditer(content))
        if mount_matches:
            bindings = _import_bindings(content)
            for m in mount_matches:
                prefix = (m.group(1) or "").strip()
                ident = (m.group(2) or "").strip()
                if not (prefix and ident):
                    continue
                module = bindings.get(ident) or ""
                if not module and re.search(r'\b(?:const|let|var|function|class)\s+' + re.escape(ident) + r'\b', content):
                    module = "."
                self.file_mounts[rel_path].append((prefix, ident, module))

        # 1. Next.js file-based API routes
        m_app = _NEXT_APP_ROUTE_RE.match(norm_rel)
        m_pages = _NEXT_PAGES_ROUTE_RE.match(norm_rel)
        if m_app or m_pages:
            route_raw = "/" + (m_app.group(1) if m_app else m_pages.group(1))
            norm_route = _normalize_route_path(route_raw)
            if norm_route:
                sym_keys = self.file_symbols.get(rel_path, [])
                matched_any = False
                for sk in sym_keys:
                    s = self.symbols.get(sk)
                    if s and s.name.upper() in {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "HANDLER", "DEFAULT"}:
                        method = s.name.upper() if s.name.upper() in {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"} else None
                        self.file_endpoints[rel_path].append((norm_route, sk, method))
                        matched_any = True
                if not matched_any:
                    self.file_endpoints[rel_path].append((norm_route, None, None))

        # 2. Backend route definitions
        nl_offsets: Optional[List[int]] = None  # built on the first match
        same_file_mounts: Dict[str, List[str]] = {}
        if not file_prefix:
            for (prefix, ident, module) in self.file_mounts[rel_path]:
                if module == ".":
                    same_file_mounts.setdefault(ident, []).append(prefix)
        for rx, _default_method in _BACKEND_ROUTE_PATTERNS:
            for match in rx.finditer(content):
                route_raw = match.group(1)
                if class_prefix and not route_raw.startswith(class_prefix):
                    full_route = class_prefix.rstrip("/") + "/" + route_raw.lstrip("/")
                else:
                    full_route = route_raw
                if file_prefix:
                    full_route = _join_route(file_prefix, full_route)
                # Same-file mount: app.use("/api", router) prefixes only the routes
                # declared on `router`, so app.get("/health") in the same file keeps
                # its own path. A mounted route is not addressable unprefixed, so
                # only the composed form is recorded.
                if nl_offsets is None:
                    nl_offsets = _newline_offsets(content)
                line_no = _line_at(nl_offsets, match.start())
                method = _match_http_method(match.group(0))
                receiver_match = _RECEIVER_RE.match(match.group(0))
                mount_prefixes = same_file_mounts.get(receiver_match.group(1), []) if receiver_match else []
                if mount_prefixes:
                    for mount_prefix in mount_prefixes:
                        norm_composed = _normalize_route_path(_join_route(mount_prefix, full_route))
                        if norm_composed:
                            self.file_endpoints[rel_path].append(
                                (norm_composed, self._find_enclosing_symbol(rel_path, line_no), method)
                            )
                    continue
                norm_route = _normalize_route_path(full_route)
                if not norm_route:
                    continue
                self.file_endpoints[rel_path].append((norm_route, self._find_enclosing_symbol(rel_path, line_no), method))

        # 3. Frontend API call sites
        for rx, default_method in _FRONTEND_CALL_PATTERNS:
            for match in rx.finditer(content):
                route_raw = match.group(1)
                norm_route = _normalize_route_path(route_raw)
                if not norm_route:
                    continue
                if nl_offsets is None:
                    nl_offsets = _newline_offsets(content)
                line_no = _line_at(nl_offsets, match.start())
                sym_key = self._find_enclosing_symbol(rel_path, line_no)
                method = _match_http_method(match.group(0)) or default_method
                self.file_api_calls[rel_path].append((norm_route, sym_key, method))

    def _resolve_relative_module(self, from_rel: str, spec: str) -> Optional[str]:
        """Resolves a relative import specifier to an indexed file, if any."""
        if not spec or not spec.startswith("."):
            return None
        base = _repo_rel_join(posixpath.dirname(from_rel), spec)
        if not base:
            return None
        prefer_ts = os.path.splitext(from_rel)[1].lower() in _TS_SOURCE_EXTS
        candidates = _js_ts_candidates(base, prefer_ts)
        for ext in (".py", ".go", ".rs", ".php", ".java"):
            candidates.append(base + ext)
        for cand in candidates:
            if cand in self.file_symbols:
                return cand
        return None

    @staticmethod
    def _route_matches(path: str, pattern_route: str) -> bool:
        if not path or not pattern_route:
            return False
        if path == pattern_route:
            return True
        try:
            pattern = "^" + re.escape(pattern_route).replace(r"\*", r"[^/]+") + "$"
            if re.match(pattern, path):
                return True
        except re.error:
            pass
        try:
            pattern2 = "^" + re.escape(path).replace(r"\*", r"[^/]+") + "$"
            if re.match(pattern2, pattern_route):
                return True
        except re.error:
            pass
        return False

    def _link_api_routes(self) -> None:
        """
        Cross-boundary semantic linking between frontend client API calls
        and backend route endpoints across languages and frameworks.
        Also records OUMV cross-stack relationships (with evidence) in `api_links`.
        """
        self.api_links = []
        try:
            # Mounted routers: `app.use("/wheel", wheelRoutes)` prefixes the routes
            # declared in the router's own file. Resolve the module binding first
            # (a router constant is not always a graph symbol), then fall back to
            # a uniquely-named symbol.
            name_to_files: Dict[str, Set[str]] = {}
            for sym in self.symbols.values():
                name_to_files.setdefault(sym.name, set()).add(sym.file_path)
            mounted: Dict[str, List[str]] = {}
            for mount_rel, mounts in self.file_mounts.items():
                for prefix, ident, module in mounts:
                    target = None
                    if module == ".":
                        target = mount_rel
                    elif module:
                        target = self._resolve_relative_module(mount_rel, module)
                    if not target:
                        owners = name_to_files.get(ident) or set()
                        if len(owners) == 1:
                            target = next(iter(owners))
                    if target and target != mount_rel:
                        mounted.setdefault(target, []).append(prefix)

            endpoint_map: Dict[str, List[Tuple[str, Optional[str], Optional[str]]]] = {}
            for rel_path, endpoints in self.file_endpoints.items():
                for norm_route, sym_key, method in endpoints:
                    if not norm_route:
                        continue
                    effective = [norm_route] + [
                        _join_route(prefix, norm_route) for prefix in mounted.get(rel_path, [])
                    ]
                    for eff_route in dict.fromkeys(effective):
                        endpoint_map.setdefault(eff_route, []).append((rel_path, sym_key, method))

            if not endpoint_map:
                return

            seen_links = set()
            for caller_rel, calls in self.file_api_calls.items():
                caller_file_node = f"file:{caller_rel}"
                for norm_route, caller_sym, caller_method in calls:
                    if not norm_route:
                        continue
                    matched_endpoints: List[Tuple[str, str, Optional[str], Optional[str]]] = []
                    if norm_route in endpoint_map:
                        matched_endpoints.extend((norm_route, rel, sym, m) for (rel, sym, m) in endpoint_map[norm_route])

                    for ep_route, eps in endpoint_map.items():
                        if ep_route != norm_route and ("*" in ep_route or "*" in norm_route):
                            if self._route_matches(norm_route, ep_route):
                                matched_endpoints.extend((ep_route, rel, sym, m) for (rel, sym, m) in eps)

                    for ep_route, ep_rel, ep_sym, ep_method in matched_endpoints:
                        if ep_rel == caller_rel:
                            continue
                        ep_file_node = f"file:{ep_rel}"
                        self.add_edge(caller_file_node, ep_file_node)

                        src = caller_sym or caller_file_node
                        dst = ep_sym or ep_file_node
                        if src != dst:
                            self.add_edge(src, dst)

                        link_key = (caller_rel, caller_sym or "", norm_route, ep_rel, ep_sym or "", ep_route)
                        if link_key not in seen_links:
                            seen_links.add(link_key)
                            self.api_links.append({
                                "source": {
                                    "type": "frontend.action",
                                    "route": norm_route,
                                    "method": caller_method,
                                    "file": caller_rel,
                                    "symbol": caller_sym,
                                },
                                "target": {
                                    "type": "backend.endpoint",
                                    "route": ep_route,
                                    "method": ep_method,
                                    "file": ep_rel,
                                    "symbol": ep_sym,
                                },
                            })
        except Exception:
            pass

    def _register_symbol(self, rel_path: str, file_node: str, symbol: CodeSymbol, sym_key: str):
        self.symbols[sym_key] = symbol
        self._sym_index = None
        if sym_key not in self.file_symbols[rel_path]:
            self.file_symbols[rel_path].append(sym_key)
        self.add_edge(file_node, sym_key)

    def _try_index_treesitter(self, code: str, rel_path: str, file_node: str, ext: str) -> bool:
        if self.backend != "treesitter":
            return False
        try:
            from tokensafe.treesitter_backend import TreeSitterBackend
            data = TreeSitterBackend.extract_graph_data(code, ext, rel_path)
        except Exception:
            return False
        if data is None:
            return False

        for mod in data.get("imports", []):
            self.file_imports[rel_path].add(mod)
            self.add_edge(file_node, f"mod:{mod}")
        for pattern in data.get("glob_imports", []):
            self.glob_imports[rel_path].add(pattern)
        for sym in data.get("imported_symbols", []):
            self.add_edge(file_node, f"sym:{sym}")

        for item in data.get("symbols", []):
            symbol = CodeSymbol(
                name=item["name"],
                kind=item["kind"],
                file_path=rel_path,
                line_start=item["line_start"],
                line_end=item["line_end"],
                signature=item["signature"],
            )
            self._register_symbol(rel_path, file_node, symbol, item["sym_key"])

        for caller_key, callee_name in data.get("calls", []):
            self.add_edge(caller_key, f"call:{callee_name}")

        return True

    def _parse_python(self, code: str, rel_path: str, file_node: str):
        try:
            tree = ast.parse(code)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            # ValueError: NUL bytes (Python < 3.12); RecursionError/MemoryError:
            # pathologically nested code. The file stays an empty node.
            return

        lines = code.splitlines()

        def walk_py(node: ast.AST, class_name: Optional[str] = None, fn_key: Optional[str] = None):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.Import):
                    for alias in child.names:
                        self.file_imports[rel_path].add(alias.name)
                        self.add_edge(file_node, f"mod:{alias.name}")
                elif isinstance(child, ast.ImportFrom):
                    mod_prefix = "." * (child.level or 0)
                    mod_name = f"{mod_prefix}{child.module or ''}"
                    if mod_name:
                        self.file_imports[rel_path].add(mod_name)
                        self.add_edge(file_node, f"mod:{mod_name}")
                    for alias in child.names:
                        if alias.name != "*":
                            self.add_edge(file_node, f"sym:{alias.name}")
                            if mod_name:
                                # `from . import utils` imports the submodule `.utils`
                                # when one exists; resolution keeps only real files.
                                self.file_imports[rel_path].add(_py_submodule_candidate(mod_name, alias.name))
                elif isinstance(child, ast.ClassDef):
                    def_line = getattr(child, "lineno", 1)
                    end = getattr(child, "end_lineno", def_line)
                    # Decorators belong to the declaration's range.
                    start = min([def_line] + [getattr(d, "lineno", def_line) for d in child.decorator_list])
                    qual = f"{class_name}::{child.name}" if class_name else child.name
                    sym_key = f"{rel_path}::{qual}"
                    sig = lines[def_line - 1].strip() if 0 < def_line <= len(lines) else child.name
                    symbol = CodeSymbol(
                        name=child.name,
                        kind="class",
                        file_path=rel_path,
                        line_start=start,
                        line_end=end,
                        signature=sig,
                    )
                    self._register_symbol(rel_path, file_node, symbol, sym_key)
                    walk_py(child, class_name=qual, fn_key=None)
                elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    def_line = getattr(child, "lineno", 1)
                    end = getattr(child, "end_lineno", def_line)
                    # Decorators belong to the declaration's range.
                    start = min([def_line] + [getattr(d, "lineno", def_line) for d in child.decorator_list])
                    qual = f"{class_name}::{child.name}" if class_name else child.name
                    sym_key = f"{rel_path}::{qual}"
                    sig = lines[def_line - 1].strip() if 0 < def_line <= len(lines) else child.name
                    symbol = CodeSymbol(
                        name=child.name,
                        kind="function",
                        file_path=rel_path,
                        line_start=start,
                        line_end=end,
                        signature=sig,
                    )
                    self._register_symbol(rel_path, file_node, symbol, sym_key)
                    walk_py(child, class_name=class_name, fn_key=sym_key)
                else:
                    if isinstance(child, ast.Call) and fn_key:
                        callee_name = None
                        if isinstance(child.func, ast.Name):
                            callee_name = child.func.id
                        elif isinstance(child.func, ast.Attribute):
                            callee_name = child.func.attr
                        if callee_name and callee_name not in _SKIP_CALLS:
                            self.add_edge(fn_key, f"call:{callee_name}")
                    walk_py(child, class_name=class_name, fn_key=fn_key)

        walk_py(tree)

    def _parse_braces(self, code: str, rel_path: str, file_node: str, ext: str):
        from tokensafe.skeletonizer import BraceLexer, Skeletonizer

        lines = code.splitlines()
        count_lines = Skeletonizer.blank_template_literals(lines)
        lexer = BraceLexer()

        # Strip comments only (keep string literals intact for import path extraction)
        no_block_comments = re.sub(r"/\*.*?\*/", "", code, flags=re.DOTALL)
        cleaned_text = re.sub(r"//.*$", "", no_block_comments, flags=re.MULTILINE)
        if ext in _JS_TS_EXTS:
            imp_re = re.compile(
                r"""(?:(?:import|export)\s+(?:.*?\s+from\s+)?['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\))"""
            )
            for m in imp_re.finditer(cleaned_text):
                mod = m.group(1) or m.group(2)
                if mod:
                    self.file_imports[rel_path].add(mod)
                    self.add_edge(file_node, f"mod:{mod}")
            # Dynamic import: `import('./X')` and `React.lazy(() => import('./X'))`.
            # The static regex requires whitespace after `import`, so lazy routes
            # produced no edge and impact analysis reported "no consumers".
            for m in re.finditer(r"""\bimport\s*\(\s*['"]([^'"]+)['"]\s*\)""", cleaned_text):
                mod = m.group(1)
                if mod:
                    self.file_imports[rel_path].add(mod)
                    self.add_edge(file_node, f"mod:{mod}")
            # Vite glob imports are patterns, not module specifiers: record them
            # and expand against the indexed file set in _resolve_local_imports.
            for m in re.finditer(r"""import\s*\.\s*meta\s*\.\s*glob(?:Eager)?\s*\(""", cleaned_text):
                args = _balanced_call_args(cleaned_text, m.end() - 1)
                for lit in re.findall(r"""['"`]([^'"`]+)['"`]""", args):
                    if lit and "${" not in lit:
                        self.glob_imports[rel_path].add(lit)
        elif ext == ".go":
            for m in re.finditer(r'^\s*import\s+(?:[A-Za-z_.]+\s+)?"([^"]+)"', cleaned_text, re.MULTILINE):
                self.file_imports[rel_path].add(m.group(1))
                self.add_edge(file_node, f"mod:{m.group(1)}")
            for blk in re.finditer(r'import\s*\((.*?)\)', cleaned_text, re.DOTALL):
                for m in re.finditer(r'"([^"]+)"', blk.group(1)):
                    self.file_imports[rel_path].add(m.group(1))
                    self.add_edge(file_node, f"mod:{m.group(1)}")
        elif ext in (".c", ".h", ".cpp", ".cc", ".cxx", ".hpp"):
            for m in re.finditer(r'^\s*#include\s+[<"]([^>"]+)[>"]', cleaned_text, re.MULTILINE):
                self.file_imports[rel_path].add(m.group(1))
                self.add_edge(file_node, f"mod:{m.group(1)}")
        else:
            for m in re.finditer(r'^\s*(?:pub\s+)?(?:use|import|using)\s+([^;\n]+)', cleaned_text, re.MULTILINE):
                mod = m.group(1).strip().rstrip(";")
                if mod:
                    self.file_imports[rel_path].add(mod)
                    self.add_edge(file_node, f"mod:{mod}")

        container_re = re.compile(
            r'^(?:export\s+(?:default\s+)?)?(?:pub(?:\([^)]*\))?\s+|public\s+|private\s+|protected\s+|internal\s+|abstract\s+|final\s+|sealed\s+|open\s+|data\s+)*'
            r'(?:class|interface|struct|impl(?:\s+[A-Za-z0-9_<>,\s]+?\s+for)?|trait|enum|record|protocol|extension|namespace|type)\s+([A-Za-z0-9_]+)'
        )
        go_struct_re = re.compile(r'^type\s+([A-Za-z0-9_]+)\s+(?:struct|interface)\b')
        ts_method_re = re.compile(
            r'^(?:(?:public|private|protected|static|readonly|async|override|get|set)\s+)*([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>]+>)?\s*\([^)]*\)\s*(?::\s*[^{;]+)?\{'
        )
        call_re = re.compile(r'\b([a-zA-Z_$][a-zA-Z0-9_$]{1,})\s*\(')

        depth = 0
        sym_stack: List[Tuple[str, int, str]] = []
        pending_header: Optional[Tuple[str, str, int, str]] = None

        for idx, (raw_line, count_src) in enumerate(zip(lines, count_lines), 1):
            clean = lexer.clean_line(count_src).strip()
            open_b, close_b = lexer.count_braces(count_src)

            matched_name: Optional[str] = None
            matched_kind: Optional[str] = None
            matched_sig = raw_line.strip()
            matched_start = idx

            if clean:
                cm = container_re.match(clean) or (go_struct_re.match(clean) if ext == ".go" else None)
                if cm:
                    matched_name = cm.group(1)
                    matched_kind = "class"
                else:
                    fn_info = Skeletonizer._extract_fn(clean)
                    if fn_info and fn_info[0] != "anonymous":
                        matched_name, raw_kind = fn_info
                        matched_kind = "function"
                        if raw_kind in ("arrow_multiline", "method_multiline", "fn_decl", "go_func", "rust_fn") and "{" not in clean:
                            if not clean.endswith(";"):
                                pending_header = (matched_name, matched_kind, idx, matched_sig)
                            matched_name = None
                    elif ext in _JS_TS_EXTS and any(k == "class" for _, _, k in sym_stack):
                        mm = ts_method_re.match(clean)
                        if mm and mm.group(1) not in _SKIP_CALLS:
                            matched_name = mm.group(1)
                            matched_kind = "function"

            if pending_header and not matched_name:
                if "{" in clean:
                    matched_name, matched_kind, matched_start, matched_sig = pending_header
                    pending_header = None
                elif ";" in clean:
                    pending_header = None

            if matched_name and matched_kind:
                class_ctx = [sk.split("::", 1)[-1] for sk, _, k in sym_stack if k == "class"]
                qual = f"{class_ctx[-1]}::{matched_name}" if (class_ctx and matched_kind == "function") else matched_name
                sym_key = f"{rel_path}::{qual}"
                symbol = CodeSymbol(
                    name=matched_name,
                    kind=matched_kind,
                    file_path=rel_path,
                    line_start=matched_start,
                    line_end=idx,
                    signature=matched_sig,
                )
                self._register_symbol(rel_path, file_node, symbol, sym_key)
                if open_b > 0:
                    sym_stack.append((sym_key, depth + 1, matched_kind))

            active_fn = next((sk for sk, _, k in reversed(sym_stack) if k == "function"), None)
            if active_fn and clean:
                for cm in call_re.finditer(clean):
                    callee = cm.group(1)
                    if callee != matched_name and callee not in _SKIP_CALLS:
                        self.add_edge(active_fn, f"call:{callee}")

            depth += open_b - close_b
            while sym_stack and depth < sym_stack[-1][1]:
                finished_key, _, _ = sym_stack.pop()
                if finished_key in self.symbols:
                    self.symbols[finished_key].line_end = idx

    def _parse_ruby(self, code: str, rel_path: str, file_node: str):
        """Stdlib Ruby parser: keyword-delimited blocks (`def`/`class`/`module` ...
        `end`) instead of braces. Mirrors the brace-parser conventions (kinds,
        quals, call edges) so both backends stay in parity."""
        lines = code.splitlines()
        require_re = re.compile(r'^\s*require(?:_relative)?\s+["\']([^"\']+)["\']')
        opener_re = re.compile(
            r'^\s*(?:def|class|module|if|unless|while|until|case|for|begin)\b|\bdo\s*(?:\|[^|]*\|)?\s*$'
        )
        container_re = re.compile(r'^\s*(?:class|module)\s+([A-Z][A-Za-z0-9_:]*)')
        method_re = re.compile(r'^\s*def\s+(?:self\.)?([a-zA-Z_][a-zA-Z0-9_]*[?!]?)')
        call_re = re.compile(r'\b([a-zA-Z_][a-zA-Z0-9_]*[?!]?)\s*\(')
        end_re = re.compile(r'\bend\b')

        # Stack items: (sym_key|None, kind|None, qual|None). None entries track
        # non-symbol keyword blocks (if/while/do/...) so `end` counting balances.
        stack: List[Tuple[Optional[str], Optional[str], Optional[str]]] = []

        for idx, raw in enumerate(lines, 1):
            no_comment = raw.split("#", 1)[0]
            # Blank out string literals so `end`-like words inside strings never count
            no_str = re.sub(r'"[^"]*"', '""', no_comment)
            no_str = re.sub(r"'[^']*'", "''", no_str)
            if not no_str.strip():
                continue

            rm = require_re.match(raw)
            if rm:
                self.file_imports[rel_path].add(rm.group(1))
                self.add_edge(file_node, f"mod:{rm.group(1)}")

            opens = len(opener_re.findall(no_str))
            closes = len(end_re.findall(no_str))

            matched_name: Optional[str] = None
            matched_kind: Optional[str] = None
            cm = container_re.match(no_str)
            if cm:
                matched_kind, matched_name = "class", cm.group(1)
            else:
                mm = method_re.match(no_str)
                if mm:
                    matched_kind, matched_name = "function", mm.group(1)

            if matched_name and matched_kind:
                class_ctx = [e[2] for e in stack if e[1] == "class"]
                qual = f"{class_ctx[-1]}::{matched_name}" if class_ctx else matched_name
                sym_key = f"{rel_path}::{qual}"
                symbol = CodeSymbol(
                    name=matched_name,
                    kind=matched_kind,
                    file_path=rel_path,
                    line_start=idx,
                    line_end=idx,
                    signature=raw.strip(),
                )
                self._register_symbol(rel_path, file_node, symbol, sym_key)
                stack.append((sym_key, matched_kind, qual))
            elif opens:
                stack.append((None, None, None))

            active_fn = next((e for e in reversed(stack) if e[1] == "function"), None)
            if active_fn and active_fn[0]:
                for cmm in call_re.finditer(no_str):
                    callee = cmm.group(1)
                    if callee != matched_name and callee not in _SKIP_CALLS:
                        self.add_edge(active_fn[0], f"call:{callee}")

            for _ in range(closes):
                if not stack:
                    break
                entry = stack.pop()
                if entry[0]:
                    sym = self.symbols.get(entry[0])
                    if sym:
                        sym.line_end = idx

    def _resolve_local_imports(self) -> None:
        """Resolves raw `file_imports` strings to real `file:<rel_path>` edges."""
        indexed_files = set(self.file_symbols.keys())
        if not indexed_files:
            return

        for rel_path in indexed_files:
            src_node = f"file:{rel_path}"
            existing = [t for t in self.edges.get(src_node, set()) if t.startswith("file:")]
            for t in existing:
                self._remove_edge(src_node, t)

        dir_to_files: Dict[str, List[str]] = {}
        for fp in indexed_files:
            d = os.path.dirname(fp)
            dir_to_files.setdefault(d, []).append(fp)

        ts_resolver = _TsPathResolver(self.root_dir)
        for rel_path, mods in self.file_imports.items():
            check_cancelled()
            src_node = f"file:{rel_path}"
            src_dir = os.path.dirname(rel_path)
            ext = os.path.splitext(rel_path)[1].lower()

            for mod in mods:
                for target_rel in self._resolve_single_import(
                    mod, src_dir, ext, indexed_files, dir_to_files, ts_resolver=ts_resolver
                ):
                    if target_rel != rel_path:
                        self.add_edge(src_node, f"file:{target_rel}")

        glob_assets: Set[str] = set()

        # Expand `import.meta.glob` patterns last: the indexed file set is now
        # known, and brace patterns must be expanded rather than fnmatched.
        for rel_path, patterns in self.glob_imports.items():
            check_cancelled()
            src_node = f"file:{rel_path}"
            src_dir = os.path.dirname(rel_path)
            positive, negative = split_negations(patterns)
            try:
                pos = [
                    p
                    for pattern in positive
                    for p in compile_patterns(_glob_pattern_to_rel(self.root_dir, src_dir, pattern))
                ]
                neg = [
                    p
                    for pattern in negative
                    for p in compile_patterns(_glob_pattern_to_rel(self.root_dir, src_dir, pattern))
                ]
            except GlobPatternError:
                continue
            if not pos:
                continue
            for target_rel in indexed_files:
                if target_rel == rel_path:
                    continue
                if matches_any(pos, target_rel) and not matches_any(neg, target_rel):
                    self.add_edge(src_node, f"file:{target_rel}")

            # Vite globs often point at assets the graph does not index (locale
            # JSON, SVG, markdown). Register the matched files as plain file
            # nodes so impact analysis can still answer "who imports this".
            for pattern in positive:
                rel_pattern = _glob_pattern_to_rel(self.root_dir, src_dir, pattern)
                if os.path.isabs(rel_pattern) or rel_pattern.startswith(".."):
                    continue
                try:
                    fs_matches = glob.glob(os.path.join(self.root_dir, rel_pattern), recursive=True)
                except (OSError, re.error):
                    continue
                for full_path in fs_matches[:200]:
                    if not os.path.isfile(full_path):
                        continue
                    target_rel = os.path.relpath(full_path, self.root_dir).replace("\\", "/")
                    if target_rel == rel_path:
                        continue
                    if any(part in IGNORED_DIRS for part in target_rel.split("/")):
                        continue
                    if _is_generated_asset(target_rel, os.path.basename(target_rel)):
                        continue
                    if matches_any(neg, target_rel):
                        continue
                    if target_rel not in self.file_stats and target_rel not in self.file_symbols:
                        try:
                            st = os.stat(full_path)
                            if not stat.S_ISREG(st.st_mode) or st.st_size > 2 * 1024 * 1024:
                                continue
                        except OSError:
                            continue
                        self.file_stats[target_rel] = (st.st_mtime, st.st_size)
                        self.file_mtimes[target_rel] = st.st_mtime
                        self.file_symbols.setdefault(target_rel, [])
                    glob_assets.add(target_rel)
                    self.add_edge(src_node, f"file:{target_rel}")

        # Glob-registered assets no glob matches any more (pattern edited or the
        # importing file removed) leave the graph; still-matched ones stay put.
        walked = self._walked_files
        if walked is not None:
            for rel_path in [p for p in self.file_stats if p not in walked and p not in glob_assets]:
                self._drop_file(rel_path)

    @staticmethod
    def _resolve_single_import(
        mod: str,
        src_dir: str,
        ext: str,
        indexed_files: Set[str],
        dir_to_files: Dict[str, List[str]],
        ts_resolver: Optional["_TsPathResolver"] = None,
    ) -> List[str]:
        if not mod:
            return []
        src_dir = src_dir.replace("\\", "/")

        if ext == ".py":
            if mod.startswith("."):
                dots = len(mod) - len(mod.lstrip("."))
                rest = mod[dots:].replace(".", "/")
                depth = len([p for p in src_dir.split("/") if p])
                if dots - 1 > depth:
                    return []  # relative import beyond the repository root
                base_dir = src_dir
                for _ in range(dots - 1):
                    base_dir = posixpath.dirname(base_dir)
                prefixes = [_repo_rel_join(base_dir, rest) if rest else base_dir]
            else:
                prefix = mod.replace(".", "/")
                # `src/` layout: `import mypkg.x` lives in `<root>/src/mypkg/x.py`.
                prefixes = [prefix, f"src/{prefix}"]
            for prefix in prefixes:
                if prefix is None:
                    continue
                stem = f"{prefix}/" if prefix else ""
                for cand in (f"{prefix}.py", f"{stem}__init__.py"):
                    if cand in indexed_files:
                        return [cand]
            return []

        if ext in _JS_TS_EXTS:
            prefer_ts = ext in _TS_SOURCE_EXTS
            if mod.startswith("."):
                base = _repo_rel_join(src_dir, mod)
                bases = [base] if base is not None else []
            elif ts_resolver is not None:
                bases = ts_resolver.bases(src_dir, mod)
            else:
                bases = []
            for base in bases:
                for cand in _js_ts_candidates(base, prefer_ts):
                    if cand in indexed_files:
                        return [cand]
            return []

        if ext == ".go":
            mod_clean = mod.strip("/")
            for d, files in dir_to_files.items():
                if d and (mod_clean == d or mod_clean.endswith(f"/{d}")):
                    return [f for f in files if f.endswith(".go")]
            return []

        if ext in (".c", ".h", ".cpp", ".cc", ".cxx", ".hpp"):
            cand = _repo_rel_join(src_dir, mod)
            return [cand] if cand and cand in indexed_files else []

        if ext == ".rs" and mod.startswith(("crate::", "super::", "self::")):
            parts = mod.split("::")[1:]
            if parts:
                rel = "/".join(parts)
                for cand in (f"{rel}.rs", f"{rel}/mod.rs", f"src/{rel}.rs", f"src/{rel}/mod.rs"):
                    if cand in indexed_files:
                        return [cand]
            return []

        return []

    # -------------------------------------------------------------
    # 1. God Nodes Analysis (Import & Call Centrality)
    # -------------------------------------------------------------
    def get_god_nodes(self, top_n: int = 5) -> List[Dict[str, Any]]:
        """
        Calculates architectural hub centrality across files.
        Prioritizes resolved file-to-file imports and import-verified symbol calls,
        and downweights test files when production files are present.
        """
        has_prod_files = any(not _is_test_file(p) and not _is_generated_file(p) for p in self.file_symbols.keys())
        has_resolved_imports = any(
            t.startswith("file:")
            for src, targets in self.edges.items()
            if src.startswith("file:")
            for t in targets
        )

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
                for caller_key in self.rev_edges.get(f"call:{sym_name}", set()):
                    caller_file = caller_key.split("::", 1)[0]
                    if caller_file == rel_path:
                        continue
                    if not has_resolved_imports or caller_file in importing_files:
                        in_degree += 1

            raw_centrality = in_degree * 2 + out_degree
            if has_prod_files and _is_test_file(rel_path):
                rank_score = raw_centrality * 0.1
            elif has_prod_files and _is_generated_file(rel_path):
                rank_score = raw_centrality * 0.01
            elif has_prod_files and in_degree == 0:
                rank_score = raw_centrality * 0.15
            else:
                rank_score = float(in_degree * 3 + out_degree)
            scores[rel_path] = {
                "file": rel_path,
                "centrality": raw_centrality,
                "dependents": in_degree,
                "dependencies": out_degree,
                "symbols_count": len(self.file_symbols.get(rel_path, [])),
                "_rank": rank_score,
            }

        ranked = sorted(scores.values(), key=lambda x: (x["_rank"], x["centrality"]), reverse=True)
        result = []
        for item in ranked[:top_n]:
            item.pop("_rank", None)
            result.append(item)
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

    def graph_guided_skeletonize(
        self,
        full_path: str,
        target_symbol: Optional[str] = None,
        include_deps: bool = True,
        dep_mode: str = "full",
        collapse_imports: bool = False,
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
        try:
            with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                code = f.read()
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

    # -------------------------------------------------------------
    # 3. API Surface Generator (tokensafe-out/API_SURFACE.md)
    # -------------------------------------------------------------
    # API-surface map guards (QA sweep finding: on real repos the map exploded to
    # 114M tokens — minified/generated bundles leaked WHOLE LINES into symbol
    # signatures (157KB each) and testdata/vendor files were not filtered).
    _SURFACE_SKIP_DIR_SEGMENTS = frozenset((
        "tests", "test", "testdata", "test_fixtures", "__tests__", "__mocks__",
        "spec", "specs", "fixtures", "mocks", "examples", "docs", "doc",
        "vendor", "third_party", "thirdparty", "node_modules", "dist", "build",
        "out", "target", "__pycache__", ".venv", "venv", "generated",
    ))
    _SURFACE_SKIP_FILE_PATTERNS = (".min.js", ".min.css", ".bundle.js", ".map", ".d.ts")
    _SURFACE_SIG_MAX = 160        # per-symbol signature cap (chars)
    _SURFACE_BODY_BUDGET = 60_000  # whole-map body budget (chars, ~15k tokens)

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

    def generate_api_surface(self, output_path: Optional[str] = None) -> str:
        """
        Generates a high-density, agent-friendly Markdown map of all classes,
        types, and exported interfaces in the project. Bounded: signatures are
        capped, testdata/vendor/minified paths skipped, whole map capped at
        _SURFACE_BODY_BUDGET chars (~15k tokens) — god-node files listed first.
        Writes a file ONLY when output_path is passed explicitly (the MCP tool
        and benchmarks consume the returned text; no implicit repo mutation).
        """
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

        lines.extend([
            "",
            "## Interface Surface Map",
            ""
        ])

        sections: List[Tuple[str, List[str]]] = []
        for rel_path, sym_keys in sorted(self.file_symbols.items()):
            check_cancelled()  # cooperative: stops a cancelled/timed-out tools/call
            if not sym_keys or self._surface_skip_path(rel_path):
                continue
            sym_lines = []
            for k in sym_keys:
                sym = self.symbols.get(k)
                if sym:
                    sym_lines.append(
                        f"- `{sym.kind}` **`{sym.name}`** (line {sym.line_start}): "
                        f"`{self._surface_signature(sym.signature)}`")
            if sym_lines:
                sections.append((rel_path, sym_lines))

        # God-node files first (highest architectural value), then the rest.
        ordered = ([s for s in sections if s[0] in god_files]
                   + [s for s in sections if s[0] not in god_files])
        omitted_files = 0
        used = 0
        for rel_path, sym_lines in ordered:
            block = len(rel_path) + sum(len(l) for l in sym_lines)
            if used + block > self._SURFACE_BODY_BUDGET:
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
        hubs = [g for g in god_nodes if g.get("dependents", 0) > 0]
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
                    sym = self.symbols.get(sk)
                    if sym:
                        matching_symbols.append({
                            "name": sym.name,
                            "kind": sym.kind,
                            "file": sym.file_path,
                            "lines": [sym.line_start, sym.line_end],
                        })
            else:
                for sk, sym in self.symbols.items():
                    # Match both names and file paths, like get_static_impact: a target
                    # that is a file path ("src/api/wheel.ts") must resolve to that
                    # file's symbols, or every path-shaped target silently matches none.
                    if t in sym.name.lower() or t in sym.file_path.lower():
                        matching_symbols.append({
                            "name": sym.name,
                            "kind": sym.kind,
                            "file": sym.file_path,
                            "lines": [sym.line_start, sym.line_end],
                        })

        result = {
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
        token = os.path.basename((name or "").replace("\\", "/")).rsplit(".", 1)[0]
        token = re.sub(r"[^A-Za-z0-9_$]", "", token)
        indexed = [
            p
            for p in sorted(set(self.file_stats) | set(self.file_symbols))
            if p != target_file and not _is_generated_asset(p, os.path.basename(p))
        ]
        total = len(indexed)
        if len(token) < 3 or not indexed:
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
        callers = set()
        for symbol_key in self.file_symbols.get(raw, []):
            name = str(symbol_key).split("::")[-1].split(".")[-1]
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
            for norm_route, caller_sym, method in calls:
                if not norm_route:
                    continue
                if caller_sym is not None and caller_sym not in depth_of:
                    continue
                if caller_sym is None and rel_path != self.symbols[next(iter(start))].file_path:
                    continue
                key = (norm_route, method, rel_path, caller_sym)
                if key in seen_routes:
                    continue
                seen_routes.add(key)
                routes.append({
                    "route": norm_route,
                    "method": method,
                    "file": rel_path,
                    "via": self.symbols[caller_sym].name if caller_sym else None,
                })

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
            "truncated": truncated,
            "evidence": evidence,
            "missingEvidence": [
                "Runtime-confirmed call order and dynamic dispatch are not included while dev-servers are offline.",
            ],
        }


# Every public reader (and the private helpers other modules call) runs on one
# pinned graph version. Writers (`scan`, indexing helpers) are left unwrapped.
_SNAPSHOT_PRIVATE_READERS = (
    "_as_repo_rel", "_file_facts", "_suggest_targets", "_text_references",
    "_match_target_keys", "_resolve_callee_keys",
)
for _name, _member in list(vars(CodeGraph).items()):
    if not callable(_member) or isinstance(_member, (staticmethod, classmethod)):
        continue
    if _name in ("scan", "add_edge", "snapshot") or (
        _name.startswith("_") and _name not in _SNAPSHOT_PRIVATE_READERS
    ):
        continue
    setattr(CodeGraph, _name, _reads_snapshot(_member))
for _name in _GRAPH_STATE_FIELDS:
    setattr(CodeGraph, _name, _graph_state_property(_name))
del _name, _member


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
            for marker in _PROJECT_MARKERS:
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
            work._walked_files = set(getattr(graph, "_walked_files", set()))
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
            except Exception:
                pass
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
        return graph if graph.symbols else None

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
            except Exception:
                pass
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
        if _is_unbounded_root(root):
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

