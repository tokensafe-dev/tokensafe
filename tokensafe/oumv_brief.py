"""One-call file brief for OUMV.

`observe` answers "what surface does this workspace expose", `smart_read_file`
answers "what does this symbol contain", and `understand(impact)` answers "who
depends on it". Reading one component used to cost three or four calls plus a
manual merge. `build_brief` composes the same primitives into one payload:
skeleton, exports, public props, mutable module state and every call site.
"""
from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import re
import time
from typing import Any, Dict, List, Optional

from tokensafe.graph_engine import GraphEngine

_MAX_SKELETON_CHARS = 16000
_MAX_ITEMS = 40


def _read_text(path: str) -> str:
    try:
        if os.path.getsize(path) > 2 * 1024 * 1024:
            return ""
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _braced_block(code: str, open_idx: int) -> Optional[str]:
    depth = 0
    for i in range(open_idx, len(code)):
        ch = code[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return code[open_idx + 1:i]
    return None


_DESTRUCTURE_LEAD_RE = re.compile(r"^\s*(?:\(\s*|function\s*[\w$]*\s*(?:<[^>]*>)?\s*\(\s*)?$")
_OPENERS = {"{": "}", "[": "]", "(": ")", "<": ">"}
_CLOSERS = {v: k for k, v in _OPENERS.items()}


def _strip_js_comments(text: str) -> str:
    """Drops `//` and `/* */` comments; string and template literals are kept."""
    out: List[str] = []
    i, n = 0, len(text)
    quote: Optional[str] = None
    while i < n:
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end == -1 else end
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _scan_top_level(text: str):
    """Yields (index, char, depth) outside string literals; `=>` is not a `>`."""
    depth = 0
    quote: Optional[str] = None
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch in _OPENERS:
            depth += 1
        elif ch in _CLOSERS and not (ch == ">" and i > 0 and text[i - 1] == "="):
            depth = max(0, depth - 1)
        yield i, ch, depth
        i += 1


def _split_top_level(text: str, sep: str) -> List[str]:
    """Splits on `sep` outside (), [], {}, <> and string literals."""
    parts: List[str] = []
    start = 0
    for i, ch, depth in _scan_top_level(text):
        if ch == sep and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _top_level_index(text: str, ch_wanted: str) -> int:
    for i, ch, depth in _scan_top_level(text):
        if ch == ch_wanted and depth == 0:
            if ch_wanted == "=" and (text[i + 1:i + 2] in ("=", ">") or text[i - 1:i] in ("!", "<", ">", "=")):
                continue
            return i
    return -1


def _js_braced_block(code: str, open_idx: int) -> Optional[str]:
    """Like `_braced_block`, but braces inside strings and comments do not count."""
    depth = 0
    i, n = open_idx, len(code)
    quote: Optional[str] = None
    while i < n:
        ch = code[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ("'", '"', "`"):
            quote = ch
        elif code.startswith("//", i):
            end = code.find("\n", i)
            i = n if end == -1 else end
            continue
        elif code.startswith("/*", i):
            end = code.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return code[open_idx + 1:i]
        i += 1
    return None


def _parse_members(body: str) -> List[Dict[str, Any]]:
    members: List[Dict[str, Any]] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("//", "/*", "*", "*/")):
            continue
        line = line.rstrip(",").rstrip(";").strip()
        m = re.match(r"(?:readonly\s+)?([A-Za-z_$][\w$]*)(\?)?\s*:\s*(.+)$", line)
        if m:
            members.append({
                "name": m.group(1),
                "optional": bool(m.group(2)),
                "type": m.group(3).strip(),
            })
        elif re.match(r"^[A-Za-z_$][\w$]*$", line):
            members.append({"name": line, "optional": False, "type": "unknown"})
    return members[:_MAX_ITEMS]


def _extract_public_props(code: str, component_names: List[str]) -> Optional[Dict[str, Any]]:
    """Best-effort props contract: named interface/type first, destructuring second."""
    candidates: List[str] = []
    for name in component_names:
        for type_name in (f"{name}Props", f"{name}Properties", "Props"):
            if type_name not in candidates:
                candidates.append(type_name)

    for type_name in candidates:
        decl = re.search(
            rf"(?:export\s+)?(?:interface\s+{re.escape(type_name)}\b[^{{]*|type\s+{re.escape(type_name)}\s*=\s*)",
            code,
        )
        if not decl:
            continue
        open_idx = code.find("{", decl.end())
        if open_idx == -1:
            continue
        body = _braced_block(code, open_idx)
        if not body:
            continue
        members = _parse_members(body)
        if members:
            return {
                "name": type_name,
                "source": "type_literal",
                "members": members,
                "confidence": "probable",
            }

    for name in component_names:
        decl = re.search(
            rf"(?:function\s+{re.escape(name)}\s*(?:<[^>]*>)?\s*\(|"
            rf"const\s+{re.escape(name)}\s*(?::[^=]+)?=\s*(?:React\.)?(?:memo|forwardRef)?\s*\()",
            code,
        )
        if not decl:
            continue
        open_idx = code.find("{", decl.end())
        if open_idx == -1:
            continue
        # The brace must open the first parameter (`Foo({` / `memo(({` /
        # `memo(function Foo({`), never the function body of `Foo(props) {`.
        if not _DESTRUCTURE_LEAD_RE.match(_strip_js_comments(code[decl.end():open_idx])):
            continue
        body = _js_braced_block(code, open_idx)
        if not body:
            continue
        members: List[Dict[str, Any]] = []
        for part in _split_top_level(_strip_js_comments(body), ","):
            part = " ".join(part.split())
            if not part or part.startswith("..."):
                continue
            colon = _top_level_index(part, ":")
            equals = _top_level_index(part, "=")
            cut = min(i for i in (colon, equals, len(part)) if i >= 0)
            raw_name = part[:cut].strip()
            if not re.match(r"^[A-Za-z_$][\w$]*$", raw_name):
                continue
            type_str = ""
            if colon >= 0 and (equals < 0 or colon < equals):
                type_str = part[colon + 1:equals if equals > colon else len(part)].strip()
            members.append({
                "name": raw_name,
                "optional": equals >= 0,
                "type": type_str or "unknown",
            })
        if members:
            return {
                "name": None,
                "source": "destructured_params",
                "members": members[:_MAX_ITEMS],
                "confidence": "probable",
            }
    return None


_JS_STATE_RE = re.compile(r"^(?:export\s+)?(let|var)\s+([A-Za-z_$][\w$]*)")
_PY_STATE_RE = re.compile(r"^([A-Za-z_][\w]*)\s*(?::[^=]+)?=")


def _extract_module_state(code: str, ext: str, lines: List[str]) -> List[Dict[str, Any]]:
    """Mutable module-level state: `let`/`var` in JS/TS, globals in Python."""
    out: List[Dict[str, Any]] = []
    if ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
        for line_no, line in enumerate(lines, 1):
            m = _JS_STATE_RE.match(line)
            if m:
                out.append({
                    "name": m.group(2),
                    "kind": m.group(1),
                    "line": line_no,
                    "snippet": line.strip()[:120],
                })
    elif ext == ".py":
        for line_no, line in enumerate(lines, 1):
            if not line or line[0].isspace():
                continue
            stripped = line.lstrip()
            if stripped.startswith(("def ", "class ", "import ", "from ", "@", "#")):
                continue
            m = _PY_STATE_RE.match(line)
            if m:
                out.append({
                    "name": m.group(1),
                    "kind": "module_global",
                    "line": line_no,
                    "snippet": line.strip()[:120],
                })
    return out[:20]


def _declaration_line(lines: List[str], sym: Any) -> str:
    """The line that declares `sym`. A decorated symbol's range starts at its
    first decorator (`@Component(...)`), so line_start alone would hide the
    `export` keyword on the declaration below it."""
    start = sym.line_start
    if not 0 < start <= len(lines):
        return ""
    end = min(len(lines), max(start, sym.line_end or start), start + 40)
    name_re = re.compile(rf"\b{re.escape(sym.name)}\b") if sym.name else None
    for idx in range(start - 1, end):
        text = lines[idx]
        if text.lstrip().startswith("@"):
            continue
        if name_re is None or name_re.search(text):
            return text
    return lines[start - 1]


def _is_symbol_exported(ext: str, sym: Any, sig_line: str, lines: List[str]) -> bool:
    name = sym.name or ""
    if ext == ".go":
        return bool(name and name[0].isupper())
    if ext == ".py":
        return bool(name and not name.startswith("_"))
    if re.match(r"\s*export\b", sig_line) or re.match(r"\s*export\b", sym.signature or ""):
        return True
    # Check declaration start line and up to 2 preceding lines for multiline TS/JS exports.
    start = max(1, sym.line_start or 1)
    for idx in range(max(0, start - 3), min(len(lines), start)):
        if re.match(rf"\s*export\b.*\b{re.escape(name)}\b", lines[idx]):
            return True
    return False


def _file_symbols(graph: Any, rel: str, lines: List[str]) -> List[Dict[str, Any]]:
    ext = os.path.splitext(rel)[1].lower()
    out: List[Dict[str, Any]] = []
    for key in graph.file_symbols.get(rel, []):
        sym = graph.symbols.get(key)
        if not sym:
            continue
        sig_line = _declaration_line(lines, sym)
        # Prefer the real declaration line when AST signature points at a chained call like `.post(`.
        signature = sym.signature
        if signature and signature.lstrip().startswith(".") and sig_line.strip():
            signature = sig_line.strip()
        out.append({
            "name": sym.name,
            "kind": sym.kind,
            "lines": [sym.line_start, sym.line_end],
            "signature": signature,
            "exported": _is_symbol_exported(ext, sym, sig_line, lines),
        })
    return out[:_MAX_ITEMS]


def _node_info(graph: Any, node: str) -> Dict[str, Any]:
    if node.startswith("file:"):
        return {"type": "file", "file": node[5:]}
    sym = graph.symbols.get(node)
    if sym:
        return {"type": "symbol", "name": sym.name, "kind": sym.kind, "file": sym.file_path}
    return {"type": "node", "id": node}


def _call_sites(graph: Any, names: List[str], impact: Dict[str, Any]) -> Dict[str, Any]:
    graph_sites: List[Dict[str, Any]] = []
    seen: set = set()
    for name in names:
        for node in graph.rev_edges.get(f"call:{name}", set()):
            info = _node_info(graph, node)
            key = (info.get("type"), info.get("file"), info.get("name"), info.get("id"))
            if key in seen:
                continue
            seen.add(key)
            info["via"] = name
            info["confidence"] = "probable"
            graph_sites.append(info)
    for dep in impact.get("directDependents", []):
        file_ref = dep.get("file") or dep.get("id") or ""
        key = ("dependent", file_ref)
        if key in seen:
            continue
        seen.add(key)
        graph_sites.append({
            "type": dep.get("type") or "file",
            "file": file_ref,
            "name": dep.get("name"),
            "via": "import_edge",
            "confidence": "probable",
        })
    text_level = impact.get("textLevelReferences", [])
    return {
        "graph": graph_sites[:25],
        "textLevel": text_level[:25],
        "total": len(graph_sites) + len(text_level),
    }


_COMPACT_CALL_SITES = 15
_COMPACT_SKELETON_CHARS = 5000
_COMPACT_BRIEF_BYTES = 8400


_DYNAMIC_DISPATCH_RE = re.compile(r"\b(?:getattr|setattr|importlib\.import_module|eval|exec|__import__)\s*\(")
_UNTYPED_PY_DEF_RE = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(([^)]*)\)\s*:")
_ANY_HINT_RE = re.compile(r"\bAny\b|:\s*any\b")


