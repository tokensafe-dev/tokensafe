"""Schema-aware slicer for heavy declarative files that break AST code tooling.

Opening a 5,000-line OpenAPI spec, Prisma schema, GraphQL SDL or SQL migration
dump costs 20k-50k tokens; generic AST skeletonization does not apply to them.
SchemaSlicer returns a compact overview when no target is given, and a targeted
slice (the requested entry + 1-hop references) when one is:

- OpenAPI/Swagger (JSON + YAML): one path + its $ref schema closure, or one schema.
- Prisma: one model block + 1-hop relation targets.
- GraphQL SDL: one type block + 1-hop field types.
- SQL (incl. pg_dump output): DDL statements only — INSERT/UPDATE history and
  COPY data are dropped; a target table yields its CREATE TABLE plus its own
  indexes, ALTER TABLE constraints, triggers, owned sequences and comments,
  with referenced types and FK target tables as the 1-hop section.

Standard library only. `target` semantics follow the `symbol` argument of
smart_read_file so agents use one familiar entry point.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import re
import hashlib
import sqlite3
import time
import threading
from collections import OrderedDict

from tokensafe.tokenizer import count_tokens
from tokensafe.paths import resolve_data_dir
from tokensafe.repo_layout import split_lines
from typing import Any, Dict, List, Optional, Tuple

# Bump whenever slicing output changes: it is part of every L1/L2/L3 cache key,
# so a code change can never serve a slice computed by an older slicer.
_SLICER_VERSION = "2"
# Safety cap on the $ref closure (number of distinct referenced components).
# Cycles are handled by a visited set; this only bounds pathological specs.
_MAX_REF_CLOSURE = 2000
# SQL: bytes of source read (COPY data blocks are skipped but still scanned).
_MAX_SQL_BYTES = 32 * 1024 * 1024
# OpenAPI JSON detection parses the whole document up to this size.
_OPENAPI_JSON_PARSE_MAX = 16 * 1024 * 1024
_HTTP_METHODS = ("get", "post", "put", "patch", "delete", "options", "head", "trace")

_OPENAPI_JSON_VERSION_RE = re.compile(rb'"(?:openapi|swagger)"\s*:\s*"?\d')
_OPENAPI_JSON_BODY_RE = re.compile(rb'"(?:paths|components|definitions)"\s*:\s*\{')
_OPENAPI_YAML_VERSION_RE = re.compile(r"""^["']?(?:openapi|swagger)["']?[ \t]*:[ \t]*["']?\d""", re.MULTILINE)
_OPENAPI_YAML_BODY_RE = re.compile(r"""^["']?(?:paths|components|definitions)["']?[ \t]*:""", re.MULTILINE)
_YAML_REF_RE = re.compile(r"""\$ref["']?\s*:\s*["']?#/([^"'\s,}\]]+)""")
_SQL_IDENT = r'(?:"(?:[^"]|"")+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][\w$]*)'
_SQL_QNAME = _SQL_IDENT + r"(?:\s*\.\s*" + _SQL_IDENT + r"){0,2}"


class SchemaSlicer:
    """Detects schema files and produces targeted, token-cheap slices with L1/L2/L3 caching."""

    _mem_cache: "OrderedDict[str, Tuple[str, Dict[str, Any]]]" = OrderedDict()
    _mem_lock = threading.Lock()
    _db_init_done = False
    _db_init_lock = threading.Lock()

    @classmethod
    def clear_memory_cache(cls):
        with cls._mem_lock:
            cls._mem_cache.clear()

    @classmethod
    def _mem_put(cls, key: str, val: Tuple[str, Dict[str, Any]], max_items: int = 80) -> None:
        """Stores entry in LRU memory cache with fixed cap."""
        with cls._mem_lock:
            cls._mem_cache[key] = val
            cls._mem_cache.move_to_end(key)
            if len(cls._mem_cache) > max_items:
                cls._mem_cache.popitem(last=False)

    @classmethod
    def _maybe_evict(cls, conn: sqlite3.Connection, max_rows: int = 2000) -> None:
        """Evicts oldest entries when schema cache exceeds max_rows."""
        try:
            row = conn.execute("SELECT COUNT(*) FROM schema_cache;").fetchone()
            count = row[0] if row else 0
            if count > max_rows:
                excess = count - max_rows
                conn.execute(
                    "DELETE FROM schema_cache WHERE cache_key IN ("
                    "SELECT cache_key FROM schema_cache ORDER BY cached_at ASC LIMIT ?"
                    ");", (excess,)
                )
        except Exception as _ts_exc:
            _ts_record_swallowed('schema_slicer', _ts_exc)

    @classmethod
    def _get_db_path(cls) -> str:
        data_dir = resolve_data_dir()
        os.makedirs(data_dir, exist_ok=True)
        return os.path.join(data_dir, "type_cache.db")

    @classmethod
    def _init_db(cls):
        db_path = cls._get_db_path()
        with cls._db_init_lock:
            if cls._db_init_done == db_path and os.path.exists(db_path):
                return
            conn = None
            try:
                conn = sqlite3.connect(db_path, timeout=5.0)
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA busy_timeout=5000;")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS schema_cache (
                        cache_key TEXT PRIMARY KEY,
                        schema_kind TEXT NOT NULL,
                        fingerprint TEXT NOT NULL,
                        target TEXT NOT NULL,
                        sliced_text TEXT NOT NULL,
                        info_json TEXT NOT NULL,
                        cached_at INTEGER NOT NULL
                    );
                """)
                conn.commit()
                cls._db_init_done = db_path
            except Exception as _ts_exc:
                _ts_record_swallowed('schema_slicer', _ts_exc)
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass

    @classmethod
    def compute_schema_fingerprint(cls, path: str, kind: str) -> str:
        """
        Computes deterministic composite fingerprint:
        - For single file: SHA-256(content)[:16]
        - For multi-file Prisma (prisma/schema/*.prisma): content hashes of all .prisma files
        - For OpenAPI with local $ref: content hashes of root + referenced local files
        """
        abs_p = os.path.abspath(path)
        base_dir = os.path.dirname(abs_p)

        # Multi-file Prisma check
        if kind == "prisma" and os.path.basename(base_dir).lower() == "schema":
            try:
                prisma_files = sorted([
                    os.path.join(base_dir, f) for f in os.listdir(base_dir) if f.endswith(".prisma")
                ])
                if len(prisma_files) > 1:
                    hasher = hashlib.sha256()
                    for pf in prisma_files:
                        with open(pf, "rb") as pff:
                            pf_bytes = pff.read()
                        pf_hash = hashlib.sha256(pf_bytes).hexdigest()
                        hasher.update(f"{os.path.basename(pf)}:{pf_hash}".encode("utf-8"))
                    return hasher.hexdigest()[:16]
            except Exception as _ts_exc:
                _ts_record_swallowed('schema_slicer', _ts_exc)

        # Single file hash or OpenAPI $ref
        try:
            with open(abs_p, "rb") as f:
                content = f.read()
            h = hashlib.sha256(content).hexdigest()[:16]
            if kind == "openapi" and b"$ref" in content:
                ref_matches = re.findall(rb'["\']?\$ref["\']?\s*:\s*["\'](\.[^"\'#]+)', content)
                if ref_matches:
                    hasher = hashlib.sha256(content)
                    for rm in sorted(set(ref_matches)):
                        ref_rel = rm.decode("utf-8", errors="ignore")
                        cand = os.path.normpath(os.path.join(base_dir, ref_rel))
                        if os.path.isfile(cand):
                            try:
                                with open(cand, "rb") as cf:
                                    cand_bytes = cf.read()
                                cand_hash = hashlib.sha256(cand_bytes).hexdigest()
                                hasher.update(f"{ref_rel}:{cand_hash}".encode("utf-8"))
                            except Exception as _ts_exc:
                                _ts_record_swallowed('schema_slicer', _ts_exc)
                    return hasher.hexdigest()[:16]
            return h
        except Exception:
            return "unknown_fp"

    @classmethod
    def detect(cls, path: str) -> Optional[str]:
        """Returns the schema kind for `path` (openapi|prisma|graphql|sql) or None."""
        ext = os.path.splitext(path)[1].lower()
        if ext == ".prisma":
            return "prisma"
        if ext in (".graphql", ".gql"):
            return "graphql"
        if ext == ".sql":
            return "sql"
        if ext == ".json":
            try:
                return "openapi" if cls._is_openapi_json(path) else None
            except Exception:
                return None
        if ext in (".yaml", ".yml"):
            try:
                return "openapi" if cls._is_openapi_yaml(path) else None
            except Exception:
                return None
        return None

    @staticmethod
    def _is_openapi_json(path: str) -> bool:
        """True only for a real OpenAPI/Swagger document.

        Requires a top-level `openapi`/`swagger` version key plus a top-level
        `paths`, `components` or `definitions` object. A nested `paths` key
        (tsconfig.json `compilerOptions.paths`) or an `openapi` npm script does
        not qualify.
        """
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            data = f.read(min(size, _OPENAPI_JSON_PARSE_MAX))
        if not _OPENAPI_JSON_VERSION_RE.search(data):
            return False  # cheap rejection for package.json, tsconfig.json, lockfiles...
        if size > _OPENAPI_JSON_PARSE_MAX:
            # Too large to parse on every read: version marker plus a body object is
            # the best cheap evidence; nested-key false positives are not plausible
            # at this size together with a version-valued `openapi`/`swagger` key.
            return bool(_OPENAPI_JSON_BODY_RE.search(data))
        try:
            doc = json.loads(data.decode("utf-8-sig", errors="replace"))
        except ValueError:
            return False
        if not isinstance(doc, dict):
            return False
        version = doc.get("openapi", doc.get("swagger"))
        if not isinstance(version, (str, int, float)) or isinstance(version, bool):
            return False
        if not re.match(r"\d", str(version)):
            return False
        return any(isinstance(doc.get(k), dict) for k in ("paths", "components", "definitions"))

    @staticmethod
    def _is_openapi_yaml(path: str) -> bool:
        """True only when `openapi:`/`swagger:` and `paths:`/`components:`/`definitions:`
        are top-level (column 0) keys; an indented `swagger:` service or option does not count."""
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            text = f.read(_OPENAPI_JSON_PARSE_MAX)
        return bool(_OPENAPI_YAML_VERSION_RE.search(text) and _OPENAPI_YAML_BODY_RE.search(text))

    @classmethod
    def slice_file(cls, path: str, target: str = "") -> Tuple[str, Dict[str, Any]]:
        """Returns (sliced_text, info). Empty `target` yields a compact overview with L1/L2/L3 caching."""
        kind = cls.detect(path)
        if not kind:
            return "", {"kind": None}

        # 1. Compute composite fingerprint and case-preserving cache key
        norm_target = target.strip()
        fp = cls.compute_schema_fingerprint(path, kind)
        cache_key = f"v{_SLICER_VERSION}::{kind}::{fp}::{norm_target}"

        # 2. Check L1 Memory
        with cls._mem_lock:
            if cache_key in cls._mem_cache:
                cls._mem_cache.move_to_end(cache_key)
                hit_text, hit_info = cls._mem_cache[cache_key]
                hit_info = dict(hit_info)
                hit_info["source"] = "L1_memory"
                return hit_text, hit_info

        # 3. Check L2 SQLite
        cls._init_db()
        db_path = cls._get_db_path()
        l2_conn = None
        try:
            l2_conn = sqlite3.connect(db_path, timeout=5.0)
            l2_conn.execute("PRAGMA busy_timeout=5000;")
            row = l2_conn.execute(
                "SELECT sliced_text, info_json FROM schema_cache WHERE cache_key = ?",
                (cache_key,)
            ).fetchone()
            if row:
                text_cached, info_raw = row[0], row[1]
                info_dict = json.loads(info_raw)
                info_dict["source"] = "L2_sqlite"
                cls._mem_put(cache_key, (text_cached, info_dict), max_items=80)
                return text_cached, info_dict
        except Exception as _ts_exc:
            _ts_record_swallowed('schema_slicer', _ts_exc)
        finally:
            if l2_conn:
                try:
                    l2_conn.close()
                except Exception:
                    pass

        # 4. Check L3 Team Sync
        try:
            from tokensafe.team_cache import TeamCache
            team_val = TeamCache.get("SCHEMA_CONTRACTS", cache_key, timeout=0.5)
            if team_val:
                parsed_team = json.loads(team_val)
                text_cached = parsed_team.get("sliced", "")
                info_dict = parsed_team.get("info", {})
                info_dict["source"] = "L3_team_cache"
                cls._mem_put(cache_key, (text_cached, info_dict), max_items=80)
                # Store back to L2
                back_conn = None
                try:
                    back_conn = sqlite3.connect(db_path, timeout=5.0)
                    back_conn.execute("""
                        INSERT OR REPLACE INTO schema_cache (cache_key, schema_kind, fingerprint, target, sliced_text, info_json, cached_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (cache_key, kind, fp, norm_target, text_cached, json.dumps(info_dict), int(time.time())))
                    cls._maybe_evict(back_conn)
                    back_conn.commit()
                except Exception as _ts_exc:
                    _ts_record_swallowed('schema_slicer', _ts_exc)
                finally:
                    if back_conn:
                        try:
                            back_conn.close()
                        except Exception:
                            pass
                return text_cached, info_dict
        except Exception as _ts_exc:
            _ts_record_swallowed('schema_slicer', _ts_exc)

        # 5. Compute fresh slice
        raw_text = ""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                raw_text = f.read()
        except OSError:
            pass

        sliced = ""
        if kind == "openapi":
            sliced, info = cls._slice_openapi(path, target.strip())
        elif kind == "prisma":
            sliced, info = cls._slice_prisma(path, target.strip())
        elif kind == "graphql":
            sliced, info = cls._slice_graphql(path, target.strip())
        elif kind == "sql":
            sliced, info = cls._slice_sql(path, target.strip())
        else:
            return "", {"kind": None}

        if not target.strip() and count_tokens(sliced) >= count_tokens(raw_text):
            return raw_text, info

        if info.get("error") or info.get("mode") == "missing":
            return sliced, info

        # 6. Save to L1, L2 SQLite, and broadcast to L3 Team Sync
        info["source"] = "parsed_live"
        cls._mem_put(cache_key, (sliced, info), max_items=80)

        save_conn = None
        try:
            save_conn = sqlite3.connect(db_path, timeout=5.0)
            save_conn.execute("""
                INSERT OR REPLACE INTO schema_cache (cache_key, schema_kind, fingerprint, target, sliced_text, info_json, cached_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (cache_key, kind, fp, norm_target, sliced, json.dumps(info), int(time.time())))
            cls._maybe_evict(save_conn)
            save_conn.commit()
        except Exception as _ts_exc:
            _ts_record_swallowed('schema_slicer', _ts_exc)
        finally:
            if save_conn:
                try:
                    save_conn.close()
                except Exception:
                    pass

        try:
            from tokensafe.team_cache import TeamCache
            payload = json.dumps({"sliced": sliced, "info": info}, ensure_ascii=False)
            TeamCache.put("SCHEMA_CONTRACTS", cache_key, payload, tokens_saved=max(40, count_tokens(raw_text) - count_tokens(sliced)))
        except Exception as _ts_exc:
            _ts_record_swallowed('schema_slicer', _ts_exc)

        return sliced, info

    # ------------------------------------------------------------------ OpenAPI

    @staticmethod
    def _decode_pointer_token(tok: str) -> str:
        from urllib.parse import unquote
        return unquote(tok).replace("~1", "/").replace("~0", "~")

    @classmethod
    def _pointer_parts(cls, pointer: str) -> List[str]:
        return [cls._decode_pointer_token(p) for p in pointer.split("/") if p != ""]

    @classmethod
    def _ref_key(cls, pointer: str) -> str:
        """'components/schemas/User' and 'definitions/User' -> 'User'; any other
        component keeps its kind so names cannot collide ('responses/NotFound')."""
        parts = cls._pointer_parts(pointer)
        if len(parts) == 3 and parts[0] == "components" and parts[1] == "schemas":
            return parts[2]
        if len(parts) == 2 and parts[0] == "definitions":
            return parts[1]
        if parts and parts[0] == "components":
            parts = parts[1:]
        return "/".join(parts)

    @classmethod
    def _resolve_json_pointer(cls, doc: Any, pointer: str) -> Any:
        node = doc
        for part in cls._pointer_parts(pointer):
            if isinstance(node, dict) and part in node:
                node = node[part]
            elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
                node = node[int(part)]
            else:
                return None
        return node

    @classmethod
    def _json_ref_closure(cls, spec: Dict[str, Any], root: Any) -> Tuple[Dict[str, Any], bool]:
        """Full transitive closure of local `#/...` $refs reachable from `root`.

        Iterative walk with a visited set (cycles terminate) and a generous size
        cap; there is no depth limit, so deep chains A -> B -> C -> ... resolve.
        Returns (closure, truncated).
        """
        acc: Dict[str, Any] = {}
        seen = set()
        stack: List[Any] = [root]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                ref = node.get("$ref")
                if isinstance(ref, str) and ref.startswith("#/"):
                    pointer = ref[2:]
                    if pointer not in seen:
                        seen.add(pointer)
                        resolved = cls._resolve_json_pointer(spec, pointer)
                        if resolved is not None:
                            if len(acc) >= _MAX_REF_CLOSURE:
                                return acc, True
                            acc[cls._ref_key(pointer)] = resolved
                            stack.append(resolved)
                stack.extend(reversed(list(node.values())))
            elif isinstance(node, list):
                stack.extend(reversed(node))
        return acc, False

    @staticmethod
    def _split_method_target(target: str) -> Optional[Tuple[str, str]]:
        """'/users get' or '/users:get' -> ('/users', 'get'); anything else -> None."""
        parts = re.split(r"[\s:]+", target, maxsplit=1)
        if len(parts) == 2 and parts[0].startswith("/") and parts[1].lower() in _HTTP_METHODS:
            return parts[0], parts[1].lower()
        return None

    @staticmethod
    def _closure_info(info: Dict[str, Any], refs: List[str], truncated: bool) -> Dict[str, Any]:
        info["refs"] = refs
        if truncated:
            info["truncated"] = True
        return info

    @classmethod
    def _slice_openapi(cls, path: str, target: str) -> Tuple[str, Dict[str, Any]]:
        ext = os.path.splitext(path)[1].lower()
        if ext in (".yaml", ".yml"):
            return cls._slice_openapi_yaml(path, target)
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                spec = json.load(f)
        except Exception as e:
            return f"[TokenSafe SchemaSlicer] Cannot parse OpenAPI JSON: {e}", {"kind": "openapi", "error": True}
        if not isinstance(spec, dict):
            return "[TokenSafe SchemaSlicer] OpenAPI document is not a JSON object", {"kind": "openapi", "error": True}

        def schema_pool() -> Dict[str, Any]:
            comps = spec.get("components") or {}
            return (comps.get("schemas") or {}) or (spec.get("definitions") or {})

        def closure_lines(root: Any, exclude: Optional[str] = None) -> Tuple[List[str], List[str], bool]:
            acc, truncated = cls._json_ref_closure(spec, root)
            if exclude is not None:
                acc.pop(exclude, None)
            lines: List[str] = []
            if acc:
                lines.append("\n# Referenced schemas ($ref closure)")
                lines.append(json.dumps(acc, indent=2, ensure_ascii=False))
            if truncated:
                lines.append(f"# ($ref closure truncated at {_MAX_REF_CLOSURE} components)")
            return lines, list(acc), truncated

        paths = spec.get("paths") or {}
        if not isinstance(paths, dict):
            paths = {}

        # Method-scoped path FIRST (e.g. "/users get" or "/users:get"), before plain target.startswith("/")
        if target:
            split = cls._split_method_target(target)
            if split:
                p, method = split
                item = paths.get(p) or {}
                op = item.get(method) if isinstance(item, dict) else None
                if op is not None:
                    extra, refs, truncated = closure_lines(op)
                    out = [f"# OpenAPI operation: {method.upper()} {p}",
                           json.dumps({method: op}, indent=2, ensure_ascii=False)] + extra
                    return "\n".join(out), cls._closure_info({"kind": "openapi", "mode": "operation"}, refs, truncated)
                return cls._openapi_overview(spec, missing=target)

        if target.startswith("/"):
            item = paths.get(target)
            if item is None:
                return cls._openapi_overview(spec, missing=target)
            extra, refs, truncated = closure_lines(item)
            out = [f"# OpenAPI path: {target}", json.dumps({target: item}, indent=2, ensure_ascii=False)] + extra
            return "\n".join(out), cls._closure_info({"kind": "openapi", "mode": "path"}, refs, truncated)
        if target:
            pool = schema_pool()
            if target in pool:
                extra, refs, truncated = closure_lines(pool[target], exclude=target)
                body = {"name": target, **(pool[target] if isinstance(pool[target], dict) else {"schema": pool[target]})}
                out = [f"# OpenAPI schema: {target}", json.dumps(body, indent=2, ensure_ascii=False)] + extra
                return "\n".join(out), cls._closure_info({"kind": "openapi", "mode": "schema"}, refs, truncated)
            return cls._openapi_overview(spec, missing=target)
        return cls._openapi_overview(spec)

    @classmethod
    def _openapi_overview(cls, spec: Dict[str, Any], missing: str = "") -> Tuple[str, Dict[str, Any]]:
        lines = [f"# OpenAPI {spec.get('openapi') or spec.get('swagger') or ''} — overview"]
        if missing:
            lines.append(f"# (target '{missing}' not found — showing the spec index)")
        paths = spec.get("paths") or {}
        lines.append(f"\n## Paths ({len(paths)})")
        for p, item in list(paths.items())[:120]:
            methods = [m.upper() for m in (item or {}) if m in _HTTP_METHODS]
            lines.append(f"  {'/'.join(methods) or '-'} {p}")
        pool = (spec.get("components") or {}).get("schemas") or spec.get("definitions") or {}
        names = list(pool.keys())
        lines.append(f"\n## Schemas ({len(names)})")
        lines.append("  " + ", ".join(names[:150]))
        lines.append("\nSlice a specific entry: symbol='/users/{id}' (path), '/users get' (operation) or 'User' (schema).")
        return "\n".join(lines), {"kind": "openapi", "mode": "overview"}

    # Mapping key at the start of a YAML line: quoted or plain, followed by ':' + space/EOL.
    _YAML_KEY_RE = re.compile(
        r"""^[ ]*(?:"((?:[^"\\]|\\.)*)"|'((?:[^']|'')*)'|([^\s#'"\-\[{][^#]*?|-[^\s#][^#]*?))[ \t]*:(?:[ \t]|$)"""
    )

    @classmethod
    def _yaml_children(cls, lines: List[str], start: int, end: int) -> "OrderedDict[str, Tuple[int, int]]":
        """Mapping keys exactly one indentation level inside lines[start:end].

        Returns key -> (first_line, end_line) where the block runs up to the next
        sibling key. Indentation-based (YAML forbids tabs for indentation), so it
        needs no YAML library and tolerates block scalars and flow values.
        """
        children: "OrderedDict[str, Tuple[int, int]]" = OrderedDict()
        child_indent: Optional[int] = None
        cur_key: Optional[str] = None
        cur_start = start
        stop = end
        for i in range(start, end):
            ln = lines[i]
            st = ln.strip()
            if not st or st.startswith("#"):
                continue
            ind = len(ln) - len(ln.lstrip(" "))
            if ind == 0 and (st.startswith("---") or st.startswith("...") or st.startswith("%")):
                continue
            if child_indent is None:
                child_indent = ind
            if ind < child_indent:
                stop = i
                break
            if ind != child_indent:
                continue
            m = cls._YAML_KEY_RE.match(ln)
            if not m:
                continue
            if m.group(1) is not None:
                key = m.group(1)
            elif m.group(2) is not None:
                key = m.group(2).replace("''", "'")
            else:
                key = m.group(3).strip()
            if cur_key is not None:
                children[cur_key] = (cur_start, i)
            cur_key, cur_start = key, i
        if cur_key is not None:
            children[cur_key] = (cur_start, stop)
        return children

    @classmethod
    def _slice_openapi_yaml(cls, path: str, target: str) -> Tuple[str, Dict[str, Any]]:
        import textwrap

        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            lines = split_lines(f.read())
        kids_cache: Dict[Tuple[int, int], "OrderedDict[str, Tuple[int, int]]"] = {}

        def kids(block: Optional[Tuple[int, int]]) -> "OrderedDict[str, Tuple[int, int]]":
            rng = (0, len(lines)) if block is None else (block[0] + 1, block[1])
            if rng not in kids_cache:
                kids_cache[rng] = cls._yaml_children(lines, rng[0], rng[1])
            return kids_cache[rng]

        def text(block: Tuple[int, int]) -> str:
            return textwrap.dedent("\n".join(lines[block[0]:block[1]])).rstrip()

        def resolve(pointer: str) -> Optional[Tuple[int, int]]:
            block: Optional[Tuple[int, int]] = None
            for part in cls._pointer_parts(pointer):
                block = kids(block).get(part)
                if block is None:
                    return None
            return block

        top = kids(None)
        paths = kids(top["paths"]) if "paths" in top else OrderedDict()
        comps = kids(top["components"]) if "components" in top else OrderedDict()
        if "schemas" in comps:
            schemas = kids(comps["schemas"])
        elif "definitions" in top:
            schemas = kids(top["definitions"])
        else:
            schemas = OrderedDict()

        def closure_lines(root_text: str, exclude: Optional[str] = None) -> Tuple[List[str], List[str], bool]:
            """Same transitive $ref closure as the JSON path: visited set + size cap, no depth limit."""
            acc: "OrderedDict[str, str]" = OrderedDict()
            seen = set()
            queue = [root_text]
            truncated = False
            while queue and not truncated:
                for m in _YAML_REF_RE.finditer(queue.pop(0)):
                    pointer = m.group(1)
                    if pointer in seen:
                        continue
                    seen.add(pointer)
                    blk = resolve(pointer)
                    if blk is None:
                        continue
                    if len(acc) >= _MAX_REF_CLOSURE:
                        truncated = True
                        break
                    body = text(blk)
                    acc[cls._ref_key(pointer)] = body
                    queue.append(body)
            if exclude is not None:
                acc.pop(exclude, None)
            out: List[str] = []
            if acc:
                out.append("\n# Referenced schemas ($ref closure)")
                out.extend(acc.values())
            if truncated:
                out.append(f"# ($ref closure truncated at {_MAX_REF_CLOSURE} components)")
            return out, list(acc), truncated

        def index_lines() -> List[str]:
            out = [f"## Paths ({len(paths)})"]
            for p, blk in list(paths.items())[:120]:
                methods = [m.upper() for m in kids(blk) if m.lower() in _HTTP_METHODS]
                out.append(f"  {'/'.join(methods) or '-'} {p}")
            out.append(f"\n## Schemas ({len(schemas)})")
            out.append("  " + ", ".join(list(schemas)[:150]))
            return out

        if not target:
            out = ["# OpenAPI (YAML) — overview", ""] + index_lines()
            out.append("\nSlice a specific entry: symbol='/users/{id}' (path), '/users get' (operation) or 'User' (schema).")
            return "\n".join(out), {"kind": "openapi", "mode": "overview"}

        def missing() -> Tuple[str, Dict[str, Any]]:
            return "\n".join([f"# target '{target}' not found"] + index_lines()), {"kind": "openapi", "mode": "missing"}

        split = cls._split_method_target(target)
        if split:
            p, method = split
            item = paths.get(p)
            op = next((b for k, b in kids(item).items() if k.lower() == method), None) if item else None
            if op is None:
                return missing()
            body = text(op)
            extra, refs, truncated = closure_lines(body)
            out = [f"# OpenAPI operation: {method.upper()} {p}", body] + extra
            return "\n".join(out), cls._closure_info({"kind": "openapi", "mode": "operation"}, refs, truncated)

        if not target.startswith("/") and target in schemas:
            body = text(schemas[target])
            extra, refs, truncated = closure_lines(body, exclude=target)
            out = [f"# OpenAPI schema: {target}", body] + extra
            return "\n".join(out), cls._closure_info({"kind": "openapi", "mode": "schema"}, refs, truncated)

        norm = target if target.startswith("/") else "/" + target
        blk = paths.get(norm) or paths.get(target.rstrip(":"))
        if not blk:
            return missing()
        body = text(blk)
        extra, refs, truncated = closure_lines(body)
        out = [f"# OpenAPI path: {norm}", body] + extra
        return "\n".join(out), cls._closure_info({"kind": "openapi", "mode": "path"}, refs, truncated)

    # ------------------------------------------------------------------ Prisma

    @classmethod
    def _slice_prisma(cls, path: str, target: str) -> Tuple[str, Dict[str, Any]]:
        abs_p = os.path.abspath(path)
        base_dir = os.path.dirname(abs_p)
        if os.path.basename(base_dir).lower() == "schema":
            try:
                prisma_files = sorted(
                    os.path.join(base_dir, f) for f in os.listdir(base_dir) if f.endswith(".prisma")
                )
            except OSError:
                prisma_files = [abs_p]
            if not prisma_files:
                prisma_files = [abs_p]
        else:
            prisma_files = [abs_p]
        src_parts = []
        for pf in prisma_files:
            with open(pf, "r", encoding="utf-8", errors="replace") as f:
                src_parts.append(f.read())
        src = "\n\n".join(src_parts)
        block_re = re.compile(r"^(model|enum|type)\s+(\w+)\s*\{(.*?)^\}", re.MULTILINE | re.DOTALL)
        blocks: Dict[str, Tuple[str, str]] = {}
        order: List[str] = []
        for m in block_re.finditer(src):
            name = m.group(2)
            blocks[name] = (m.group(1), m.group(0))
            order.append(name)
        if not target:
            lines = [f"# Prisma schema — overview ({len(blocks)} definitions)", ""]
            for name in order[:150]:
                kind_name, body = blocks[name]
                fields = len(re.findall(r"^\s{2,}\w+", body, re.MULTILINE))
                lines.append(f"  {kind_name} {name} ({fields} fields)")
            lines.append("\nSlice a model: symbol='User'.")
            return "\n".join(lines), {"kind": "prisma", "mode": "overview"}
        if target not in blocks:
            return f"# target '{target}' not found. Definitions: {', '.join(order[:100])}", {"kind": "prisma", "mode": "missing"}
        kind_name, body = blocks[target]
        out = [f"# Prisma {kind_name} {target}", body]
        # 1-hop: capitalized field types that are themselves defined blocks
        refs = set()
        for fm in re.finditer(r"^\s{2,}\w+\s+([A-Z]\w*)(?:\?|\[\])?(?:\s|$)", body, re.MULTILINE):
            if fm.group(1) in blocks and fm.group(1) != target:
                refs.add(fm.group(1))
        if refs:
            out.append("\n# 1-hop related definitions")
            for r in sorted(refs):
                out.append(blocks[r][1])
        return "\n".join(out), {"kind": "prisma", "mode": "model", "refs": sorted(refs)}

    # ------------------------------------------------------------------ GraphQL

    @classmethod
    def _slice_graphql(cls, path: str, target: str) -> Tuple[str, Dict[str, Any]]:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            src = f.read()
        src = re.sub(r'"""[\s\S]*?"""', '""', src)  # drop block descriptions for overview scanning
        block_re = re.compile(r"^(type|input|interface|enum)\s+(\w+)([^{}]*?)\{(.*?)\}", re.MULTILINE | re.DOTALL)
        blocks: Dict[str, Tuple[str, str]] = {}
        order: List[str] = []
        for m in block_re.finditer(src):
            name = m.group(2)
            blocks[name] = (m.group(1), m.group(0))
            order.append(name)
        for m in re.finditer(r"^(scalar|union)\s+(\w+)([^\n]*)", src, re.MULTILINE):
            name = m.group(2)
            if name not in blocks:
                blocks[name] = (m.group(1), m.group(0).strip())
                order.append(name)
        if not target:
            lines = [f"# GraphQL SDL — overview ({len(blocks)} definitions)", ""]
            for name in order[:150]:
                kind_name, _ = blocks[name]
                lines.append(f"  {kind_name} {name}")
            lines.append("\nSlice a type: symbol='User'.")
            return "\n".join(lines), {"kind": "graphql", "mode": "overview"}
        if target not in blocks:
            return f"# target '{target}' not found. Definitions: {', '.join(order[:100])}", {"kind": "graphql", "mode": "missing"}
        kind_name, body = blocks[target]
        out = [f"# GraphQL {kind_name} {target}", body]
        refs = set()
        for fm in re.finditer(r":\s*\[?([A-Z]\w*)[!\]]*(?:\s|$)", body):
            if fm.group(1) in blocks and fm.group(1) != target:
                refs.add(fm.group(1))
        if refs:
            out.append("\n# 1-hop related types")
            for r in sorted(refs):
                out.append(blocks[r][1])
        return "\n".join(out), {"kind": "graphql", "mode": "type", "refs": sorted(refs)}

    # ------------------------------------------------------------------ SQL

    # Kept for compatibility: statements whose head marks them as schema DDL.
    _SQL_DDL_RE = re.compile(
        r"^\s*(?:CREATE|ALTER|COMMENT\s+ON)\b",
        re.IGNORECASE,
    )
    # Lexer hot spots: comments, quoted strings/identifiers, statement ends, $tag$ quotes.
    _SQL_TOKEN_RE = re.compile(r"""--|/\*|'|"|;|\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$""")
    _SQL_COPY_STDIN_RE = re.compile(r"^COPY\b[\s\S]*\bFROM\s+STDIN\b", re.IGNORECASE)
    _SQL_COPY_END_RE = re.compile(r"^\\\.[ \t\r]*$", re.MULTILINE)
    _SQL_OWNER_ONLY_RE = re.compile(r"^ALTER\b[\s\S]*\bOWNER\s+TO\s+\S+\s*$", re.IGNORECASE)

    _SQL_CLASSIFIERS = [
        ("table", re.compile(
            rf"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:GLOBAL|LOCAL)\s+)?(?:TEMP(?:ORARY)?\s+|UNLOGGED\s+|FOREIGN\s+)?"
            rf"TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>{_SQL_QNAME})", re.IGNORECASE)),
        ("view", re.compile(
            rf"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?(?:RECURSIVE\s+)?(?:MATERIALIZED\s+)?"
            rf"VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>{_SQL_QNAME})", re.IGNORECASE)),
        ("index", re.compile(
            rf"^CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>{_SQL_QNAME})\s+)?"
            rf"ON\s+(?:ONLY\s+)?(?P<table>{_SQL_QNAME})", re.IGNORECASE)),
        ("sequence", re.compile(
            rf"^CREATE\s+(?:(?:TEMP(?:ORARY)?|UNLOGGED)\s+)?SEQUENCE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>{_SQL_QNAME})",
            re.IGNORECASE)),
        ("sequence_owner", re.compile(
            rf"^ALTER\s+SEQUENCE\s+(?:IF\s+EXISTS\s+)?(?P<name>{_SQL_QNAME})[\s\S]*?\bOWNED\s+BY\s+(?P<column>{_SQL_QNAME})",
            re.IGNORECASE)),
        ("alter_table", re.compile(
            rf"^ALTER\s+(?:FOREIGN\s+)?TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?P<table>{_SQL_QNAME})", re.IGNORECASE)),
        ("type", re.compile(rf"^CREATE\s+TYPE\s+(?P<name>{_SQL_QNAME})", re.IGNORECASE)),
        ("domain", re.compile(rf"^CREATE\s+DOMAIN\s+(?P<name>{_SQL_QNAME})", re.IGNORECASE)),
        ("function", re.compile(
            rf"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE|AGGREGATE)\s+(?P<name>{_SQL_QNAME})", re.IGNORECASE)),
        ("trigger", re.compile(
            rf"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:CONSTRAINT\s+)?TRIGGER\s+(?P<name>{_SQL_IDENT})[\s\S]*?"
            rf"\bON\s+(?:ONLY\s+)?(?P<table>{_SQL_QNAME})", re.IGNORECASE)),
        ("policy", re.compile(
            rf"^CREATE\s+POLICY\s+(?P<name>{_SQL_IDENT})\s+ON\s+(?P<table>{_SQL_QNAME})", re.IGNORECASE)),
        ("rule", re.compile(
            rf"^CREATE\s+(?:OR\s+REPLACE\s+)?RULE\s+(?P<name>{_SQL_IDENT})[\s\S]*?\bTO\s+(?P<table>{_SQL_QNAME})",
            re.IGNORECASE)),
        ("comment", re.compile(
            rf"^COMMENT\s+ON\s+(?:TABLE|VIEW|MATERIALIZED\s+VIEW|FOREIGN\s+TABLE)\s+(?P<table>{_SQL_QNAME})", re.IGNORECASE)),
        ("comment", re.compile(rf"^COMMENT\s+ON\s+COLUMN\s+(?P<column>{_SQL_QNAME})", re.IGNORECASE)),
        ("schema", re.compile(rf"^CREATE\s+SCHEMA\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>{_SQL_IDENT})", re.IGNORECASE)),
        ("ddl", re.compile(r"^(?:CREATE|ALTER)\b", re.IGNORECASE)),
    ]
    _SQL_REFERENCES_RE = re.compile(rf"\bREFERENCES\s+(?:ONLY\s+)?(?P<table>{_SQL_QNAME})", re.IGNORECASE)

    @staticmethod
    def _strip_sql_leading_noise(stmt: str) -> str:
        """Drops leading comments (pg_dump '--' headers, /* */) and psql meta-command lines."""
        s = stmt
        while True:
            s = s.lstrip()
            if s.startswith("--") or s.startswith("\\"):
                nl = s.find("\n")
                s = "" if nl < 0 else s[nl + 1:]
            elif s.startswith("/*"):
                e = s.find("*/")
                s = "" if e < 0 else s[e + 2:]
            else:
                return s.rstrip()

    @classmethod
    def _iter_sql_statements(cls, src: str):
        """Yields statements split on top-level ';'.

        Semicolons inside '...' / E'...' strings, "quoted" identifiers, -- and
        /* nested */ comments and $$ / $tag$ dollar-quoted bodies do not split.
        After `COPY ... FROM stdin;` the inline data block up to the `\\.` line is
        skipped, so row data can never be mistaken for SQL.
        """
        n = len(src)
        pos = start = 0
        while pos < n:
            m = cls._SQL_TOKEN_RE.search(src, pos)
            if not m:
                break
            tok, i = m.group(0), m.start()
            if tok == "--":
                nl = src.find("\n", i)
                pos = n if nl < 0 else nl + 1
            elif tok == "/*":
                depth, j = 1, i + 2
                while depth and j < n:
                    a, b = src.find("/*", j), src.find("*/", j)
                    if b < 0:
                        j = n
                        break
                    if 0 <= a < b:
                        depth, j = depth + 1, a + 2
                    else:
                        depth, j = depth - 1, b + 2
                pos = j
            elif tok == "'":
                backslash = i > 0 and src[i - 1] in "eE" and not (i > 1 and (src[i - 2].isalnum() or src[i - 2] == "_"))
                j = i + 1
                while True:
                    k = src.find("'", j)
                    if k < 0:
                        j = n
                        break
                    if backslash:
                        bs, t = 0, k - 1
                        while t > i and src[t] == "\\":
                            bs, t = bs + 1, t - 1
                        if bs % 2:
                            j = k + 1
                            continue
                    if src.startswith("'", k + 1):
                        j = k + 2
                        continue
                    j = k + 1
                    break
                pos = j
            elif tok == '"':
                j = i + 1
                while True:
                    k = src.find('"', j)
                    if k < 0:
                        j = n
                        break
                    if src.startswith('"', k + 1):
                        j = k + 2
                        continue
                    j = k + 1
                    break
                pos = j
            elif tok == ";":
                stmt = cls._strip_sql_leading_noise(src[start:i])
                pos = i + 1
                if stmt:
                    if cls._SQL_COPY_STDIN_RE.match(stmt):
                        end = cls._SQL_COPY_END_RE.search(src, pos)
                        pos = n if end is None else end.end()
                    yield stmt
                start = pos
            else:  # $$ or $tag$
                if i > 0 and (src[i - 1].isalnum() or src[i - 1] == "_"):
                    pos = i + 1  # `$` inside an identifier (foo$bar), not a quote
                    continue
                close = src.find(tok, m.end())
                pos = n if close < 0 else close + len(tok)
        tail = cls._strip_sql_leading_noise(src[start:])
        if tail:
            yield tail

    @staticmethod
    def _sql_name_parts(qname: Optional[str]) -> Tuple[str, ...]:
        """'"public"."Users"' / public.users / `users` -> ('public', 'users'), case-folded."""
        if not qname:
            return ()
        out = []
        for p in re.findall(_SQL_IDENT, qname):
            if p[0] == '"':
                p = p[1:-1].replace('""', '"')
            elif p[0] in "`[":
                p = p[1:-1]
            out.append(p.lower())
        return tuple(out)

    @staticmethod
    def _sql_display(qname: str) -> str:
        parts = []
        for p in re.findall(_SQL_IDENT, qname):
            if p[0] == '"':
                p = p[1:-1].replace('""', '"')
            elif p[0] in "`[":
                p = p[1:-1]
            parts.append(p)
        return ".".join(parts)

    @staticmethod
    def _sql_suffix_match(obj: Tuple[str, ...], tgt: Tuple[str, ...]) -> bool:
        return bool(obj) and bool(tgt) and len(tgt) <= len(obj) and obj[-len(tgt):] == tgt

    @classmethod
    def _classify_sql(cls, stmt: str) -> Optional[Dict[str, Any]]:
        if not cls._SQL_DDL_RE.match(stmt):
            return None
        if cls._SQL_OWNER_ONLY_RE.match(stmt):
            return None  # pg_dump `ALTER ... OWNER TO role` noise
        for kind, rx in cls._SQL_CLASSIFIERS:
            m = rx.match(stmt)
            if not m:
                continue
            g = m.groupdict()
            entry: Dict[str, Any] = {"kind": kind, "text": stmt, "name": (), "display": "", "table": ()}
            if g.get("name"):
                entry["name"] = cls._sql_name_parts(g["name"])
                entry["display"] = cls._sql_display(g["name"])
            if g.get("table"):
                entry["table"] = cls._sql_name_parts(g["table"])
            if g.get("column"):
                entry["table"] = cls._sql_name_parts(g["column"])[:-1]
            entry["references"] = [cls._sql_name_parts(r.group("table")) for r in cls._SQL_REFERENCES_RE.finditer(stmt)]
            return entry
        return None

    @classmethod
    def _slice_sql(cls, path: str, target: str) -> Tuple[str, Dict[str, Any]]:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            src = f.read(_MAX_SQL_BYTES)
        entries = [e for e in (cls._classify_sql(s) for s in cls._iter_sql_statements(src)) if e]

        # Sequences owned by a table column (pg_dump: ALTER SEQUENCE ... OWNED BY t.col).
        owners = {e["name"]: e["table"] for e in entries if e["kind"] == "sequence_owner" and e["name"]}
        for e in entries:
            if e["kind"] == "sequence" and e["name"] in owners:
                e["table"] = owners[e["name"]]

        tables = [e["display"] for e in entries if e["kind"] == "table"]
        if not target:
            counts: Dict[str, int] = {}
            for e in entries:
                counts[e["kind"]] = counts.get(e["kind"], 0) + 1
            summary = ", ".join(f"{k}: {v}" for k, v in sorted(counts.items()))
            lines = [f"# SQL DDL skeleton — {len(entries)} DDL statements, {len(tables)} tables (DML/COPY data omitted)",
                     f"# {summary}" if summary else "", ""]
            for t in tables[:150]:
                lines.append(f"  {t}")
            others = [f"{e['kind']} {e['display']}" for e in entries if e["kind"] in ("view", "type", "domain", "function")]
            if others:
                lines.append("")
                for o in others[:100]:
                    lines.append(f"  {o}")
            lines.append("\nSlice a table: symbol='users' (or 'public.users').")
            return "\n".join(lines), {"kind": "sql", "mode": "overview", "tables": tables}

        tgt = cls._sql_name_parts(target)
        if not tgt:
            return f"# target '{target}' not found among {len(entries)} DDL statements", {"kind": "sql", "mode": "missing"}

        defining = {"table", "view", "type", "domain", "function", "sequence", "index", "schema"}
        selected: List[int] = []
        primary_tables: List[Tuple[str, ...]] = []
        for idx, e in enumerate(entries):
            if e["kind"] in defining and cls._sql_suffix_match(e["name"], tgt):
                selected.append(idx)
                if e["kind"] in ("table", "view"):
                    primary_tables.append(e["name"])
            elif e["table"] and cls._sql_suffix_match(e["table"], tgt):
                selected.append(idx)  # its indexes, constraints, triggers, owned sequences, comments

        if not selected:
            # Last resort: DDL that mentions the identifier (a column or constraint name).
            word = re.compile(r'(?<![\w$])"?' + re.escape(tgt[-1]) + r'"?(?![\w$])', re.IGNORECASE)
            mentions = [e["text"] for e in entries if word.search(e["text"])]
            if not mentions:
                return f"# target '{target}' not found among {len(entries)} DDL statements", {"kind": "sql", "mode": "missing"}
            return ";\n\n".join(mentions) + ";", {"kind": "sql", "mode": "mentions", "statements": len(mentions)}

        chosen = set(selected)
        main_text = "\n".join(entries[i]["text"] for i in selected)
        # 1-hop: user-defined types used by the selected definitions, and tables they reference by FK.
        hop: List[int] = []
        for idx, e in enumerate(entries):
            if idx in chosen:
                continue
            if e["kind"] in ("type", "domain") and e["name"]:
                if re.search(cls._sql_name_pattern(e["name"]), main_text, re.IGNORECASE):
                    hop.append(idx)
        fk_targets = []
        for i in selected:
            for ref in entries[i]["references"]:
                if ref and ref not in fk_targets and not any(cls._sql_suffix_match(t, ref) for t in primary_tables):
                    fk_targets.append(ref)
        for idx, e in enumerate(entries):
            if idx in chosen or idx in hop or e["kind"] != "table":
                continue
            if any(cls._sql_suffix_match(e["name"], ref) or cls._sql_suffix_match(ref, e["name"]) for ref in fk_targets):
                hop.append(idx)

        out = ";\n\n".join(entries[i]["text"] for i in selected) + ";"
        if hop:
            out += "\n\n-- 1-hop related definitions (referenced types and FK target tables)\n"
            out += ";\n\n".join(entries[i]["text"] for i in sorted(hop)) + ";"
        info = {"kind": "sql", "mode": "ddl", "statements": len(selected),
                "refs": [entries[i]["display"] for i in sorted(hop)]}
        return out, info

    @staticmethod
    def _sql_name_pattern(parts: Tuple[str, ...]) -> str:
        """Regex for a (possibly schema-qualified, possibly quoted) reference to `parts`."""
        quoted = [r'"?' + re.escape(p) + r'"?' for p in parts]
        last = quoted[-1]
        if len(quoted) > 1:
            head = r"\s*\.\s*".join(quoted[:-1])
            return r"(?<![\w$])(?:" + head + r"\s*\.\s*)?" + last + r"(?![\w$])"
        return r"(?<![\w$.])" + last + r"(?![\w$])"
