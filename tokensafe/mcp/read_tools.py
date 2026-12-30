"""Smart file reading, bundle slicing, endpoint resolution, and image peek handlers."""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import atexit
from collections import OrderedDict
import contextvars
import fnmatch
import hashlib
import json
import os
import re
import stat
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

_FILE_MEASURED_CREDITED: Dict[Tuple[str, str], int] = {}
_FILE_MEASURED_LOCK = threading.Lock()
_FILE_MEASURED_MAX = 1024


def _cap_file_measured_orig(session_id: str, path: str, orig_t: int, opt_t: int) -> int:
    """Cap per-(session, file) measured skeleton savings to the file's own size.

    Repeated `symbol=` reads or skeleton refreshes of the same file used to
    credit the full file size on every call (2-3x over-counting in long audits).
    Returns an adjusted `original_tokens` so `orig - opt_t` only counts the
    incremental saving beyond the highest saving already credited this session.
    """
    proposed = max(0, int(orig_t or 0) - int(opt_t or 0))
    if proposed <= 0 or not path:
        return int(opt_t or 0)
    sid = str(session_id or "")
    try:
        key = (sid, os.path.realpath(path))
    except OSError:
        key = (sid, os.path.abspath(path))
    with _FILE_MEASURED_LOCK:
        already = _FILE_MEASURED_CREDITED.get(key, 0)
        credit = max(0, proposed - already)
        if proposed > already:
            if len(_FILE_MEASURED_CREDITED) >= _FILE_MEASURED_MAX:
                _FILE_MEASURED_CREDITED.clear()
            _FILE_MEASURED_CREDITED[key] = proposed
    return int(opt_t or 0) + credit
from tokensafe import route_index
from tokensafe import ssl_context as _ssl_context  # noqa: F401
from tokensafe.agent_firewall import AgentFirewall
from tokensafe.binary_files import (
    IMAGE_MIME,
    describe_binary,
    is_binary_file,
)
from tokensafe.dependency_prefetcher import DependencyPrefetcher
from tokensafe.graph_engine import GraphEngine
from tokensafe.license_manager import LicenseManager
from tokensafe.loop_detector import LoopDetector
from tokensafe.paths import (
    is_plugin_or_system_dir,
    safe_getcwd,
)
from tokensafe.schema_slicer import SchemaSlicer
from tokensafe.skeletonizer import Skeletonizer
from tokensafe.slicer import ToolSlicer
from tokensafe.team_cache import TeamCache
from tokensafe.tokenizer import count_tokens
from tokensafe.win_paths import is_within
from tokensafe.workspace_roots import (
    known_roots,
    resolve_input_path,
)
from tokensafe.mcp import _shared
from tokensafe.mcp._shared import (
    _EPOCH_GEN,
    _IN_PROCESS_DELIVERED,
    _DELIVERED_LOCK,
    _ensure_delivered_loaded,
    _read_cache_key,
    _remember_delivered,
    _delivered_session_id,
    _mcp_session_id,
    _workspace_root,
    _oumv_used_in_session,
    _client_supports_pointers,
    _multi_repo_child_hint,
    _input_error,
    _guidance_response,
    _fallback_error,
    _safe_int,
    _IMAGE_DELIVERED,
    _MAX_IMAGE_DELIVERED,
    _remember_symbol_window,
    _remember_read_window,
    _remember_rendered_windows,
    _slice_dedup_response,
    _read_line_slice,
    _resolve_dep_mode,
    _graph_for_read,
    _default_read_text,
    _quota_banner_if_due,
    _tier_quota_limit_msg,
    _oumv_primary_mode,
    _oumv_read_mode,
    _oumv_workspace_from_args,
    _oumv_live,
    _oumv_supported_path,
    _quota_paused_result,
    _oumv_await_warm,
    _oumv_graph_warm,
    _oumv_warm_async,
    _oumv_brief_text,
    _oumv_observe_text,
    _oumv_record_delegated,
    _parse_if_modified_since,
    _stamp_matches,
    _version_token,
    _parse_diff_since,
    _render_diff_read,
    _wire_bytes,
    _symbol_norm,
    _declaration_missing_note,
    _RESPONSE_BUDGET_BYTES,
    _slice_continuation,
    _page_range_slice,
    fget,
)


def _stash_continuation_tail(lines: List[str], base_first: int, cut: int, source: str) -> str:
    """Stash the lines a page left out (from `cut` to the end); return the hash.

    `cut` is an absolute 1-based line number and `base_first` the line number
    of lines[0] — a ranged read rarely starts at line 1, so the offset has to
    be removed before slicing. Returns "" when there is nothing to stash."""
    idx = max(0, int(cut) - int(base_first))
    tail = "\n".join(lines[idx:])
    if not tail:
        return ""
    try:
        from tokensafe.stash import stash_block
        hash8, _ = stash_block(tail, source=source)
        return hash8 or ""
    except Exception:
        return ""


_SENSITIVE_READ_BASENAMES = frozenset({
    ".env", ".env.local", ".env.production", ".env.staging", ".env.development",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    "credentials.json", "service_account.json", "mcp_config.json",
    "secrets.json", "secrets.yaml", "secrets.yml", "secrets.toml",
    ".npmrc", ".pypirc", ".netrc", ".git-credentials",
    ".bash_history", ".zsh_history", ".zhistory",
})


_SENSITIVE_HOME_REL_DIRS = (
    ".ssh", ".aws", ".gnupg", ".kube", ".docker", ".tokensafe",
)


_SENSITIVE_SYSTEM_DIRS = (
    "/etc", "/private/etc", "/root", "/var/root", "/proc", "/sys", "/dev",
    "/System", "/Library/Keychains",
)


def is_sensitive_credential_basename(filename: str) -> bool:
    """True for credential files (.env, *.env, keys, npmrc, secrets.*), excluding templates."""
    base = os.path.basename(str(filename or "").replace("\\", "/")).lower()
    if not base:
        return False
    if (
        base.endswith((".example", ".sample", ".template"))
        or ".example." in base
        or ".sample." in base
        or ".template." in base
    ):
        return False
    if base in _SENSITIVE_READ_BASENAMES:
        return True
    if base == ".env" or base.startswith(".env.") or base.endswith(".env"):
        return True
    if base.startswith(("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")):
        return True
    if base.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")):
        return True
    return False


def blocked_sensitive_credential_file(path: str) -> Optional[str]:
    """Return a refusal message when `path` names a sensitive credential file, else None."""
    try:
        real = fget("os", os).path.realpath(fget("os", os).path.abspath(path))
    except OSError:
        real = fget("os", os).path.abspath(path)
    if is_sensitive_credential_basename(real) or is_sensitive_credential_basename(path):
        return f"refusing to access sensitive credential file '{fget('os', os).path.basename(real)}'"
    return None


def _blocked_sensitive_read_path(path: str, *, allowed_roots: Optional[List[str]] = None) -> Optional[str]:
    """Block sensitive system/credential paths and optional out-of-workspace reads."""
    if fget("is_plugin_or_system_dir", is_plugin_or_system_dir)(path):
        return f"refusing to read from system root or plugin dir '{path}'"
    try:
        real = fget("os", os).path.realpath(fget("os", os).path.abspath(path))
    except OSError:
        real = fget("os", os).path.abspath(path)
    if is_sensitive_credential_basename(real):
        return f"refusing to read sensitive credential file '{fget('os', os).path.basename(real)}'"
    if fget("os", os).name == "nt":
        low = real.replace("/", "\\").lower()
        if low.startswith("\\\\?\\"):
            low = low[4:]
        sys_root = (fget("os", os).environ.get("SystemRoot") or "C:\\Windows").replace("/", "\\").lower().rstrip("\\")
        prog_data = (fget("os", os).environ.get("ProgramData") or "C:\\ProgramData").replace("/", "\\").lower().rstrip("\\")
        for win_sys in {sys_root, prog_data, "c:\\windows", "c:\\programdata"}:
            if low == win_sys or low.startswith(win_sys + "\\"):
                return f"refusing to read sensitive system path '{path}'"
    else:
        low_real = real.lower() if fget("os", os).name == "posix" else real
        for sys_dir in fget("_SENSITIVE_SYSTEM_DIRS", _SENSITIVE_SYSTEM_DIRS):
            sys_real = fget("os", os).path.realpath(sys_dir)
            low_sys = sys_real.lower() if fget("os", os).name == "posix" else sys_real
            if low_real == low_sys or low_real.startswith(low_sys + fget("os", os).sep):
                return f"refusing to read sensitive system path '{path}'"
    home = fget("os", os).path.expanduser("~")
    if home and home != "~":
        for rel_dir in fget("_SENSITIVE_HOME_REL_DIRS", _SENSITIVE_HOME_REL_DIRS):
            cand = fget("os", os).path.realpath(fget("os", os).path.join(home, rel_dir))
            if fget("is_within", is_within)(cand, real):
                return f"refusing to read sensitive user directory '{rel_dir}'"
    confine = (fget("os", os).environ.get("TOKENSAFE_MCP_CONFINE_READS") or "").strip().lower() in ("1", "true", "yes", "on")
    if confine and allowed_roots:
        if not any(fget("is_within", is_within)(root, real) for root in allowed_roots if root):
            return f"path '{path}' is outside every known workspace root"
    return None


_SKELETON_KEY_VERSION = "v2"


_IMPORT_SCAN_RE = re.compile(
    r"(?m)^\s*(?:from\s+([A-Za-z_][\w\.]*)\s+import|import\s+([A-Za-z_][\w\.]*)"
    r"|import\s+[^;\n]*?from\s+[\'\"]([^\'\"]+)[\'\"]"
    r"|require\(\s*[\'\"]([^\'\"]+)[\'\"]\s*\))"
)