def _detect_static_unknowns(
    code: str,
    ext: str,
    symbols: List[Dict[str, Any]],
    call_sites: Dict[str, Any],
    impact: Dict[str, Any],
) -> List[Dict[str, str]]:
    """List semantic facts static graph inspection cannot establish on its own."""
    unknowns: List[Dict[str, str]] = []
    if code and _DYNAMIC_DISPATCH_RE.search(code):
        unknowns.append({
            "area": "dynamic_dispatch",
            "reason": "Dynamic attribute/module dispatch present; static call graph cannot prove all edges.",
            "requires": "live_runtime",
        })
    if ext == ".py" and code:
        untyped = [
            m.group(1)
            for line in code.splitlines()
            for m in (_UNTYPED_PY_DEF_RE.match(line),)
            if m and not m.group(1).startswith("_")
        ]
        if untyped:
            unknowns.append({
                "area": "return_types",
                "reason": f"{len(untyped)} public function(s) lack return annotations (e.g. {untyped[0]}).",
                "requires": "review_or_test",
            })
    if code and _ANY_HINT_RE.search(code):
        unknowns.append({
            "area": "type_erasure",
            "reason": "`Any`/`any` annotations leave runtime payload shapes unverified by static signatures.",
            "requires": "live_runtime",
        })
    if not call_sites.get("graph") and call_sites.get("textLevel"):
        unknowns.append({
            "area": "caller_resolution",
            "reason": "Call sites resolved only via text-level scan; import/call edges are unconfirmed.",
            "requires": "live_runtime",
        })
    if (impact.get("textLevelCoverage") or {}).get("partial"):
        unknowns.append({
            "area": "bounded_call_scan",
            "reason": "Text-level caller scan hit coverage cap; additional callers may exist.",
            "requires": "full_search",
        })
    try:
        from tokensafe.file_kinds import contains_async_work_markers
        if code and contains_async_work_markers(code):
            unknowns.append({
                "area": "async_side_effects",
                "reason": "Async/background task markers present; execution timing and side effects are unknown statically.",
                "requires": "live_runtime",
            })
    except Exception as _ts_exc:
        _ts_record_swallowed('oumv_brief', _ts_exc)
    return unknowns


