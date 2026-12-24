"""Team Shared Graph Registry client and cross-repo RepoRouter.

Zero external runtime dependencies (Python stdlib only). Publishes metadata-only
code graphs (symbols, signatures, edges, symbol_defs/symbol_refs — never raw
file bodies by default) to ``tokensafe-api`` and caches downloaded read-only
snapshots locally with ETag/304 validation.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tokensafe.census import default_repo_id, load_repo_graph_config
from tokensafe.cloud_url import cloud_base_url
from tokensafe.license_manager import LicenseManager
from tokensafe.paths import resolve_data_dir
from tokensafe.ssl_context import shared_ssl_context

_LIST_TTL_SEC = 60.0
_LIST_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}


def _safe_filename(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", value).strip("_") or "repo"


def _symbol_hash(sym_norm: str) -> str:
    return hashlib.sha256(sym_norm.encode("utf-8", errors="ignore")).hexdigest()


def resolve_repo_name(name: str, repos: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Resolve a short or full repository name without ever guessing on ambiguity.

    Precedence:
      1. Exact ``repo_id`` match (case-sensitive, then unique case-insensitive);
      2. Unique last-segment / suffix match (``payments`` -> ``acme/payments-service``);
      3. Unique substring match;
      4. ``ambiguous`` or ``unknown`` with candidate list.
    """
    want = (name or "").strip()
    if not want:
        return {"ok": False, "reason": "unknown", "candidates": list(repos)}
    for r in repos:
        if r.get("repo_id") == want:
            return {"ok": True, "repo": r}
    lw = want.lower()
    exact_ci = [r for r in repos if str(r.get("repo_id") or "").lower() == lw]
    if len(exact_ci) == 1:
        return {"ok": True, "repo": exact_ci[0]}

    seg = []
    for r in repos:
        rid = str(r.get("repo_id") or "").lower()
        last = rid.rsplit("/", 1)[-1]
        if last == lw or rid.endswith("/" + lw):
            seg.append(r)
    if len(seg) == 1:
        return {"ok": True, "repo": seg[0]}
    if len(seg) > 1:
        return {"ok": False, "reason": "ambiguous", "candidates": seg}

    contains = [r for r in repos if lw in str(r.get("repo_id") or "").lower()]
    if len(contains) == 1:
        return {"ok": True, "repo": contains[0]}
    if len(contains) > 1:
        return {"ok": False, "reason": "ambiguous", "candidates": contains}
    return {"ok": False, "reason": "unknown", "candidates": list(repos)}


