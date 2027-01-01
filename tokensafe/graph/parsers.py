"""Multi-language AST/lexer parsers and TS/JS/Python import resolvers."""

from __future__ import annotations

import ast
import bisect
import warnings
import glob
import json
import os
import posixpath
import re
import stat
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple

from tokensafe.globmatch import GlobPatternError, compile_patterns, matches_any, split_negations
from tokensafe.repo_layout import CACHE_SCHEMA_VERSION, DEFAULT_IGNORED_DIRS, split_lines
from tokensafe.graph.cache import CodeSymbol

if TYPE_CHECKING:
    from tokensafe.graph._types import _CodeGraphHost as _GraphMixinBase
else:
    _GraphMixinBase = object

IGNORED_DIRS = set(DEFAULT_IGNORED_DIRS)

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
_CACHE_SCHEMA_VERSION = CACHE_SCHEMA_VERSION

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


_IMPORT_BINDING_PATTERNS = [
    re.compile(r'\bimport\s+(?:\{([^}]*)\}|([A-Za-z_$][\w$]*))\s*from\s*[`"\']([^`"\']+)[`"\']'),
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



class _GraphParsersMixin(_GraphMixinBase):
    if TYPE_CHECKING:
        _sym_index: Optional[Any]

    def _index_file(self, full_path: str, rel_path: str):
        """Indexes a single code file using Tree-sitter (if available) or stdlib parsers."""
        self._purge_file(rel_path)
        try:
            st = os.stat(full_path)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 2 * 1024 * 1024:
                return
            with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                # A BOM is not source: ast.parse rejects it and the file lost every symbol.
                content = f.read().lstrip("\ufeff")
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
        lines = split_lines(content)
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
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                tree = ast.parse(code)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            # ValueError: NUL bytes (Python < 3.12); RecursionError/MemoryError:
            # pathologically nested code. The file stays an empty node.
            return

        lines = split_lines(code)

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

        lines = split_lines(code)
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
        lines = split_lines(code)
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