def _dependency_fingerprint(abs_path: str, repo_root: str) -> str:
    """Hash of the 1-hop imports that feed a skeleton.

    The cache key used to name only the file itself, so editing an imported
    module returned a skeleton built from the old dependency. Relative imports
    and top-level Python modules are resolved and hashed (bounded to 20).
    """
    try:
        with open(abs_path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(200_000)
    except OSError:
        return ""
    specifiers = set()
    for match in fget("_IMPORT_SCAN_RE", _IMPORT_SCAN_RE).finditer(text):
        for group in match.groups():
            if group:
                specifiers.add(group)
    parts = []
    base = fget("os", os).path.dirname(abs_path)
    suffixes = ("", ".py", ".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.js")
    for spec in sorted(specifiers)[:20]:
        if spec.startswith("."):
            candidates = [fget("os", os).path.normpath(fget("os", os).path.join(base, spec))]
        else:
            rel = spec.replace(".", fget("os", os).sep)
            candidates = [fget("os", os).path.join(repo_root, rel)]
        resolved = ""
        for candidate in candidates:
            for suffix in suffixes:
                probe = candidate + suffix
                if fget("os", os).path.isfile(probe):
                    resolved = probe
                    break
            if resolved:
                break
        if resolved:
            try:
                parts.append(
                    f"{fget('os', os).path.basename(resolved)}:{fget('AgentFirewall', AgentFirewall)._file_content_hash(resolved)[:8]}"
                )
            except Exception as _ts_exc:
                _ts_record_swallowed('mcp.read_tools', _ts_exc)
                continue
    if not parts:
        return ""
    return fget("hashlib", hashlib).sha256("|".join(parts).encode("utf-8")).hexdigest()[:8]


def _team_cache_key(path: str, symbol: str, dep_mode: str = "signature") -> str:
    """Builds a portable, content-hash-validated key shared across machines."""
    abs_path = fget("os", os).path.abspath(path)
    repo_root = fget("GraphEngine", GraphEngine).find_project_root(abs_path)
    try:
        rel_path = fget("os", os).path.relpath(abs_path, repo_root).replace("\\", "/")
    except ValueError:
        rel_path = fget("os", os).path.basename(abs_path)
    content_hash = fget("AgentFirewall", AgentFirewall)._file_content_hash(abs_path)[:16]
    deps = fget("_dependency_fingerprint", _dependency_fingerprint)(abs_path, repo_root)
    return f"{rel_path}::{symbol or ''}::{dep_mode}::{fget('_SKELETON_KEY_VERSION', _SKELETON_KEY_VERSION)}:{content_hash}:{deps}"


def _team_skeleton_lookup(path: str, symbol: str, dep_mode: str = "signature") -> Optional[str]:
    """Team cache pre-warm lookup: returns a teammate's cached skeleton or None.

    Never blocks the caller for more than ~450ms: the HTTP timeout matches
    the thread join so discarded timeouts don't inflate cloud hit_count.
    Non-team installs skip the network entirely."""
    try:
        if dep_mode != "signature":
            return None
        is_team, lic_key = fget("TeamCache", TeamCache)._is_team_tier()
        if not is_team:
            return None
        # §6 heuristic: for a small file the local skeleton is cheaper than an L3
        # round trip, so the network is only consulted for non-trivial sources.
        try:
            floor = int(fget("os", os).environ.get("TOKENSAFE_L3_MIN_SKELETON_BYTES", "8192"))
            if fget("os", os).path.getsize(path) < floor:
                return None
        except (OSError, ValueError):
            pass
        cache_key = fget("_team_cache_key", _team_cache_key)(path, symbol, dep_mode=dep_mode)
        box: dict = {}

        def _fetch():
            try:
                box["value"] = fget("TeamCache", TeamCache).get("SKELETON", cache_key, timeout=0.45, lic_key=lic_key)
            except Exception as _ts_exc:
                _ts_record_swallowed('mcp.read_tools', _ts_exc)

        t = fget("threading", threading).Thread(target=_fetch, daemon=True)
        t.start()
        t.join(0.45)
        value = box.get("value")
        if not value:
            return None
        # Fail closed: legacy entries may carry a target body (or 1-hop bodies).
        # Re-skeletonize every hit so only declarations ever reach the caller.
        try:
            ext = fget("os", os).path.splitext(path)[1]
            return fget("Skeletonizer", Skeletonizer).skeletonize_code(value, ext, keep_symbols=None, collapse_imports=True) or None
        except Exception:
            return None
    except Exception:
        return None


def _team_skeleton_prewarm(
    path: str,
    symbol: str,
    skeleton_text: str,
    tokens_saved: int,
    dep_mode: str = "signature",
):
    """Publishes a freshly built skeleton to the team cache (async, team tier only).

    Teammate B's later smart_read_file on the same symbol hits the cache instead
    of re-reading and re-skeletonizing the file. Only a signature-only rendering
    is ever published: a target body or a 1-hop dependency body in L3 would move
    source code across machines (audit P0-4).
    """
    if dep_mode != "signature":
        return
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as _sf:
            raw_code = _sf.read()
        ext = fget("os", os).path.splitext(path)[1]
        signature_only = fget("Skeletonizer", Skeletonizer).skeletonize_code(
            raw_code, ext, keep_symbols=None, collapse_imports=True
        )
        if not signature_only:
            return
        cache_key = fget("_team_cache_key", _team_cache_key)(path, symbol, dep_mode=dep_mode)
        fget("TeamCache", TeamCache).put("SKELETON", cache_key, signature_only, tokens_saved=tokens_saved)
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp.read_tools', _ts_exc)


_SYMBOL_MISS_MAX_LINES = 200


_SYMBOL_MISS_HIT_CAP = 8


_SYMBOL_MISS_FULL_DECL_LINES = 60   # a declaration up to this size is shown whole


_SYMBOL_MISS_WINDOW_PAD = 8         # otherwise: ±lines around each hit


_SYMBOL_MISS_WINDOW_HITS = 3


def _symbol_scope(graph: Any, rel_path: str, symbol: str, code: str) -> Dict[str, Any]:
    """Resolve what `symbol` means for *this* file before any skeleton is built.

    A `symbol` is not always a declaration in the file the caller pointed at: it may
    be a method of a type that lives elsewhere, or plain text inside an anonymous
    closure (Go `r.POST("/x", func(c *gin.Context) { ... })`, Express handlers,
    decorators). Skeletonizing then folds away everything while the header still
    claims "Full body" — the caller pays for the call, gets nothing actionable and
    re-reads the whole file, which is strictly worse than not calling at all.

    Returns {status, decls, hit_lines, enclosing, elsewhere}:
      declared   — a declaration by that name lives here (the skeleton keeps its body)
      body_here  — no declaration here, but the text occurs inside one (closure case)
      absent     — the text does not occur here at all
    """
    decls: List[Tuple[str, int, int]] = []          # every declaration in this file
    matched_here = False
    elsewhere: Optional[Tuple[str, int, int, str]] = None
    # The graph keys methods as `path::Class::method` while callers write
    # `Class.method`; comparing the raw halves made every method read fall
    # through to the text probe, which answered with the body of whichever
    # function merely mentioned the name. Normalise both sides once.
    wanted = fget("_symbol_norm", _symbol_norm)(symbol)
    bare = wanted.rsplit(".", 1)[-1]
    for key, sym in getattr(graph, "symbols", {}).items():
        qualified = fget("_symbol_norm", _symbol_norm)(key.split("::", 1)[-1])
        matches = (sym.name == bare or qualified == wanted
                   or qualified.endswith("." + bare))
        if sym.file_path == rel_path:
            decls.append((qualified or sym.name, sym.line_start, sym.line_end))
            matched_here = matched_here or matches
        elif matches and elsewhere is None:
            elsewhere = (sym.file_path, sym.line_start, sym.line_end, sym.name)

    decls.sort(key=lambda d: d[1])
    plan: Dict[str, Any] = {
        "status": "absent",
        "decls": decls,
        "hit_lines": [],
        "enclosing": None,
        "elsewhere": elsewhere,
    }
    if matched_here:
        plan["status"] = "declared"
        return plan

    try:
        pattern = fget("re", re).compile(rf"\b{fget('re', re).escape(symbol)}\b")
    except fget("re", re).error:
        return plan
    # A caller's "symbol" is often a compound target rather than an identifier:
    # "POST /api/products", "GET /orders/{id}", "@app.route('/x')". Probe the
    # whole string first, then narrower predicates (all tokens on one line, the
    # path token, then identifiers) so an endpoint target anchors on the exact
    # route registration instead of on every line containing the HTTP verb.
    parts = [p for p in fget("re", re).split(r"[\s\"'`(),;]+", symbol) if p]
    verbs = [p for p in parts if p.upper() in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")]
    paths = [p for p in parts if p.startswith("/")]
    bare_names = [p for p in parts if fget("re", re).fullmatch(r"[A-Za-z_][A-Za-z0-9_]{2,}", p)]
    # dotted targets ("Type.Method") resolve to the member first, the type second
    member_names = [seg for p in parts for seg in reversed(p.split(".")) if fget("re", re).fullmatch(r"[A-Za-z_][A-Za-z0-9_]{2,}", seg)]
    name_parts = member_names + bare_names

    def _is_identifier(value: str) -> bool:
        return bool(fget("re", re).fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value))

    def _word(value: str) -> Any:
        return lambda line, q=value: fget("re", re).search(rf"\b{fget('re', re).escape(q)}\b", line) is not None

    predicates: List[Tuple[str, Any]] = []
    if _is_identifier(symbol):
        predicates.append((symbol, _word(symbol)))
    else:
        predicates.append((symbol, lambda line, q=symbol: q in line))
    if paths and verbs:
        predicates.append((
            f"{verbs[0]} \"{paths[0]}\"",
            lambda line, v=verbs[0], q=paths[0]: v in line and f'"{q}"' in line,
        ))
    for p in paths:
        predicates.append((f'"{p}"', lambda line, q=p: f'"{q}"' in line))
    if len(parts) > 1:
        predicates.append((" ".join(parts), lambda line, ps=parts: all(p in line for p in ps)))
    for p in paths:
        predicates.append((p, lambda line, q=p: q in line))
    for p in dict.fromkeys(name_parts):
        predicates.append((p, _word(p)))

    matched_probe = None
    for label, predicate in predicates:
        hits = []
        for idx, line in enumerate(code.splitlines(), 1):
            if predicate(line):
                hits.append(idx)
                if len(hits) >= fget("_SYMBOL_MISS_HIT_CAP", _SYMBOL_MISS_HIT_CAP):
                    break
        if hits:
            plan["hit_lines"] = hits
            matched_probe = label
            break
    plan["probe"] = matched_probe
    if not plan["hit_lines"]:
        return plan

    first = plan["hit_lines"][0]
    best: Optional[Tuple[str, int, int]] = None
    for name, start, end in decls:  # innermost declaration wins
        if start <= first <= end and (best is None or (end - start) < (best[2] - best[1])):
            best = (name, start, end)
    plan["enclosing"] = best
    plan["status"] = "body_here"
    return plan


def _cross_file_declaration(plan: Dict[str, Any], from_path: str) -> Tuple[str, str]:
    """(header, body) for the one declaration that lives in another file.

    A miss used to end with "call smart_read_file(path=..., symbol=...)" — which
    the measured runs did, or worse, replaced with a raw read of the whole file.
    When the declaration is small the answer fits in this response, so the
    follow-up call disappears.
    """
    elsewhere = plan.get("elsewhere")
    if not elsewhere:
        return "", ""
    rel, start, end, name = elsewhere
    if end < start or (end - start + 1) > fget("_SYMBOL_MISS_FULL_DECL_LINES", _SYMBOL_MISS_FULL_DECL_LINES):
        return "", ""
    try:
        root = fget("GraphEngine", GraphEngine).find_project_root(from_path)
        full = fget("os", os).path.join(root, rel)
        if fget("os", os).path.getsize(full) > 2_000_000:
            return "", ""
        with open(full, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except (OSError, ValueError):
        return "", ""
    if start > len(lines):
        return "", ""
    version = fget("route_index", route_index).file_version(full)
    header = f"// --- L{start}-L{end} ({rel}, {name}, ver={version})"
    return header, "\n".join(lines[start - 1:end])


def _render_symbol_scope_miss(plan: Dict[str, Any], path: str, symbol: str, code: str) -> str:
    """Honest, actionable replacement for a skeleton that folded the requested symbol away."""
    base = fget("os", os).path.basename(path)
    hits = ", ".join(f"L{n}" for n in plan["hit_lines"]) or "none"
    probe = plan.get("probe")
    probe_note = f" (matched '{probe}')" if probe and probe != symbol else ""
    elsewhere = plan["elsewhere"]
    decl_header, decl_body = fget("_cross_file_declaration", _cross_file_declaration)(plan, path)
    pointer = ""
    if elsewhere and not decl_body:
        r, es, ee, _n = elsewhere
        pointer = (
            f"\n// ['{symbol}' is declared in {r} L{es}-L{ee} — call smart_read_file(path=\"{r}\", symbol=\"{symbol}\")"
            f" if you need that declaration instead]"
        )
    tail = f"\n{decl_header}\n{decl_body}" if decl_body else ""

    if plan["status"] == "absent":
        decl_txt = ", ".join(f"{n} L{s}-L{e}" for n, s, e in plan["decls"][:12]) or "none indexed"
        head = f"// [TS: '{symbol}' does not occur in {base}"
        if decl_body:
            head += f"; declared in {elsewhere[0]} L{elsewhere[1]}-L{elsewhere[2]}, shown below]"
        else:
            head += f". Declarations here: {decl_txt}]"
        return f"{head}{pointer}{tail}"

    lines = code.splitlines()
    enclosing = plan["enclosing"]
    windows: List[Tuple[int, int]] = []

    if enclosing and (enclosing[2] - enclosing[1] + 1) <= fget("_SYMBOL_MISS_FULL_DECL_LINES", _SYMBOL_MISS_FULL_DECL_LINES):
        name, start, end = enclosing
        windows = [(start, end)]
        head = (
            f"// [TS: '{symbol}' at {base} {hits}{probe_note} inside {name} L{start}-L{end}"
            f" — full declaration below]"
        )
    else:
        pad = fget("_SYMBOL_MISS_WINDOW_PAD", _SYMBOL_MISS_WINDOW_PAD)
        for hit in plan["hit_lines"][:fget("_SYMBOL_MISS_WINDOW_HITS", _SYMBOL_MISS_WINDOW_HITS)]:
            windows.append((max(1, hit - pad), min(len(lines), hit + pad)))
        windows.sort()
        merged: List[Tuple[int, int]] = []
        for s, e in windows:
            if merged and s <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        windows = merged
        where = f"inside {enclosing[0]} L{enclosing[1]}-L{enclosing[2]}" if enclosing else "outside any declaration"
        head = (
            f"// [TS: '{symbol}' is not a declaration in {base}; hits {hits}{probe_note} {where}"
            f" — ±{pad} lines per hit]"
        )

    if not windows:
        return f"{head}{pointer}{tail}"

    budget = fget("_SYMBOL_MISS_MAX_LINES", _SYMBOL_MISS_MAX_LINES)
    chunks: List[str] = []
    for i, (s, e) in enumerate(windows):
        if budget <= 0:
            chunks.append(f"// [... {len(windows) - i} more window(s) suppressed; request start_line/end_line]")
            break
        e = min(e, s + budget - 1)
        budget -= (e - s + 1)
        # Always print the range: it is the `start_line`/`end_line` the caller needs
        # when the snippet they edit occurs more than once in the file.
        chunks.append(f"// --- L{s}-L{e}")
        chunks.append("\n".join(lines[s - 1:e]))
        if e < windows[i][1]:
            chunks.append("// [window truncated]")

    return f"{head}{pointer}\n" + "\n".join(chunks) + tail


def _endpoint_symbol_index(graph: Any) -> Dict[str, List[Tuple[str, str, int, int]]]:
    """name -> [(file, qualified, start, end)] for resolving named route handlers."""
    index: Dict[str, List[Tuple[str, str, int, int]]] = {}
    for key, sym in getattr(graph, "symbols", {}).items():
        qualified = key.split("::", 1)[-1]
        index.setdefault(sym.name, []).append(
            (sym.file_path, qualified, sym.line_start, sym.line_end)
        )
    return index


def _endpoint_callee_line(
    names: List[str], hit: Any, index: Dict[str, List[Tuple[str, str, int, int]]], limit: int = 2
) -> str:
    """`name -> path Ls-Le` for the handler's cross-file callees, capped.

    This is the second half of the one-call promise: the route call says where
    the work continues, so the follow-up read is a direct path+symbol hit
    instead of another search. Callees in the handler's own top-level directory
    come first — a framework helper three trees away is not where the fix lives.
    """
    top = lambda file: file.split("/", 1)[0].lower()
    ranked: List[Tuple[int, str]] = []
    for name in names:
        entries = index.get(name) or []
        if len(entries) != 1:
            continue
        file, _qualified, start, end = entries[0]
        if file == hit.file:
            continue
        ranked.append((0 if top(file) == top(hit.file) else 1, f"{name} → {file} L{start}-L{end}"))
    ranked.sort()
    return "; ".join(entry for _rank, entry in ranked[:limit])


def _render_endpoint_slice(
    endpoint: Any,
    prefer_path: str,
    tracker: Any,
    max_lines: int = 160,
    fallback_on_miss: bool = False,
    explicit_root: Optional[str] = None,
) -> Optional[str]:
    """Route → handler body in one response: path, line range, whole-file version."""
    verb, route = endpoint
    root = explicit_root or fget("_workspace_root", _workspace_root)() or fget("safe_getcwd", safe_getcwd)()
    if not root:
        return None
    root = fget("os", os).path.abspath(root)
    if prefer_path:
        # The caller named the file: its own project root is the honest scan root,
        # even when the MCP workspace points somewhere else.
        try:
            root = fget("GraphEngine", GraphEngine).find_project_root(prefer_path)
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.read_tools', _ts_exc)
    graph = None
    files: Optional[List[str]] = None
    try:
        graph = fget("GraphEngine", GraphEngine).get_instance(root)
        files = list(graph.file_stats.keys())
        # Routes are already extracted into the graph; use them as file hints so
        # the endpoint slice does not re-parse every candidate in the repo.
        hints = []
        for rel_hint, eps in getattr(graph, "file_endpoints", {}).items():
            for ep in eps:
                ep_route = str(ep[0] or "")
                if ep_route and (ep_route == route or ep_route.endswith(route) or route.endswith(ep_route)):
                    hints.append(rel_hint)
                    break
        if hints:
            seen_hints = set()
            ordered = []
            for rel_hint in hints + [f for f in files if f not in hints]:
                if rel_hint in seen_hints:
                    continue
                seen_hints.add(rel_hint)
                ordered.append(rel_hint)
            files = ordered
    except Exception:
        files = None
    prefer_rel = ""
    if prefer_path and files is not None:
        try:
            root_real = fget("os", os).path.realpath(root)
            real = fget("os", os).path.realpath(prefer_path)
            if real == root_real or real.startswith(root_real + fget("os", os).sep):
                prefer_rel = fget("os", os).path.relpath(real, root_real).replace("\\", "/")
                files = [prefer_rel] + [f for f in files if f != prefer_rel]
        except ValueError:
            prefer_rel = ""
    hits, scanned = fget("route_index", route_index).find_registrations(root, verb, route, files=files)
    label = f"{verb} {route}".strip()
    if prefer_rel and hits:
        # The caller named a file: expand it first even though the repo answer is
        # sorted independently of the caller's context.
        hits.sort(key=lambda h: (h.file != prefer_rel, not h.exact, h.file, h.line))
    if not hits:
        if fallback_on_miss:
            return None
        others, _ = fget("route_index", route_index).find_registrations(root, "", route, files=files, max_hits=3)
        if others:
            verbs = ", ".join(sorted({f"{h.verb} {h.route} L{h.line} in {h.file}" for h in others}))
            return (
                f"// [TS endpoint: no registration for '{label}' — the path exists as {verbs};"
                f" retry with one of those verbs]"
            )
        return (
            f"// [TS endpoint: no registration for '{label}' among {scanned} code files."
            f" Find the literal with scoped_search(query=\"{route}\") or pass the file path.]"
        )
    index = fget("_endpoint_symbol_index", _endpoint_symbol_index)(graph) if graph is not None else {}
    entries: List[str] = []
    total = 0
    for pos, hit in enumerate(hits, 1):
        full = fget("os", os).path.join(root, hit.file)
        version = fget("route_index", route_index).file_version(full)
        prefix = f"[{pos}] " if len(hits) > 1 else ""
        head = (
            f"// [TS endpoint {prefix}{verb} {route} → {hit.file} L{hit.line}-L{hit.end_line} "
            f"ver={version} via {hit.via}]"
        )
        body_lines, first, last = hit.body, hit.line, hit.end_line
        body_file = hit.file
        if hit.handler_kind == "named" and hit.handler:
            short = hit.handler.split(".")[-1]
            decls = [d for d in index.get(short, []) if d[0] != hit.file] or index.get(short, [])
            if decls:
                file, _qualified, start, end = decls[0]
                try:
                    with open(fget("os", os).path.join(root, file), "r", encoding="utf-8", errors="replace") as handle:
                        src = handle.read().splitlines()
                    body_lines, first, last = src[start - 1:end], start, end
                    body_file = file
                    head = (
                        f"// [TS endpoint {prefix}{verb} {route} → handler {short} in {file} "
                        f"L{start}-L{end} ver={fget('route_index', route_index).file_version(fget('os', os).path.join(root, file))}]"
                    )
                except OSError:
                    pass
        if total + (last - first + 1) > max_lines:
            entries.append(f"// [... {len(hits) - pos + 1} more registration(s) suppressed; pass path= to pick one]")
            break
        total += last - first + 1
        entries.append(head)
        names = hit.callees() if hit.handler_kind == "inline" else fget("route_index", route_index).extract_callees("\n".join(body_lines))
        callees = fget("_endpoint_callee_line", _endpoint_callee_line)(names, hit, index)
        if callees:
            entries.append(f"// calls: {callees}")
        entries.append(f"// --- L{first}-L{last}")
        entries.extend(body_lines)
        # 1-call cross-stack contract slice (v5.25): attach matching FE caller snippet
        if graph is not None:
            try:
                from tokensafe.cross_stack import build_unified_graph
                fe_eps = getattr(graph, "file_endpoints", {}) or {}
                caller_note = []
                for rel_p, eps in fe_eps.items():
                    if rel_p == hit.file or not rel_p.endswith((".ts", ".tsx", ".js", ".jsx", ".vue", ".svelte")):
                        continue
                    for ep in eps:
                        ep_r = str(ep[0] or "")
                        if ep_r and (ep_r == route or route.endswith(ep_r) or ep_r.endswith(route)):
                            ln_no = int(ep[1] or 1) if len(ep) > 1 and str(ep[1]).isdigit() else 1
                            caller_note.append(f"{rel_p}:L{ln_no}")
                            break
                    if len(caller_note) >= 3:
                        break
                if caller_note:
                    entries.append(f"// cross-stack callers: {', '.join(caller_note)}")
            except Exception:
                pass
        # Do not record an endpoint body as a delivered range: this is a
        # synthesized view, and _shape_result may fold it after this point.
        # A later ranged read must still be allowed to fetch the raw file.
    delivered = "\n".join(entries) + "\n"
    if tracker is not None:
        try:
            orig_chars = 0
            for file in {h.file for h in hits}:
                orig_chars += fget("os", os).path.getsize(fget("os", os).path.join(root, file))
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="ENDPOINT_SLICE",
                original_tokens=max(1, orig_chars // 4),
                optimized_tokens=fget("count_tokens", count_tokens)(delivered),
                details={"endpoint": label, "hits": len(hits), "scanned": scanned},
            )
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.read_tools', _ts_exc)
    return delivered



_IMAGE_MIME = IMAGE_MIME


_MAX_IMAGE_BASE64_BYTES = 512 * 1024


def _parse_region(raw: Any) -> Optional[Tuple[int, int, int, int]]:
    """'x,y,w,h' or [x, y, w, h] -> (x, y, w, h); None when absent or invalid."""
    if raw is None or raw == "":
        return None
    parts: Any = raw
    if isinstance(raw, str):
        parts = [chunk.strip() for chunk in raw.replace("[", "").replace("]", "").split(",")]
    try:
        values = [int(float(str(v).strip())) for v in parts]
    except (TypeError, ValueError):
        return None
    if len(values) != 4:
        return None
    x, y, w, h = values
    if x < 0 or y < 0 or w <= 0 or h <= 0:
        return None
    return (x, y, w, h)


def _render_image_peek(path: str, args: dict, tracker=None) -> dict:
    """Return a text metadata block plus a downscaled MCP image block."""
    import base64

    base = fget("os", os).path.basename(path)
    force_full = bool(args.get("force_full"))
    region = _parse_region(args.get("region"))
    region_tag = ",".join(str(v) for v in region) if region else ""
    digest = ""
    dedupe_key = None
    if not force_full:
        try:
            digest = fget("AgentFirewall", AgentFirewall)._file_content_hash(path)
        except Exception:
            digest = ""
        if digest:
            dedupe_key = (fget("_mcp_session_id", _mcp_session_id)(), f"{digest}:region:{region_tag}")
            if dedupe_key in fget("_IMAGE_DELIVERED", _IMAGE_DELIVERED):
                try:
                    if tracker is not None:
                        tracker.record_event(
                            session_id=fget("_mcp_session_id", _mcp_session_id)(),
                            event_type="IMAGE_DEDUPE",
                            original_tokens=300,
                            optimized_tokens=0,
                            details={"file": base, "sha256": digest[:16]},
                        )
                except Exception as _ts_exc:
                    _ts_record_swallowed('mcp.read_tools', _ts_exc)
                return {"content": [{"type": "text", "text": f"// [TokenSafe: image {base} already delivered this session — pass force_full=true to re-read.]"}]}

    from tokensafe.image_downscale import ImageDownscaler

    try:
        max_edge = int(args.get("max_edge") or 1024)
    except (TypeError, ValueError):
        max_edge = 1024
    max_edge = max(256, min(max_edge, 1024))
    crop_args = {"region": region} if region else {}
    meta = ImageDownscaler.optimize(path, max_edge=max_edge, **crop_args)
    if not meta.get("success"):
        err = str(meta.get("error") or "image optimization failed")
        return fget("_fallback_error", _fallback_error)(
            "smart_read_file", err,
            hint="the image was NOT shown to you — do not describe it; convert it to PNG/JPEG and read that",
        )
    optimized = str(meta.get("optimized_path") or path)
    dims = meta.get("dimensions") or meta.get("new_dimensions") or (0, 0)
    width, height = (int(dims[0]), int(dims[1])) if isinstance(dims, (list, tuple)) and len(dims) >= 2 else (0, 0)
    tokens = int(meta.get("estimated_tokens") or meta.get("new_tokens") or 0)
    blob = b""
    for edge in (max_edge, 768, 512):
        candidate_meta = meta if edge == max_edge else ImageDownscaler.optimize(path, max_edge=edge, **crop_args)
        candidate = str(candidate_meta.get("optimized_path") or path)
        try:
            with open(candidate, "rb") as fh:
                blob = fh.read()
        except OSError:
            blob = b""
        if blob and len(base64.b64encode(blob)) <= fget("_MAX_IMAGE_BASE64_BYTES", _MAX_IMAGE_BASE64_BYTES):
            optimized = candidate
            if edge != max_edge:
                dims = candidate_meta.get("dimensions") or candidate_meta.get("new_dimensions") or dims
                tokens = int(candidate_meta.get("estimated_tokens") or candidate_meta.get("new_tokens") or tokens)
            break
    if not blob:
        return fget("_fallback_error", _fallback_error)("smart_read_file", "image could not be read")
    ext = fget("os", os).path.splitext(optimized)[1].lower() or fget("os", os).path.splitext(path)[1].lower()
    mime = fget("_IMAGE_MIME", _IMAGE_MIME).get(ext, "application/octet-stream")
    # A container the upstream would reject must never be reported as a
    # delivered image: the model would believe it saw the picture.
    from tokensafe.binary_files import is_vision_mime as _is_vision_mime
    if not _is_vision_mime(mime):
        from tokensafe.image_downscale import missing_decoder_hint as _missing_decoder_hint
        source_ext = fget("os", os).path.splitext(path)[1].lower() or ext
        return fget("_fallback_error", _fallback_error)(
            "smart_read_file",
            f"{base} was NOT shown to you: {_missing_decoder_hint(source_ext)}",
            hint="install the decoder or convert the file to PNG/JPEG/WEBP and read that; do not describe the image",
        )

    # Delta screenshots (2.2): a re-read of an edited image that kept most tiles
    # identical sends only the bounding box of the changed tiles.
    delta_payload = None
    unchanged_payload = None
    if not force_full:
        try:
            from tokensafe import image_delta
            from tokensafe.image_downscale import (
                delta_bbox,
                estimate_vision_tokens,
                optimize_bytes,
                tile_signatures,
            )

            session_id = fget("_mcp_session_id", _mcp_session_id)()
            state_key = image_delta.frame_key(session_id, path, region_tag)
            new_sigs = tile_signatures(blob)
            if new_sigs:
                prev = image_delta.get_frame(state_key)
                if prev and prev.get("digest") != digest:
                    verdict = delta_bbox(prev, new_sigs, image_delta.min_unchanged())
                    if verdict.get("usable") and verdict.get("changed_tiles") == 0:
                        unchanged_payload = {"content": [{"type": "text", "text": (
                            f"// [TS image] {base} is visually unchanged since the frame you already "
                            f"have ({width}x{height}, 100% of tiles identical) — reuse it or pass "
                            "force_full=true to re-read.")}]}
                        try:
                            if tracker is not None:
                                tracker.record_event(
                                    session_id=session_id,
                                    event_type="IMAGE_DELTA",
                                    original_tokens=tokens,
                                    optimized_tokens=0,
                                    details={"file": base, "changed_tiles": 0, "unchanged_pct": 100.0},
                                )
                        except Exception as _ts_exc:
                            _ts_record_swallowed('mcp.read_tools', _ts_exc)
                    elif verdict.get("usable") and verdict.get("bbox"):
                        box = verdict["bbox"]
                        cropped = optimize_bytes(blob, max_edge=max(width, height), mime=mime, region=box)
                        cblob = cropped.get("data") or b""
                        if cropped.get("cropped") and cblob:
                            cdims = cropped.get("dimensions") or (0, 0)
                            cw, ch = int(cdims[0]), int(cdims[1])
                            ctokens = int(cropped.get("new_tokens") or estimate_vision_tokens(cw, ch))
                            cmime = str(cropped.get("mime") or mime)
                            delta_text = (
                                f"// [TS image delta] {base} — {verdict['unchanged_pct']:.0f}% unchanged, "
                                f"changed: {verdict['changed_tiles']} tile(s), region "
                                f"{box[0]},{box[1]},{box[2]},{box[3]} of {width}x{height} "
                                f"({cw}x{ch}, {cmime}, {len(cblob):,} bytes, ~{ctokens} vision tokens; "
                                f"full frame was ~{tokens}). Pass force_full=true for the whole frame."
                            )
                            delta_payload = _image_payload(
                                delta_text, cblob, cmime, tracker,
                                event_type="IMAGE_DELTA",
                                original_tokens=tokens, optimized_tokens=ctokens,
                                details={"file": base, "changed_tiles": verdict["changed_tiles"],
                                         "total_tiles": verdict["total_tiles"],
                                         "unchanged_pct": verdict["unchanged_pct"],
                                         "bbox": list(box)},
                            )
                image_delta.remember_frame(state_key, blob, new_sigs, digest=digest, mime=mime)
        except Exception:
            delta_payload = None
            unchanged_payload = None
    if unchanged_payload is not None:
        if dedupe_key is not None:
            _mark_image_delivered(dedupe_key)
        return unchanged_payload
    if delta_payload is not None:
        if dedupe_key is not None:
            _mark_image_delivered(dedupe_key)
        return delta_payload

    text = (
        f"// [TS image] {base} "
        f"({width}x{height}, {mime}, {len(blob):,} bytes, ~{tokens} vision tokens)"
    )
    payload = _image_payload(
        text, blob, mime, tracker, event_type="IMAGE_PEEK",
        original_tokens=tokens, optimized_tokens=tokens,
        details={"file": base, "bytes": len(blob), "mime": mime},
    )
    if dedupe_key is not None:
        _mark_image_delivered(dedupe_key)
    return payload


def _image_payload(
    text: str,
    blob: bytes,
    mime: str,
    tracker=None,
    *,
    event_type: str = "IMAGE_PEEK",
    original_tokens: int = 0,
    optimized_tokens: int = 0,
    details: Optional[Dict[str, Any]] = None,
) -> dict:
    """Text block + base64 image block shared by image peek and PDF pages."""
    import base64

    encoded = base64.b64encode(blob).decode("ascii")
    if len(encoded) <= fget("_MAX_IMAGE_BASE64_BYTES", _MAX_IMAGE_BASE64_BYTES):
        payload: dict = {
            "content": [
                {"type": "text", "text": text},
                {"type": "image", "data": encoded, "mimeType": mime},
            ]
        }
    else:
        payload = {
            "content": [{
                "type": "text",
                "text": f"{text}\nPreview omitted: encoded image exceeds 512 KiB.",
            }]
        }
    try:
        if tracker is not None:
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type=event_type,
                original_tokens=original_tokens,
                optimized_tokens=optimized_tokens,
                details=details or {},
            )
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp.read_tools', _ts_exc)
    return payload


def _is_pdf_path(path: str) -> bool:
    """A .pdf path (or a %PDF- header on a misnamed file)."""
    try:
        from tokensafe.pdf_reader import is_pdf
        return bool(is_pdf(path))
    except Exception:
        return fget("os", os).path.splitext(path)[1].lower() == ".pdf"


def _mark_image_delivered(dedupe_key: Any) -> None:
    store = fget("_IMAGE_DELIVERED", _IMAGE_DELIVERED)
    store[dedupe_key] = 1
    while len(store) > fget("_MAX_IMAGE_DELIVERED", _MAX_IMAGE_DELIVERED):
        store.popitem(last=False)


def _render_pdf_page_peek(path: str, args: dict, tracker=None) -> dict:
    """Render one PDF page as an image block (deduped per session/page)."""
    from tokensafe import pdf_reader
    from tokensafe.image_downscale import estimate_vision_tokens

    base = fget("os", os).path.basename(path)
    try:
        page = int(args.get("page") or 1)
    except (TypeError, ValueError):
        page = 0
    if page < 1:
        return fget("_input_error", _input_error)(
            "smart_read_file",
            f"invalid page {args.get('page')!r} — pages are 1-based",
            fix="pass page=1 (1-based) with include_image=true",
            example={"path": path, "include_image": True, "page": 1},
        )
    force_full = bool(args.get("force_full"))
    region = _parse_region(args.get("region"))
    region_tag = ",".join(str(v) for v in region) if region else ""
    dedupe_key = None
    if not force_full:
        try:
            digest = fget("AgentFirewall", AgentFirewall)._file_content_hash(path)
        except Exception:
            digest = ""
        if digest:
            dedupe_key = (fget("_mcp_session_id", _mcp_session_id)(), f"{digest}:pdf:{page}:region:{region_tag}")
            if dedupe_key in fget("_IMAGE_DELIVERED", _IMAGE_DELIVERED):
                try:
                    if tracker is not None:
                        tracker.record_event(
                            session_id=fget("_mcp_session_id", _mcp_session_id)(),
                            event_type="IMAGE_DEDUPE",
                            original_tokens=300,
                            optimized_tokens=0,
                            details={"file": base, "page": page, "sha256": digest[:16]},
                        )
                except Exception as _ts_exc:
                    _ts_record_swallowed('mcp.read_tools', _ts_exc)
                return {"content": [{"type": "text", "text": (
                    f"// [TokenSafe: PDF page {page} of {base} already delivered this session — "
                    "pass force_full=true to re-read.]")}]}
    try:
        max_edge = int(args.get("max_edge") or 1024)
    except (TypeError, ValueError):
        max_edge = 1024
    max_edge = max(256, min(max_edge, 1024))
    rendered = pdf_reader.render_page(path, page=page, max_edge=max_edge)
    if not rendered.get("success"):
        return fget("_fallback_error", _fallback_error)(
            "smart_read_file",
            f"{base}: {rendered.get('error') or 'PDF page render failed'}",
            hint="install pymupdf (`pip install pymupdf`) or poppler-utils, or read the text with smart_read_file(path, pages=...)",
        )
    blob = rendered.get("data") or b""
    width = int(rendered.get("width") or 0)
    height = int(rendered.get("height") or 0)
    mime = "image/png"
    if region:
        from tokensafe.image_downscale import optimize_bytes
        cropped = optimize_bytes(blob, max_edge=max(width, height), mime=mime, region=region)
        if cropped.get("cropped") and cropped.get("data"):
            blob = cropped["data"]
            cdims = cropped.get("dimensions") or (0, 0)
            width, height = int(cdims[0]), int(cdims[1])
            mime = str(cropped.get("mime") or mime)
    tokens = estimate_vision_tokens(width, height)
    count = pdf_reader.page_count(path)
    of_total = f"/{count}" if count else ""
    text = (
        f"// [TS pdf page] {base} page {page}{of_total} "
        f"({width}x{height}, {mime}, {len(blob):,} bytes, ~{tokens} vision tokens, "
        f"rendered by {rendered.get('backend')})"
    )
    try:
        raw_tokens = max(1, fget("os", os).path.getsize(path) // 4)
    except OSError:
        raw_tokens = max(1, len(blob) // 4)
    payload = _image_payload(
        text, blob, mime, tracker, event_type="IMAGE_PDF_PAGE",
        original_tokens=raw_tokens, optimized_tokens=tokens,
        details={"file": base, "page": page, "bytes": len(blob), "backend": rendered.get("backend")},
    )
    if dedupe_key is not None:
        _mark_image_delivered(dedupe_key)
    return payload


def _read_pdf_text(path: str, args: dict, tracker=None) -> dict:
    """Extract a PDF's text layer (pages='1-3' or all pages, bounded)."""
    from tokensafe import pdf_reader

    base = fget("os", os).path.basename(path)
    pages_arg = args.get("pages")
    if pages_arg is None and args.get("page") is not None:
        pages_arg = args.get("page")
    result = pdf_reader.extract_text(path, pages=pages_arg)
    if not result.get("success"):
        message = f"{base}: {result.get('error') or 'PDF text extraction failed'}"
        if result.get("no_backend"):
            return fget("_fallback_error", _fallback_error)(
                "smart_read_file", message,
                hint="install pymupdf (`pip install pymupdf`), use include_image=true&page=N, or the host's native read",
            )
        return fget("_input_error", _input_error)(
            "smart_read_file", message,
            fix="pass pages='1-3' (1-based) or page=1; omit pages for the whole document",
            example={"path": path, "pages": "1-2"},
        )
    count = result.get("page_count")
    pages = result.get("pages") or []
    page_range = (f"{pages[0]}-{pages[-1]}" if len(pages) > 1 else str(pages[0])) if pages else "?"
    if result.get("no_text_layer"):
        return {"content": [{"type": "text", "text": (
            f"// [TS pdf] {base} ({count or '?'} page(s), no text layer on pages {page_range}) — "
            "this looks scanned or image-only. Call smart_read_file(path, include_image=true, "
            f"page={pages[0] if pages else 1}) to get the page as an image block.")}]}
    text = str(result.get("text") or "")
    header = (
        f"// [TS pdf] {base} — {count if count is not None else '?'} page(s), pages {page_range}, "
        f"text layer via {result.get('backend')}"
        + (", truncated to fit context" if result.get("truncated") else "")
    )
    delivered = f"{header}\n{text}"
    try:
        if tracker is not None:
            full_tokens = fget("count_tokens", count_tokens)(str(result.get("full_text") or text))
            kept_tokens = fget("count_tokens", count_tokens)(delivered)
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="PDF_TEXT",
                original_tokens=max(full_tokens, kept_tokens),
                optimized_tokens=kept_tokens,
                details={"file": base, "pages": page_range, "backend": result.get("backend"),
                         "truncated": bool(result.get("truncated"))},
            )
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp.read_tools', _ts_exc)
    return {"content": [{"type": "text", "text": delivered}]}


def _read_pdf(path: str, args: dict, tracker=None) -> dict:
    """smart_read_file PDF branch: text layer by default, a rendered page with include_image."""
    if args.get("include_image"):
        return fget("_render_pdf_page_peek", _render_pdf_page_peek)(path, args, tracker)
    return fget("_read_pdf_text", _read_pdf_text)(path, args, tracker)


_RETRY_SUBDIR_PROBE_CAP = 400


def _missing_path_retry_example(path: Any, bases: List[Any], known: Optional[List[Any]] = None) -> Optional[Dict[str, Any]]:
    """A retry example that can actually resolve, or None when none is suggested.

    The not-found error used to echo ``{"path": path, "root": active_ws}``,
    which was the exact call that had just failed whenever the workspace root
    was the only base. When the workspace is a folder of repositories the file
    lives one level down (``<ws>/<repo>/<repo-relative path>``), so probe each
    base's immediate subdirectories for ``<sub>/<path>`` and use that
    subdirectory as ``root`` with the original repo-relative path. Ambiguity
    is not guessed at, absolute paths get no retry, and containment is checked
    so ``..`` never escapes a probed base.
    """
    raw = str(path or "").strip()
    os_mod = fget("os", os)
    if not raw or os_mod.path.isabs(raw):
        return None
    probe_dirs: List[str] = []
    for item in list(bases or []) + list(known or []):
        if not item:
            continue
        text = str(item).strip()
        if text.lower().startswith("file://"):
            from urllib.parse import unquote, urlparse
            text = unquote(urlparse(text).path or "")
        try:
            base = os_mod.path.realpath(os_mod.path.abspath(os_mod.path.expanduser(text)))
        except (OSError, ValueError):
            continue
        if base not in probe_dirs and os_mod.path.isdir(base):
            probe_dirs.append(base)
    is_within_fn = fget("is_within", is_within)
    matches: List[str] = []
    seen_sub_reals = set()
    for base in probe_dirs:
        try:
            names = sorted(os_mod.listdir(base))
        except OSError:
            continue
        checked = 0
        for name in names:
            if name.startswith("."):
                continue
            if checked >= _RETRY_SUBDIR_PROBE_CAP:
                break
            sub = os_mod.path.join(base, name)
            if not os_mod.path.isdir(sub):
                continue
            checked += 1
            cand = os_mod.path.abspath(os_mod.path.join(sub, raw))
            if not is_within_fn(sub, cand):
                continue
            if not os_mod.path.isfile(cand):
                continue
            try:
                real_sub = os_mod.path.realpath(sub)
            except OSError:
                real_sub = sub
            if real_sub not in seen_sub_reals:
                seen_sub_reals.add(real_sub)
                matches.append(sub)
    if len(matches) == 1:
        return {"path": raw, "root": matches[0]}
    return None


_OUMV_READ_HINT_SHOWN: set = set()
_RAW_SLICE_COUNTS: Dict[str, int] = {}
_RAW_SLICE_HINT_SHOWN: set = set()
_SYMBOL_USED_SESSIONS: set = set()


def _raw_slice_symbol_hint(path: str, delivered: str) -> str:
    """One-time nudge toward `symbol=` after repeated raw-line slices on code files."""
    try:
        session = str(fget("_mcp_session_id", _mcp_session_id)() or "")
        if not session or session in _SYMBOL_USED_SESSIONS or session in _RAW_SLICE_HINT_SHOWN:
            return ""
        from tokensafe.repo_layout import CODE_EXTS
        ext = fget("os", os).path.splitext(path or "")[1].lower()
        if ext not in CODE_EXTS:
            return ""
        count = _RAW_SLICE_COUNTS.get(session, 0) + 1
        _RAW_SLICE_COUNTS[session] = count
        _threshold = 4
        try:
            from tokensafe.quota_autopilot import evaluate_autopilot as _qa_eval
            _qa_h = _qa_eval()
            if _qa_h.enabled and _qa_h.gear >= 2:
                _threshold = 1 if len((delivered or "").splitlines()) >= 120 else 2
        except Exception:
            pass
        if count < _threshold:
            return ""
        base = fget("os", os).path.basename(path)
        tip = (
            f"\n\n_💡 Tip: smart_read_file(path='{base}', symbol='<name>') returns a full "
            "function/class with exact Lx-Ly bounds and AST compression instead of guessing line ranges._"
        )
        if fget("_wire_bytes", _wire_bytes)(delivered + tip) > fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES):
            return ""
        _RAW_SLICE_HINT_SHOWN.add(session)
        return tip
    except Exception:
        return ""


def _oumv_read_hint(args: dict, result: dict) -> str:
    """One-line nudge to `oumv(action='brief')` on an OUMV-supported stack.

    A session that read 46 files and never called oumv did so because nothing
    told it the stack was OUMV-supported (the graph was cold, so the read was
    not delegated). Shown once per session, only for a plain successful read.
    """
    try:
        if not isinstance(result, dict) or result.get("isError") or result.get("_oumv_delegated"):
            return ""
        content = result.get("content")
        if not isinstance(content, list) or not content:
            return ""
        text = str((content[0] or {}).get("text") or "")
        if not text or text.lstrip().startswith("// [TS: oumv"):
            return ""
        workspace = fget("_oumv_workspace_from_args", _oumv_workspace_from_args)(args)
        if not workspace:
            return ""
        session = str(fget("_mcp_session_id", _mcp_session_id)() or "")
        key = f"{session}\x00{workspace}"
        if key in _OUMV_READ_HINT_SHOWN:
            return ""
        if fget("_oumv_used_in_session", _oumv_used_in_session)(workspace):
            return ""
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            return ""
        resolved, _m, _e = fget("resolve_input_path", resolve_input_path)(
            raw_path, base=[args.get("root"), args.get("cwd"), fget("_workspace_root", _workspace_root)()],
            mode="read", must_exist=True,
        )
        if not resolved or not fget("_oumv_supported_path", _oumv_supported_path)(workspace, resolved):
            return ""
        _OUMV_READ_HINT_SHOWN.add(key)
        try:
            target = fget("os", os).path.relpath(resolved, fget("os", os).path.realpath(workspace))
        except Exception:
            target = raw_path
        return (
            f"\n\n_ℹ️ OUMV stack: oumv(action='brief', target='{target}') returns this file's "
            "skeleton and call sites in one call; oumv(action='understand', query='impact', "
            f"target='{target}') gives the blast radius before an edit._"
        )
    except Exception:
        return ""


def _catalog_key_filter(args: dict) -> List[str]:
    """`keys=[...]` or `key="a.b,c.d"`: the i18n keys the caller named."""
    raw = args.get("keys")
    if raw is None:
        raw = args.get("key")
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()][:64]
    return [part.strip() for part in str(raw).replace("\n", ",").split(",") if part.strip()][:64]