def _compact_brief(brief: Dict[str, Any]) -> Dict[str, Any]:
    """Keeps the brief under the MCP transport cap before the guard sees it.

    The 16 KB skeleton alone exceeds the 8.8 KB wire budget; the Zero-Spill
    fold then dropped call sites and coverage. A compact brief keeps every
    top-level key, caps long arrays with an explicit `_omitted` count and
    trims the skeleton last, so the caller can still decide to pass
    verbose=True instead of expanding an opaque marker.
    """
    for key in ("exports", "moduleState"):
        items = brief.get(key)
        if isinstance(items, list) and len(items) > _COMPACT_CALL_SITES:
            brief[key] = items[:_COMPACT_CALL_SITES] + [{"_omitted": len(items) - _COMPACT_CALL_SITES}]
    # Trim noisy textLevel hits first (max 5, 120-char snippet) so skeleton stays useful.
    call_sites = brief.get("callSites")
    if isinstance(call_sites, dict):
        tl = call_sites.get("textLevel")
        if isinstance(tl, list):
            trimmed_tl = []
            for item in tl[:5]:
                if isinstance(item, dict) and isinstance(item.get("text"), str) and len(item["text"]) > 120:
                    trimmed_tl.append({**item, "text": item["text"][:120]})
                else:
                    trimmed_tl.append(item)
            if len(tl) > 5:
                trimmed_tl.append({"_omitted": len(tl) - 5})
            call_sites["textLevel"] = trimmed_tl
        gr = call_sites.get("graph")
        if isinstance(gr, list) and len(gr) > _COMPACT_CALL_SITES:
            call_sites["graph"] = gr[:_COMPACT_CALL_SITES] + [{"_omitted": len(gr) - _COMPACT_CALL_SITES}]
    skeleton = str(brief.get("skeleton") or "")
    if len(skeleton) > _COMPACT_SKELETON_CHARS:
        skeleton = skeleton[:_COMPACT_SKELETON_CHARS] + "\n// [brief: skeleton truncated; pass verbose=true for the full view]"
        brief["skeleton"] = skeleton
    suffix = "\n// [brief: skeleton truncated]"
    for _ in range(16):
        raw_json = json.dumps(brief, ensure_ascii=False, separators=(",", ":"))
        if len(raw_json) <= _COMPACT_BRIEF_BYTES:
            break
        current = str(brief.get("skeleton") or "")
        if len(current) <= 2500:
            break
        over = len(raw_json) - _COMPACT_BRIEF_BYTES
        keep = max(2500, len(current) - max(over, 500) - len(suffix))
        candidate = current[:keep] + suffix
        if len(candidate) >= len(current):
            break
        brief["skeleton"] = candidate
    return brief


