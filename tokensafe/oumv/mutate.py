"""OUMV mutate, offline OCC editing, policy enforcement, preview, and build mixin."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tokensafe.oumv._shared import (  # noqa: F401
    _ASYNC_SCOPE_NOTE,
    _CALL_CTX,
    _CLIENT_MIN_VERSION,
    _CLIENT_PROTOCOL_VERSION,
    _DEFAULT_RPC_OPENER,
    _INFLIGHT,
    _INFLIGHT_LOCK,
    _KEEP_ALIVE_POOL,
    _LOCALE_PATH_RE,
    _LOOPBACK_NAMES,
    _NO_REQUEST_ID_METHODS,
    _RPC_DEFAULT_TIMEOUT,
    _RPC_IDS,
    _RPC_MAX_REPLY_BYTES,
    _RPC_MAX_TIMEOUT,
    _RPC_TIMEOUTS,
    _UNSUPPORTED_HINTS,
    OUMVRpcError,
    OUMVUnsupportedMethodError,
    Any,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    ThreadPoolExecutor,
    Tuple,
    _dedupe_fts_rows,
    _inflight_add,
    _inflight_remove,
    _is_english_locale,
    _is_loopback_url,
    _is_low_signal_index_path,
    _is_method_missing,
    _is_rpc_method_patched,
    _new_request_id,
    _remote_runtimes_allowed,
    _tracks_request,
    _ts_record_swallowed,
    _wire_at_least,
    as_completed,
    contains_async_work_markers,
    current_rpc_opener,
    deque,
    difflib,
    get_active_workspace_via_facade,
    hashlib,
    http,
    ipaddress,
    is_background_job_path,
    is_within,
    json,
    os,
    oumv_home,
    re,
    resolve_workspace,
    safe_getcwd,
    socket,
    threading,
    time,
    urllib,
    uuid,
)

if TYPE_CHECKING:
    from tokensafe.oumv._types import _OUMVGatewayHost as _OUMVMixinBase
else:
    _OUMVMixinBase = object


class _OUMVMutateMixin(_OUMVMixinBase):
    """OUMV mutate, offline OCC editing, policy enforcement, preview, and build mixin."""

    @staticmethod
    def _file_symbol_items(ws: str, rel_path: str) -> List[Tuple[str, Any]]:
        """(qualified name, symbol) pairs declared in one file, e.g. ("UserService::save", sym).

        Parsed without crawling the repository. The qualified name is the graph key
        minus its `<rel_path>::` prefix, so nesting (class -> method) is kept.
        """
        try:
            from tokensafe.graph_engine import CodeGraph
            full = os.path.join(ws, rel_path)
            if not os.path.isfile(full):
                return []
            graph = CodeGraph(ws, use_disk_cache=False)
            graph._index_file(full, rel_path)
        except Exception:
            return []
        prefix = f"{rel_path}::"
        items: List[Tuple[str, Any]] = []
        for key in graph.file_symbols.get(rel_path, []):
            sym = graph.symbols.get(key)
            if sym is None:
                continue
            qual = key[len(prefix):] if key.startswith(prefix) else sym.name
            items.append((qual, sym))
        return items

    @classmethod
    def _file_symbols(cls, ws: str, rel_path: str) -> List[Any]:
        """Symbols declared in one file, parsed without crawling the repository."""
        return [sym for _qual, sym in cls._file_symbol_items(ws, rel_path)]

    @classmethod
    def _resolve_symbol_range(cls, ws: str, rel_path: str, symbol: str) -> Optional[tuple]:
        """Line range of exactly one declaration, or None when absent or ambiguous.

        `UserService.save` / `UserService::save` must name that method: the old
        lookup dropped the qualifier, matched every `save` (and, as a last resort,
        any name ending in it, e.g. `autosave`) and kept the tightest range, so
        `mutate` could overwrite `OrderRepo.save` instead. Now:
          1. exact qualified path (`save` = top-level, `UserService::save` = method);
          2. a qualified path ending in the requested one (`Outer::UserService::save`);
          3. the bare name, then case-insensitively, only when a single declaration
             carries it (functions/methods outrank same-named locals).
        Several remaining candidates are ambiguous and return None, never a guess.
        """
        items = cls._file_symbol_items(ws, rel_path)
        if not items:
            return None
        wanted = (symbol or "").strip()
        parts = [p for p in re.split(r"::|\.", wanted) if p]
        if not parts:
            return None
        qualified = "::".join(parts)
        short = parts[-1]

        def _pick(cands: List[Tuple[str, Any]]) -> Optional[Any]:
            if not cands:
                return None
            funcs = [c for c in cands if c[1].kind in ("function", "method")]
            pool = funcs or cands
            spans = {(s.line_start, s.line_end) for _q, s in pool}
            return pool[0][1] if len(spans) == 1 else None

        stages = [
            [c for c in items if c[0] == qualified],
            [c for c in items if c[0].endswith("::" + qualified)],
        ]
        if len(parts) == 1:
            stages.append([c for c in items if c[1].name == short])
            stages.append([c for c in items if c[1].name.lower() == short.lower()])
        else:
            # Languages whose graph keys carry no class nesting (e.g. Go receivers)
            # still resolve a qualified request when the bare name is unique.
            stages.append([c for c in items if c[1].name == short])

        best = None
        for cands in stages:
            if cands:
                best = _pick(cands)
                break
        if best is None or best.line_start < 1 or best.line_end < best.line_start:
            return None
        return best.line_start, best.line_end

    @classmethod
    def _file_symbol_qualified_names(cls, ws: str, rel_path: str) -> List[str]:
        return [qual.replace("::", ".") for qual, _s in cls._file_symbol_items(ws, rel_path)]

    @staticmethod
    def _splice_range(content: str, start_line: int, end_line: int, replacement: str) -> str:
        """Replaces lines [start_line, end_line] (1-based, inclusive) in `content`."""
        # Parsers end a line at "\n" only; str.splitlines also splits at form feeds
        # and U+2028, which moved the splice off the symbol.
        lines = re.findall(r"[^\n]*\n|[^\n]+", content)
        newline = "\r\n" if "\r\n" in content[:4096] else "\n"
        rep = replacement.replace("\r\n", "\n").replace("\n", newline)
        if not rep.endswith(("\n", "\r")):
            rep += newline
        return "".join(lines[:start_line - 1]) + rep + "".join(lines[end_line:])

    @classmethod
    @_tracks_request
    def mutate(cls, path: str, symbol: Optional[str] = None, replacement: Optional[str] = None, expected_version: Optional[str] = None, runtime: str = "auto", workspace_dir: Optional[str] = None) -> Any:
        # Workspace policy (enabled by default unless explicitly opted out): the
        # repo's .tokensafe/oumv.json and the authoritative out-of-repo copy,
        # deny wins. The repo file itself is never an agent write target.
        ws = resolve_workspace(workspace_dir)
        cls._enforce_write_policy(ws, "mutate", [path])

        url: Optional[str] = None
        try:
            url = cls._resolve_client_url(runtime=runtime, target=path, workspace_dir=workspace_dir)
            # Spec §4.3: `mode` is mandatory when `symbol` is present. Sending only
            # the symbol made the runtime default to replace and write the snippet
            # as the WHOLE file — a one-function edit truncated every other symbol.
            # The deprecated filePath/source aliases and null fields are gone: every
            # runtime reads path/replacement, and a null never means "absent".
            params: Dict[str, Any] = {"path": path, "mode": "symbol" if symbol else "replace"}
            if symbol:
                params["symbol"] = symbol
            if replacement is not None:
                params["replacement"] = replacement
            if expected_version:
                params["expectedVersion"] = expected_version
            # Spec §3: give the runtime a hard budget and a stable per-request key so
            # a retry after a transport loss cannot apply the same edit twice.
            params["timeoutMs"] = int(os.environ.get("TOKENSAFE_OUMV_MUTATE_TIMEOUT_MS", "30000"))
            params["idempotencyKey"] = uuid.uuid4().hex
            res = cls._rpc_call(url, "oumv/applyEdit", params)
            cls._invalidate_graph_after_write(ws, [path])
            return res
        except RuntimeError as e:
            fallback_reason: Optional[str] = None
            if isinstance(e, OUMVRpcError) and e.transport == "refused":
                # Nothing was delivered (the dev server stopped): forget the endpoint
                # and perform the same guarded edit offline.
                cls._forget_endpoint(url)
                fallback_reason = str(e)
            elif isinstance(e, OUMVRpcError) and e.transport in ("timeout", "lost"):
                # The request may have reached the runtime and been applied. Writing
                # it again offline (or letting the agent blindly retry) could apply
                # it twice or clobber what the runtime wrote.
                raise RuntimeError(
                    f"[OUMV TIMEOUT] {e}. The runtime may have applied the edit: re-read "
                    "file.version (oumv observe L1) before retrying with expectedVersion."
                ) from e
            elif isinstance(e, OUMVRpcError) and not isinstance(e, OUMVUnsupportedMethodError):
                if not _is_method_missing(e):
                    # Explicit safety rejection (conflict, syntax, permission): obey it.
                    raise
                # Spec §8.5 (revision v1.11): a *live* runtime that does not register
                # applyEdit has no write path on purpose (read-only deployment, or the
                # production lock-down). The offline path below would silently restore
                # the very write path the deployment removed, so refuse instead of
                # editing behind its back. The fallback stays for a runtime that died
                # mid-flight, where nothing is reachable to ask.
                if cls._runtime_is_reachable(url):
                    raise RuntimeError(
                        "[OUMV PERMISSION_DENIED: -32007] the OUMV runtime is running read-only "
                        "(oumv/applyEdit is not registered, spec §8.5); the edit was refused instead "
                        "of being written offline behind its back."
                    )
                # Fail closed only when handshake itself is ambiguous (timeout/lost connection).
                if not url:
                    raise
                try:
                    cls._rpc_call(url, "oumv/handshake", {"protocolVersion": _CLIENT_PROTOCOL_VERSION, "minVersion": _CLIENT_MIN_VERSION})
                except OUMVRpcError as probe_exc:
                    if probe_exc.transport in ("timeout", "lost"):
                        raise RuntimeError(
                            f"[OUMV PERMISSION_DENIED: -32007] cannot confirm read-only runtime at {url} "
                            f"is offline ({probe_exc}); refusing offline fallback (spec §8.5)."
                        ) from probe_exc
                else:
                    raise RuntimeError(
                        "[OUMV PERMISSION_DENIED: -32007] the OUMV runtime is running read-only "
                        "(oumv/applyEdit is not registered, spec §8.5); the edit was refused instead "
                        "of being written offline behind its back."
                    )
                # Nothing answered: the dev server is offline, so the same guarded edit
                # is performed locally and the result says why.
                e = OUMVUnsupportedMethodError(str(e), code=getattr(e, "code", None))
            # Out-of-the-box direct fallback when live dev-servers are offline
            if replacement is not None:
                abs_path = os.path.normpath(os.path.join(ws, path))
                # Real-path containment: a raw prefix test accepts sibling
                # directories whose names share a prefix (`app` vs `application`).
                if not is_within(ws, abs_path) or cls._is_sensitive_path(ws, abs_path):
                    raise RuntimeError(f"[OUMV SECURITY_VIOLATION: -32003] Sensitive or out-of-workspace path blocked: {path}")

                # Read -> OCC check -> write under TokenSafe's per-file lock.
                with oumv_home.file_write_lock(abs_path):
                    return cls._offline_write_locked(
                        ws, path, abs_path, symbol, replacement, expected_version, e, fallback_reason
                    )
            raise

    @classmethod
    def _offline_write_locked(cls, ws: str, path: str, abs_path: str, symbol: Optional[str],
                              replacement: str, expected_version: Optional[str],
                              e: BaseException, fallback_reason: Optional[str]) -> Dict[str, Any]:
        """The guarded offline edit; the caller holds ``file_write_lock(abs_path)``.

        The lock only serializes TokenSafe's own writers (gateway mutate and
        apply_edits). External editors do not take it, so the final re-hash
        right before ``os.replace`` stays.
        """
        content = b""
        current_version = None
        # A mutate whose target resolves to a directory used to reach the writer
        # and fail as "[Errno 21] Is a directory: .tokensafe_atomic_xxx", leaving
        # a temp entry behind (2026-12-11 audit). Refuse it as an input error,
        # before anything is written.
        if os.path.isdir(abs_path):
            raise RuntimeError(
                f"[OUMV TARGET_IS_DIRECTORY] '{path}' is a directory, not a file; "
                "mutate needs a file path"
            )
        if os.path.isfile(abs_path):
            with open(abs_path, "rb") as f:
                content = f.read()
            current_version = "sha256:" + hashlib.sha256(content).hexdigest()

        # A symbol-scoped edit replaces that declaration only. Writing the
        # snippet as the whole file — which this path used to do — silently
        # truncated every other symbol in the target.
        new_content = replacement
        symbol_range = None
        if symbol and os.path.isfile(abs_path):
            rel_path = os.path.relpath(abs_path, os.path.abspath(ws)).replace("\\", "/")
            symbol_range = cls._resolve_symbol_range(ws, rel_path, symbol)
            if not symbol_range:
                known = cls._file_symbol_qualified_names(ws, rel_path)
                raise RuntimeError(
                    f"[OUMV SYMBOL_NOT_FOUND] '{symbol}' is not declared in {path}, "
                    f"or several declarations share that name (qualify it, e.g. Class.method). "
                    f"Known symbols: {', '.join(known[:12]) or 'none'}. "
                    f"For a non-declaration range use apply_edits(start_line/end_line) instead."
                )
            start_line, end_line = symbol_range
            try:
                current_text = content.decode("utf-8")
            except UnicodeDecodeError as exc:
                # errors="replace" rewrote every non-UTF-8 byte outside the
                # symbol as U+FFFD: a one-function edit corrupted the file.
                raise RuntimeError(
                    f"[OUMV ENCODING_UNSUPPORTED] {path} is not valid UTF-8 ({exc.reason} at byte "
                    f"{exc.start}); a symbol edit would corrupt the rest of the file. Convert it to "
                    "UTF-8 first or replace the whole file."
                ) from exc
            new_content = cls._splice_range(current_text, start_line, end_line, replacement)

        # Syntax pre-flight: never persist syntactically broken code (OUMV spec §8 Mutation Policy)
        from tokensafe.syntax_guard import check_syntax
        syntax_check = check_syntax(abs_path, new_content)
        if syntax_check.get("status") == "failed":
            raise RuntimeError(
                f"[OUMV SYNTAX_ERROR: -32002] Edit rejected by syntax guard "
                f"({syntax_check.get('tool')}): {syntax_check.get('error')}"
            )

        # Guard order (spec §3.1 rule 5, revision v1.21): policy -> boundary ->
        # existence -> syntax -> expectedVersion -> OCC. The version checks run
        # after the syntax pre-flight, so a stale version with a replacement
        # that does not parse answers -32002 instead of claiming a conflict.
        # OCC is the protocol's write contract, not an option: without a
        # version an offline write silently overwrote whatever changed since
        # the agent last looked. The current version is in the error, so the
        # retry is one call.
        if current_version is not None and not expected_version:
            raise RuntimeError(
                f"[OUMV VERSION_REQUIRED: -32011] expectedVersion is required to edit an existing file "
                f"({path}); its current version is {current_version}. Re-read it if you have not "
                "seen this version, then retry with expectedVersion."
            )
        if expected_version and current_version is None:
            raise RuntimeError(
                f"[OUMV CONFLICT: -32001] OCC version mismatch: expected {expected_version}, "
                f"but {path} does not exist"
            )
        if expected_version and current_version and expected_version != current_version:
            current_text = content.decode("utf-8", errors="replace") if content else ""
            old_lines = current_text.splitlines()
            new_lines = new_content.splitlines()
            diff_lines = list(
                difflib.unified_diff(
                    old_lines,
                    new_lines,
                    fromfile=f"{path} (current)",
                    tofile=f"{path} (proposed)",
                    n=2,
                    lineterm="",
                )
            )
            changed_lines: List[int] = []
            for hline in diff_lines:
                m = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", hline)
                if m:
                    changed_lines.append(int(m.group(1)))
                if len(changed_lines) >= 20:
                    break
            compact_diff = "\n".join(diff_lines[:40])[:1500]
            conflict_data = {
                "reason": "version_mismatch",
                "currentVersion": current_version,
                "expectedVersion": expected_version,
                "changedLines": changed_lines,
                "compactDiff": compact_diff,
            }
            raise OUMVRpcError(
                f"[OUMV CONFLICT: -32001] OCC version mismatch: expected {expected_version}, "
                f"current is {current_version}"
                + (f"; changedLines={changed_lines}" if changed_lines else ""),
                code=-32001,
                data=conflict_data,
            )

        # Automatic backup of previous content before overwriting
        from tokensafe.atomic_io import write_atomic
        backup_path = None
        if current_version is not None:
            try:
                # Outside the repo: an agent could otherwise rewrite or delete
                # its own rollback points.
                backup_dir = oumv_home.backup_dir(ws)
                os.makedirs(backup_dir, exist_ok=True)
                digest = hashlib.sha256(content).hexdigest()[:8]
                # The path hash keeps `a/index.ts` and `b/index.ts` in separate
                # retention groups (prune_backups groups by the part after
                # the first "_").
                rel_key = os.path.relpath(abs_path, os.path.abspath(ws)).replace("\\", "/")
                path_tag = hashlib.sha256(rel_key.encode("utf-8")).hexdigest()[:8]
                backup_path = os.path.join(
                    backup_dir, f"{digest}_{path_tag}-{os.path.basename(abs_path)}.bak"
                )
                write_atomic(backup_path, content)
            except Exception:
                backup_path = None

        # Re-check right before the rename: the syntax guard can take seconds,
        # and a write that landed meanwhile must not be overwritten.
        if cls._hash_version(abs_path) != current_version:
            raise RuntimeError(
                f"[OUMV CONFLICT: -32001] {path} changed while the edit was being checked "
                f"(expected {current_version}, now {cls._hash_version(abs_path)}); nothing was written."
            )
        # New files get ordinary permissions, not mkstemp's 0600.
        # The link target is written, never the link replaced by a file.
        write_atomic(os.path.realpath(abs_path), new_content, mode=None if current_version is not None else 0o644)

        new_version = "sha256:" + hashlib.sha256(new_content.encode("utf-8")).hexdigest()
        cls._invalidate_graph_after_write(ws, [abs_path])
        try:
            cls.prune_backups(ws)
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)
        result = {
            "success": True,
            "path": path,
            "symbol": symbol,
            "newVersion": new_version,
            "mode": "OUT_OF_THE_BOX_DIRECT_EDIT",
            "syntaxCheck": syntax_check,
            "message": "Surgical edit applied directly to workspace file (dev-server offline)",
        }
        if symbol_range:
            result["symbolRange"] = {"startLine": symbol_range[0], "endLine": symbol_range[1]}
        if backup_path:
            result["backupPath"] = backup_path
            result["rollbackHint"] = f"Previous content backed up at {backup_path}"
        if isinstance(e, OUMVUnsupportedMethodError):
            # The runtime was reachable but has no applyEdit: the edit was
            # mediated by the gateway instead. Say so instead of implying
            # the runtime verified it.
            result["mode"] = "RUNTIME_LACKS_APPLYEDIT_OFFLINE_FALLBACK"
            result["runtimeFallbackReason"] = str(e)
            result["message"] = (
                "Live runtime does not implement oumv/applyEdit; edit applied by the gateway "
                "with the same OCC, syntax-guard and backup checks"
            )
        elif fallback_reason:
            result["mode"] = "RUNTIME_GONE_OFFLINE_FALLBACK"
            result["runtimeFallbackReason"] = fallback_reason
        return result

    @staticmethod
    def _invalidate_graph_after_write(ws: Optional[str], paths: Optional[List[str]] = None) -> None:
        """A gateway write changed source: re-index exactly those paths.

        `apply_edits` already invalidates; the `oumv mutate` path (live and
        offline) is the other writer. Re-indexing the named files keeps the warm
        graph honest without a full repository re-walk on the next observe."""
        try:
            from tokensafe.graph_engine import GraphEngine
            rel_paths: List[str] = []
            for raw in paths or []:
                if not raw:
                    continue
                base = os.path.abspath(ws or safe_getcwd())
                abs_path = raw if os.path.isabs(raw) else os.path.join(base, raw)
                try:
                    rel_paths.append(os.path.relpath(abs_path, base).replace("\\", "/"))
                except ValueError:
                    continue
            if rel_paths:
                GraphEngine.invalidate_paths(ws or ".", rel_paths)
            else:
                GraphEngine.invalidate(ws or ".")
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)

    @classmethod
    def _enforce_write_policy(cls, ws: Optional[str], action: str, paths: Sequence[Optional[str]] = ()) -> None:
        """Raises PERMISSION_DENIED for a policy-denied action or a policy-file target."""
        base = ws or get_active_workspace_via_facade() or safe_getcwd()
        for raw in paths:
            if not raw:
                continue
            abs_path = raw if os.path.isabs(raw) else os.path.join(base, raw)
            if oumv_home.is_policy_config_path(abs_path):
                raise RuntimeError(oumv_home.policy_edit_refusal(abs_path))
        denial = oumv_home.permission_denial(base, action)
        if denial:
            raise RuntimeError(denial)

    @classmethod
    @_tracks_request
    def preview(cls, path: str, symbol: Optional[str] = None, replacement: Optional[str] = None,
                expected_version: Optional[str] = None, batch: Optional[List[dict]] = None,
                runtime: str = "auto", workspace_dir: Optional[str] = None,
                _retried: bool = False) -> Any:
        """Dry-run an edit: returns the would-be result WITHOUT writing anything.

        Delegates to a live runtime implementing `oumv/previewEdit` when one is
        connected. Without a live runtime, only the honest subset is served
        offline: a whole-file replacement preview (real unified diff against the
        current bytes + syntax check). Symbol-level offline preview is refused
        instead of guessing a diff the runtime never computed.
        """
        ws = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
        # A preview of an edit to the policy file is refused like the edit itself;
        # `permissions.preview=false` (either policy file) turns previews off.
        batch_paths = [str(item.get("path") or item.get("filePath") or "")
                       for item in (batch or []) if isinstance(item, dict)]
        cls._enforce_write_policy(ws, "preview", [path, *batch_paths])
        # Same wire shape as mutate (spec §4.3): an explicit mode, no deprecated
        # aliases and no null fields, so a symbol preview cannot degrade into a
        # whole-file diff.
        if batch:
            params: Dict[str, Any] = {"edits": batch}
        else:
            params = {"path": path, "mode": "symbol" if symbol else "replace"}
            if symbol:
                params["symbol"] = symbol
            if replacement is not None:
                params["replacement"] = replacement
            if expected_version:
                params["expectedVersion"] = expected_version
        if not batch:
            preview_abs = os.path.normpath(os.path.join(ws, path))
            if not is_within(ws, preview_abs) or cls._is_sensitive_path(ws, preview_abs):
                return {
                    "mode": "OFFLINE_FULL_FILE_PREVIEW",
                    "error": "SECURITY_VIOLATION",
                    "detail": f"Sensitive or out-of-workspace path blocked: {path}",
                }
        else:
            for _bp in batch_paths:
                if _bp:
                    _babs = os.path.normpath(os.path.join(ws, _bp))
                    if not is_within(ws, _babs) or cls._is_sensitive_path(ws, _babs):
                        return {
                            "mode": "OFFLINE_FULL_FILE_PREVIEW",
                            "error": "SECURITY_VIOLATION",
                            "detail": f"Sensitive or out-of-workspace path blocked: {_bp}",
                        }
        try:
            url = cls._resolve_client_url(runtime=runtime, target=path, workspace_dir=workspace_dir)
            res = cls._rpc_call(url, "oumv/previewEdit", params)
            if isinstance(res, dict):
                res.setdefault("mode", "LIVE_RUNTIME_PREVIEW")
            return res
        except OUMVRpcError as e:
            if e.transport == "refused" and not _retried:
                cls._forget_endpoint(url)
                return cls.preview(path, symbol=symbol, replacement=replacement,
                                   expected_version=expected_version, batch=batch,
                                   runtime=runtime, workspace_dir=workspace_dir, _retried=True)
            if not _is_method_missing(e):
                raise  # explicit protocol rejection (conflict/syntax/permission) — obey it
            return {
                "mode": "OFFLINE_FULL_FILE_PREVIEW",
                "path": path,
                "error": "UNSUPPORTED_OFFLINE",
                "detail": "runtime does not implement oumv/previewEdit",
            }
        except RuntimeError as e:
            if not any(hint in str(e).lower() for hint in _UNSUPPORTED_HINTS):
                offline = {
                    "mode": "OFFLINE_FULL_FILE_PREVIEW",
                    "path": path,
                    "workspace": ws,
                    "requiresRuntime": True,
                    "hint": (
                        "mutate.preview needs a live OUMV runtime implementing oumv/previewEdit "
                        "(wire 1.6.0+). Only whole-file replacement previews work offline."
                    ),
                }
                if symbol:
                    offline["error"] = "UNSUPPORTED_OFFLINE"
                    offline["detail"] = "symbol-level preview needs the runtime's AST; nothing was computed or written"
                    return offline
                if replacement is None:
                    offline["error"] = "VALIDATION_FAILED"
                    offline["detail"] = "offline preview requires 'replacement' (whole-file content)"
                    return offline
                abs_path = os.path.normpath(os.path.join(ws, path))
                if not is_within(ws, abs_path) or cls._is_sensitive_path(ws, abs_path):
                    return {"mode": "OFFLINE_FULL_FILE_PREVIEW", "error": "SECURITY_VIOLATION", "detail": f"Sensitive or out-of-workspace path blocked: {path}"}
                current = ""
                if os.path.isfile(abs_path):
                    with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                        current = f.read()
                import difflib
                diff_lines = list(difflib.unified_diff(
                    current.splitlines(keepends=True),
                    (replacement or "").splitlines(keepends=True),
                    fromfile=f"a/{path}", tofile=f"b/{path}",
                ))
                offline["diff"] = "".join(diff_lines)
                offline["unchanged"] = current == (replacement or "")
                offline["currentVersion"] = cls._hash_version(abs_path)
                from tokensafe.syntax_guard import check_syntax
                offline["syntaxCheck"] = check_syntax(abs_path, replacement)
                return offline
            raise

    @classmethod
    @_tracks_request
    def build(cls, command: Optional[str] = None, target: Optional[str] = None,
              timeout_ms: Optional[int] = None, runtime: str = "auto", workspace_dir: Optional[str] = None) -> Any:
        """Proxies `oumv/build` to a live runtime; no fabricated offline diagnostics.

        §14.3 is an optional extension: a runtime that does not implement it
        answers -32601, and without a live runtime the honest answer is that the
        gateway cannot run the application's own build — not a guessed verdict.
        """
        cls.mark_oumv_used(workspace_dir)
        # Build runs the application's own commands: policy applies.
        cls._enforce_write_policy(workspace_dir, "build")
        params: Dict[str, Any] = {}
        if command:
            params["command"] = command
        if target:
            params["target"] = target
        if timeout_ms:
            params["timeoutMs"] = int(timeout_ms)
        try:
            url = cls._resolve_client_url(runtime=runtime, target=target, workspace_dir=workspace_dir)
            # The caller's budget plus a margin for the runtime to report; a fixed
            # 3 s cut every real build and reported it as "runtime unreachable".
            http_timeout = (
                min(int(timeout_ms) / 1000.0 + 5.0, _RPC_MAX_TIMEOUT) if timeout_ms else None
            )
            res = cls._rpc_call(url, "oumv/build", params, timeout=http_timeout)
            if isinstance(res, dict) and "evidence" not in res:
                res["evidence"] = {"provenance": "runtime", "confidence": "confirmed", "sourceAdapter": "live-devserver"}
            return res
        except OUMVRpcError as e:
            if not _is_method_missing(e):
                raise
            raise OUMVUnsupportedMethodError(str(e), code=e.code)
        except RuntimeError as e:
            # A plain RuntimeError here means no runtime is reachable: the honest
            # answer is a skip with a reason, never a fabricated verdict.
            if any(hint in str(e).lower() for hint in _UNSUPPORTED_HINTS):
                raise
            return {
                "status": "skipped",
                "command": command or "none",
                "diagnostics": [],
                "skipReason": (
                    "oumv/build needs a live OUMV runtime implementing §14.3; "
                    "no DevServer is reachable in this workspace"
                ),
                "requiresRuntime": True,
                "hint": "start 'tokensafe dev' (or the app's OUMV adapter) and retry; or run the build/test command yourself",
            }