def _find_mapped_test_file(abs_path: str, root: str) -> str:
    """Cheap os.path.isfile lookup for the mapped test file (zero subprocess)."""
    if not abs_path or not root:
        return ""
    base = os.path.basename(abs_path)
    stem, ext = os.path.splitext(base)
    ext = ext.lower()
    if ext not in (".py", ".ts", ".tsx", ".js", ".jsx", ".go"):
        return ""
    if stem.startswith("test_") or stem.endswith(("_test", ".test", ".spec")):
        return ""
    parent = os.path.dirname(abs_path)
    cands = []
    if ext == ".py":
        cands = [
            os.path.join(root, "tests", f"test_{stem}.py"),
            os.path.join(parent, f"test_{stem}.py"),
        ]
    elif ext == ".go":
        cands = [os.path.join(parent, f"{stem}_test.go")]
    else:
        cands = [
            os.path.join(parent, f"{stem}.test{ext}"),
            os.path.join(parent, f"{stem}.spec{ext}"),
            os.path.join(parent, "__tests__", f"{stem}.test{ext}"),
        ]
    for cand in cands:
        if os.path.isfile(cand):
            try:
                return os.path.relpath(os.path.realpath(cand), os.path.realpath(root)).replace("\\", "/")
            except Exception:
                return cand
    return ""