def _runtime_live(workspace: str) -> bool:
    """Cheap liveness probe: a trusted descriptor whose port is listening."""
    try:
        from tokensafe.oumv_gateway import OUMVGateway
        return bool(OUMVGateway.get_live_ports(workspace))
    except Exception:
        return False


def _enrich_live_brief(workspace: str, brief: Dict[str, Any], timeout: float = 0.6) -> None:
    """Attach compact live runtime facts to `brief` under a strict time budget."""
    started = time.monotonic()
    rel = str(brief.get("target") or "")
    ext = os.path.splitext(rel)[1].lower()
    is_fe = ext in (".tsx", ".jsx", ".vue", ".svelte")
    is_js_ts = ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
    runtime_hint = "frontend" if is_fe else ("auto" if is_js_ts else "backend")
    try:
        from tokensafe.oumv_gateway import OUMVGateway
        fe, be = OUMVGateway.get_endpoints(workspace_dir=workspace)
        if runtime_hint == "auto":
            runtime_hint = "frontend" if fe and not be else ("backend" if be and not fe else "frontend")
        target_url = (fe if runtime_hint == "frontend" else be) or fe or be
        if not target_url or not target_url.get("url"):
            return
        if (time.monotonic() - started) > timeout:
            brief.setdefault("evidence", {})["liveSkippedReason"] = "timeout"
            return

        endpoint_url = target_url["url"]
        token = target_url.get("authToken") or target_url.get("sessionToken")
        params: Dict[str, Any] = {"level": "surface"}
        if brief.get("symbol"):
            params["target"] = str(brief["symbol"])
        surface = OUMVGateway._rpc_call(
            endpoint_url, "oumv/observe", params, timeout=max(0.15, timeout - (time.monotonic() - started)), token=token
        )
        if not isinstance(surface, dict):
            return
        data = surface.get("data") if isinstance(surface.get("data"), dict) else surface
        live_info: Dict[str, Any] = {}
        export_names = {str(e.get("name") or "") for e in (brief.get("exports") or []) if isinstance(e, dict)}
        if brief.get("symbol"):
            export_names.add(str(brief["symbol"]))

        if runtime_hint == "frontend":
            comps = data.get("components") or data.get("nodes") or []
            matched = []
            if isinstance(comps, list):
                for comp in comps:
                    if not isinstance(comp, dict):
                        continue
                    cname = str(comp.get("name") or comp.get("component") or "")
                    cfile = str(comp.get("file") or comp.get("source") or "")
                    if (cname and cname in export_names) or (cfile and rel and rel.endswith(cfile.lstrip("./"))):
                        matched.append(comp)
            if matched:
                first = matched[0]
                props_val = first.get("props") if "props" in first else first.get("signals")
                live_info["mounted"] = bool(first.get("mounted", True))
                if props_val is not None:
                    live_info["activeProps"] = json.dumps(props_val, ensure_ascii=False)[:512]
            route_val = data.get("route") or data.get("url") or surface.get("route")
            if route_val:
                live_info["renderedRoute"] = str(route_val)[:200]
        else:
            endpoints = data.get("endpoints") or []
            matched_routes = []
            if isinstance(endpoints, list):
                for ep in endpoints:
                    if not isinstance(ep, dict):
                        continue
                    efile = str(ep.get("file") or ep.get("handlerFile") or "")
                    ehandler = str(ep.get("handler") or ep.get("symbol") or "")
                    if (efile and rel and rel.endswith(efile.lstrip("./"))) or (ehandler and any(n in ehandler for n in export_names if n)):
                        matched_routes.append(
                            {
                                "method": ep.get("method"),
                                "path": ep.get("path"),
                                "middleware": (ep.get("middleware") or [])[:6],
                            }
                        )
            if matched_routes:
                live_info["matchedRoutes"] = matched_routes[:5]
                mws = matched_routes[0].get("middleware") or []
                if mws:
                    live_info["middleware"] = mws[:8]
            traces = data.get("traces") or data.get("recentTraces") or []
            if isinstance(traces, list) and traces and isinstance(traces[0], dict):
                t0 = traces[0]
                live_info["lastTrace"] = {
                    k: t0.get(k)
                    for k in ("status", "latencyMs", "sqlCount", "error")
                    if k in t0
                }

        if live_info:
            brief["live"] = live_info
            ev = brief.setdefault("evidence", {})
            ev["provenance"] = "hybrid"
            sections = ev.setdefault("sections", {})
            sections["live"] = "runtime-confirmed"
    except Exception as exc:
        brief.setdefault("evidence", {})["liveSkippedReason"] = type(exc).__name__


