"""API route extraction, cross-stack endpoint linking, and local import resolution."""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import glob
import os
import posixpath
import re
import stat
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple

from tokensafe.call_context import check_cancelled
from tokensafe.globmatch import GlobPatternError, compile_patterns, matches_any, split_negations
from tokensafe.graph.parsers import (
    IGNORED_DIRS,
    _JS_TS_EXTS,
    _STATIC_ASSET_EXTS,
    _TS_SOURCE_EXTS,
    _TsPathResolver,
    _balanced_call_args,
    _glob_pattern_to_rel,
    _import_bindings,
    _is_generated_asset,
    _js_ts_candidates,
    _line_at,
    _newline_offsets,
    _python_from_import_candidates,
    _repo_rel_join,
)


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
    (re.compile(r'\b(?:r|router|g|e|app|mux)\.(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\(\s*["\']([^"\']+)["\']'), None),
    # Go chi: r.Get("/users", ...), mux.Post("/login", ...)
    (re.compile(r'\b(?:r|router|g|e|app|mux|api|v1|sr)\.(?:Get|Post|Put|Delete|Patch|Head|Options)\(\s*["\'](/[^"\'?#]*)["\']'), None),
    # Go 1.22+ net/http ServeMux: mux.HandleFunc("POST /api/auth", ...), mux.Handle("GET /api/player", ...)
    (re.compile(r'\b(?:http|[A-Za-z_]\w*)\.(?:HandleFunc|Handle)\(\s*["\'](?:(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+)?(/[^"\'?#]*)["\']'), None),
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
_GO122_METHOD_RE = re.compile(r'\(\s*["\'](GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+/')


def _match_http_method(matched_text: str) -> Optional[str]:
    """Extracts the HTTP verb from a matched route-declaration or client-call fragment.

    Searches only the matched fragment (method word always precedes the route string),
    so route segments like `/get-started` never produce a false method.
    """
    if not matched_text:
        return None
    m = _GO122_METHOD_RE.search(matched_text)
    if m:
        return m.group(1).upper()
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
    if p in ("/", "*", "/*", "/**", "/*/*"):
        return ""
    return p


_TEST_ROUTE_RE = re.compile(r'(?:^|/)(?:tests?|__tests__|spec)(?:/|$)|(?:_test\.go|\.(?:test|spec)\.[a-z0-9]+)$', re.IGNORECASE)
_SCRIPT_ROUTE_RE = re.compile(r'(?:^|/)scripts(?:/|$)', re.IGNORECASE)
_FE_COMPONENT_EXTS = (".tsx", ".jsx", ".vue", ".svelte")
_FE_COMPONENT_DIR_RE = re.compile(r'(?:^|/)(?:components|views|screens|hooks)(?:/|$)', re.IGNORECASE)
_CHI_ROUTE_BLOCK_RE = re.compile(r'\b[A-Za-z_]\w*\.Route\(\s*["\'](/[^"\']*)["\']\s*,\s*func\s*\([^)]*\)\s*\{')


def _go_chi_prefix_map(content: str) -> List[Tuple[int, int, str]]:
    """Return (start_offset, end_offset, prefix) spans for Go chi `.Route("/p", func(...) { ... })` blocks."""
    spans: List[Tuple[int, int, str]] = []
    n = len(content)
    for m in _CHI_ROUTE_BLOCK_RE.finditer(content):
        prefix = m.group(1).strip()
        brace_start = m.end() - 1
        depth = 0
        pos = brace_start
        while pos < n:
            ch = content[pos]
            if ch in ('"', "'", '`'):
                q = ch
                pos += 1
                while pos < n and content[pos] != q:
                    pos += 2 if (q != '`' and content[pos] == '\\') else 1
                pos += 1
                continue
            if ch == '/' and pos + 1 < n and content[pos + 1] == '/':
                nl = content.find('\n', pos)
                pos = n if nl < 0 else nl + 1
                continue
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    spans.append((brace_start, pos, prefix))
                    break
            pos += 1
    return spans


def _enclosing_chi_prefix(spans: List[Tuple[int, int, str]], offset: int) -> str:
    prefix = ""
    for start, end, seg in sorted(spans, key=lambda item: item[0]):
        if start <= offset <= end:
            prefix = _join_route(prefix, seg)
    return prefix


_ROUTE_INDEX_EXTS = (".go", ".ts", ".mts", ".cts", ".js", ".mjs", ".cjs", ".py", ".java", ".kt", ".cs", ".php", ".rb")