_COMPACT_SLICE_EXTS = frozenset({
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java",
    ".c", ".cpp", ".cs", ".rb", ".php", ".swift", ".kt",
})


def _slice_comment_and_literal_lines(text: str, ext: str, n_lines: int) -> Optional[Tuple[set, set]]:
    """Return (comment_only_lines, protected_lines) using 0-based line indexes.

    comment_only_lines: lines containing only a real single-line comment (excluding
        shebangs and `// [` annotations).
    protected_lines: lines spanned by multiline string/template literals or block comments
        where blank-line collapsing must not touch content.
    Returns None when lexing fails so callers can fail closed without corrupting code.
    """
    if ext == ".rb":
        return set(), set()
    if ext == ".py":
        import io as _io
        import tokenize as _tok
        comment_only: set = set()
        protected: set = set()
        lines = text.splitlines()
        try:
            for tok in _tok.generate_tokens(_io.StringIO(text).readline):
                if tok.type == _tok.COMMENT:
                    row = tok.start[0] - 1
                    if 0 <= row < n_lines:
                        stripped = lines[row].strip()
                        if stripped.startswith("#") and not stripped.startswith("#!"):
                            comment_only.add(row)
                elif tok.type == _tok.STRING:
                    s_row = tok.start[0] - 1
                    e_row = tok.end[0] - 1
                    if e_row > s_row:
                        for r in range(max(0, s_row), min(n_lines, e_row + 1)):
                            protected.add(r)
        except (_tok.TokenError, IndentationError):
            return None
        return comment_only, protected
    # C/JS/TS/Go/Rust/Java/C++/C#/PHP/Swift/Kotlin lexer for // comments, /* */, backticks, """ / " / '
    comment_only = set()
    protected = set()
    raw_lines = text.splitlines()
    length = len(text)
    idx = 0
    line_no = 0
    state = "code"  # code | block | line | backtick | triple | dquote | squote
    while idx < length:
        ch = text[idx]
        nxt = text[idx + 1] if idx + 1 < length else ""
        if state == "code":
            if ch == "\n":
                line_no += 1
                idx += 1
                continue
            if ch == "/" and nxt == "*":
                state = "block"
                protected.add(line_no)
                idx += 2
                continue
            if ch == "/" and nxt == "/":
                if 0 <= line_no < n_lines:
                    stripped = raw_lines[line_no].strip()
                    if stripped.startswith("//") and not stripped.startswith("// ["):
                        comment_only.add(line_no)
                state = "line"
                idx += 2
                continue
            if ch == "`":
                state = "backtick"
                protected.add(line_no)
                idx += 1
                continue
            if ch == '"' and text[idx:idx + 3] == '"""':
                state = "triple"
                protected.add(line_no)
                idx += 3
                continue
            if ch == '"':
                state = "dquote"
                idx += 1
                continue
            if ch == "'":
                # Ignore C++ digit separators (1'000) and Rust lifetimes ('a).
                if idx > 0 and text[idx - 1].isdigit() and nxt.isdigit():
                    idx += 1
                    continue
                if ext == ".rs" and (nxt.isalpha() or nxt == "_") and (idx + 2 >= length or text[idx + 2] != "'"):
                    idx += 1
                    continue
                state = "squote"
                idx += 1
                continue
            idx += 1
            continue
        if state == "line":
            if ch == "\n":
                line_no += 1
                state = "code"
            idx += 1
            continue
        if state == "block":
            protected.add(line_no)
            if ch == "*" and nxt == "/":
                state = "code"
                idx += 2
                continue
            if ch == "\n":
                line_no += 1
            idx += 1
            continue
        if state == "backtick":
            protected.add(line_no)
            if ch == "\\" and ext != ".go":
                if nxt == "\n":
                    line_no += 1
                    protected.add(line_no)
                idx += 2
                continue
            if ch == "`":
                state = "code"
                idx += 1
                continue
            if ch == "\n":
                line_no += 1
            idx += 1
            continue
        if state == "triple":
            protected.add(line_no)
            if ch == "\\":
                if nxt == "\n":
                    line_no += 1
                    protected.add(line_no)
                idx += 2
                continue
            if ch == '"' and text[idx:idx + 3] == '"""':
                state = "code"
                idx += 3
                continue
            if ch == "\n":
                line_no += 1
            idx += 1
            continue
        if state == "dquote":
            if ch == "\\":
                if nxt == "\n":
                    line_no += 1
                    protected.add(line_no)
                idx += 2
                continue
            if ch == '"':
                state = "code"
                idx += 1
                continue
            if ch == "\n":
                line_no += 1
                state = "code"
            idx += 1
            continue
        if state == "squote":
            if ch == "\\":
                if nxt == "\n":
                    line_no += 1
                    protected.add(line_no)
                idx += 2
                continue
            if ch == "'":
                state = "code"
                idx += 1
                continue
            if ch == "\n":
                line_no += 1
                state = "code"
            idx += 1
            continue
    return comment_only, protected


def _raw_slice_compact_gear() -> Tuple[bool, int]:
    """Return (should_compact, gear) for RAW_SLICE compaction."""
    env = fget("os", os).environ.get("TOKENSAFE_COMPACT_RAW_SLICE", "").strip()
    if env == "1":
        return True, 1
    if env == "0":
        return False, 0
    try:
        from tokensafe.quota_autopilot import evaluate_autopilot as _qa_eval
        _qa_s = _qa_eval()
        if _qa_s.enabled and _qa_s.gear >= 1:
            return True, int(_qa_s.gear)
    except Exception:
        pass
    return False, 0


def _compact_raw_slice(text: str, ext: str, start_line: int, *, gear: int = 1) -> Tuple[str, bool]:
    """Compact blank-line runs and long comment-only blocks in a RAW_SLICE.

    Pure stdlib; never modifies code lines, strings, or indentation. Returns
    (compacted_text, changed). Gear >= 2 compacts 3+ comment lines, trims
    trailing whitespace outside protected literals, and lowers the minimum to
    30 lines / 5% savings; Gear 0-1 keeps 60 lines / 10% / 5+ comment lines.
    """
    if ext not in _COMPACT_SLICE_EXTS:
        return text, False
    lines = (text or "").splitlines()
    min_lines = 30 if gear >= 2 else 60
    keep_ratio = 0.95 if gear >= 2 else 0.90
    min_comment_run = 3 if gear >= 2 else 5
    trim_trailing = gear >= 2
    if len(lines) < min_lines:
        return text, False
    lexed = _slice_comment_and_literal_lines(text, ext, len(lines))
    if lexed is None:
        return text, False
    comment_only, protected = lexed
    comment_prefix = "#" if ext == ".py" else "//"
    out: List[str] = []
    blank_run = 0
    i = 0
    while i < len(lines):
        ln = lines[i]
        stripped = ln.strip()
        if not stripped:
            if i in protected:
                blank_run = 0
                out.append(ln)
            else:
                blank_run += 1
                if blank_run <= 1:
                    out.append("")
            i += 1
            continue
        blank_run = 0
        if i in comment_only and i not in protected:
            j = i + 1
            while j < len(lines) and j in comment_only and j not in protected:
                j += 1
            if (j - i) >= min_comment_run:
                a = start_line + i
                b = start_line + j - 1
                indent = ln[:len(ln) - len(ln.lstrip())]
                out.append(f"{indent}{comment_prefix} ... [L{a}-L{b}: {j - i} comment lines omitted]")
                i = j
                continue
        if trim_trailing and i not in protected:
            ln = ln.rstrip(" \t")
        out.append(ln)
        i += 1
    candidate = "\n".join(out)
    if len(candidate) >= len(text) * keep_ratio:
        return text, False
    raw_tok = fget("count_tokens", count_tokens)(text)
    new_tok = fget("count_tokens", count_tokens)(candidate)
    if new_tok >= raw_tok * keep_ratio:
        return text, False
    return candidate, True

def _make_workset_digest(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip() and not ln.strip().startswith("// [")]
    defs = [ln for ln in lines if ln.startswith(("def ", "async def ", "class ", "export ", "function ", "func ", "struct ", "impl "))]
    picked = (defs[:6] + lines[:4]) if defs else lines[:8]
    return " | ".join(dict.fromkeys(picked))[:450]