def build_brief(workspace: str, target: str, symbol: Optional[str] = None,
                verbose: bool = False) -> Dict[str, Any]:
    """Builds the single-call brief for one file or symbol."""
    raw = (target or "").strip()
    evidence = {
        "provenance": "static",
        "sourceAdapter": "tokensafe-graph-engine",
        # The skeleton/exports/props/state/version are exact file text; only the
        # text-level call sites are probable (graph edges are confirmed).
        "confidence": "mixed",
        "static": True,
        "sections": {
            "file": "confirmed",
            "skeleton": "confirmed",
            "exports": "confirmed",
            "publicProps": "confirmed",
            "moduleState": "confirmed",
            "callSites": "probable",
        },
    }
    if not raw:
        return {
            "target": raw,
            "targetResolved": False,
            "error": "target or path is required",
            "warnings": ["target or path is required"],
            "evidence": evidence,
        }

    graph = GraphEngine.get_instance(workspace)
    graph.scan()
    # One graph version for the whole brief: tool calls run concurrently, and a
    # rescan publishing between two lookups mixed file_symbols of one version
    # with symbols of another.
    with graph.snapshot():
        brief = _build_brief_from_graph(graph, raw, symbol, evidence)
    # The brief is static either way; this says whether a live dev server was
    # reachable, so the caller knows a runtime-confirmed answer exists.
    brief["runtime"] = "LIVE" if _runtime_live(workspace) else "STATIC"
    if (
        brief["runtime"] == "LIVE"
        and brief.get("targetResolved")
        and os.environ.get("TOKENSAFE_OUMV_BRIEF_LIVE", "1").strip().lower() not in ("0", "false", "no")
    ):
        _enrich_live_brief(workspace, brief, timeout=0.6)
    return brief if verbose else _compact_brief(brief)