def extract_file_route_index(content: str, rel_path: str, max_routes: int = 24) -> List[Tuple[int, str, str]]:
    """Return sorted unique ``(line_no, method, full_route)`` entries for one source file.

    Fast single-file extractor (no full-repo graph scan) used to keep route paths
    and composed prefixes visible when a large route file is folded to an AST skeleton.
    """
    if not content or not rel_path:
        return []
    norm_rel = rel_path.replace("\\", "/")
    lower_rel = norm_rel.lower()
    if not lower_rel.endswith(_ROUTE_INDEX_EXTS):
        return []
    if _TEST_ROUTE_RE.search(norm_rel) or _SCRIPT_ROUTE_RE.search(norm_rel):
        return []
    is_next_api = bool(_NEXT_APP_ROUTE_RE.match(norm_rel) or _NEXT_PAGES_ROUTE_RE.match(norm_rel))
    if lower_rel.endswith(_FE_COMPONENT_EXTS) or (
        bool(_FE_COMPONENT_DIR_RE.search(norm_rel)) and not is_next_api and not lower_rel.endswith(".go")
    ):
        return []

    class_prefix = ""
    m_prefix = _CONTROLLER_PREFIX_RE.search(content)
    if m_prefix:
        class_prefix = m_prefix.group(1) or m_prefix.group(2) or ""

    file_prefix = ""
    for rx in _FRAMEWORK_PREFIX_PATTERNS:
        m = rx.search(content)
        if m:
            file_prefix = (m.group(1) or "").strip()
            break

    chi_spans = _go_chi_prefix_map(content) if lower_rel.endswith(".go") else []
    nl_offsets: Optional[List[int]] = None
    seen: Set[Tuple[str, str]] = set()
    rows: List[Tuple[int, str, str]] = []
    for rx, default_method in _BACKEND_ROUTE_PATTERNS:
        for match in rx.finditer(content):
            route_raw = match.group(1)
            if class_prefix and not route_raw.startswith(class_prefix):
                full_route = class_prefix.rstrip("/") + "/" + route_raw.lstrip("/")
            else:
                full_route = route_raw
            if file_prefix:
                full_route = _join_route(file_prefix, full_route)
            if chi_spans:
                chi_prefix = _enclosing_chi_prefix(chi_spans, match.start())
                if chi_prefix:
                    full_route = _join_route(chi_prefix, full_route)
            norm_route = _normalize_route_path(full_route)
            if not norm_route or norm_route in ("/**", "/*/*"):
                continue
            method = (_match_http_method(match.group(0)) or default_method or "ANY").upper()
            key = (method, norm_route)
            if key in seen:
                continue
            seen.add(key)
            if nl_offsets is None:
                nl_offsets = _newline_offsets(content)
            line_no = _line_at(nl_offsets, match.start())
            rows.append((line_no, method, norm_route))
    rows.sort(key=lambda item: (item[0], item[2], item[1]))
    return rows[: max(1, int(max_routes or 24))]


def format_file_route_banner(content: str, rel_path: str, max_routes: int = 24) -> str:
    """Format a compact one-line route index comment for folded route files, or ``''``."""
    entries = extract_file_route_index(content, rel_path, max_routes=max_routes)
    if not entries:
        return ""
    comment = "#" if rel_path.lower().endswith((".py", ".rb")) else "//"
    items = ", ".join(f"{method} {route} (L{line_no})" for line_no, method, route in entries)
    return f"{comment} Routes in {rel_path}: {items}"



if TYPE_CHECKING:
    from tokensafe.graph._types import _CodeGraphHost as _GraphMixinBase
else:
    _GraphMixinBase = object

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



class _GraphRoutesMixin(_GraphMixinBase):
    def _extract_api_routes_and_calls(self, content: str, rel_path: str) -> None:
        self.file_endpoints[rel_path] = []
        self.file_api_calls[rel_path] = []
        self.file_mounts[rel_path] = []

        norm_rel = rel_path.replace("\\", "/")
        if _TEST_ROUTE_RE.search(norm_rel) or _SCRIPT_ROUTE_RE.search(norm_rel):
            return
        lower_rel = norm_rel.lower()
        is_next_api = bool(_NEXT_APP_ROUTE_RE.match(norm_rel) or _NEXT_PAGES_ROUTE_RE.match(norm_rel))
        skip_backend_patterns = (
            lower_rel.endswith(_FE_COMPONENT_EXTS)
            or (bool(_FE_COMPONENT_DIR_RE.search(norm_rel)) and not is_next_api and not lower_rel.endswith(".go"))
        )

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
        m_route = _NEXT_APP_ROUTE_RE.match(norm_rel) or _NEXT_PAGES_ROUTE_RE.match(norm_rel)
        if m_route:
            route_raw = "/" + m_route.group(1)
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
        chi_spans = _go_chi_prefix_map(content) if lower_rel.endswith(".go") else []
        same_file_mounts: Dict[str, List[str]] = {}
        if not file_prefix:
            for (prefix, ident, module) in self.file_mounts[rel_path]:
                if module == ".":
                    same_file_mounts.setdefault(ident, []).append(prefix)
        for rx, _default_method in (() if skip_backend_patterns else _BACKEND_ROUTE_PATTERNS):
            for match in rx.finditer(content):
                route_raw = match.group(1)
                if class_prefix and not route_raw.startswith(class_prefix):
                    full_route = class_prefix.rstrip("/") + "/" + route_raw.lstrip("/")
                else:
                    full_route = route_raw
                if file_prefix:
                    full_route = _join_route(file_prefix, full_route)
                if chi_spans:
                    chi_prefix = _enclosing_chi_prefix(chi_spans, match.start())
                    if chi_prefix:
                        full_route = _join_route(chi_prefix, full_route)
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
        except Exception as _ts_exc:
            _ts_record_swallowed('graph.routes', _ts_exc)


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
            positive, negative = split_negations(list(patterns))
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
                prefixes: List[Optional[str]] = [_repo_rel_join(base_dir, rest) if rest else base_dir]
            else:
                mod_prefix = mod.replace(".", "/")
                # `src/` layout: `import mypkg.x` lives in `<root>/src/mypkg/x.py`.
                prefixes = [mod_prefix, f"src/{mod_prefix}"]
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
                rel_base = _repo_rel_join(src_dir, mod)
                bases = [rel_base] if rel_base is not None else []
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
            c_cand = _repo_rel_join(src_dir, mod)
            return [c_cand] if c_cand and c_cand in indexed_files else []

        if ext == ".rs" and mod.startswith(("crate::", "super::", "self::")):
            parts = mod.split("::")[1:]
            if parts:
                rel = "/".join(parts)
                for cand in (f"{rel}.rs", f"{rel}/mod.rs", f"src/{rel}.rs", f"src/{rel}/mod.rs"):
                    if cand in indexed_files:
                        return [cand]
            return []

        return []