def handle_smart_read_file(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    _args = args if isinstance(args, dict) else {}
    _force_full = bool(_args.get("force_full", False))
    _raw_p = str(_args.get("path") or "").strip()
    _raw_sym = str(_args.get("symbol") or _args.get("sym") or "").strip()
    _active_ws = str(fget("_workspace_root", _workspace_root)() or "")
    _root_pre = str(_args.get("root") or _args.get("cwd") or _active_ws or "")
    _abs_pre = (_raw_p if os.path.isabs(_raw_p) else os.path.join(_root_pre, _raw_p)) if (_raw_p and _root_pre) else ""
    _sid = str(fget("_mcp_session_id", _mcp_session_id)())
    _is_partial_args = bool(
        _raw_sym
        or _args.get("endpoint")
        or _args.get("start_line") is not None
        or _args.get("end_line") is not None
        or _args.get("keys")
        or _args.get("dep_mode")
        or _args.get("targets")
    )
    _pre_safe = False
    if _abs_pre and os.path.isfile(_abs_pre):
        try:
            _allowed_pre = [r for r in (_active_ws, *known_roots()) if r]
            _blocked_pre = _blocked_sensitive_read_path(_abs_pre, allowed_roots=_allowed_pre)
            _pre_safe = (not _blocked_pre) and (os.path.getsize(_abs_pre) <= 262144)
        except OSError:
            _pre_safe = False

    # 1. Post-Edit Semantic Delta for whole-file re-reads (explicit start_line/end_line
    #    stays on `_handle_smart_read_file_core`'s battle-tested `_slice_coverage` paging/dedupe).
    if _pre_safe and not _force_full and not _is_partial_args:
        try:
            with open(_abs_pre, "r", encoding="utf-8", errors="replace") as _fh:
                _full_src = _fh.read()
            from tokensafe import delta_read as _dr
            _pdiff = _dr.compute_post_edit_delta(_sid, _abs_pre, _full_src)
            if _pdiff:
                _dr.record_delivered_slice(_sid, _abs_pre, _full_src, 1, max(1, len(_full_src.splitlines())))
                return {"content": [{"type": "text", "text": _pdiff["text"]}]}
        except Exception as _ts_exc:
            _ts_record_swallowed("mcp.read_tools", _ts_exc)

    # 1.5 Cross-Agent Shared Working-Set Bus (sibling/subagent hit at identical SHA)
    _can_workset_lookup = (
        _pre_safe
        and not _force_full
        and not _raw_sym
        and not _args.get("endpoint")
        and not _args.get("keys")
        and not _args.get("dep_mode")
        and not _args.get("targets")
    )
    if _can_workset_lookup:
        try:
            from tokensafe import shared_workset as _sw
            _ws_sl = int(_args["start_line"]) if _args.get("start_line") is not None else None
            _ws_el = int(_args["end_line"]) if _args.get("end_line") is not None else None
            _sib = _sw.lookup_sibling_fact(
                _root_pre, _abs_pre, session_id=_sid, start_line=_ws_sl, end_line=_ws_el,
            )
            if _sib:
                return {"content": [{"type": "text", "text": _sib["text"]}]}
        except Exception as _ts_exc:
            _ts_record_swallowed("mcp.read_tools", _ts_exc)

    # 2. Intra-Symbol L1 Class Outline for giant classes/structs/impls (>120 lines)
    if _pre_safe and _raw_sym and "." not in _raw_sym and not _force_full and not _args.get("endpoint"):
        try:
            from tokensafe.intra_symbol import outline_class_symbol
            with open(_abs_pre, "r", encoding="utf-8", errors="replace") as _fh:
                _full_src = _fh.read()
            _ext = os.path.splitext(_abs_pre)[1].lower()
            _outlined = outline_class_symbol(_full_src, _ext, _raw_sym)
            if _outlined:
                _otext, _otok, _ntok = _outlined
                try:
                    tracker.record_event(
                        session_id=_sid,
                        event_type="AST_SKELETON",
                        original_tokens=_otok,
                        optimized_tokens=_ntok,
                        details={"file": os.path.basename(_abs_pre), "class": _raw_sym, "kind": "intra_symbol_l1"},
                        measurement="measured",
                    )
                except Exception as _ts_exc:
                    _ts_record_swallowed("mcp.read_tools", _ts_exc)
                return {"content": [{"type": "text", "text": _otext}]}
        except Exception as _ts_exc:
            _ts_record_swallowed("mcp.read_tools", _ts_exc)

    result = _handle_smart_read_file_core(name, args, tracker, quota, is_quota_exceeded)

    # Record delivered lines into delta_read snapshot cache for subsequent calls.
    if _pre_safe and isinstance(result, dict) and not result.get("isError"):
        try:
            _txt_pub = ""
            if isinstance(result.get("content"), list) and result["content"]:
                _txt_pub = str(result["content"][0].get("text") or "")
            _is_folded_or_skel = (
                not _txt_pub
                or "[TOCP" in _txt_pub[:200]
                or "[TokenSafe folded:" in _txt_pub
                or "[TokenSafe: lines " in _txt_pub
                or "Skeleton" in _txt_pub[:120]
                or _txt_pub.startswith("// [TS:")
            )
            if not _raw_sym and not _is_folded_or_skel:
                _sl = int(_args.get("start_line") if _args.get("start_line") is not None else 1)
                with open(_abs_pre, "r", encoding="utf-8", errors="replace") as _fh:
                    _full_src = _fh.read()
                _total_ln = max(1, len(_full_src.splitlines()))
                _raw_el = _args.get("end_line")
                _el = min(_total_ln, int(_raw_el) if _raw_el is not None else _total_ln)
                from tokensafe import delta_read as _dr
                _dr.record_delivered_slice(_sid, _abs_pre, _full_src, _sl, _el)
            _is_raw_slice = (
                _txt_pub.startswith("// [TOCP Raw Slice:")
                and "[TokenSafe folded:" not in _txt_pub
                and "not delivered (response budget)" not in _txt_pub[-300:]
            )
            if _root_pre and (not _is_folded_or_skel or _is_raw_slice) and len(_txt_pub) > 80 and not _raw_sym:
                from tokensafe import shared_workset as _sw
                if _is_partial_args:
                    _rsl = _args.get("start_line")
                    _rel = _args.get("end_line")
                    if _rsl is not None and _rel is not None:
                        try:
                            _isl, _iel = int(_rsl), int(_rel)
                        except (TypeError, ValueError):
                            _isl, _iel = 0, -1
                        if _isl > 0 and (_iel - _isl + 1) >= 40:
                            _sw.publish_fact(
                                _root_pre, _abs_pre, session_id=_sid,
                                digest=_make_workset_digest(_txt_pub),
                                start_line=_isl, end_line=_iel,
                            )
                else:
                    _sw.publish_fact(_root_pre, _abs_pre, session_id=_sid, digest=_make_workset_digest(_txt_pub))
        except Exception as _ts_exc:
            _ts_record_swallowed("mcp.read_tools", _ts_exc)
    try:
        if isinstance(result, dict) and not result.get("isError") and not result.get("_oumv_delegated"):
            content = result.get("content")
            if isinstance(content, list) and content and isinstance(content[0], dict):
                txt = str(content[0].get("text") or "")
                raw_p = str((args or {}).get("path") or "").strip()
                if raw_p and not txt.lstrip().startswith("// test:") and txt and not txt.startswith("// [TS: unchanged"):
                    root = str((args or {}).get("root") or (args or {}).get("cwd") or fget("_workspace_root", _workspace_root)() or "")
                    if root:
                        abs_p = raw_p if os.path.isabs(raw_p) else os.path.join(root, raw_p)
                        rel_test = _find_mapped_test_file(abs_p, root)
                        if rel_test:
                            txt = f"// test: {rel_test}\n" + txt
                            if (args or {}).get("with_tests"):
                                try:
                                    test_abs = os.path.join(root, rel_test)
                                    with open(test_abs, "r", encoding="utf-8", errors="replace") as _tfh:
                                        _tsrc = _tfh.read()
                                    from tokensafe.skeletonizer import Skeletonizer
                                    _tskel = Skeletonizer.skeletonize_code(_tsrc, os.path.splitext(rel_test)[1])
                                    if _tskel:
                                        txt += f"\n\n// [Mapped test skeleton: {rel_test}]\n{_tskel[:1500]}"
                                except Exception:
                                    pass
                            content[0]["text"] = txt
    except Exception:
        pass
    hint = _oumv_read_hint(args if isinstance(args, dict) else {}, result)
    if hint:
        try:
            result["content"][0]["text"] = str(result["content"][0].get("text") or "") + hint
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.read_tools', _ts_exc)
    return result


def _handle_smart_read_file_core(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    _bad_edit_keys = [k for k in ("hunks", "edits") if k in args]
    if _bad_edit_keys:
        _target_tool = "apply_edits" if "edits" in _bad_edit_keys else "edit_file"
        return fget("_input_error", _input_error)(
            "smart_read_file",
            f"unexpected edit parameter(s) {', '.join(repr(k) for k in _bad_edit_keys)} passed to smart_read_file",
            fix=f"use tokensafe:{_target_tool} for edits, or omit {', '.join(_bad_edit_keys)} to read the file",
            example={"path": str(args.get("path") or "src/app.py")},
        )
    path = args.get("path") or args.get("file_path") or args.get("file") or ""
    symbol = args.get("symbol") or args.get("sym") or args.get("target") or ""
    inc_deps, eff_dep_mode = fget("_resolve_dep_mode", _resolve_dep_mode)(args)
    force_full = bool(args.get("force_full", False))
    start_line = args.get("start_line")
    end_line = args.get("end_line")
    # Clamp explicit line ranges to sane bounds so bad indices can never produce
    # empty output or negative-index slicing artifacts.
    try:
        if start_line is not None and not isinstance(start_line, bool):
            start_line = int(start_line)
        elif isinstance(start_line, bool):
            raise TypeError("start_line cannot be bool")
        if end_line is not None and not isinstance(end_line, bool):
            end_line = int(end_line)
        elif isinstance(end_line, bool):
            raise TypeError("end_line cannot be bool")
    except (TypeError, ValueError):
        return fget("_input_error", _input_error)(
            "smart_read_file",
            "start_line/end_line must be integers",
            fix="pass integer line numbers for start_line and end_line",
            example={"path": str(args.get("path") or "src/app.py"), "start_line": 1, "end_line": 80},
        )

    if end_line is not None and end_line < 1:
        return fget("_input_error", _input_error)(
            "smart_read_file",
            "end_line must be >= 1",
            fix="pass a positive 1-based end_line (>= 1)",
            example={"path": str(args.get("path") or "src/app.py"), "start_line": 1, "end_line": 80},
        )
    if start_line is not None:
        start_line = max(1, start_line)
    swap_note = ""
    if (start_line is not None and end_line is not None
            and end_line >= 1 and start_line > end_line):
        original_start, original_end = start_line, end_line
        start_line, end_line = end_line, start_line
        swap_note = (
            f"// [TokenSafe: auto-swapped reversed start_line/end_line "
            f"(got {original_start}..{original_end}; reading {start_line}..{end_line})]\n"
        )

    # A route target ("POST /api/products") is resolved across the repo in one
    # call: registration site → handler body → path + line range + version.
    # Without this the caller spent two calls to find the file and a third to
    # read the handler (measured: 6.3 discovery calls per edit in matrix v4).
    endpoint_target = str(args.get("endpoint") or "").strip()
    if not endpoint_target:
        endpoint_target = str(symbol or "").strip()
    endpoint = fget("route_index", route_index).parse_endpoint(endpoint_target) if endpoint_target else None
    if endpoint and fget("_oumv_primary_mode", _oumv_primary_mode)() != "off":
        oumv_ws = fget("_oumv_workspace_from_args", _oumv_workspace_from_args)(args)
        if fget("_oumv_live", _oumv_live)(oumv_ws):
            observed = fget("_oumv_observe_text", _oumv_observe_text)(endpoint_target, oumv_ws)
            if observed:
                fget("_oumv_record_delegated", _oumv_record_delegated)(tracker, "observe", endpoint_target, 0, 0)
                return {"content": [{"type": "text", "text":
                    f"// [TS: oumv observe L3 endpoint]\n{observed}"}], "_oumv_delegated": True}
    explicit_root_early = (args.get("root") or args.get("project_path")
                           or args.get("workspace_dir") or args.get("cwd"))
    if endpoint:
        rendered = fget("_render_endpoint_slice", _render_endpoint_slice)(
            endpoint, path, tracker, fallback_on_miss=bool(path),
            explicit_root=str(explicit_root_early) if explicit_root_early else None,
        )
        if rendered is not None:
            return {"content": [{"type": "text", "text": rendered}]}

    active_ws = fget("_workspace_root", _workspace_root)()
    explicit_root = (args.get("root") or args.get("project_path")
                     or args.get("workspace_dir") or args.get("cwd"))
    if path:
        bases = [explicit_root, active_ws]
        resolved, _meta_info, resolve_err = fget("resolve_input_path", resolve_input_path)(
            path,
            base=bases,
            mode="read",
            must_exist=True,
        )
        if resolve_err:
            # Never echo the call that just failed back as "Retry with": only
            # offer a base/path pair that was found to resolve (see helper).
            example = None
            near = None
            if "does not exist" in resolve_err:
                example = _missing_path_retry_example(
                    path, bases, fget("known_roots", known_roots)()
                )
                # A folder of repositories: the path lives under exactly one
                # child repo -> bind to it here rather than making the caller
                # repeat the read; a near-miss repo name is named in the error.
                child_example, near = fget("_multi_repo_child_hint", _multi_repo_child_hint)(bases, path)
                if child_example:
                    bound, _bm, _be = fget("resolve_input_path", resolve_input_path)(
                        child_example["path"], base=child_example["root"], mode="read", must_exist=True
                    )
                    if bound:
                        path = bound
                        resolved = bound
                        resolve_err = None
            if resolve_err:
                return fget("_input_error", _input_error)(
                    "smart_read_file",
                    f"File not found: {path}. {resolve_err}" + (f" {near}" if near else ""),
                    fix="pass a valid repository-relative path with root='/abs/repo' or an existing absolute path",
                    example=example,
                )
        path = resolved or path

    if not path or not fget("os", os).path.exists(path):
        _got = sorted(k for k in (args or {}).keys() if k not in ("cwd", "root"))
        _msg = f"File not found: {path or '<empty>'}"
        if not path and _got:
            _msg += f" (no path/file_path/file argument; got keys: {', '.join(_got[:8])})"
        return fget("_input_error", _input_error)(
            "smart_read_file",
            _msg,
            fix="pass `path` (or `file_path`) or `endpoint` / `targets` / `package_name`+`symbol` pointing to an existing file",
            example={"path": "src/app.py", "symbol": "main"},
        )
    blocked_read = fget("_blocked_sensitive_read_path", _blocked_sensitive_read_path)(
        path,
        allowed_roots=[r for r in [active_ws, *fget("known_roots", known_roots)()] if r],
    )
    if blocked_read:
        return fget("_input_error", _input_error)(
            "smart_read_file",
            blocked_read,
            fix="pass a source file inside your project workspace instead of a system, plugin, or credential path",
        )
    try:
        st = fget("os", os).stat(path)
        if not fget("stat", stat).S_ISREG(st.st_mode):
            return fget("_input_error", _input_error)(
                "smart_read_file",
                f"path is not a regular file: {path}",
                fix="pass a file path (use repo_map(view='tree', path=...) to inspect directories)",
                example={"path": f"{path}/<filename>"},
            )
    except OSError as e:
        return fget("_fallback_error", _fallback_error)("smart_read_file", f"cannot stat path: {e}")

    # Image/binary gate must run before any text path (if_modified_since,
    # diff_since, baselines): a PNG with diff_since was previously opened
    # as UTF-8 text before this guard was reached.
    from tokensafe.image_downscale import IMAGE_EXTENSIONS as _IMAGE_EXTENSIONS

    if fget("os", os).path.splitext(path)[1].lower() in _IMAGE_EXTENSIONS:
        if not args.get("include_image"):
            return fget("_input_error", _input_error)(
                "smart_read_file",
                f"'{fget('os', os).path.basename(path)}' is an image; pass include_image=true to attach a downscaled preview",
                fix="set include_image=true to inspect an image file",
                example={"path": path, "include_image": True},
            )
        return fget("_render_image_peek", _render_image_peek)(path, args, tracker)

    # PDFs are binary to is_binary_file, but carry a text layer (or a renderable
    # page): handle them before the binary gate so `pages="1-2"` returns text
    # and `include_image=true&page=1` returns an image block.
    if fget("_is_pdf_path", _is_pdf_path)(path):
        return fget("_read_pdf", _read_pdf)(path, args, tracker)

    if fget("is_binary_file", is_binary_file)(path):
        return fget("_fallback_error", _fallback_error)(
            "smart_read_file",
            f"'{fget('os', os).path.basename(path)}' appears to be a binary file ({fget('describe_binary', describe_binary)(path)})",
        )

    # Cheap delta read: when the caller already has this file and passes the
    # mtime/timestamp it saw, an unchanged file answers with one line instead
    # of re-emitting a slice. Explicit symbol/range requests bypass this.
    ims_raw = args.get("if_modified_since")
    if ims_raw and not symbol and start_line is None and end_line is None and not force_full:
        # Equality at the stamp's own precision (an ISO stamp without a
        # fraction matches 10:00:00.812 as 10:00:00), never "not newer": a
        # restored file has an OLDER mtime and different bytes.
        unchanged = fget("_stamp_matches", _stamp_matches)(st, fget("_parse_if_modified_since", _parse_if_modified_since)(ims_raw))
        if unchanged:
            try:
                rel = fget("os", os).path.relpath(path, active_ws) if active_ws else path
            except ValueError:
                rel = path
            from datetime import datetime

            from datetime import timezone

            mtime_iso = datetime.fromtimestamp(
                st.st_mtime_ns / 1_000_000_000, tz=timezone.utc
            ).isoformat(timespec="seconds")
            return {
                "content": [{
                    "type": "text",
                    "text": (
                        f"// [TS: unchanged] {rel} (mtime {mtime_iso}, size {st.st_size:,}, "
                        f"version {fget('_version_token', _version_token)(st)})\n"
                        "Reuse the content returned earlier; if your context was compacted, re-call "
                        "smart_read_file without if_modified_since or with force_full=true."
                    ),
                }]
            }

    # Diff-on-change: when a raw baseline exists for this session, a changed
    # file returns only the unified-diff hunks instead of a full body.
    diff_raw = args.get("diff_since")
    if diff_raw and not symbol and start_line is None and end_line is None and not force_full:
        parsed_diff = fget("_parse_diff_since", _parse_diff_since)(diff_raw)
        if parsed_diff:
            try:
                rel = fget("os", os).path.relpath(path, active_ws) if active_ws else path
            except ValueError:
                rel = path
            if rel.startswith(".."):
                rel = fget("os", os).path.basename(path)
            kind, diff_value = parsed_diff
            raw_diff = str(diff_raw).strip()
            if kind == "time":
                unchanged = fget("_stamp_matches", _stamp_matches)(st, diff_value)
                current_hash = ""
            else:
                current_hash = fget("AgentFirewall", AgentFirewall)._file_content_hash(path)
                unchanged = bool(diff_value) and current_hash.startswith(diff_value)
            if unchanged:
                from datetime import datetime

                from datetime import timezone

                mtime_iso = datetime.fromtimestamp(
                    st.st_mtime_ns / 1_000_000_000, tz=timezone.utc
                ).isoformat(timespec="seconds")
                return {
                    "content": [{
                        "type": "text",
                        "text": (
                            f"// [TS: unchanged] {rel} (mtime {mtime_iso}, size {st.st_size:,}, "
                            f"version {fget('_version_token', _version_token)(st)})\n"
                            "No diff: the file matches the version you already have."
                        ),
                    }]
                }
            from tokensafe.read_baseline import get as _get_read_baseline

            baseline = _get_read_baseline(fget("_delivered_session_id", _delivered_session_id)(), path, tracker=tracker)
            hash_matches = (
                kind != "hash"
                or str((baseline or {}).get("sha256") or "").startswith(diff_value)
            )
            if baseline and baseline.get("content") is not None and hash_matches:
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as fh:
                        current_text = fh.read()
                except OSError:
                    current_text = ""
                if current_text:
                    rendered_diff, diff_stats = fget("_render_diff_read", _render_diff_read)(
                        str(baseline.get("content") or ""),
                        current_text,
                        rel,
                        raw_diff,
                    )
                    if rendered_diff is not None:
                        tracker.record_event(
                            session_id=fget("_mcp_session_id", _mcp_session_id)(),
                            event_type="DIFF_READ",
                            original_tokens=fget("count_tokens", count_tokens)(current_text),
                            optimized_tokens=fget("count_tokens", count_tokens)(rendered_diff),
                            details={"file": rel, **diff_stats},
                        )
                        if rendered_diff == "":
                            return {
                                "content": [{
                                    "type": "text",
                                    "text": f"// [TS: unchanged] {rel} (no textual diff)",
                                }]
                            }
                        return {"content": [{"type": "text", "text": rendered_diff}]}
                    tracker.record_event(
                        session_id=fget("_mcp_session_id", _mcp_session_id)(),
                        event_type="DIFF_READ_FALLBACK",
                        original_tokens=fget("count_tokens", count_tokens)(current_text),
                        optimized_tokens=0,
                        details={"file": rel, **diff_stats},
                    )


    # (image/binary gate runs earlier, before any text read)

    # Bloated lockfiles (package-lock.json, Cargo.lock, poetry.lock, pnpm-lock.yaml):
    # Extract compact dependency bill with reversible hash anchor instead of a 30k token dump.
    from tokensafe.format_parsers.lockfiles import LockfileReducer
    if LockfileReducer.is_lockfile(path) and start_line is None and end_line is None and not force_full:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                raw_lock_text = f.read()
            reduced_lock, was_reduced = LockfileReducer.reduce(raw_lock_text, fget("os", os).path.basename(path))
            if was_reduced:
                orig_t = fget("count_tokens", count_tokens)(raw_lock_text)
                opt_t = fget("count_tokens", count_tokens)(reduced_lock)
                tracker.record_event(
                    session_id=fget("_mcp_session_id", _mcp_session_id)(),
                    event_type="LOCKFILE_REDUCE",
                    original_tokens=orig_t,
                    optimized_tokens=opt_t,
                    details={"file": fget("os", os).path.basename(path), "saved": orig_t - opt_t}
                )
                return {"content": [{"type": "text", "text": reduced_lock}]}
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.read_tools', _ts_exc)

    # Tabular and database dump files (CSV, TSV, SQL, HAR):
    # Extract schema, data types, and sample rows instead of dumping 10k rows into context.
    from tokensafe.format_parsers.tabular import TabularReducer
    if TabularReducer.is_tabular_or_dump(path) and start_line is None and end_line is None and not force_full:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                raw_data_text = f.read()
            ext_lower = fget("os", os).path.splitext(path)[1].lower()
            if ext_lower in (".csv", ".tsv"):
                reduced_tab, was_reduced = TabularReducer.reduce_csv(raw_data_text)
            elif ext_lower == ".sql":
                reduced_tab, was_reduced = TabularReducer.reduce_sql_dump(raw_data_text)
            elif ext_lower == ".har":
                reduced_tab, was_reduced = TabularReducer.reduce_har(raw_data_text)
            else:
                reduced_tab, was_reduced = raw_data_text, False

            if was_reduced:
                orig_t = fget("count_tokens", count_tokens)(raw_data_text)
                opt_t = fget("count_tokens", count_tokens)(reduced_tab)
                tracker.record_event(
                    session_id=fget("_mcp_session_id", _mcp_session_id)(),
                    event_type="TABULAR_REDUCE",
                    original_tokens=orig_t,
                    optimized_tokens=opt_t,
                    details={"file": fget("os", os).path.basename(path), "saved": orig_t - opt_t}
                )
                return {"content": [{"type": "text", "text": reduced_tab}]}
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.read_tools', _ts_exc)

    # String catalogs (i18n messages): 100% payload, AST folding cannot help.
    # A digest + reversible anchor replaces the whole file — unless the caller
    # named a line range: that is a read (v5.8.0; the digest used to come back
    # for it too, while advising exactly that ranged read).
    from tokensafe.format_parsers.i18n_strings import StringCatalogReducer
    if StringCatalogReducer.is_string_catalog(path) and start_line is None and end_line is None and not force_full:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                raw_cat_text = f.read()
            wanted_keys = _catalog_key_filter(args)
            if wanted_keys:
                selected_cat = StringCatalogReducer.select(raw_cat_text, wanted_keys, path)
                if selected_cat:
                    orig_t = fget("count_tokens", count_tokens)(raw_cat_text)
                    opt_t = fget("count_tokens", count_tokens)(selected_cat)
                    tracker.record_event(
                        session_id=fget("_mcp_session_id", _mcp_session_id)(),
                        event_type="STRING_CATALOG_SELECT",
                        original_tokens=orig_t,
                        optimized_tokens=opt_t,
                        details={"file": fget("os", os).path.basename(path),
                                 "keys": len(wanted_keys), "saved": orig_t - opt_t}
                    )
                    return {"content": [{"type": "text", "text": selected_cat}]}
            reduced_cat, was_cat = StringCatalogReducer.reduce(raw_cat_text, path)
            if was_cat:
                orig_t = fget("count_tokens", count_tokens)(raw_cat_text)
                opt_t = fget("count_tokens", count_tokens)(reduced_cat)
                tracker.record_event(
                    session_id=fget("_mcp_session_id", _mcp_session_id)(),
                    event_type="STRING_CATALOG_REDUCE",
                    original_tokens=orig_t,
                    optimized_tokens=opt_t,
                    details={"file": fget("os", os).path.basename(path), "saved": orig_t - opt_t}
                )
                return {"content": [{"type": "text", "text": reduced_cat}]}
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.read_tools', _ts_exc)

    # Kubernetes manifests (.yaml / .yml with multiple resources):
    if path.lower().endswith((".yaml", ".yml")) and start_line is None and end_line is None and not force_full:
        from tokensafe.format_parsers.docker_k8s import ContainerAndK8sReducer
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                raw_k8s_text = f.read()
            reduced_k8s, was_k8s = ContainerAndK8sReducer.reduce_k8s_yaml(raw_k8s_text)
            if was_k8s:
                orig_t = fget("count_tokens", count_tokens)(raw_k8s_text)
                opt_t = fget("count_tokens", count_tokens)(reduced_k8s)
                tracker.record_event(
                    session_id=fget("_mcp_session_id", _mcp_session_id)(),
                    event_type="K8S_MANIFEST_REDUCE",
                    original_tokens=orig_t,
                    optimized_tokens=opt_t,
                    details={"file": fget("os", os).path.basename(path), "saved": orig_t - opt_t}
                )
                return {"content": [{"type": "text", "text": reduced_k8s}]}
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.read_tools', _ts_exc)

    # Structured NDJSON / JSON log files (.ndjson, .log, .jsonl):
    if path.lower().endswith((".ndjson", ".log", ".jsonl")) and start_line is None and end_line is None and not force_full:
        from tokensafe.format_parsers.json_log import JSONLogReducer
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                raw_log_text = f.read()
            if JSONLogReducer.is_ndjson_log(raw_log_text):
                reduced_log, was_log = JSONLogReducer.reduce(raw_log_text)
                if was_log:
                    orig_t = fget("count_tokens", count_tokens)(raw_log_text)
                    opt_t = fget("count_tokens", count_tokens)(reduced_log)
                    tracker.record_event(
                        session_id=fget("_mcp_session_id", _mcp_session_id)(),
                        event_type="JSON_LOG_REDUCE",
                        original_tokens=orig_t,
                        optimized_tokens=opt_t,
                        details={"file": fget("os", os).path.basename(path), "saved": orig_t - opt_t}
                    )
                    return {"content": [{"type": "text", "text": reduced_log}]}
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.read_tools', _ts_exc)

    # Game-engine assets (.tscn/.tres/.unity/.prefab/.meta): declarative trees
    # with no AST to fold — a structural digest beats a full 4k-line dump, and a
    # symbol returns the exact node/object block instead of the whole scene.
    from tokensafe.format_parsers.game_assets import GameAssetSlicer
    game_kind = GameAssetSlicer.detect(path)
    if game_kind and start_line is None and end_line is None and not force_full:
        sliced_game, ginfo = GameAssetSlicer.slice_file(fget("os", os).path.abspath(path), symbol or "")
        if sliced_game:
            orig_t = st.st_size // 4
            sliced_t = fget("count_tokens", count_tokens)(sliced_game)
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="GAME_ASSET_SLICE",
                original_tokens=orig_t,
                optimized_tokens=sliced_t,
                details={"kind": game_kind, "mode": ginfo.get("mode"),
                         "target": (symbol or "")[:120]}
            )
            return {"content": [{"type": "text", "text": sliced_game}]}

    # Heavy declarative schema files (OpenAPI/Swagger/Prisma/GraphQL/SQL DDL):
    # generic AST skeletonization does not apply — route to the schema slicer.
    # `symbol` carries the target (a spec path, model, type or table); an empty
    # symbol yields a compact overview instead of a 20k-50k token dump.
    schema_kind = fget("SchemaSlicer", SchemaSlicer).detect(fget("os", os).path.abspath(path))
    if schema_kind and start_line is None and end_line is None and not force_full:
        sliced, sinfo = fget("SchemaSlicer", SchemaSlicer).slice_file(fget("os", os).path.abspath(path), target=(symbol or ""))
        if sliced:
            orig_t = st.st_size // 4
            sliced_t = fget("count_tokens", count_tokens)(sliced)
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="SCHEMA_SLICE",
                original_tokens=orig_t,
                optimized_tokens=sliced_t,
                details={"kind": sinfo.get("kind"), "mode": sinfo.get("mode"), "target": (symbol or "")[:120]}
            )
            header = f"// [TokenSafe Schema Slice: {sinfo.get('kind')} | mode={sinfo.get('mode')} | target='{(symbol or '')[:80]}']\n"
            return {"content": [{"type": "text", "text": header + sliced}]}

    # Community 500k quota reached: soft-degrade to bounded raw read (disable Graph/AST/Pointer/Team Cache)
    if is_quota_exceeded:
        if start_line is not None or end_line is not None:
            raw_chunk, err = fget("_read_line_slice", _read_line_slice)(path, start_line, end_line)
            if err:
                return fget("_fallback_error", _fallback_error)("smart_read_file", err)
        else:
            cap = 250
            raw_lines: List[str] = []
            total_seen = 0
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for idx, line in enumerate(f, 1):
                    total_seen = idx
                    if idx <= cap:
                        raw_lines.append(line)
            raw_chunk = "".join(raw_lines)
            if total_seen > cap:
                raw_chunk += f"\n// [TokenSafe {fget('_tier_quota_limit_msg', _tier_quota_limit_msg)(quota)} Showing raw lines 1-{cap} of {total_seen}. AST/graph slicing & pointer dedup are paused.]\n"
        banner = fget("_quota_banner_if_due", _quota_banner_if_due)(quota, tracker, fget("_mcp_session_id", _mcp_session_id)())
        return {"content": [{"type": "text", "text": banner + swap_note + (raw_chunk or "")}]}

    abs_path = fget("_read_cache_key", _read_cache_key)(path)
    sym_clean = (symbol or "").strip()
    if sym_clean:
        _SYMBOL_USED_SESSIONS.add(str(fget("_mcp_session_id", _mcp_session_id)() or ""))
    cache_sym = f"{sym_clean}@{eff_dep_mode}" if (sym_clean and eff_dep_mode != "signature") else sym_clean

    if start_line is None and end_line is None:
        cur_hash = fget("AgentFirewall", AgentFirewall)._file_content_hash(abs_path)
        with fget("_DELIVERED_LOCK", _DELIVERED_LOCK):
            fget("_ensure_delivered_loaded", _ensure_delivered_loaded)()
            delivered = fget("_IN_PROCESS_DELIVERED", _IN_PROCESS_DELIVERED).get((abs_path, sym_clean, eff_dep_mode))
            already_here = bool(delivered and cur_hash and delivered == (cur_hash, fget("_EPOCH_GEN", _shared._EPOCH_GEN)))
        allow_pointer = (not force_full) and fget("_client_supports_pointers", _client_supports_pointers)() and already_here
        is_hit, cached_text, saved_dedup = fget("AgentFirewall", AgentFirewall).check_cache(
            fget("_delivered_session_id", _delivered_session_id)(),
            abs_path,
            symbol=cache_sym,
            tracker=tracker,
            allow_pointer=allow_pointer,
        )
        if is_hit and cached_text:
            if cur_hash and not already_here:
                fget("_remember_delivered", _remember_delivered)(abs_path, sym_clean, eff_dep_mode, cur_hash)
            return {"content": [{"type": "text", "text": cached_text}]}

    # Check loop detector (skip when force_full explicitly recovers from a pointer)
    if not force_full:
        is_loop, repeats, msg = fget("LoopDetector", LoopDetector).check_loop(fget("_mcp_session_id", _mcp_session_id)(), "smart_read_file", args)
        if is_loop:
            return {"isError": True, "content": [{"type": "text", "text": f"⚠️ {msg}"}]}

    # Deterministic OUMV-first routing on supported code files (skips CSS/docs/config/i18n).
    # Never replace an explicit symbol= request (caller wants the body, not a brief)
    # and skip small files (<4 KB) where a direct read is faster and smaller than a brief.
    if (fget("_oumv_primary_mode", _oumv_primary_mode)() != "off" and not force_full
            and not sym_clean
            and start_line is None and end_line is None
            and inc_deps and eff_dep_mode == "signature"
            and abs_path and fget("os", os).path.isfile(abs_path)
            and fget("os", os).path.getsize(abs_path) <= 512 * 1024):
        fallback_ws = fget("_oumv_workspace_from_args", _oumv_workspace_from_args)(args)
        read_mode = fget("_oumv_read_mode", _oumv_read_mode)()
        try:
            from tokensafe.oumv_router import classify_file
            verdict = classify_file(fallback_ws, abs_path, use_cache=True)
        except Exception:
            verdict = {"route": "skip", "repo_root": fallback_ws, "pkg": None, "rel_path": ""}
        oumv_ws = verdict.get("repo_root") or fallback_ws
        supported = verdict.get("route") in ("static", "live_eligible") and bool(verdict.get("pkg"))
        if not supported and not verdict.get("pkg"):
            # Back-compat fallback for tests patching `_oumv_supported_path` directly.
            if verdict.get("route") != "skip" or verdict.get("reason") == "unsupported-stack":
                supported = fget("_oumv_supported_path", _oumv_supported_path)(oumv_ws, abs_path)
        file_sz = fget("os", os).path.getsize(abs_path)
        live_bridge = fget("_oumv_live", _oumv_live)(oumv_ws) if supported else False
        if supported and not live_bridge and verdict.get("route") == "live_eligible" and file_sz > 2048:
            try:
                from tokensafe import dev_supervisor
                dev_supervisor.ensure_live_runtime(oumv_ws, wait_sec=0.0, pkg=verdict.get("pkg"))
            except Exception as _ts_exc:
                _ts_record_swallowed('mcp.read_tools', _ts_exc)
        warm = fget("_oumv_graph_warm", _oumv_graph_warm)(oumv_ws) if supported else False
        _min_warm_sz = 2048 if verdict.get("route") == "live_eligible" else 4096
        if supported and read_mode == "static" and not warm and file_sz > _min_warm_sz:
            try:
                _warm_wait = float(fget("os", os).environ.get("TOKENSAFE_OUMV_WARM_WAIT_S", "0.35"))
                warm = bool(fget("_oumv_await_warm", _oumv_await_warm)(oumv_ws, max(0.05, _warm_wait)))
            except Exception:
                warm = False
        may_delegate = supported and read_mode != "off" and (
            (read_mode == "live" and live_bridge) or (read_mode == "static" and warm))
        if may_delegate:
            if not warm:
                fget("_oumv_warm_async", _oumv_warm_async)(oumv_ws)
            else:
                try:
                    rel_path = fget("os", os).path.relpath(fget("os", os).path.realpath(abs_path), fget("os", os).path.realpath(oumv_ws))
                except Exception:
                    rel_path = fget("os", os).path.basename(abs_path)
                brief_text = fget("_oumv_brief_text", _oumv_brief_text)(oumv_ws, rel_path, sym_clean)
                if brief_text:
                    try:
                        with open(abs_path, "r", encoding="utf-8", errors="replace") as _raw_handle:
                            raw_tokens = fget("count_tokens", count_tokens)(_raw_handle.read())
                    except Exception:
                        raw_tokens = max(1, fget("os", os).path.getsize(abs_path) // 4)
                    brief_tokens = fget("count_tokens", count_tokens)(brief_text)
                    prov = "live" if live_bridge else "static"
                    fget("_oumv_record_delegated", _oumv_record_delegated)(
                        tracker, "brief", rel_path, raw_tokens, brief_tokens,
                        provenance=prov)
                    _occ_ver = ""
                    try:
                        _occ_ver = fget("route_index", route_index).file_version(abs_path) or ""
                    except Exception:
                        _occ_ver = ""
                    _ver_tag = f" ver={_occ_ver}" if _occ_ver else ""
                    return {"content": [{"type": "text", "text":
                        f"// [OUMV {prov} · brief {rel_path}]{_ver_tag}\n{brief_text}"}], "_oumv_delegated": True}

    # Explicit line range (handles single-bound start_line or end_line as well as both)
    if start_line is not None or end_line is not None:
        if not force_full and not sym_clean:
            deduped = fget("_slice_dedup_response", _slice_dedup_response)(path, start_line, end_line)
            if deduped is not None:
                try:
                    _first_d = 1 if start_line is None or start_line < 1 else int(start_line)
                    _last_d = int(end_line) if end_line is not None else None
                    _snap_lines = None
                    if _last_d is not None and _last_d >= _first_d:
                        try:
                            _dkey = _shared._window_key(path)
                        except OSError:
                            _dkey = fget("os", os).path.abspath(path)
                        with _shared._LAST_READ_WINDOWS_LOCK:
                            _dsnap = _shared._READ_SNAPSHOTS.get(_dkey)
                            if _dsnap is not None:
                                _snap_lines = _dsnap[1]
                    if _snap_lines is not None and _last_d is not None:
                        _full_s = "\n".join(_snap_lines[_first_d - 1:_last_d])
                        _orig_dt = fget("count_tokens", count_tokens)(_full_s)
                        _opt_dt = fget("count_tokens", count_tokens)(swap_note + deduped)
                        if _orig_dt > _opt_dt:
                            tracker.record_event(
                                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                                event_type="READ_DEDUPE",
                                original_tokens=_orig_dt,
                                optimized_tokens=_opt_dt,
                                details={
                                    "file": fget("os", os).path.basename(path),
                                    "lines": f"{_first_d}-{_last_d}",
                                    "kind": "slice_dedup",
                                },
                                measurement="measured",
                            )
                except Exception as _ts_exc:
                    _ts_record_swallowed('mcp.read_tools', _ts_exc)
                return {"content": [{"type": "text", "text": swap_note + deduped}]}
        content, err = fget("_read_line_slice", _read_line_slice)(path, start_line, end_line)
        if err:
            example = {"path": path, "start_line": 1, "end_line": 80}
            if (
                isinstance(start_line, int) and isinstance(end_line, int)
                and end_line > 0 and start_line > end_line
            ):
                # The caller's own bounds, in order (v5.8.0): "lines 1-80" sent a
                # start=200/end=100 request nowhere near what it asked for.
                example = {"path": path, "start_line": end_line, "end_line": start_line}
            return fget("_input_error", _input_error)(
                "smart_read_file",
                err,
                fix="adjust start_line/end_line to valid 1-based bounds within the file (start_line <= end_line)",
                example=example,
            )
        requested_lines = (content or "").splitlines()
        slice_first = start_line if start_line is not None else 1
        requested_last = slice_first + len(requested_lines) - 1 if requested_lines else max(1, slice_first - 1)
        prefetch_block = ""
        if not sym_clean or eff_dep_mode == "full":
            prefetch_block, _ = fget("DependencyPrefetcher", DependencyPrefetcher).prefetch_for_session(path, session_id=fget("_mcp_session_id", _mcp_session_id)())
        # One response, filled from the top and cut at the end (v5.8.0): 51
        # ranged reads in the 2026-12-04 transcripts came back as 20 head +
        # 15 tail lines with a hole in the middle. The prelude goes first.
        range_hash = ""
        _rlines = (content or "").splitlines()
        _cut0 = 0
        if fget("_wire_bytes", _wire_bytes)(content or "") > fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES):
            # Probe with no hash: only the lines left after the cut are stashed,
            # not the whole slice (stashing the whole file made every folded read
            # look like the full body had been delivered).
            _pf0, _pt0, _cut0 = fget("_page_range_slice", _page_range_slice)(
                prefetch_block, fget("os", os).path.basename(path), slice_first, content or "", ""
            )
            if _cut0:
                range_hash = _stash_continuation_tail(
                    _rlines, slice_first, _cut0, "range_continuation")
        prefetch_block, page_text, cut = fget("_page_range_slice", _page_range_slice)(
            prefetch_block, fget("os", os).path.basename(path), slice_first, content or "", range_hash
        )
        if cut and cut != _cut0:
            # The expand hint is part of the response budget, so a page cut with
            # the hint in place can end a line earlier than the hash-less probe:
            # re-stash from the final cut or that line lands nowhere.
            range_hash = _stash_continuation_tail(
                _rlines, slice_first, cut, "range_continuation")
            prefetch_block, page_text, cut = fget("_page_range_slice", _page_range_slice)(
                prefetch_block, fget("os", os).path.basename(path), slice_first, content or "", range_hash
            )
        slice_last = cut - 1 if cut else requested_last
        prefetch_block = swap_note + (prefetch_block or "")
        # Only the delivered lines count as read: hunk auto-scoping and the
        # slice dedup must not trust a line the caller never saw.
        fget("_remember_read_window", _remember_read_window)(path, slice_first, slice_last)
        range_label = f"{slice_first}-{slice_last}" if requested_lines else str(slice_first)
        continuation = ""
        if cut:
            continuation = fget("_slice_continuation", _slice_continuation)(cut, requested_last, range_hash)
        _raw_page_text = page_text
        _slice_compacted = False
        if not force_full and page_text:
            _do_compact, _comp_gear = _raw_slice_compact_gear()
            if _do_compact:
                _ext_s = fget("os", os).path.splitext(path)[1].lower()
                page_text, _slice_compacted = _compact_raw_slice(page_text, _ext_s, slice_first, gear=_comp_gear)
        _r_base = fget("os", os).path.basename(path)
        _r_hdr_plain = f"// [TOCP Raw Slice: lines {range_label} of {_r_base}]\n"
        _r_hdr = f"// [TOCP Raw Slice: lines {range_label} of {_r_base} · compacted]\n" if _slice_compacted else _r_hdr_plain
        delivered = (
            (prefetch_block or "")
            + _r_hdr
            + page_text
            + continuation
        )
        if continuation and fget("_wire_bytes", _wire_bytes)(delivered) > fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES):
            # The expand hash is a bonus; the response budget is hard.
            continuation = fget("_slice_continuation", _slice_continuation)(cut, requested_last)
            delivered = (
                (prefetch_block or "")
                + _r_hdr
                + page_text
                + continuation
            )
        # A requested line range is a read, not an optimization: the caller already
        # knew what it wanted and any agent does the same with offset/limit. Charging
        # the whole file as the counterfactual credited 257k tokens to a 30-line read
        # of a 29k-line file (measured in the lifetime aggregate) and hid regressions.
        _sym_tip = _raw_slice_symbol_hint(path, delivered)
        if _sym_tip:
            delivered += _sym_tip
        delivered_tokens = fget("count_tokens", count_tokens)(delivered)
        if _slice_compacted:
            _slice_orig_tok = max(
                delivered_tokens,
                fget("count_tokens", count_tokens)(
                    (prefetch_block or "") + _r_hdr_plain + _raw_page_text + continuation + (_sym_tip or "")
                ),
            )
        else:
            _slice_orig_tok = delivered_tokens
        tracker.record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            event_type="RAW_SLICE",
            original_tokens=_slice_orig_tok,
            optimized_tokens=delivered_tokens,
            details={"file": fget("os", os).path.basename(path), "lines": range_label,
                     "symbol": sym_clean[:120],
                     "counterfactual": "same_range",
                     "compacted": _slice_compacted,
                     "paged": bool(cut)}
        )
        return {"content": [{"type": "text", "text": delivered}]}

    if symbol:
        # Resolve the symbol against this file's declarations *before* skeletonizing.
        # A miss used to fall through to a whole-file skeleton whose header claimed
        # "Full body" — the caller then re-read the file anyway (measured in the
        # OUMV agent matrix: smart_read_file saved zero read tokens).
        scope_plan = None
        raw_for_scope = ""
        graph_for_scope = None
        rel_for_scope = ""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as _sf:
                raw_for_scope = _sf.read()
            graph_for_scope, rel_for_scope = fget("_graph_for_read", _graph_for_read)(path)
            scope_plan = fget("_symbol_scope", _symbol_scope)(graph_for_scope, rel_for_scope, symbol, raw_for_scope)
        except Exception:
            scope_plan = None
        if scope_plan and scope_plan["status"] in ("body_here", "absent"):
            anchored = fget("_render_symbol_scope_miss", _render_symbol_scope_miss)(scope_plan, path, symbol, raw_for_scope)
            fget("_remember_rendered_windows", _remember_rendered_windows)(path, anchored)
            tracker.record_event(
                session_id=fget("_mcp_session_id", _mcp_session_id)(),
                event_type="SYMBOL_TEXT_ANCHOR",
                original_tokens=fget("count_tokens", count_tokens)(raw_for_scope),
                optimized_tokens=fget("count_tokens", count_tokens)(anchored),
                details={
                    "file": fget("os", os).path.basename(path),
                    "symbol": symbol,
                    "resolution": scope_plan["status"],
                    "hits": len(scope_plan["hit_lines"]),
                    "enclosing": (scope_plan["enclosing"] or ("", 0, 0))[0],
                }
            )
            return {"content": [{"type": "text", "text": anchored}]}

        # Team pre-warm hit: a teammate already skeletonized this symbol
        team_skel = fget("_team_skeleton_lookup", _team_skeleton_lookup)(path, symbol, dep_mode=eff_dep_mode)
        if team_skel:
            raw_code = raw_for_scope
            if not raw_code:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    raw_code = f.read()
            orig_t = fget("count_tokens", count_tokens)(raw_code)
            skel_t = fget("count_tokens", count_tokens)(team_skel)
            _sid = fget("_mcp_session_id", _mcp_session_id)()
            _capped_orig = _cap_file_measured_orig(_sid, path, orig_t, skel_t)
            tracker.record_event(
                session_id=_sid,
                event_type="TEAM_CACHE_HIT",
                original_tokens=_capped_orig,
                optimized_tokens=skel_t,
                details={"file": fget("os", os).path.basename(path), "symbol": symbol, "dep_mode": eff_dep_mode, "source": "team_cache"}
            )
            prefetch_block = ""
            if eff_dep_mode == "full":
                prefetch_block, _ = fget("DependencyPrefetcher", DependencyPrefetcher).prefetch_for_session(path, session_id=fget("_mcp_session_id", _mcp_session_id)())
            header = f"// [TokenSafe Team-Cached Skeleton for '{symbol}' | shared by a teammate]\n"
            fget("_remember_symbol_window", _remember_symbol_window)(path, symbol)
            return {"content": [{"type": "text", "text": (prefetch_block or "") + header + team_skel}]}

        try:
            if graph_for_scope is not None:
                graph, rel_path = graph_for_scope, rel_for_scope
            else:
                graph, rel_path = fget("_graph_for_read", _graph_for_read)(path)
            graph_skel = graph.graph_guided_skeletonize(
                path,
                target_symbol=symbol,
                include_deps=inc_deps,
                dep_mode=eff_dep_mode,
                collapse_imports=(eff_dep_mode != "full"),
                source_code=raw_for_scope or None,
                fast_slice=True,
            )
            if graph_skel:
                raw_code = raw_for_scope
                if not raw_code:
                    with open(path, "r", encoding="utf-8", errors="replace") as f:
                        raw_code = f.read()
                orig_t = fget("count_tokens", count_tokens)(raw_code)
                skel_t = fget("count_tokens", count_tokens)(graph_skel)
                saved = max(0, orig_t - skel_t)
                _sid = fget("_mcp_session_id", _mcp_session_id)()
                _capped_orig = _cap_file_measured_orig(_sid, path, orig_t, skel_t)
                _credited = max(0, _capped_orig - skel_t)
                tracker.record_event(
                    session_id=_sid,
                    event_type="GRAPH_SKELETON",
                    original_tokens=_capped_orig,
                    optimized_tokens=skel_t,
                    details={
                        "file": fget("os", os).path.basename(path),
                        "symbol": symbol,
                        "saved_tokens": _credited,
                        "include_deps": inc_deps,
                        "dep_mode": eff_dep_mode,
                    }
                )
                if not inc_deps:
                    dep_label = "Surgical single-symbol isolation"
                elif eff_dep_mode == "full":
                    dep_label = "Full body + 1-hop dependencies"
                else:
                    dep_label = "Full body + 1-hop signature deps"
                # Never claim a body the renderer did not keep: the audit
                # measured "Full body" on answers that had none.
                _missing = fget("_declaration_missing_note", _declaration_missing_note)(path, symbol, graph_skel)
                if _missing:
                    dep_label = _missing
                header = f"// [TokenSafe Graph-Guided Skeleton for '{symbol}' | {dep_label}]\n"
                fget("_team_skeleton_prewarm", _team_skeleton_prewarm)(path, symbol, graph_skel, saved, dep_mode=eff_dep_mode)
                prefetch_block = ""
                if eff_dep_mode == "full":
                    prefetch_block, _ = fget("DependencyPrefetcher", DependencyPrefetcher).prefetch_for_session(path, session_id=fget("_mcp_session_id", _mcp_session_id)())
                fget("_remember_symbol_window", _remember_symbol_window)(path, symbol)
                return {"content": [{"type": "text", "text": (prefetch_block or "") + header + graph_skel}]}
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.read_tools', _ts_exc)

        overwrite, metrics = fget("ToolSlicer", ToolSlicer).optimize_read_file({"Path": path}, context_hint=symbol)
        if overwrite:
            s_line = overwrite["StartLine"]
            e_line = overwrite["EndLine"]
            content, _ = fget("_read_line_slice", _read_line_slice)(path, s_line, e_line)
            prefetch_block = ""
            if eff_dep_mode == "full":
                prefetch_block, _ = fget("DependencyPrefetcher", DependencyPrefetcher).prefetch_for_session(path, session_id=fget("_mcp_session_id", _mcp_session_id)())
            header = f"// [TOCP Targeted Window: lines {s_line}-{e_line} for '{symbol}']\n"
            fget("_remember_read_window", _remember_read_window)(path, s_line, e_line)
            return {"content": [{"type": "text", "text": (prefetch_block or "") + header + (content or "")}]}

    # AST skeleton or bounded raw, rendered by the same helper `oumv observe`
    # uses to seed the read cache — one renderer means a pointer always refers
    # to text the model actually received.
    # Explicit force_full=true without symbol/range must deliver raw content (paged if over budget),
    # never silently fold back into an AST skeleton and credit skeleton savings.
    if force_full and not symbol:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as _ff_fh:
                content = _ff_fh.read()
            orig_t = fget("count_tokens", count_tokens)(content)
            skel_t = orig_t
            source = "raw"
        except OSError:
            content, orig_t, skel_t, source = fget("_default_read_text", _default_read_text)(path)
    else:
        content, orig_t, skel_t, source = fget("_default_read_text", _default_read_text)(path)
    if source == "skeleton" and content:
        try:
            _fsize = fget("os", os).path.getsize(path)
            if _fsize <= 512 * 1024:
                from tokensafe.graph.routes import format_file_route_banner
                _ws = active_ws or ""
                try:
                    _rel = fget("os", os).path.relpath(path, _ws).replace("\\", "/") if _ws else fget("os", os).path.basename(path)
                except ValueError:
                    _rel = fget("os", os).path.basename(path)
                if _rel.startswith(".."):
                    _rel = fget("os", os).path.basename(path)
                if _rel.lower().endswith((".go", ".ts", ".mts", ".cts", ".js", ".mjs", ".cjs", ".py", ".java", ".kt", ".cs", ".php", ".rb")):
                    with open(path, "r", encoding="utf-8", errors="replace") as _rf:
                        _route_banner = format_file_route_banner(_rf.read(), _rel)
                    if _route_banner and _route_banner not in content:
                        _lines_c = content.split("\n", 2)
                        if len(_lines_c) >= 3 and _lines_c[0].startswith(("// [TOCP", "# [TOCP")):
                            content = f"{_lines_c[0]}\n{_lines_c[1]}\n{_route_banner}\n{_lines_c[2]}"
                        else:
                            content = f"{_route_banner}\n{content}"
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.read_tools', _ts_exc)
    if source == "skeleton" and orig_t > skel_t:
        _sid = fget("_mcp_session_id", _mcp_session_id)()
        _capped_orig = _cap_file_measured_orig(_sid, path, orig_t, skel_t)
        tracker.record_event(
            session_id=_sid,
            event_type="AST_SKELETON",
            original_tokens=_capped_orig,
            optimized_tokens=skel_t,
            details={"target_file": fget("os", os).path.basename(path), "saved_tokens": max(0, _capped_orig - skel_t)}
        )
    if source == "raw" and fget("_wire_bytes", _wire_bytes)(content or "") > fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES):
        # A whole-file raw read must not fall through to the hard fold: the
        # fold trims the middle with no way to ask for the rest. Page it from
        # line 1 with the same continuation hint a ranged read carries.
        try:
            raw_content = content or ""
            prefetch_block = ""
            try:
                prefetch_block, _ = fget("DependencyPrefetcher", DependencyPrefetcher).prefetch_for_session(path, session_id=fget("_mcp_session_id", _mcp_session_id)())
            except Exception:
                prefetch_block = ""
            if prefetch_block and raw_content.startswith(prefetch_block):
                raw_content = raw_content[len(prefetch_block):]
            if raw_content:
                total_lines = len(raw_content.splitlines())
                range_hash = ""
                _rlines = raw_content.splitlines()
                _cut0 = 0
                try:
                    _pf0, _pt0, _cut0 = fget("_page_range_slice", _page_range_slice)(
                        "", fget("os", os).path.basename(path), 1, raw_content, ""
                    )
                    if _cut0:
                        range_hash = _stash_continuation_tail(
                            _rlines, 1, _cut0, "read_continuation")
                except Exception:
                    range_hash = ""
                _pf, page_text, cut = fget("_page_range_slice", _page_range_slice)(
                    "", fget("os", os).path.basename(path), 1, raw_content, range_hash
                )
                if cut and cut != _cut0:
                    # Same reason as the ranged read: the hint's bytes can push
                    # the page one line shorter than the hash-less probe.
                    try:
                        range_hash = _stash_continuation_tail(
                            _rlines, 1, cut, "read_continuation")
                    except Exception as _ts_exc:
                        _ts_record_swallowed('mcp.read_tools', _ts_exc)
                    _pf, page_text, cut = fget("_page_range_slice", _page_range_slice)(
                        "", fget("os", os).path.basename(path), 1, raw_content, range_hash
                    )
                _raw_fb_page = page_text
                _fb_compacted = False
                if not force_full and page_text:
                    _do_compact, _comp_gear = _raw_slice_compact_gear()
                    if _do_compact:
                        _ext_s = fget("os", os).path.splitext(path)[1].lower()
                        page_text, _fb_compacted = _compact_raw_slice(page_text, _ext_s, 1, gear=_comp_gear)
                last_line = (cut - 1) if cut else total_lines
                fget("_remember_read_window", _remember_read_window)(path, 1, last_line)
                _fb_base = fget("os", os).path.basename(path)
                _fb_hdr_plain = f"// [TOCP Raw Slice: lines 1-{last_line} of {_fb_base}]\n"
                header = (
                    f"// [TOCP Raw Slice: lines 1-{last_line} of {_fb_base} · compacted]\n"
                    if _fb_compacted else _fb_hdr_plain
                )
                tail = fget("_slice_continuation", _slice_continuation)(cut, total_lines, range_hash) if cut else ""
                delivered = header + page_text + tail
                if cut and fget("_wire_bytes", _wire_bytes)(delivered) > fget("_RESPONSE_BUDGET_BYTES", _RESPONSE_BUDGET_BYTES):
                    tail = fget("_slice_continuation", _slice_continuation)(cut, total_lines)
                    delivered = header + page_text + tail
                delivered_tokens = fget("count_tokens", count_tokens)(delivered)
                if _fb_compacted:
                    _fb_orig_tok = max(
                        delivered_tokens,
                        fget("count_tokens", count_tokens)(_fb_hdr_plain + _raw_fb_page + tail),
                    )
                else:
                    _fb_orig_tok = delivered_tokens
                tracker.record_event(
                    session_id=fget("_mcp_session_id", _mcp_session_id)(),
                    event_type="RAW_SLICE",
                    original_tokens=_fb_orig_tok,
                    optimized_tokens=delivered_tokens,
                    details={"file": fget("os", os).path.basename(path), "lines": f"1-{last_line}",
                             "counterfactual": "same_range", "compacted": _fb_compacted, "paged": bool(cut)}
                )
                return {"content": [{"type": "text", "text": delivered}]}
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp.read_tools', _ts_exc)
    return {"content": [{"type": "text", "text": content}]}