def _build_brief_from_graph(graph: Any, raw: str, symbol: Optional[str], evidence: Dict[str, Any]) -> Dict[str, Any]:
    rel = graph._as_repo_rel(raw)
    target_symbol = (symbol or "").strip() or None
    warnings: List[str] = []

    if rel not in graph.file_stats and rel not in graph.file_symbols:
        # A bare component name is a valid brief target too.
        matches = [
            key for key, sym in graph.symbols.items()
            if sym.name == rel or key.endswith(f"::{rel}")
        ]
        if matches:
            stem = os.path.splitext(os.path.basename(rel))[0].lower()

            def _rank(key: str) -> tuple:
                sym = graph.symbols[key]
                file_stem = os.path.splitext(os.path.basename(sym.file_path))[0].lower()
                return (
                    0 if file_stem == stem else 1,
                    0 if sym.signature.lstrip().startswith("export") else 1,
                    sym.file_path,
                )

            matches.sort(key=_rank)
            target_symbol = target_symbol or graph.symbols[matches[0]].name
            rel = graph.symbols[matches[0]].file_path
        else:
            return {
                "target": raw,
                "targetResolved": False,
                "warnings": ["target not found in the graph index"],
                "suggestions": graph._suggest_targets(rel),
                "evidence": evidence,
            }

    full = os.path.join(graph.root_dir, rel)
    code = _read_text(full)
    lines = code.splitlines() if code else []
    ext = os.path.splitext(rel)[1].lower()

    symbols = _file_symbols(graph, rel, lines)
    exported = [s for s in symbols if s["exported"]] or symbols
    component_names = [s["name"] for s in exported if s["name"][:1].isupper()]
    if not component_names:
        component_names = [os.path.splitext(os.path.basename(rel))[0]]

    props = None
    if ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
        props = _extract_public_props(code, component_names)
    module_state = _extract_module_state(code, ext, lines)

    skeleton = ""
    try:
        skeleton = graph.graph_guided_skeletonize(
            full, target_symbol, include_deps=True, dep_mode="signature"
        )
    except Exception:
        skeleton = ""
    if not skeleton:
        try:
            from tokensafe.skeletonizer import Skeletonizer
            skel_path, _orig, _skel = Skeletonizer.get_skeleton_file(full, target_symbol)
            skeleton = _read_text(skel_path) if skel_path else ""
        except Exception:
            skeleton = ""
    if len(skeleton) > _MAX_SKELETON_CHARS:
        skeleton = skeleton[:_MAX_SKELETON_CHARS] + "\n// [brief: skeleton truncated]"
        warnings.append(f"skeleton truncated at {_MAX_SKELETON_CHARS} chars")

    impact = graph.get_static_impact(rel)
    names = [s["name"] for s in exported]
    if target_symbol and target_symbol not in names:
        names.insert(0, target_symbol)
    call_sites = _call_sites(graph, names, impact)
    if not call_sites["graph"] and call_sites["textLevel"]:
        warnings.append(
            "no static import/call edge; call sites are probable text-level references"
        )
    if impact.get("textLevelCoverage", {}).get("partial"):
        warnings.append("text-level call-site scan was bounded")

    unknowns = _detect_static_unknowns(code, ext, symbols, call_sites, impact)

    brief: Dict[str, Any] = {
        "target": rel,
        "targetResolved": True,
        "targetKind": "symbol" if target_symbol else "file",
        "file": graph._file_facts(rel),
        "exports": exported,
        "publicProps": props,
        "moduleState": module_state,
        "skeleton": skeleton,
        "callSites": call_sites,
        "unknowns": unknowns,
        "warnings": warnings + impact.get("warnings", []),
        "coverage": {
            "textLevel": impact.get("textLevelCoverage"),
            "skeletonChars": len(skeleton),
            "symbols": len(symbols),
        },
        "evidence": evidence,
    }
    if target_symbol:
        brief["symbol"] = target_symbol
    return brief
