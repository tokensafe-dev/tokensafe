"""OUMV runtime descriptor validation, trust, staleness, and backup pruning mixin."""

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
)

if TYPE_CHECKING:
    from tokensafe.oumv._types import _OUMVGatewayHost as _OUMVMixinBase
else:
    _OUMVMixinBase = object


class _OUMVDescriptorsMixin(_OUMVMixinBase):
    """OUMV runtime descriptor validation, trust, staleness, and backup pruning mixin."""

    @staticmethod
    def _is_sensitive_path(ws: str, abs_path: str) -> bool:
        """True for credentials, keys, and VCS internals blocked by SPEC §12."""
        try:
            rel = os.path.relpath(os.path.realpath(abs_path), os.path.realpath(ws)).replace("\\", "/")
        except Exception:
            rel = abs_path.replace("\\", "/")
        parts = [p.lower() for p in rel.split("/") if p]
        base = parts[-1] if parts else ""
        if ".git" in parts:
            return True
        for idx in range(len(parts) - 1):
            if parts[idx] == ".tokensafe" and parts[idx + 1] == "keys":
                return True
        if base in (".npmrc", ".pypirc", ".netrc", "credentials.json", "service_account.json", "secrets.json", "secrets.yaml", "secrets.yml"):
            return True
        if base == ".env" or base.startswith(".env."):
            if base not in (".env.example", ".env.sample", ".env.template"):
                return True
        if base.startswith(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")):
            return True
        if base.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")):
            return True
        return False

    @staticmethod
    def global_runtime_file(workspace_dir: str) -> str:
        """Zero-footprint global runtime descriptor path outside the target repo."""
        # oumv_home.ws_id / tokensafe_home key policy, backups and tokens the same way.
        canonical = os.path.realpath(os.path.abspath(workspace_dir))
        ws_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        tokensafe_home = os.environ.get("TOKENSAFE_HOME") or os.path.expanduser("~/.tokensafe")
        return os.path.join(tokensafe_home, "runtimes", f"{ws_id}.json")

    @staticmethod
    def _pid_is_alive(pid: Any) -> bool:
        """§9.2 liveness: a descriptor whose writer process is gone is stale.

        POSIX only — Windows has no signal-0 probe, so there the mtime/heartbeat
        age check (``_DESCRIPTOR_MAX_AGE_SEC``) remains the liveness signal.
        """
        try:
            value = int(pid)
        except (TypeError, ValueError):
            return True
        if value <= 0 or value == os.getpid():
            return True
        if os.name != "posix":
            return True
        try:
            os.kill(value, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True

    @staticmethod
    def _descriptor_workspace_root(data: Dict[str, Any]) -> str:
        recorded = (
            data.get("workspaceRoot")
            or (data.get("frontend") or {}).get("workspaceRoot")
            or (data.get("backend") or {}).get("workspaceRoot")
            or data.get("workspace")
        )
        return str(recorded or "")

    @classmethod
    def _child_runtime_files(cls, workspace_dir: str) -> List[str]:
        """Descriptors for nested apps inside a monorepo or multi-repo container root."""
        try:
            from tokensafe.paths import is_plugin_or_system_dir, is_project_root
            root = os.path.realpath(os.path.abspath(workspace_dir))
            home = os.path.realpath(os.path.expanduser("~"))
            if os.path.dirname(root) == root or root == home or is_plugin_or_system_dir(root):
                return []
            root_is_project = is_project_root(root)
            runtimes = os.path.dirname(cls.global_runtime_file(root))
            if not os.path.isdir(runtimes):
                return []
            out: List[str] = []
            for name in os.listdir(runtimes):
                if not name.endswith(".json"):
                    continue
                path = os.path.join(runtimes, name)
                try:
                    with open(path, "r", encoding="utf-8") as handle:
                        data = json.load(handle)
                    recorded = cls._descriptor_workspace_root(data if isinstance(data, dict) else {})
                    if not recorded:
                        continue
                    recorded_real = os.path.realpath(os.path.abspath(recorded))
                    if recorded_real == root:
                        continue
                    if root_is_project:
                        if os.path.commonpath([root, recorded_real]) == root:
                            out.append(path)
                    elif os.path.dirname(recorded_real) == root and is_project_root(recorded_real):
                        out.append(path)
                except Exception as _ts_exc:
                    _ts_record_swallowed('oumv_gateway', _ts_exc)
                    continue
            return out
        except Exception:
            return []

    @staticmethod
    def _descriptor_path_is_trusted(path: str, workspace_dir: Optional[str] = None) -> bool:
        """Only the global registry is trusted; a repo-local descriptor is not.

        A descriptor committed to the repository is data from the repo: it could
        name another project's runtime (or another host, or another workspace's
        token) and the gateway would adopt it. The global entry lives outside the
        repo, is written 0600, and must record this workspace root, so adopting it
        cannot redirect the gateway or hand it a token it never issued.
        """
        try:
            canonical = os.path.realpath(os.path.abspath(path))
            tokensafe_home = os.environ.get("TOKENSAFE_HOME") or os.path.expanduser("~/.tokensafe")
            runtimes_dir = os.path.realpath(os.path.join(tokensafe_home, "runtimes"))
            if os.path.dirname(canonical) != runtimes_dir:
                return False
            if os.name == "posix" and (os.stat(canonical).st_mode & 0o077):
                return False  # group/world-readable: the descriptor carries a token
            with open(canonical, "r", encoding="utf-8") as f:
                data = json.load(f)
            # §9.2 liveness (revision v1.36): a crashed run must not pin clients to
            # a dead endpoint, and its token must not be read from a corpse.
            pids = [
                p for p in (
                    data.get("pid"),
                    (data.get("frontend") or {}).get("pid") if isinstance(data.get("frontend"), dict) else None,
                    (data.get("backend") or {}).get("pid") if isinstance(data.get("backend"), dict) else None,
                )
                if p is not None
            ]
            if pids and not any(_OUMVDescriptorsMixin._pid_is_alive(p) for p in pids):
                return False
            recorded = (
                data.get("workspaceRoot")
                or (data.get("frontend") or {}).get("workspaceRoot")
                or (data.get("backend") or {}).get("workspaceRoot")
                or data.get("workspace")
            )
            if not recorded:
                return False
            recorded_real = os.path.realpath(os.path.abspath(str(recorded)))
            if workspace_dir and recorded_real != os.path.realpath(os.path.abspath(workspace_dir)):
                return False  # entry under this key describes another root: stale reuse
            from tokensafe.paths import is_transient_dir
            if is_transient_dir(recorded_real) and not os.path.isdir(recorded_real):
                return False
            return True
        except Exception:
            return False

    @staticmethod
    def _record_stale(st: Dict[str, Any], kind: Any, url: Any, reason: str) -> None:
        """Collects a descriptor that must not be adopted, with the reason."""
        st.setdefault("stale", []).append({"kind": kind, "url": url, "reason": reason})

    @classmethod
    def _check_workspace_runtime_files(cls, workspace_dir: str, st: Optional[Dict[str, Any]] = None):
        st = st if st is not None else cls._state_for(workspace_dir)
        # Only the global registry is adopted; a repo-local descriptor is reported
        # as untrusted instead of being read (a clone must not be able to redirect
        # calls or hand over another workspace's token).
        for repo_descriptor in (
            os.path.join(workspace_dir, ".oumv", "runtime.json"),
            os.path.join(workspace_dir, ".tokensafe", "runtime.json"),
        ):
            if os.path.isfile(repo_descriptor):
                cls._record_stale(
                    st, None, None,
                    f"{os.path.basename(os.path.dirname(repo_descriptor))}/runtime.json is repo-local "
                    "and is not trusted",
                )
        global_path = cls.global_runtime_file(workspace_dir)
        lock_paths: List[str] = []
        if os.path.isfile(global_path):
            if cls._descriptor_path_is_trusted(global_path, workspace_dir):
                lock_paths = [global_path]
            else:
                try:
                    with open(global_path, "r", encoding="utf-8") as f:
                        json.load(f)
                    cls._record_stale(
                        st, None, None,
                        "global runtime descriptor is not trusted (mode or workspace root)",
                    )
                except Exception as exc:
                    cls._record_stale(st, None, None, f"runtime.json is unreadable: {exc}")
        # Also pick up monorepo child descriptors even when the root descriptor
        # exists (e.g. root holds backend while frontend lives in packages/web).
        for child in cls._child_runtime_files(workspace_dir):
            if child in lock_paths:
                continue
            try:
                with open(child, "r", encoding="utf-8") as f:
                    child_data = json.load(f)
                child_root = cls._descriptor_workspace_root(child_data if isinstance(child_data, dict) else {})
                if child_root and cls._descriptor_path_is_trusted(child, child_root):
                    lock_paths.append(child)
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)
                continue
        now = time.time()
        for lp in lock_paths:
            if not os.path.isfile(lp):
                continue
            try:
                # §9.2: a reader treats a descriptor without a live handshake as
                # stale, and an old one is stale by age even if a port answers.
                if now - os.path.getmtime(lp) > cls._DESCRIPTOR_MAX_AGE_SEC:
                    cls._record_stale(st, None, None, f"{os.path.basename(lp)} is older than 12 h (stale dev server)")
                    continue
                with open(lp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    raise ValueError("descriptor root is not an object")
            except Exception as exc:
                # A corrupt registry must be reported, never silently trusted.
                cls._record_stale(st, None, None, f"{os.path.basename(lp)} is unreadable: {exc}")
                continue
            raw_services = data.get("services")
            if isinstance(raw_services, (list, dict)):
                iter_svcs = raw_services if isinstance(raw_services, list) else [dict(v, name=k) for k, v in raw_services.items() if isinstance(v, dict)]
                for svc_item in iter_svcs:
                    if not isinstance(svc_item, dict):
                        continue
                    s_name = str(svc_item.get("name") or "").strip()
                    s_url = str(svc_item.get("url") or "").strip()
                    if s_name and s_url:
                        st.setdefault("services", {})[s_name] = {
                            "name": s_name,
                            "role": str(svc_item.get("role") or "backend"),
                            "url": s_url,
                            "authToken": svc_item.get("authToken") or svc_item.get("sessionToken"),
                            "source": "descriptor",
                            "workspaceRoot": str(svc_item.get("workspaceRoot") or data.get("workspaceRoot") or workspace_dir),
                        }
            for kind, slot, default_name in (
                ("frontend", "fe", "tokensafe-ui"),
                ("backend", "be", "tokensafe-backend"),
            ):
                info = data.get(kind)
                if not isinstance(info, dict) or not info.get("url"):
                    continue
                url = str(info["url"])
                if not _is_loopback_url(url) and not _remote_runtimes_allowed():
                    # A descriptor committed to a repo could otherwise point the
                    # gateway (edits, session token, observe answers) at any host.
                    cls._record_stale(st, kind, url, "descriptor points at a non-loopback host (refused)")
                    continue
                # Adapters that never write their token into the descriptor (PHP;
                # Node given only the env token) were launched by TokenSafe with a
                # token it recorded outside the repo.
                token = (
                    info.get("auth_token") or info.get("authToken")
                    or info.get("session_token") or info.get("sessionToken")
                    or oumv_home.read_session_token(workspace_dir, kind)
                )
                handshake = cls._handshake(url, token)
                if handshake is None:
                    cls._record_stale(st, kind, url, "descriptor present but no live OUMV handshake")
                    continue
                entry = {
                    "kind": kind,
                    "name": info.get("name", default_name),
                    "version": info.get("version", "1.0.0"),
                    "url": url,
                    "sessionToken": token,
                    # Wire 1.11.0 canonical name; the legacy key stays for one MINOR.
                    "authToken": token,
                    "healthy": True,
                    "source": "descriptor",
                    "capabilities": cls._caps_from_handshake(handshake),
                }
                if kind == "backend" and info.get("frontend"):
                    # Spec §7.4: the descriptor names its browser bridge, so
                    # discovery knows client components are reachable.
                    entry["bridge"] = info.get("frontend")
                st[slot] = entry
        return st

    @classmethod
    def prune_stale_descriptors(cls, workspace_dir: Optional[str] = None) -> List[str]:
        """Removes this workspace's descriptors that have no live runtime.

        Explicit `tokensafe oumv doctor --prune` only: a reader never deletes a
        file on its own (it could race a writer that is just starting up).
        """
        ws = workspace_dir or get_active_workspace_via_facade() or safe_getcwd()
        removed: List[str] = []
        for path in (
            cls.global_runtime_file(ws),
            os.path.join(ws, ".tokensafe", "runtime.json"),
            os.path.join(ws, ".oumv", "runtime.json"),
        ):
            if not os.path.isfile(path):
                continue
            try:
                if time.time() - os.path.getmtime(path) > cls._DESCRIPTOR_MAX_AGE_SEC:
                    os.unlink(path)
                    removed.append(path)
                    continue
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    raise ValueError("descriptor root is not an object")
            except Exception:
                os.unlink(path)
                removed.append(path)
                continue
            live = False
            for key in ("frontend", "backend"):
                info = data.get(key)
                if info and info.get("url") and cls._runtime_is_reachable(
                    info["url"], info.get("authToken") or info.get("sessionToken")
                ):
                    live = True
            if not live:
                os.unlink(path)
                removed.append(path)
        return removed

    @classmethod
    def prune_backups(cls, workspace_dir: str, *, keep_per_file: int = 20,
                      max_age_days: int = 30) -> List[str]:
        """Bounds ``TOKENSAFE_HOME/backups/<ws_id>``: the newest ``keep_per_file``
        per source file and nothing older than ``max_age_days``. Best-effort by
        design — a retention failure must never fail the mutation that
        triggered it."""
        directory = oumv_home.backup_dir(workspace_dir)
        if not os.path.isdir(directory):
            return []
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return []
        groups: Dict[str, List[Any]] = {}
        for entry in entries:
            if not entry.is_file() or not entry.name.endswith(".bak"):
                continue
            stem = entry.name.split("_", 1)[1] if "_" in entry.name else entry.name
            groups.setdefault(stem, []).append(entry)
        now = time.time()
        removed: List[str] = []
        for backups in groups.values():
            backups.sort(key=lambda item: item.stat().st_mtime, reverse=True)
            for index, entry in enumerate(backups):
                try:
                    age_days = (now - entry.stat().st_mtime) / 86400
                except OSError:
                    continue
                if index >= keep_per_file or age_days > max_age_days:
                    try:
                        os.unlink(entry.path)
                        removed.append(entry.path)
                    except OSError:
                        pass
        return removed