def handle_smart_bundle(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    targets = args.get("targets")
    if not isinstance(targets, list) or not targets:
        return fget("_input_error", _input_error)(
            "smart_read_file",
            "missing required 'targets' array of {path, symbol} objects",
            fix="pass a non-empty `targets` list of {path, symbol} objects",
            example={"targets": [{"path": "src/a.py", "symbol": "Foo"}]},
        )
    if len(targets) > 8:
        return fget("_input_error", _input_error)(
            "smart_read_file",
            "too many targets (max 8)",
            fix="split `targets` into batches of at most 8 items",
        )
    if is_quota_exceeded:
        fget("LicenseManager", LicenseManager).should_emit_quota_banner(tracker, session_id=fget("_mcp_session_id", _mcp_session_id)(), every_n_turns=5)
        return fget("_quota_paused_result", _quota_paused_result)("smart_read_file (targets)", quota, "smart_bundle")

    inc_deps, _eff_dep_mode = fget("_resolve_dep_mode", _resolve_dep_mode)(args)
    max_tokens = fget("_safe_int", _safe_int)(fget("os", os).environ.get("TOKENSAFE_BUNDLE_MAX_TOKENS"), 6000, lo=1000, hi=50000)

    active_ws = fget("_workspace_root", _workspace_root)()
    # `root`/`cwd` were ignored here: a relative target joined the session
    # root (possibly another repo) and then the process cwd (`/` for a
    # GUI-spawned server), answering "File(s) not found: /pkg/x.py".
    explicit_root = args.get("root") or args.get("cwd")
    if explicit_root:
        _er = str(explicit_root).strip()
        if not fget("os", os).path.isabs(_er) and active_ws and fget("os", os).path.isdir(fget("os", os).path.join(active_ws, _er)):
            explicit_root = fget("os", os).path.abspath(fget("os", os).path.join(active_ws, _er))
        elif not fget("os", os).path.isabs(_er):
            explicit_root = None
    bundle_bases = [explicit_root, active_ws]
    by_file: Dict[str, List[str]] = {}
    unresolved: List[str] = []
    for t in targets:
        if not isinstance(t, dict) or not str(t.get("path") or "").strip():
            return fget("_input_error", _input_error)(
                "smart_read_file",
                "each target must be {path: str, symbol?: str}",
                fix="ensure every item in `targets` is an object with a non-empty `path`",
                example={"targets": [{"path": "src/a.py", "symbol": "Foo"}]},
            )
        raw_p = str(t["path"]).strip()
        if fget("os", os).path.isabs(raw_p):
            target_p = fget("os", os).path.abspath(raw_p)
        else:
            resolved_p, _meta_info, _resolve_err = fget("resolve_input_path", resolve_input_path)(
                raw_p, base=bundle_bases, mode="read", must_exist=True
            )
            if not resolved_p:
                unresolved.append(raw_p)
                continue
            target_p = resolved_p
        blocked_read = fget("_blocked_sensitive_read_path", _blocked_sensitive_read_path)(
            target_p,
            allowed_roots=[r for r in [active_ws, *fget("known_roots", known_roots)()] if r],
        )
        if blocked_read:
            return fget("_input_error", _input_error)(
                "smart_read_file",
                blocked_read,
                fix="pass project file paths inside your workspace",
            )
        by_file.setdefault(target_p, []).append(str(t.get("symbol") or "").strip())

    missing = unresolved + [p for p in by_file if not fget("os", os).path.isfile(p)]
    if missing:
        base_note = next(
            (b for b in bundle_bases if b and fget("os", os).path.dirname(fget("os", os).path.abspath(str(b))) != fget("os", os).path.abspath(str(b))),
            None,
        )
        where = (
            f" (relative paths resolved against '{fget('os', os).path.abspath(str(base_note))}')"
            if unresolved and base_note
            else (" (no root: pass 'root' or 'cwd' with repo-relative paths)" if unresolved else "")
        )
        return {"isError": True, "content": [{"type": "text", "text": f"File(s) not found: {', '.join(missing)}{where}"}]}

    bundle_max_bytes = 512 * 1024
    file_sections: List[Tuple[str, str, List[str]]] = []  # (abs_path, body, import_lines)
    dep_lines: List[str] = []
    seen_dep_lines: set = set()
    orig_tokens_est = 0
    bundle_force_full = bool(args.get("force_full"))
    # Collect per-file range / force_full requests so {path, start_line, end_line}
    # inside `targets` returns real lines instead of silently skeletonizing.
    range_requests: Dict[str, List[Tuple[Optional[int], Optional[int], bool]]] = {}
    full_files: set = set()
    for _t in targets:
        if not isinstance(_t, dict):
            continue
        _rp = str(_t.get("path") or "").strip()
        if not _rp:
            continue
        if fget("os", os).path.isabs(_rp):
            _tp = fget("os", os).path.abspath(_rp)
        else:
            _tp, _m, _e = fget("resolve_input_path", resolve_input_path)(
                _rp, base=bundle_bases, mode="read", must_exist=True
            )
            if not _tp:
                continue
        _sl = _t.get("start_line")
        _el = _t.get("end_line")
        _ff = bool(_t.get("force_full") or bundle_force_full)
        if _sl is not None or _el is not None:
            try:
                _sl_i = max(1, int(_sl)) if _sl is not None else 1
                _el_i = max(_sl_i, int(_el)) if _el is not None else None
            except (TypeError, ValueError):
                _sl_i, _el_i = None, None
            if _sl_i is not None:
                range_requests.setdefault(_tp, []).append((_sl_i, _el_i, _ff))
        elif _ff and not str(_t.get("symbol") or "").strip():
            full_files.add(_tp)

    _imp_line_re = fget("re", re).compile(r"^\s*(?:import\s|from\s+\S+\s+import\b|use\s|using\s|#include|require(?:_relative)?\s|extern crate\s).*$", fget("re", re).MULTILINE)

    def _is_complete_import_line(line: str) -> bool:
        s = line.strip()
        if not s:
            return False
        # Never pull the opening line of a multiline import (`import {`, `from x import (`)
        # out of its block, which leaves broken dangling identifier lists.
        if s.count("{") != s.count("}") or s.count("(") != s.count(")") or s.endswith((",", "\\", "{", "(")):
            return False
        return True

    for p, symbols in by_file.items():
        try:
            st_b = fget("os", os).stat(p)
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                code = f.read(bundle_max_bytes)
        except OSError as e:
            return fget("_fallback_error", _fallback_error)("smart_bundle", f"cannot read {p}: {e}")
        orig_tokens_est += max(200, st_b.st_size // 4)
        ext = fget("os", os).path.splitext(p)[1].lower()
        if p in range_requests:
            all_lines = code.splitlines()
            chunks: List[str] = []
            for _sl_i, _el_i, _ff in range_requests[p]:
                _end = min(len(all_lines), _el_i) if _el_i is not None else len(all_lines)
                chunks.append(f"// --- L{_sl_i}-L{_end}")
                chunks.extend(all_lines[_sl_i - 1:_end])
            skel = "\n".join(chunks)
            imp_lines: List[str] = []
            keep = None
        elif p in full_files:
            skel = code
            imp_lines = sorted({m.group(0).strip() for m in _imp_line_re.finditer(skel) if _is_complete_import_line(m.group(0))})
            keep = None
        else:
            # Normalize dotted "Class.method" targets cleanly for both skeletonizer and graph lookup.
            keep = set()
            for s in symbols:
                if not s:
                    continue
                keep.add(s)
                if "::" in s:
                    keep.add(s.replace("::", "."))
            keep = keep or None
            skel = fget("Skeletonizer", Skeletonizer).skeletonize_code(code, ext, keep_symbols=keep)
            # If a requested symbol was not matched verbatim anywhere, annotate honestly
            if keep:
                missing_syms = [
                    s for s in sorted(keep)
                    if s.rsplit(".", 1)[-1] not in skel
                ]
                if missing_syms:
                    skel = (
                        f"// [Note: symbol(s) not found in file: {', '.join(missing_syms)}]\n"
                        + skel
                    )
            imp_lines = sorted({m.group(0).strip() for m in _imp_line_re.finditer(skel) if _is_complete_import_line(m.group(0))})
        file_sections.append((p, skel, imp_lines))

        if inc_deps and keep:
            try:
                graph, rel = fget("_graph_for_read", _graph_for_read)(p)
                if graph and rel:
                    with graph.snapshot():
                        for sym in keep:
                            # Support both "Class::method" / "Class.method" and bare "Class" / "fn"
                            sym_col = sym.replace(".", "::")
                            keys = [
                                k for k in graph.symbols
                                if k == f"{rel}::{sym}"
                                or k == f"{rel}::{sym_col}"
                                or k.startswith(f"{rel}::{sym}::")
                                or k.startswith(f"{rel}::{sym_col}::")
                            ]
                            for key in keys[:12]:
                                qual = key[len(rel) + 2:]
                                nb = graph.get_neighborhood(qual, target_file=rel)
                                for dep_key in sorted(nb.get("one_hop", [])):
                                    dep_sym = graph.symbols.get(dep_key)
                                    if not dep_sym:
                                        continue
                                    line = f"  {qual} -> {dep_key.split('::', 1)[-1]}: {dep_sym.signature.strip()[:160]}"
                                    if line not in seen_dep_lines:
                                        seen_dep_lines.add(line)
                                        dep_lines.append(line)
            except Exception as _ts_exc:
                _ts_record_swallowed('mcp.read_tools', _ts_exc)

    # Shared imports: lines present in 2+ files are emitted once
    from collections import Counter
    imp_counter = Counter()
    for _p, _skel, imps in file_sections:
        imp_counter.update(set(imps))
    shared = sorted({ln for ln, cnt in imp_counter.items() if cnt >= 2 and len(ln) > 4})

    parts: List[str] = []
    if shared:
        parts.append("// [Shared imports — deduplicated across files]")
        parts.extend(f"  {ln}" for ln in shared[:40])
    for p, skel, imps in file_sections:
        body = skel
        if shared:
            body = "\n".join(ln for ln in body.splitlines() if ln.strip() not in shared)
        label = (
            f"{len(range_requests[p])} line range(s)"
            if p in range_requests
            else ("full file" if p in full_files else f"{len(by_file[p])} symbol target(s)")
        )
        parts.append(f"\n// ===== {fget('os', os).path.basename(p)} ({label}) =====")
        parts.append(body)
    if dep_lines:
        parts.append("\n// [Merged 1-hop dependency signatures (deduplicated)]")
        parts.extend(dep_lines)
    bundle = "\n".join(parts)

    bundle_t = fget("count_tokens", count_tokens)(bundle)
    if bundle_t > max_tokens and dep_lines:
        # Graceful degradation: drop the merged dependency signatures first
        deps_idx = bundle.find("\n// [Merged 1-hop dependency signatures")
        if deps_idx > 0:
            bundle = bundle[:deps_idx] + (
                f"\n// [TokenSafe smart_bundle: dependency signatures omitted (output cap {max_tokens} tokens)"
                " — narrow the 'targets' list for deeper detail.]"
            )
        bundle_t = fget("count_tokens", count_tokens)(bundle)
    if bundle_t > max_tokens:
        bundle += f"\n// [TokenSafe smart_bundle: output exceeds the {max_tokens}-token cap — narrow the 'targets' list.]"

    tracker.record_event(
        session_id=fget("_mcp_session_id", _mcp_session_id)(),
        event_type="BUNDLE",
        original_tokens=min(orig_tokens_est, 200000),
        optimized_tokens=bundle_t,
        details={"files": len(by_file), "targets": len(targets), "shared_imports": len(shared), "dep_lines": len(dep_lines)}
    )
    return {"content": [{"type": "text", "text": bundle}]}



def handle_slice_external_type(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    pkg = str(args.get("package_name") or args.get("package") or "").strip()
    sym = str(args.get("symbol") or args.get("type") or args.get("type_name") or "").strip()
    proj_root = str(args.get("project_root") or "").strip() or fget("_workspace_root", _workspace_root)() or None
    if not pkg or not sym:
        return fget("_fallback_error", _fallback_error)("slice_external_type", "missing required 'package_name' or 'symbol' argument")
    try:
        from tokensafe.type_slicer import TypeSlicer
        res = TypeSlicer.slice_package_type(pkg, sym, project_root=proj_root)
        dts_bytes = res.pop("_dts_bytes", 0)
        json_text = fget("json", json).dumps(res, indent=2, ensure_ascii=False)
        opt_tokens = fget("count_tokens", count_tokens)(json_text)
        if res.get("found"):
            orig_tokens = max(opt_tokens, dts_bytes // 4) if dts_bytes else max(opt_tokens, 500)
        else:
            orig_tokens = opt_tokens
        tracker.record_event(
            session_id=fget("_mcp_session_id", _mcp_session_id)(),
            event_type="TYPE_SLICE",
            original_tokens=orig_tokens,
            optimized_tokens=opt_tokens,
            details={"package": pkg, "symbol": sym, "source": res.get("source", "parsed"), "found": res.get("found", False)}
        )
        return {"content": [{"type": "text", "text": json_text}]}
    except Exception as e:
        return fget("_fallback_error", _fallback_error)("slice_external_type", f"error slicing external type: {e}")