def build_publish_payload(
    root: str,
    *,
    repo_id: Optional[str] = None,
    scip_paths: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Build a metadata-only Team Graph publish payload (never includes raw source)."""
    from tokensafe.graph_engine import CodeGraph
    from tokensafe.graph.scip_overlay import apply_scip_overlay

    abs_root = os.path.abspath(root)
    g = CodeGraph(abs_root, use_disk_cache=True)
    g.scan(force=False)
    if scip_paths:
        apply_scip_overlay(g, scip_paths)

    cfg = load_repo_graph_config(abs_root)
    rid = str(repo_id or cfg.get("repo_id") or default_repo_id(abs_root))
    head_sha = ""
    git_remote = ""
    branch = ""
    try:
        import subprocess
        for attr, cmd in (
            ("head", ["git", "rev-parse", "HEAD"]),
            ("remote", ["git", "config", "--get", "remote.origin.url"]),
            ("branch", ["git", "rev-parse", "--abbrev-ref", "HEAD"]),
        ):
            proc = subprocess.run(cmd, cwd=abs_root, capture_output=True, text=True, timeout=2.0, check=False)
            if proc.returncode == 0:
                val = (proc.stdout or "").strip()
                if attr == "head":
                    head_sha = val
                elif attr == "remote":
                    git_remote = val
                else:
                    branch = val
    except Exception:
        pass

    langs: set = set()
    defs: List[Dict[str, Any]] = []
    refs: List[Dict[str, Any]] = []
    symbols_json: Dict[str, Dict[str, Any]] = {}
    edges_json: List[List[str]] = []

    ext_to_lang = {
        ".py": "python", ".ts": "typescript", ".tsx": "typescript",
        ".js": "javascript", ".jsx": "javascript", ".go": "go",
        ".rs": "rust", ".java": "java", ".kt": "kotlin", ".cs": "csharp",
        ".rb": "ruby", ".php": "php", ".c": "c", ".cpp": "cpp",
    }

    with g.snapshot():
        for sk, sym in g.symbols.items():
            ext = os.path.splitext(sym.file_path)[1].lower()
            if ext in ext_to_lang:
                langs.add(ext_to_lang[ext])
            norm = sym.name.lower()
            shash = _symbol_hash(norm)
            symbols_json[sk] = {
                "name": sym.name,
                "kind": sym.kind,
                "file_path": sym.file_path,
                "line_start": sym.line_start,
                "line_end": sym.line_end,
                "signature": (sym.signature or "")[:512],
            }
            if len(defs) < 50_000:
                defs.append({
                    "file_path": sym.file_path,
                    "symbol_hash": shash,
                    "symbol_norm": norm,
                    "kind": sym.kind,
                    "line_start": sym.line_start,
                    "line_end": sym.line_end,
                    "signature": (sym.signature or "")[:512],
                })

        prov_map = getattr(g, "edge_provenance", None) or {}
        for src, tgts in g.edges.items():
            src_sym = g.symbols.get(src)
            for tgt in tgts:
                edges_json.append([src, tgt, prov_map.get((src, tgt), "heuristic")])
                if src_sym and len(refs) < 100_000:
                    if tgt in g.symbols:
                        ref_name = g.symbols[tgt].name.lower()
                    elif tgt.startswith("call:"):
                        ref_name = tgt[5:].lower()
                    else:
                        continue
                    refs.append({
                        "file_path": src_sym.file_path,
                        "symbol_hash": _symbol_hash(ref_name),
                        "edge_kind": "CALLS",
                        "occ_count": 1,
                        "first_line": src_sym.line_start,
                    })

    snapshot_obj = {
        "repo_id": rid,
        "head_sha": head_sha,
        "symbols": symbols_json,
        "edges": edges_json,
        "scip_doc_hashes": dict(g.scip_doc_hashes),
        "metadata_only": True,
    }
    raw_bytes = json.dumps(snapshot_obj, separators=(",", ":")).encode("utf-8")
    gz_bytes = gzip.compress(raw_bytes)
    gz_b64 = base64.b64encode(gz_bytes).decode("ascii")

    return {
        "repo_id": rid,
        "git_remote": git_remote,
        "default_branch": branch,
        "head_sha": head_sha,
        "languages": sorted(langs),
        "scip_enabled": bool(g.scip_doc_hashes),
        "node_count": len(symbols_json),
        "edge_count": len(edges_json),
        "snapshot_gzip_b64": gz_b64,
        "has_raw_source": False,
        "defs": defs,
        "refs": refs,
    }


def hydrate_graph_from_snapshot(snapshot: Dict[str, Any]) -> Any:
    """Hydrate a read-only in-memory ``CodeGraph`` from a downloaded metadata snapshot."""
    from tokensafe.graph.cache import CodeSymbol
    from tokensafe.graph_engine import CodeGraph

    g = CodeGraph(".", use_disk_cache=False)
    for sk, info in (snapshot.get("symbols") or {}).items():
        if not isinstance(info, dict):
            continue
        sym = CodeSymbol(
            name=str(info.get("name") or ""),
            kind=str(info.get("kind") or "function"),
            file_path=str(info.get("file_path") or ""),
            line_start=int(info.get("line_start") or 0),
            line_end=int(info.get("line_end") or 0),
            signature=str(info.get("signature") or ""),
        )
        g.symbols[sk] = sym
        g.file_symbols.setdefault(sym.file_path, []).append(sk)
    for edge in snapshot.get("edges") or []:
        if isinstance(edge, list) and len(edge) >= 2:
            prov = str(edge[2]) if len(edge) >= 3 else "heuristic"
            g.add_edge(str(edge[0]), str(edge[1]), provenance=prov)
    scip_hashes = snapshot.get("scip_doc_hashes") or {}
    if isinstance(scip_hashes, dict):
        g.scip_doc_hashes = {str(k): str(v) for k, v in scip_hashes.items()}
    return g


class TeamGraphClient:
    """HTTP client for ``/api/team/graph/*`` on ``tokensafe-api``."""

    DEFAULT_TIMEOUT = 10.0

    @classmethod
    def _auth_header(cls, lic_key: Optional[str] = None) -> str:
        if lic_key:
            return f"Bearer {lic_key}"
        key = LicenseManager.get_license_key() if hasattr(LicenseManager, "get_license_key") else ""
        if not key:
            info = LicenseManager.get_license_info() if hasattr(LicenseManager, "get_license_info") else {}
            key = str((info or {}).get("license_key") or (info or {}).get("key") or "")
        if not key:
            key = os.environ.get("TOKENSAFE_LICENSE_KEY", "")
        if not key:
            raise RuntimeError("No TokenSafe Team license configured; run `tokensafe login`")
        return f"Bearer {key}"

    @classmethod
    def _cache_dir(cls) -> str:
        path = os.path.join(resolve_data_dir(), "team_graphs")
        os.makedirs(path, exist_ok=True)
        return path

    @classmethod
    def _request(
        cls,
        method: str,
        path: str,
        *,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        lic_key: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> Tuple[int, bytes, Dict[str, str]]:
        base = cloud_base_url().rstrip("/")
        url = f"{base}{path}"
        req_headers = {"Authorization": cls._auth_header(lic_key)}
        if headers:
            req_headers.update(headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=shared_ssl_context()) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, resp.read(), resp_headers
        except urllib.error.HTTPError as err:
            if err.code == 304:
                return 304, b"", {k.lower(): v for k, v in (err.headers or {}).items()}
            detail = err.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"HTTP {err.code} on {path}: {detail}") from err

    @classmethod
    def list_repos(cls, *, force: bool = False, lic_key: Optional[str] = None) -> List[Dict[str, Any]]:
        cache_key = lic_key or "default"
        now = time.monotonic()
        if not force and cache_key in _LIST_CACHE:
            ts, rows = _LIST_CACHE[cache_key]
            if (now - ts) < _LIST_TTL_SEC:
                return rows
        status, raw, _ = cls._request("GET", "/api/team/graph/repos", lic_key=lic_key)
        if status != 200:
            raise RuntimeError(f"unexpected status {status}")
        data = json.loads(raw.decode("utf-8"))
        rows = list(data.get("repos") or [])
        _LIST_CACHE[cache_key] = (now, rows)
        return rows

    @classmethod
    def fetch_snapshot(cls, repo_id: str, *, lic_key: Optional[str] = None) -> Dict[str, Any]:
        cdir = cls._cache_dir()
        safe = _safe_filename(repo_id)
        gz_path = os.path.join(cdir, f"{safe}.json.gz")
        etag_path = os.path.join(cdir, f"{safe}.etag")
        headers: Dict[str, str] = {}
        if os.path.isfile(etag_path) and os.path.isfile(gz_path):
            try:
                with open(etag_path, "r", encoding="utf-8") as f:
                    etag = f.read().strip()
                if etag:
                    headers["If-None-Match"] = etag
            except OSError:
                pass
        q = urllib.parse.urlencode({"repo_id": repo_id})
        status, raw, resp_headers = cls._request(
            "GET", f"/api/team/graph/snapshot?{q}", headers=headers, lic_key=lic_key
        )
        if status == 304 and os.path.isfile(gz_path):
            with open(gz_path, "rb") as f:
                raw = f.read()
        elif status == 200:
            with open(gz_path, "wb") as f:
                f.write(raw)
            etag = resp_headers.get("etag", "")
            if etag:
                with open(etag_path, "w", encoding="utf-8") as f:
                    f.write(etag)
        else:
            raise RuntimeError(f"failed to fetch snapshot for {repo_id}: HTTP {status}")
        return json.loads(gzip.decompress(raw).decode("utf-8"))

    @classmethod
    def query_symbols(cls, query: str, *, limit: int = 30, lic_key: Optional[str] = None) -> Dict[str, Any]:
        q = urllib.parse.urlencode({"q": query, "limit": limit})
        status, raw, _ = cls._request("GET", f"/api/team/graph/symbols?{q}", lic_key=lic_key)
        if status != 200:
            raise RuntimeError(f"symbol query failed: HTTP {status}")
        return json.loads(raw.decode("utf-8"))

    @classmethod
    def publish_repo(
        cls,
        root: str,
        *,
        repo_id: Optional[str] = None,
        scip_paths: Optional[Sequence[str]] = None,
        lic_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload = build_publish_payload(root, repo_id=repo_id, scip_paths=scip_paths)
        status, raw, _ = cls._request(
            "POST", "/api/team/graph/publish", body=payload, lic_key=lic_key, timeout=30.0
        )
        if status != 200:
            raise RuntimeError(f"publish failed: HTTP {status}")
        _LIST_CACHE.clear()
        return json.loads(raw.decode("utf-8"))


class RepoRouter:
    """Resolves a team repo name and hydrates its cached read-only CodeGraph."""

    _GRAPH_CACHE: Dict[str, Tuple[str, Any]] = {}

    @classmethod
    def resolve_and_load(cls, repo_name: str, *, lic_key: Optional[str] = None) -> Dict[str, Any]:
        repos = TeamGraphClient.list_repos(lic_key=lic_key)
        res = resolve_repo_name(repo_name, repos)
        if not res.get("ok"):
            return res
        repo = res["repo"]
        rid = str(repo["repo_id"])
        sha = str(repo.get("graph_sha256") or repo.get("head_sha") or "")
        cached = cls._GRAPH_CACHE.get(rid)
        if cached and cached[0] == sha:
            return {"ok": True, "repo": repo, "graph": cached[1]}
        snap = TeamGraphClient.fetch_snapshot(rid, lic_key=lic_key)
        graph = hydrate_graph_from_snapshot(snap)
        cls._GRAPH_CACHE[rid] = (sha, graph)
        return {"ok": True, "repo": repo, "graph": graph}
