"""
Universal OUMV (Observe, Understand, Mutate, Verify) Runtime Gateway for TokenSafe.
Connects AI coding agents to live Frontend (tokensafe-ui, Vite, React) and Backend
(FastAPI, Go, Node.js) DevServers via UARP JSON-RPC 2.0.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import json
import time
import re
import socket
import atexit
import hashlib
import difflib
import http.client
import ipaddress
import itertools
import functools
import threading
import uuid
import urllib.request
import urllib.error
import urllib.parse
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, Any, Optional, Tuple, List, Sequence, Set
from tokensafe.paths import get_active_workspace, safe_getcwd
from tokensafe.win_paths import is_within
from tokensafe import oumv_home
from tokensafe.file_kinds import contains_async_work_markers, is_background_job_path


from tokensafe.oumv_transport import (
    _LOCALE_PATH_RE,
    _is_english_locale,
    _is_low_signal_index_path,
    OUMVRpcError,
    OUMVUnsupportedMethodError,
    _ASYNC_SCOPE_NOTE,
    _CLIENT_MIN_VERSION,
    _CLIENT_PROTOCOL_VERSION,
    _DEFAULT_RPC_OPENER,
    _KEEP_ALIVE_POOL,
    _KeepAlivePool,
    _LOOPBACK_NAMES,
    _NoRedirect,
    _RPC_DEFAULT_TIMEOUT,
    _RPC_MAX_REPLY_BYTES,
    _RPC_MAX_TIMEOUT,
    _RPC_OPENER,
    _RPC_TIMEOUTS,
    _UNSUPPORTED_HINTS,
    _dedupe_fts_rows,
    _is_loopback_url,
    _is_method_missing,
    _remote_runtimes_allowed,
    _wire_at_least,
)

# Unique JSON-RPC ids per process: every call used to send id 1.
_RPC_IDS = itertools.count(1)

# Spec §2.1: every request carries a `requestId` the runtime can be asked to
# cancel. Handshake and cancel itself are control messages and carry none.
_NO_REQUEST_ID_METHODS = frozenset({"oumv/handshake", "oumv/cancel"})

# In-flight registry: {workspace key: {requestId: {"url", "method", "count", "startedAt"}}}
# in insertion order, so cancel(target='last') names the most recent request.
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT: Dict[str, Dict[str, Dict[str, Any]]] = {}

# Per-thread call scope set by @_tracks_request: one tool call runs in one thread.
_CALL_CTX = threading.local()


def _new_request_id() -> str:
    return str(uuid.uuid4())


def _inflight_add(ws_key: str, request_id: str, url: str, method: str) -> None:
    with _INFLIGHT_LOCK:
        per_ws = _INFLIGHT.setdefault(ws_key, {})
        entry = per_ws.pop(request_id, None) or {"count": 0}
        entry.update({"url": url, "method": method, "startedAt": time.time()})
        entry["count"] += 1
        per_ws[request_id] = entry  # re-inserted last: most recent


def _inflight_remove(ws_key: str, request_id: str) -> None:
    with _INFLIGHT_LOCK:
        per_ws = _INFLIGHT.get(ws_key)
        if not per_ws or request_id not in per_ws:
            return
        per_ws[request_id]["count"] -= 1
        if per_ws[request_id]["count"] <= 0:
            del per_ws[request_id]
        if not per_ws:
            _INFLIGHT.pop(ws_key, None)


def _tracks_request(fn):
    """Gives a public gateway call one requestId for all of its runtime RPCs.

    The caller may supply `request_id` (so a parallel call can cancel it);
    otherwise a uuid4 is generated. A result produced by a live runtime echoes
    it as `requestId`. Nested calls (preview's offline retry) reuse the outer
    scope.
    """

    @functools.wraps(fn)
    def wrapper(cls, *args, request_id: Optional[str] = None, **kwargs):
        outer = getattr(_CALL_CTX, "scope", None)
        rid = str(request_id or "").strip()
        if outer is not None and not rid:
            return fn(cls, *args, **kwargs)
        scope = {
            "requestId": rid or _new_request_id(),
            "ws": cls._ws_key(kwargs.get("workspace_dir")),
            "live": False,
        }
        _CALL_CTX.scope = scope
        try:
            res = fn(cls, *args, **kwargs)
        finally:
            _CALL_CTX.scope = outer
        if scope["live"] and isinstance(res, dict):
            res.setdefault("requestId", scope["requestId"])
        return res

    return wrapper


class OUMVGateway:
    """Dispatches OUMV protocol calls to live DevServers with zero-config discovery."""

    # Per-workspace endpoint cache: one process serves several workspace roots
    # (multi-root sessions), so root A's live runtime must never leak into
    # root B's status/observe answer.
    _workspace_states: Dict[str, Dict[str, Any]] = {}
    # The MCP server runs tool calls concurrently: one thread adding a root's
    # state while another iterates every root raised "dictionary changed size
    # during iteration". Inserts and whole-dict walks go through this lock.
    _states_lock = threading.Lock()
    _SCAN_INTERVAL_SEC: float = 5.0
    # Liveness cache for descriptor-derived ports: the bash guard runs per command,
    # so a TCP probe must be memoized instead of blocking every invocation.
    _port_liveness: Dict[Tuple[str, int], Tuple[float, bool]] = {}
    _PORT_TTL_SEC: float = 8.0
    # Handshake memo: the 5 s scan used to open a new runtime session on every
    # pass and never close any. The handshake result carries the sessionId the
    # runtime issued, and later calls reuse it.
    _handshake_cache: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
    _handshake_cache_lock = threading.Lock()
    _HANDSHAKE_TTL_SEC: float = 300.0
    _PORT_PROBE_TIMEOUT: float = 0.05
    # Descriptors left behind by a crashed dev server must not stay authoritative forever.
    _DESCRIPTOR_MAX_AGE_SEC: float = 12 * 3600.0

    @classmethod
    def _is_port_open(cls, host: str, port: int, timeout: Optional[float] = None, use_cache: bool = True) -> bool:
        """Cheap TCP liveness check with a short TTL cache (never raises)."""
        key = (host or "127.0.0.1", int(port))
        now = time.time()
        if use_cache:
            hit = cls._port_liveness.get(key)
            if hit and (now - hit[0]) < cls._PORT_TTL_SEC:
                return hit[1]
        alive = False
        try:
            with socket.create_connection(key, timeout=timeout or cls._PORT_PROBE_TIMEOUT):
                alive = True
        except OSError:
            alive = False
        cls._port_liveness[key] = (now, alive)
        return alive

    @classmethod
    def _is_url_live(cls, url: Optional[str]) -> bool:
        """True when a runtime URL's port accepts connections (port-less URLs are trusted)."""
        if not url:
            return False
        try:
            parsed = urllib.parse.urlparse(url)
            port = parsed.port
        except ValueError:
            return False
        except Exception:
            return True
        if not port:
            return True
        return cls._is_port_open(parsed.hostname or "127.0.0.1", int(port))

    @classmethod
    def _ws_key(cls, workspace_dir: Optional[str] = None) -> str:
        """Canonical per-workspace cache key (realpath'd, never empty)."""
        base = workspace_dir or get_active_workspace() or safe_getcwd()
        return os.path.realpath(os.path.abspath(base))

    @classmethod
    def _state_for(cls, workspace_dir: Optional[str] = None) -> Dict[str, Any]:
        """Per-workspace endpoint state: {"fe", "be", "last_scan"}."""
        key = cls._ws_key(workspace_dir)
        with cls._states_lock:
            st = cls._workspace_states.setdefault(key, {"fe": None, "be": None, "services": {}, "last_scan": 0.0})
            st.setdefault("services", {})
            return st

    @classmethod
    def _states_snapshot(cls) -> List[Tuple[str, Dict[str, Any]]]:
        """(ws key, state) pairs, copied under the lock so callers may iterate."""
        with cls._states_lock:
            return list(cls._workspace_states.items())

    @classmethod
    def _drop_stale_descriptor_endpoints(cls, workspace_dir: Optional[str] = None) -> List[Dict[str, Any]]:
        """Clears descriptor-sourced endpoints whose port no longer listens.

        A descriptor is a hint written by the dev server; after a crash it keeps
        pointing at a dead (or reused) port and every consumer would report CONNECTED.
        Without a workspace_dir, every cached workspace is checked; with one, only
        that root's state is touched (and its drops reported to the caller).
        Returns the dropped entries so callers can explain the downgrade.
        """
        dropped: List[Dict[str, Any]] = []
        if workspace_dir is not None:
            states = [cls._state_for(workspace_dir)]
        elif cls._workspace_states:
            states = [st for _key, st in cls._states_snapshot()]
        else:
            states = [cls._state_for(None)]
        for st in states:
            for slot in ("fe", "be"):
                entry = st.get(slot)
                # Probe-discovered endpoints die too: only descriptor entries used to
                # be checked, so a stopped dev server stayed "connected" for the life
                # of the process and every write failed instead of going offline.
                if entry:
                    url = entry.get("url")
                    if url and not cls._is_url_live(url):
                        dropped.append(entry)
                        st[slot] = None
        return dropped

    @classmethod
    def _disconnect_endpoint(cls, url: Optional[str], token: Optional[str] = None) -> None:
        """Best-effort session close before an endpoint is dropped or the process exits."""
        if not url:
            return
        try:
            handshake = cls._handshake(url, token)
            session_id = (handshake or {}).get("sessionId")
            if isinstance(session_id, str) and session_id:
                cls._rpc_call(url, "oumv/disconnect", {"sessionId": session_id}, timeout=1.0, token=token)
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)

    @classmethod
    def shutdown(cls) -> None:
        """Close every known live runtime session (process-exit hook)."""
        seen = set()
        for _key, st in cls._states_snapshot():
            for slot in ("fe", "be"):
                entry = st.get(slot)
                url = (entry or {}).get("url")
                if not url or url in seen:
                    continue
                seen.add(url)
                if cls._is_url_live(url):
                    cls._disconnect_endpoint(url, entry.get("authToken") or entry.get("sessionToken"))
        _KEEP_ALIVE_POOL.close_all()

    @classmethod
    def _forget_endpoint(cls, url: Optional[str]) -> None:
        """Drops every cached endpoint at `url` (it refused a connection)."""
        if not url:
            return
        cls._disconnect_endpoint(url)
        for _key, st in cls._states_snapshot():
            for slot in ("fe", "be"):
                entry = st.get(slot)
                if entry and entry.get("url") == url:
                    st[slot] = None
        try:
            parsed = urllib.parse.urlparse(url)
            if parsed.port:
                cls._port_liveness.pop((parsed.hostname or "127.0.0.1", int(parsed.port)), None)
        except ValueError:
            pass

    @classmethod
    def get_endpoints(cls, workspace_dir: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Returns (frontend_endpoint, backend_endpoint) for the given workspace root.

        Each root has its own scan timestamp and endpoint pair; a scan performed for
        root A never satisfies root B's discovery.
        """
        st = cls._state_for(workspace_dir)
        now = time.time()
        if now - st["last_scan"] > cls._SCAN_INTERVAL_SEC:
            cls.scan(workspace_dir=workspace_dir)
        elif not st["fe"] and not st["be"]:
            # Negative result cached: without a runtime, every call used to
            # re-probe all 14 well-known URLs. Until the interval passes only
            # the cheap descriptor files are re-read, so a dev server that
            # writes its runtime.json is still picked up at once.
            ws = workspace_dir or get_active_workspace() or safe_getcwd()
            cls._check_workspace_runtime_files(ws, st)
        cls._drop_stale_descriptor_endpoints(workspace_dir)
        return st["fe"], st["be"]

    @classmethod
    def scan(cls, workspace_dir: Optional[str] = None):
        """Scans workspace runtime lockfiles and local ports in parallel."""
        ws = workspace_dir or get_active_workspace() or safe_getcwd()
        st = cls._state_for(ws)
        st["stale"] = []
        st["last_scan"] = time.time()

        # 0. A probe-found endpoint is re-confirmed on every scan: its port may now
        # belong to another checkout's dev server (or to nothing OUMV at all).
        for slot in ("fe", "be"):
            entry = st.get(slot)
            if entry and entry.get("source") != "descriptor":
                handshake = cls._handshake(entry.get("url"), entry.get("authToken") or entry.get("sessionToken"))
                if handshake is None or not cls._probed_runtime_belongs_to(handshake, entry["url"], ws):
                    st[slot] = None

        # 1. Check workspace runtime files (.tokensafe/runtime.json or .oumv/runtime.json)
        cls._check_workspace_runtime_files(ws, st)

        # 2. Parallel candidate probe for remaining missing endpoints
        env_fe = os.environ.get("TOKENSAFE_FRONTEND_URL")
        fe_candidates = [
            *( [env_fe] if env_fe else [] ),
            "http://localhost:5173/__oumv/rpc",
            "http://localhost:5173/__tokensafe_ui/rpc",
            "http://localhost:5173/__agent_dom/rpc",
            "http://localhost:3000/__oumv/rpc",
            "http://localhost:3000/__tokensafe_ui/rpc",
            "http://localhost:4173/__oumv/rpc",
            "http://localhost:5174/__oumv/rpc",
            "http://localhost:8081/__oumv/rpc",
        ]

        env_be = os.environ.get("TOKENSAFE_BACKEND_URL")
        be_candidates = [
            *( [env_be] if env_be else [] ),
            "http://localhost:8080/__oumv/rpc",
            "http://localhost:8000/__oumv/rpc",
            "http://localhost:3000/__oumv/rpc",
            "http://localhost:3001/__oumv/rpc",
            "http://localhost:5000/__oumv/rpc",
            "http://localhost:9000/__oumv/rpc",
            "http://localhost:4000/__oumv/rpc",
        ]

        skip_fe_probe = False
        skip_be_probe = False
        try:
            from tokensafe.retrofit import detect_project_stack_cached
            stack = detect_project_stack_cached(ws)
            has_fe = bool(stack.get("frontend"))
            has_be = bool(stack.get("backend"))
            if st.get("fe") and has_fe and not has_be and not env_be:
                skip_be_probe = True
            if st.get("be") and has_be and not has_fe and not env_fe:
                skip_fe_probe = True
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)

        with ThreadPoolExecutor(max_workers=6) as executor:
            future_fe = executor.submit(cls._probe_candidates, fe_candidates, "frontend", ws) if (not st["fe"] and not skip_fe_probe) else None
            future_be = executor.submit(cls._probe_candidates, be_candidates, "backend", ws) if (not st["be"] and not skip_be_probe) else None

            if future_fe:
                found_fe = future_fe.result()
                if found_fe:
                    st["fe"] = found_fe
            if future_be:
                found_be = future_be.result()
                if found_be:
                    st["be"] = found_be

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
            if os.stat(canonical).st_mode & 0o077:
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
            if pids and not any(OUMVGateway._pid_is_alive(p) for p in pids):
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
        ws = workspace_dir or get_active_workspace() or safe_getcwd()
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

    @staticmethod
    def _caps_from_handshake(res: Dict[str, Any]) -> Dict[str, Any]:
        """Capability summary from a live handshake (never from a descriptor file:
        a descriptor is a hint, the handshake is what the runtime actually serves)."""
        caps = res.get("capabilities") if isinstance(res.get("capabilities"), dict) else {}

        def _sub(name: str) -> Dict[str, Any]:
            val = caps.get(name)
            return val if isinstance(val, dict) else {}

        return {
            "observeLevels": _sub("observe").get("levels"),
            "causality": _sub("understand").get("causality"),
            "occ": _sub("mutate").get("occ"),
            # Spec §8.5 (revision v1.11): a read-only deployment registers no writing
            # method at all, so the answer is -32601 and this flag is the
            # authoritative "do not edit behind its back" signal.
            "readOnly": bool(caps.get("readOnly")),
            # Spec §7.4 (revision v1.12): a browser bridge turns the server runtime
            # into one that can see client components and dispatch DOM actions.
            "bridge": {
                "ephemeralDispatch": bool(_sub("mutate").get("ephemeralDispatch")),
                "surfaceDiff": bool(_sub("verify").get("surfaceDiff")),
            },
            "protocolVersion": res.get("protocolVersion"),
        }

    @classmethod
    def _handshake(cls, url: Optional[str], token: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """The runtime's handshake result, or None when nothing OUMV answers at `url`.

        Memoised per (url, token): a scan every 5 s created a new runtime session
        each time and never closed one, so a long-lived dev server accumulated
        sessions forever. The TTL is well below the default session TTL.
        """
        if not url:
            return None
        key = (url, token or "")
        now = time.time()
        with cls._handshake_cache_lock:
            cached = cls._handshake_cache.get(key)
        if cached and now - cached[0] < cls._HANDSHAKE_TTL_SEC:
            return cached[1]
        try:
            res = cls._rpc_call(url, "oumv/handshake", {"protocolVersion": _CLIENT_PROTOCOL_VERSION, "minVersion": _CLIENT_MIN_VERSION}, token=token)
        except Exception:
            return None
        if isinstance(res, dict) and "runtimeInfo" in res:
            negotiated = res.get("negotiatedVersion")
            if isinstance(negotiated, str) and negotiated and not _wire_at_least(negotiated, _CLIENT_MIN_VERSION):
                return None
            with cls._handshake_cache_lock:
                cls._handshake_cache[key] = (now, res)
            return res
        return None

    @classmethod
    def _send_cancel(cls, url: str, request_id: str, token: Optional[str]) -> None:
        """Best-effort `oumv/cancel` after a local timeout (spec §3).

        Without it the runtime keeps working on a request whose caller has given
        up — a long build or verify used to run to completion unobserved.
        """
        try:
            headers = {"Content-Type": "application/json", "User-Agent": "TokenSafe-Gateway/1.0"}
            if token:
                headers["X-OUMV-Auth-Token"] = token
                headers["X-OUMV-Session-Token"] = token
            params_obj: Dict[str, Any] = {"requestId": request_id}
            with cls._handshake_cache_lock:
                cached = cls._handshake_cache.get((url, token or ""))
            if cached and isinstance(cached[1], dict) and cached[1].get("sessionId"):
                params_obj["sessionId"] = cached[1]["sessionId"]
            payload = json.dumps({
                "jsonrpc": "2.0",
                "id": next(_RPC_IDS),
                "method": "oumv/cancel",
                "params": params_obj,
            }).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with _RPC_OPENER.open(req, timeout=1.0):
                pass
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)

    @classmethod
    def _tcp_open_ports(cls, urls: Sequence[str], timeout: float = 0.05) -> Set[Tuple[str, int]]:
        """Parallel 50ms TCP precheck over deduplicated (host, port) targets."""
        targets: Dict[Tuple[str, int], Tuple[str, int]] = {}
        for url in urls:
            try:
                parsed = urllib.parse.urlparse(str(url or ""))
                if not parsed.port:
                    continue
                hp = ((parsed.hostname or "127.0.0.1"), int(parsed.port))
                targets[hp] = hp
            except ValueError:
                continue
        if not targets:
            return set()
        open_set: Set[Tuple[str, int]] = set()
        with ThreadPoolExecutor(max_workers=min(8, len(targets))) as ex:
            futs = {
                ex.submit(cls._is_port_open, host, port, timeout, False): (host, port)
                for host, port in targets.values()
            }
            for fut in as_completed(futs):
                hp = futs[fut]
                try:
                    if fut.result():
                        open_set.add(hp)
                except Exception as _ts_exc:
                    _ts_record_swallowed('oumv_gateway', _ts_exc)
        return open_set

    @classmethod
    def _probe_candidates(cls, urls: List[str], kind: str, workspace_dir: Optional[str] = None) -> Optional[Dict[str, Any]]:
        # Fast-path filter: only send HTTP handshakes to listening TCP ports
        # when neither _RPC_OPENER nor _handshake/_rpc_call/_rpc_send is monkeypatched in tests.
        unpatched_net = (
            _RPC_OPENER is _DEFAULT_RPC_OPENER
            and cls.__dict__.get("_handshake", _DEFAULT_HANDSHAKE_OBJ) is _DEFAULT_HANDSHAKE_OBJ
            and cls.__dict__.get("_rpc_call", _DEFAULT_RPC_CALL_OBJ) is _DEFAULT_RPC_CALL_OBJ
            and cls.__dict__.get("_rpc_send", _DEFAULT_RPC_SEND_OBJ) is _DEFAULT_RPC_SEND_OBJ
            and os.environ.get("TOKENSAFE_OUMV_SKIP_TCP_PRECHECK") != "1"
        )
        candidate_urls = list(urls)
        if unpatched_net and candidate_urls:
            open_hp = cls._tcp_open_ports(candidate_urls, timeout=cls._PORT_PROBE_TIMEOUT)
            filtered: List[str] = []
            for u in candidate_urls:
                try:
                    p = urllib.parse.urlparse(u)
                    if not p.port or ((p.hostname or "127.0.0.1"), int(p.port)) in open_hp:
                        filtered.append(u)
                except ValueError:
                    continue
            candidate_urls = filtered
            if not candidate_urls:
                return None

        # A runtime TokenSafe spawned for this root answers only with its token.
        token = oumv_home.read_session_token(workspace_dir, kind)
        for url in candidate_urls:
            res = cls._handshake(url, token)
            used_token = token
            if res is None and token and cls._is_url_live(url):
                # A runtime not launched by TokenSafe has its own (or no) token.
                res = cls._handshake(url)
                used_token = None
            if res is None:
                continue
            if workspace_dir is not None and not cls._probed_runtime_belongs_to(res, url, workspace_dir):
                continue
            info = res.get("runtimeInfo") if isinstance(res.get("runtimeInfo"), dict) else {}
            return {
                "kind": kind,
                "name": info.get("name", f"{kind}-runtime"),
                "version": info.get("version", "1.0.0"),
                "url": url,
                "sessionToken": used_token,
            # Wire 1.11.0 canonical name; the legacy key stays for one MINOR.
            "authToken": used_token,
                "healthy": True,
                "source": "probe",
                "capabilities": cls._caps_from_handshake(res),
            }
        return None

    @classmethod
    def _probed_runtime_belongs_to(cls, handshake: Dict[str, Any], url: str, workspace_dir: str) -> bool:
        """Whether a runtime found by a well-known-port probe may serve `workspace_dir`."""
        want = cls._ws_key(workspace_dir)
        info = handshake.get("runtimeInfo") if isinstance(handshake.get("runtimeInfo"), dict) else {}
        reported = None
        for src in (info, handshake):
            for key in ("workspaceRoot", "root", "cwd"):
                val = src.get(key) if isinstance(src, dict) else None
                if isinstance(val, str) and val.strip():
                    reported = val.strip()
                    break
            if reported:
                break
        if reported:
            try:
                return os.path.realpath(os.path.abspath(reported)) == want
            except Exception:
                return False

        want_id = hashlib.sha256(want.encode("utf-8")).hexdigest()[:16]
        reported_id = info.get("workspaceId") or handshake.get("workspaceId")
        if isinstance(reported_id, str) and reported_id.strip():
            return reported_id.strip().lower().startswith(want_id.lower()) or want_id.lower().startswith(reported_id.strip().lower())

        def _host_port(u: Optional[str]) -> Optional[Tuple[str, Optional[int]]]:
            if not u:
                return None
            try:
                p = urllib.parse.urlsplit(str(u))
                host = (p.hostname or "").lower()
                if host in ("127.0.0.1", "::1", "0.0.0.0"):
                    host = "localhost"
                return (host, p.port)
            except ValueError:
                return None

        target_hp = _host_port(url)
        matched_self = False
        for ws_key, st in cls._states_snapshot():
            for slot in ("fe", "be"):
                entry = st.get(slot)
                if not entry:
                    continue
                entry_url = entry.get("url")
                if entry_url == url or (target_hp and _host_port(entry_url) == target_hp):
                    if ws_key == want:
                        matched_self = True
                    else:
                        return False
        if matched_self:
            return True

        # Check persisted global runtime descriptors so one checkout never
        # hijacks a port owned by another checkout's dev server.
        tokensafe_home = os.environ.get("TOKENSAFE_HOME") or os.path.expanduser("~/.tokensafe")
        runtimes_dir = os.path.join(tokensafe_home, "runtimes")
        if target_hp and os.path.isdir(runtimes_dir):
            try:
                for fname in os.listdir(runtimes_dir):
                    if not fname.endswith(".json"):
                        continue
                    fpath = os.path.join(runtimes_dir, fname)
                    try:
                        with open(fpath, "r", encoding="utf-8") as fh:
                            ddata = json.load(fh)
                    except Exception as _ts_exc:
                        _ts_record_swallowed('oumv_gateway', _ts_exc)
                        continue
                    if not isinstance(ddata, dict):
                        continue
                    rec = cls._descriptor_workspace_root(ddata)
                    rec_key = cls._ws_key(rec) if rec else ""
                    for prof in ("frontend", "backend"):
                        purl = (ddata.get(prof) or {}).get("url") if isinstance(ddata.get(prof), dict) else None
                        if _host_port(purl) == target_hp:
                            if rec_key and rec_key != want:
                                return False
                            if rec_key == want and cls._descriptor_path_is_trusted(fpath, want):
                                return True
            except OSError:
                pass

        return str(os.environ.get("TOKENSAFE_OUMV_ALLOW_UNBOUND_PROBE") or "").strip().lower() in ("1", "true", "yes")

    @classmethod
    def _runtime_is_reachable(cls, url: Optional[str], token: Optional[str] = None) -> bool:
        """True when a live OUMV runtime answers a handshake at `url`."""
        return cls._handshake(url, token) is not None

    @classmethod
    def _rpc_call(
        cls,
        endpoint_url: str,
        method: str,
        params: Optional[dict] = None,
        timeout: Optional[float] = None,
        token: Optional[str] = None,
    ) -> Any:
        if timeout is None:
            timeout = _RPC_TIMEOUTS.get(method, _RPC_DEFAULT_TIMEOUT)
        if not _is_loopback_url(endpoint_url) and not _remote_runtimes_allowed():
            raise OUMVRpcError(
                f"refusing non-loopback OUMV runtime {endpoint_url} "
                "(set TOKENSAFE_OUMV_ALLOW_REMOTE=1 to allow)",
                transport="refused",
            )
        params = dict(params or {})
        scope = getattr(_CALL_CTX, "scope", None)
        tracked_id: Optional[str] = None
        if method not in _NO_REQUEST_ID_METHODS:
            tracked_id = str(params.get("requestId") or "").strip() or (
                scope["requestId"] if scope else _new_request_id()
            )
            params["requestId"] = tracked_id
        headers = {"Content-Type": "application/json", "User-Agent": "TokenSafe-Gateway/1.0"}
        # Session tokens live in per-workspace states; a URL identifies its runtime
        # unambiguously, so scan every root's state for a match. A descriptor probe
        # passes the token before the entry is adopted.
        if token is None:
            for _key, st in cls._states_snapshot():
                for slot in ("fe", "be"):
                    entry = st.get(slot)
                    if entry and entry.get("url") == endpoint_url and (entry.get("authToken") or entry.get("sessionToken")):
                        token = entry.get("authToken") or entry["sessionToken"]
                        break
                if token:
                    break

        if token:
            headers["X-OUMV-Auth-Token"] = token
            headers["X-OUMV-Session-Token"] = token

        # Reuse the session the handshake issued instead of opening a new one on
        # every call; the handshake memo makes this the same session for the TTL.
        if method != "oumv/handshake":
            with cls._handshake_cache_lock:
                cached = cls._handshake_cache.get((endpoint_url, token or ""))
            if cached:
                session_id = cached[1].get("sessionId")
                if isinstance(session_id, str) and session_id:
                    params.setdefault("sessionId", session_id)

        def _send_once() -> Any:
            payload_bytes = json.dumps({
                "jsonrpc": "2.0",
                "id": next(_RPC_IDS),
                "method": method,
                "params": params,
            }).encode("utf-8")
            req = urllib.request.Request(
                endpoint_url,
                data=payload_bytes,
                headers=headers,
                method="POST",
            )
            return cls._rpc_send(req, endpoint_url, timeout)

        ws_key = scope["ws"] if scope else "_global"
        if tracked_id:
            _inflight_add(ws_key, tracked_id, endpoint_url, method)
        try:
            try:
                result = _send_once()
            except OUMVRpcError as exc:
                err_reason = str((exc.data or {}).get("reason") or "") if isinstance(exc.data, dict) else ""
                is_session_error = exc.code == -32011 and (
                    err_reason in ("session_required", "session_expired")
                    or (not err_reason and "session" in str(exc).lower())
                )
                if is_session_error and method != "oumv/handshake":
                    with cls._handshake_cache_lock:
                        cls._handshake_cache.pop((endpoint_url, token or ""), None)
                    hs = cls._handshake(endpoint_url, token)
                    if isinstance(hs, dict) and isinstance(hs.get("sessionId"), str):
                        params["sessionId"] = hs["sessionId"]
                        result = _send_once()
                    else:
                        raise
                else:
                    raise
        except OUMVRpcError as exc:
            # A local timeout must tell the runtime to stop: without cancel it
            # kept running a request whose caller had already given up.
            if getattr(exc, "transport", None) == "timeout" and tracked_id:
                cls._send_cancel(endpoint_url, tracked_id, token)
            raise
        finally:
            if tracked_id:
                _inflight_remove(ws_key, tracked_id)
        if tracked_id and scope is not None:
            scope["live"] = True
        return result

    @classmethod
    def _send_raw_post(
        cls,
        endpoint_url: str,
        payload_bytes: bytes,
        headers: Dict[str, str],
        timeout: float,
    ) -> Any:
        """Send JSON-RPC POST via Keep-Alive pool (or patched _RPC_OPENER)."""
        from tokensafe.call_context import check_cancelled
        check_cancelled()

        if _RPC_OPENER is not _DEFAULT_RPC_OPENER:
            req = urllib.request.Request(
                endpoint_url, data=payload_bytes, headers=headers, method="POST"
            )
            with _RPC_OPENER.open(req, timeout=timeout) as resp:
                body = resp.read(_RPC_MAX_REPLY_BYTES + 1)
                if len(body) > _RPC_MAX_REPLY_BYTES:
                    raise OUMVRpcError(f"reply from {endpoint_url} exceeds {_RPC_MAX_REPLY_BYTES} bytes")
                return json.loads(body.decode("utf-8"))

        parsed = urllib.parse.urlparse(endpoint_url)
        scheme = parsed.scheme or "http"
        netloc = parsed.netloc
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        for attempt in range(2):
            conn, reused = _KEEP_ALIVE_POOL.acquire(scheme, netloc, timeout)
            try:
                conn.request("POST", path, body=payload_bytes, headers=headers)
                resp = conn.getresponse()
                body = resp.read(_RPC_MAX_REPLY_BYTES + 1)
                status = resp.status
                if len(body) > _RPC_MAX_REPLY_BYTES:
                    try:
                        conn.close()
                    except Exception as _ts_exc:
                        _ts_record_swallowed('oumv_gateway', _ts_exc)
                    raise OUMVRpcError(f"reply from {endpoint_url} exceeds {_RPC_MAX_REPLY_BYTES} bytes")
                conn_hdr = (resp.getheader("Connection") or "").lower()
                will_close = conn_hdr == "close" or (resp.version < 11 and conn_hdr != "keep-alive")
                if will_close:
                    try:
                        conn.close()
                    except Exception as _ts_exc:
                        _ts_record_swallowed('oumv_gateway', _ts_exc)
                else:
                    _KEEP_ALIVE_POOL.release(scheme, netloc, conn)
                if status >= 400:
                    raw_text = body.decode("utf-8", "replace")
                    code = None
                    msg = raw_text.strip() or f"HTTP {status}"
                    try:
                        err = json.loads(raw_text).get("error")
                        if isinstance(err, dict):
                            code = err.get("code")
                            msg = err.get("message") or msg
                        elif isinstance(err, str):
                            msg = err
                    except Exception as _ts_exc:
                        _ts_record_swallowed('oumv_gateway', _ts_exc)
                    raise OUMVRpcError(f"JSON-RPC error ({code}) from {endpoint_url}: {msg}", code=code)
                return json.loads(body.decode("utf-8"))
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
                try:
                    conn.close()
                except Exception as _ts_exc:
                    _ts_record_swallowed('oumv_gateway', _ts_exc)
                if reused and attempt == 0:
                    continue
                raise
            except Exception:
                try:
                    conn.close()
                except Exception as _ts_exc:
                    _ts_record_swallowed('oumv_gateway', _ts_exc)
                raise

    @classmethod
    def _rpc_send(cls, req: urllib.request.Request, endpoint_url: str, timeout: float) -> Any:
        try:
            headers = dict(req.header_items())
            payload_bytes = req.data if isinstance(req.data, (bytes, bytearray)) else b""
            data = cls._send_raw_post(endpoint_url, payload_bytes, headers, timeout)
            if not isinstance(data, dict):
                raise OUMVRpcError(f"non-JSON-RPC reply from {endpoint_url}")
            if "error" in data and data["error"]:
                err = data["error"]
                if isinstance(err, dict):
                    code = err.get("code")
                    msg = err.get("message") or str(err)
                    raise OUMVRpcError(
                        f"JSON-RPC error ({code}) from {endpoint_url}: {msg}",
                        code=code,
                        data=err.get("data") if isinstance(err.get("data"), dict) else None,
                    )
                raise OUMVRpcError(f"JSON-RPC error from {endpoint_url}: {err}")
            return data.get("result")
        except OUMVRpcError:
            raise
        except urllib.error.HTTPError as exc:
            # Some bridges answer an unsupported method with HTTP 400 instead of a
            # JSON-RPC envelope. Treat that as a protocol error (RuntimeError) so
            # callers can fall back to offline operation instead of crashing on OSError.
            code, msg = cls._http_error_detail(exc)
            raise OUMVRpcError(f"JSON-RPC error ({code}) from {endpoint_url}: {msg}", code=code) from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (ConnectionRefusedError, socket.gaierror)):
                raise OUMVRpcError(f"runtime unreachable at {endpoint_url}: {reason}", transport="refused") from exc
            kind = "timeout" if isinstance(reason, (TimeoutError, socket.timeout)) else "lost"
            raise OUMVRpcError(f"runtime unreachable at {endpoint_url}: {reason}", transport=kind) from exc
        except ValueError as exc:
            raise OUMVRpcError(f"non-JSON reply from {endpoint_url}: {exc}") from exc
        except (TimeoutError, socket.timeout) as exc:
            raise OUMVRpcError(
                f"runtime timed out at {endpoint_url} after {timeout:g}s: {exc}", transport="timeout"
            ) from exc
        except ConnectionRefusedError as exc:
            raise OUMVRpcError(f"runtime unreachable at {endpoint_url}: {exc}", transport="refused") from exc
        except OSError as exc:
            raise OUMVRpcError(f"runtime connection lost at {endpoint_url}: {exc}", transport="lost") from exc

    @staticmethod
    def _http_error_detail(exc: urllib.error.HTTPError) -> Tuple[Optional[int], str]:
        """Extracts (JSON-RPC code, message) from an HTTP error body (read once)."""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:
            return None, str(exc)
        try:
            err = json.loads(raw).get("error")
            if isinstance(err, dict):
                return err.get("code"), err.get("message") or raw.strip() or str(exc)
            if isinstance(err, str):
                return None, err
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)
        return None, raw.strip() or str(exc)

    @classmethod
    def register_service(
        cls,
        name: str,
        url: str,
        role: str = "backend",
        workspace_dir: Optional[str] = None,
        auth_token: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Registers a named service in the multi-service OUMV registry (TS-INT-01)."""
        svc_name = str(name or "").strip()
        if not svc_name or not url:
            raise ValueError("service name and url are required")
        st = cls._state_for(workspace_dir)
        entry: Dict[str, Any] = {
            "name": svc_name,
            "role": role,
            "url": url,
            "source": "registered",
            "workspaceRoot": cls._ws_key(workspace_dir),
        }
        if auth_token:
            entry["authToken"] = auth_token
        if meta:
            entry["meta"] = dict(meta)
        st.setdefault("services", {})[svc_name] = entry
        if role == "frontend" and not st.get("fe"):
            st["fe"] = entry
        elif role == "backend" and not st.get("be"):
            st["be"] = entry
        return entry

    @classmethod
    def list_services(cls, workspace_dir: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        """Returns all known named services (fe, be, descriptor services[], env TOKENSAFE_SERVICES)."""
        st = cls._state_for(workspace_dir)
        svcs: Dict[str, Dict[str, Any]] = dict(st.get("services") or {})
        if st.get("fe"):
            svcs.setdefault(str(st["fe"].get("name") or "frontend"), st["fe"])
        if st.get("be"):
            svcs.setdefault(str(st["be"].get("name") or "backend"), st["be"])
        raw_env = os.environ.get("TOKENSAFE_SERVICES", "").strip()
        if raw_env:
            if raw_env.startswith("[") or raw_env.startswith("{"):
                try:
                    parsed = json.loads(raw_env)
                    items = parsed.items() if isinstance(parsed, dict) else [(x.get("name"), x) for x in parsed if isinstance(x, dict)]
                    for k, v in items:
                        if not k:
                            continue
                        if isinstance(v, str):
                            svcs.setdefault(str(k), {"name": str(k), "role": "backend", "url": v, "source": "env"})
                        elif isinstance(v, dict) and v.get("url"):
                            svcs.setdefault(str(k), {"name": str(k), "role": str(v.get("role") or "backend"), "url": str(v["url"]), "source": "env"})
                except ValueError:
                    pass
            else:
                for part in raw_env.split(","):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        k, v = k.strip(), v.strip()
                        if k and v:
                            svcs.setdefault(k, {"name": k, "role": "backend", "url": v, "source": "env"})
        return svcs

    @classmethod
    def get_service(cls, name: str, workspace_dir: Optional[str] = None) -> Optional[Dict[str, Any]]:
        return cls.list_services(workspace_dir=workspace_dir).get(name)

    @classmethod
    def _resolve_client_url(cls, runtime: str = "auto", target: Optional[str] = None, workspace_dir: Optional[str] = None) -> str:
        fe, be = cls.get_endpoints(workspace_dir=workspace_dir)

        if runtime and runtime.startswith("service:"):
            svc_name = runtime.split(":", 1)[1].strip()
            svc = cls.get_service(svc_name, workspace_dir=workspace_dir)
            if not svc or not svc.get("url"):
                raise RuntimeError(f"Named OUMV service '{svc_name}' not found in registry")
            return svc["url"]
        if runtime == "frontend":
            if not fe:
                raise RuntimeError("No active frontend runtime detected on ports 5173/3000")
            return fe["url"]
        elif runtime == "backend":
            if not be:
                raise RuntimeError("No active backend runtime detected on ports 8080/8000")
            return be["url"]

        # Auto detection based on target
        if target:
            try:
                from tokensafe.retrofit import OUMVProjectContext
                # The call's own root: the active workspace may be another repo.
                ctx = OUMVProjectContext.get_for_workspace(workspace_dir)
                detected_rt = ctx.resolve_target_runtime(target)
                if detected_rt == "backend" and be:
                    return be["url"]
                elif detected_rt == "frontend" and fe:
                    return fe["url"]
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)

            # Frontend files first: an absolute `/…/App.tsx` starts with "/" too.
            if target.endswith((".tsx", ".jsx", ".vue", ".svelte")) and fe:
                return fe["url"]
            # Backend hints: HTTP method prefixes, API paths, SQL, handlers
            if any(target.startswith(m) for m in ["GET ", "POST ", "PUT ", "DELETE ", "PATCH "]) or "/api/" in target or target.startswith("/"):
                if be:
                    return be["url"]
            # Frontend hints: DOM selectors (#, .), components (<, JSX, Tab)
            if any(target.startswith(c) for c in ["#", ".", "[", "button", "input"]) or target.startswith("<"):
                if fe:
                    return fe["url"]

        # Default fallback: backend if exists else frontend
        if be:
            return be["url"]
        if fe:
            return fe["url"]
        raise RuntimeError("No live OUMV runtime (Frontend or Backend) detected in workspace.")

    @classmethod
    def _runtime_marker_path(cls, workspace_dir: Optional[str] = None) -> str:
        from tokensafe.paths import resolve_data_dir
        ws = os.path.realpath(os.path.abspath(workspace_dir or get_active_workspace()))
        ws_id = hashlib.sha256(ws.encode("utf-8")).hexdigest()[:16]
        return os.path.join(resolve_data_dir(), f".oumv_used_{ws_id}")

    @classmethod
    def mark_oumv_used(cls, workspace_dir: Optional[str] = None) -> None:
        try:
            marker = cls._runtime_marker_path(workspace_dir)
            os.makedirs(os.path.dirname(marker), exist_ok=True)
            with open(marker, "w", encoding="utf-8") as f:
                f.write(str(time.time()))
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)

    @classmethod
    def was_recently_used(cls, workspace_dir: Optional[str] = None, max_age_sec: float = 1800.0) -> bool:
        try:
            marker = cls._runtime_marker_path(workspace_dir)
            if not os.path.isfile(marker):
                return False
            return (time.time() - os.path.getmtime(marker)) < max_age_sec
        except Exception:
            return False

    @classmethod
    def get_live_ports(cls, workspace_dir: Optional[str] = None) -> List[int]:
        """Ports from OUMV runtime descriptors that are fresh AND actually listening.

        Guards that hard-block raw curl rely on this list, so a descriptor left behind
        by a crashed dev server (or a port later reused by another process) must not
        count as a live runtime.
        """
        ws = workspace_dir or get_active_workspace()
        now = time.time()
        ports: List[int] = []
        allow_remote = _remote_runtimes_allowed()
        candidates: List[Tuple[str, str]] = [
            (cls.global_runtime_file(ws), ws),
            (os.path.join(ws, ".tokensafe", "runtime.json"), ws),
            (os.path.join(ws, ".oumv", "runtime.json"), ws),
        ]
        for child in cls._child_runtime_files(ws):
            try:
                with open(child, "r", encoding="utf-8") as cf:
                    cdata = json.load(cf)
                croot = cls._descriptor_workspace_root(cdata if isinstance(cdata, dict) else {})
                if croot:
                    candidates.append((child, croot))
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)
        seen_paths: set = set()
        for lp, trust_root in candidates:
            if lp in seen_paths or not os.path.isfile(lp) or not cls._descriptor_path_is_trusted(lp, trust_root):
                continue
            seen_paths.add(lp)
            try:
                if (now - os.path.getmtime(lp)) > cls._DESCRIPTOR_MAX_AGE_SEC:
                    continue
                with open(lp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for sec in ("frontend", "backend"):
                    url = (data.get(sec) or {}).get("url")
                    if not url or (not allow_remote and not _is_loopback_url(url)):
                        continue
                    parsed = urllib.parse.urlparse(url)
                    if not parsed.port:
                        continue
                    port = int(parsed.port)
                    if port in ports:
                        continue
                    if cls._is_port_open(parsed.hostname or "127.0.0.1", port):
                        ports.append(port)
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)
        return ports

    # 1. Tool: oumv_status
    @classmethod
    def status(cls, workspace_dir: Optional[str] = None, warm_graph: bool = True,
               verbose: bool = False, mark_used: bool = True) -> Dict[str, Any]:
        # Session-start hooks call status() to render the live line; that is not
        # a code read/edit, so it must not silence the one-shot read/edit
        # advisory for the next 30 minutes (mark_used=False). An agent-initiated
        # oumv status keeps marking.
        if mark_used:
            cls.mark_oumv_used(workspace_dir)
        ws = workspace_dir or get_active_workspace() or safe_getcwd()
        # A container ("folder of repos") is not a project: warming its graph
        # would crawl every child repo at once, and the first commit is never the
        # container. Report the child verdicts instead (see `repos` below).
        container = False
        if ws:
            try:
                from tokensafe.paths import is_project_root
                container = not is_project_root(ws)
            except Exception:
                container = False
        cls.scan(workspace_dir=ws)
        # A descriptor whose port is closed must not be reported as a live runtime.
        dropped = cls._drop_stale_descriptor_endpoints(ws)
        st = cls._state_for(ws)
        fe, be = st["fe"], st["be"]

        # Out-of-the-box stack detection
        stack_info = {}
        from tokensafe.stack_summary import compact_detected_stack
        try:
            from tokensafe.retrofit import detect_project_stack_cached
            stack_info = detect_project_stack_cached(ws)
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)

        fe_stack = stack_info.get("frontend") or {}
        be_stack = stack_info.get("backend") or {}
        fe_detected, be_detected = bool(fe_stack), bool(be_stack)

        def _role_block(connected: Optional[Dict[str, Any]], stack: Dict[str, Any]) -> Dict[str, Any]:
            if connected:
                _secret_keys = ("sessionToken", "authToken", "session_token", "auth_token")
                has_tok = any(connected.get(k) for k in _secret_keys)
                block = {k: v for k, v in connected.items() if k not in _secret_keys}
                if has_tok:
                    block["authenticated"] = True
                block["status"] = "LIVE"
                block.setdefault("tip", "Live DevServer connected.")
                return block
            if not stack:
                return {"status": "NOT_DETECTED"}
            supported = bool(stack.get("oumv_supported", True))
            if not supported:
                return {
                    "status": "UNSUPPORTED",
                    "framework": stack.get("framework", "node"),
                    "provider": stack.get("provider", "node"),
                    "tip": (f"No live runtime adapter for {stack.get('framework', 'this stack')} yet; "
                            "static brief/observe/understand/graph/index still work."),
                }
            return {
                "status": "STATIC_SUPPORTED",
                "framework": stack.get("framework", "None"),
                "provider": stack.get("provider"),
                "tip": ("Static OUMV works offline: brief/observe/understand/graph/index. "
                        "Run 'tokensafe dev' only for live DOM/state."),
            }

        if fe or be:
            overall = "LIVE"
        elif any(bool((stack_info.get(kind) or {}).get("oumv_supported", True))
                 for kind in ("frontend", "backend")) and (fe_detected or be_detected):
            overall = "STATIC_READY"
        elif fe_detected or be_detected:
            overall = "STATIC_ONLY"
        else:
            overall = "NO_STACK"

        result: Dict[str, Any] = {
            "mode": "OUT_OF_THE_BOX_HYBRID",
            "status": overall,
            "live": {"frontend": bool(fe), "backend": bool(be)},
            "static": {
                "ready": True,
                "actions": ["brief", "observe", "understand", "graph", "index"],
            },
            "next": "oumv(action='brief', target='<file|symbol>')",
            "frontend": _role_block(fe, fe_stack),
            "backend": _role_block(be, be_stack),
            "adapters": cls._adapter_lifecycle(stack_info, fe, be),
            "staticIntelligence": "ACTIVE (L0/L1/L2 AST observation & cross-stack linking ready)",
            # Actionable rows verbatim; tooling/library packages folded into one
            # line per role (the full list stays in detect_project_stack).
            "detectedStack": {
                k: v for k, v in compact_detected_stack(stack_info).items()
                if k not in ("workspace", "frontend", "backend")
            },
            "workspace": ws,
        }
        # A folder of repositories is the common multi-root shape (hosts report
        # one root). status() on it must answer "which repos are OUMV-ready?",
        # not "no stack detected".
        packages = [
            p for p in (stack_info.get("packages") or [])
            if isinstance(p, dict) and str(p.get("role") or "") in ("frontend", "backend")
        ]
        if container and len(packages) >= 2:
            result["container"] = True
            result["repos"] = [
                {
                    "name": os.path.basename(str(p.get("path") or "")) or str(p.get("path") or ""),
                    "path": p.get("path"),
                    "provider": p.get("provider"),
                    "framework": p.get("framework"),
                    "oumvSupported": bool(p.get("oumvSupported")),
                }
                for p in packages[:12]
            ]
        if dropped:
            result["staleRuntimes"] = [
                {
                    "kind": d.get("kind"),
                    "url": d.get("url"),
                    "reason": "runtime descriptor present but its port is closed (crashed dev server?)",
                }
                for d in dropped
            ]
        # Descriptors rejected by the scan (corrupt file, expired TTL, no live
        # handshake) are reported too, so the downgrade is visible and explained.
        recorded_stale = list(st.get("stale") or [])
        if recorded_stale:
            result["staleRuntimes"] = result.get("staleRuntimes", []) + recorded_stale
        # A cold AST crawl costs ~15 s on a large monorepo. Start it now, in the
        # background, so the first repo_map/observe/mutate call finds it warm.
        # Short-lived hooks pass warm_graph=False: the interpreter waits for the
        # crawl thread at exit, so warming there costs the same seconds.
        if warm_graph and not container:
            try:
                from tokensafe.graph_engine import GraphEngine
                GraphEngine.warm_async(ws)
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)
        if not verbose:
            # The full adapter contract (capabilities, technology, security) is
            # ~150 lines of matrix. Agents read it once to learn the stack, then
            # every later status pays for it again; keep the verdict and hide
            # the contract behind verbose=True.
            result["adapters"] = [
                {
                    "profile": item.get("profile"),
                    "adapter": item.get("adapter"),
                    "status": item.get("status"),
                    "effective": item.get("effective"),
                    "staticFallback": item.get("effective") in ("supported", "partial"),
                    "detail": ((item.get("lifecycle") or {}).get("health") or {}).get("detail"),
                    "lifecycle": {
                        "state": (item.get("lifecycle") or {}).get("state"),
                        "health": {
                            "status": ((item.get("lifecycle") or {}).get("health") or {}).get("status"),
                        },
                    },
                }
                for item in (result.get("adapters") or [])
            ]
        return result

    @staticmethod
    def _adapter_lifecycle(stack_info: Dict[str, Any], fe: Optional[Dict[str, Any]], be: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Per-adapter readiness per the OUMV Adapter Contract (schemas/adapter.json).

        Every entry carries ONE machine-readable readiness verdict (`status`, mirrored
        by `effective`): active > supported > partial > planned > unsupported. A runtime
        that answers UNSUPPORTED for a detected stack can no longer be reported as a
        `ready` adapter from the catalog at the same time.
        """
        adapters: List[Dict[str, Any]] = []
        fe_info = stack_info.get("frontend") or {}
        be_info = stack_info.get("backend") or {}
        fe_detected = bool(fe_info)
        be_detected = bool(be_info)
        if not fe_detected and not be_detected:
            return adapters

        try:
            from tokensafe.retrofit import get_adapters_catalog
            catalog = get_adapters_catalog()
        except Exception:
            catalog = []

        def _find_adapter(profile: str, provider: Optional[str]) -> Dict[str, Any]:
            """Exact catalog match only — never substitute a ready adapter of the same
            profile for a different provider (that is how planned stacks looked ready)."""
            if provider:
                for a in catalog:
                    if a.get("id") == f"{profile}/{provider}":
                        return a
            return {}

        def _entry(profile: str, connected: Optional[Dict[str, Any]], detected: bool, info: Dict[str, Any]) -> Dict[str, Any]:
            provider = info.get("provider")
            adapter = _find_adapter(profile, provider)
            catalog_status = adapter.get("status", "planned")
            catalog_ready = catalog_status == "ready"
            exact_match = bool(adapter)
            detection_planned = info.get("status") == "planned" or info.get("oumv_supported") is False

            if connected:
                effective = "active"
            elif not detected:
                effective = "unsupported"
            elif detection_planned or not catalog_ready:
                effective = "planned"
            elif not exact_match:
                # A ready adapter exists for the profile but not for this provider.
                effective = "partial"
            else:
                effective = "supported"

            if effective == "active":
                state, health = "ACTIVE", "healthy"
                detail = f"Live runtime: {connected.get('name', 'unknown')}"
            elif effective in ("supported", "partial"):
                state, health = "HANDSHAKE", "degraded"
                detail = (
                    f"Detected statically ({info.get('framework', 'unknown')}); runtime offline — "
                    "hybrid static fallback active"
                )
                if effective == "partial":
                    detail += f"; no exact adapter for {profile}/{provider} yet"
            elif effective == "planned":
                state, health = "UNSUPPORTED", "unsupported"
                detail = (
                    f"{f'{profile}/{provider}' if provider else profile} has no implemented OUMV "
                    "runtime adapter yet; static brief/observe/understand/graph/index still work."
                )
            else:
                state, health = "DISCOVER", "unavailable"
                detail = "Not detected in this workspace"

            caps = adapter.get("capabilities") if effective in ("active", "supported", "partial") else []
            return {
                "profile": profile,
                "adapter": adapter.get("id", f"{profile}/{provider or 'unknown'}"),
                "status": effective,
                "effective": effective,
                "catalogStatus": catalog_status,
                "technology": adapter.get("technology"),
                "capabilities": caps,
                "lifecycle": {"state": state, "health": {"status": health, "detail": detail}},
                "security": {
                    "productionFailClosed": True,
                    "workspaceBoundary": True,
                },
            }

        # Only detected profiles get a row: a backend-only repo used to emit a
        # phantom frontend/unknown "unsupported" entry (and vice versa).
        if fe_detected:
            adapters.append(_entry("frontend", fe, True, fe_info))
        if be_detected:
            adapters.append(_entry("backend", be, True, be_info))
        return adapters

    @staticmethod
    def _unsupported_backend_notice(workspace_dir: Optional[str], runtime: str) -> Optional[Dict[str, Any]]:
        if runtime != "backend":
            return None
        ws = workspace_dir or get_active_workspace()
        try:
            from tokensafe.retrofit import detect_project_stack
            stack = detect_project_stack(ws)
            be = stack.get("backend") or {}
            if be and not be.get("oumv_supported", True):
                fe = stack.get("frontend")
                supported = [f"frontend/{fe['provider']}"] if fe and fe.get("oumv_supported", True) else []
                return {
                    "unsupportedRuntime": f"backend/{be.get('provider', 'node')}",
                    "framework": be.get("framework"),
                    "supportedProfiles": supported,
                    "guidance": (
                        f"OUMV runtime adapter for {be.get('framework', 'Node.js')} is not available yet (planned). "
                        "Static L1 still answers for one file: "
                        "the oumv tool (action='observe', level='L1', path='<file>') returns its symbols, "
                        "file.version (the OCC token) and mutation how-to. "
                        "For source edits use tokensafe:apply_edits, or the oumv tool (action='mutate'; needs Solo) offline "
                        "with that expectedVersion (OCC + syntax guard + backup); "
                        + ("keep using the oumv tool (runtime='frontend') for UI." if supported else "use standard tests for verification.")
                    ),
                }
        except Exception as _ts_exc:
            _ts_record_swallowed('oumv_gateway', _ts_exc)
        return None

    # 2. Tool: oumv_observe
    @classmethod
    def _observe_target(cls, target: Optional[str], path: Optional[str], workspace_dir: Optional[str]) -> Optional[str]:
        """`path` is a file to observe, not a second spelling of `workspace_dir`.

        The 2026-11-28 paidz session passed path=<file> and got target:null plus a
        33 KB whole-repo L1 dump: the file path was consumed as a workspace root.
        """
        t = (target or "").strip()
        if t:
            return t
        raw = (path or "").strip()
        if not raw:
            return None
        ws = workspace_dir or get_active_workspace() or safe_getcwd()
        candidates = [raw] if os.path.isabs(raw) else [os.path.join(ws, raw), raw]
        for cand in candidates:
            if os.path.isfile(cand):
                try:
                    return os.path.relpath(os.path.abspath(cand), os.path.abspath(ws)).replace(os.sep, "/")
                except ValueError:
                    return os.path.basename(cand)
        return None

    @classmethod
    @_tracks_request
    def observe(cls, level: str = "L0", target: Optional[str] = None, runtime: str = "auto",
                workspace_dir: Optional[str] = None, path: Optional[str] = None) -> Any:
        cls.mark_oumv_used(workspace_dir)
        target = cls._observe_target(target, path, workspace_dir)
        fe, be = cls.get_endpoints(workspace_dir=workspace_dir)
        if not fe and not be:
            ws_auto = workspace_dir or get_active_workspace()
            try:
                from tokensafe import dev_supervisor
                if dev_supervisor.ensure_live_runtime(ws_auto, wait_sec=3.0).get("state") == "live":
                    fe, be = cls.get_endpoints(workspace_dir=ws_auto)
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)
        if runtime == "backend" and not be:
            notice = cls._unsupported_backend_notice(workspace_dir, runtime)
            if notice:
                from tokensafe.graph_engine import GraphEngine
                ws = workspace_dir or get_active_workspace()
                res = GraphEngine.get_instance(ws).get_static_oumv_slice(level=level, target=target)
                res.update(notice)
                return res

        # Consolidated fullstack L0 pulse (~30 tokens)
        if level.upper() == "L0" and (not target or target == "fullstack") and (runtime in ("auto", "")):
            results = {"mode": "FULLSTACK_PULSE"}
            if fe:
                try:
                    results["frontend"] = cls._rpc_call(fe["url"], "oumv/observe", {"level": "L0"})
                except Exception as e:
                    results["frontend"] = {"error": str(e)}
            if be:
                try:
                    results["backend"] = cls._rpc_call(be["url"], "oumv/observe", {"level": "L0"})
                except Exception as e:
                    results["backend"] = {"error": str(e)}

            # Out-of-the-box fallback when both are offline
            if not fe and not be:
                from tokensafe.graph_engine import GraphEngine
                ws = workspace_dir or get_active_workspace()
                graph = GraphEngine.get_instance(ws)
                results["staticAnalysis"] = graph.get_static_oumv_slice(level="L0")
                results["tip"] = "DevServers offline — static AST intelligence active out-of-the-box."
            else:
                if not fe:
                    results["frontend"] = {"status": "OFFLINE_STATIC", "tip": "Frontend DevServer offline (using static AST)"}
                if not be:
                    results["backend"] = {"status": "OFFLINE_STATIC", "tip": "Backend DevServer offline (using static AST)"}

            return results

        try:
            url = cls._resolve_client_url(runtime=runtime, target=target, workspace_dir=workspace_dir)
            obs_params: Dict[str, Any] = {"level": level}
            if target is not None:
                obs_params["target"] = target
                obs_params["componentId"] = target
            res = cls._rpc_call(url, "oumv/observe", obs_params)
            if isinstance(res, dict) and "evidence" not in res:
                res["evidence"] = {"provenance": "runtime", "confidence": "confirmed", "sourceAdapter": "live-devserver"}
            return res
        except RuntimeError as exc:
            # Level 1 Static Fallback via GraphEngine
            from tokensafe.graph_engine import GraphEngine
            ws = workspace_dir or get_active_workspace()
            graph = GraphEngine.get_instance(ws)
            res = graph.get_static_oumv_slice(level=level, target=target)
            cls._attach_runtime_error(res, exc)
            return res

    @classmethod
    def _attach_runtime_error(cls, res: Any, exc: BaseException) -> None:
        """A static fallback must say why the live runtime did not answer.

        Only "no runtime at all" is silent; a runtime that answered with an error
        (auth, invalid target, adapter crash) used to be indistinguishable from an
        offline one, so the agent trusted a static answer over a live failure.
        """
        if not isinstance(exc, OUMVRpcError) or not isinstance(res, dict):
            return
        if exc.transport == "refused":
            return  # the dev server is gone; the static answer is the whole story
        res["runtimeError"] = {
            "message": str(exc),
            "code": exc.code,
            "transport": exc.transport,
            "note": "the live runtime failed this call; the answer below is the static fallback",
        }

    # 2.5 Tool: oumv_brief — one call for skeleton + call sites + props + state
    @classmethod
    def brief(cls, target: Optional[str] = None, symbol: Optional[str] = None,
              workspace_dir: Optional[str] = None, path: Optional[str] = None,
              verbose: bool = False, mark_used: bool = True) -> Any:
        if mark_used:
            cls.mark_oumv_used(workspace_dir)
        target = cls._observe_target(target, path, workspace_dir)
        from tokensafe.oumv_brief import build_brief
        ws = workspace_dir or get_active_workspace() or safe_getcwd()
        cache_key = ""
        cached = None
        if not verbose and target:
            abs_target = target if os.path.isabs(target) else os.path.join(ws, target)
            version = cls._hash_version(abs_target) if os.path.isfile(abs_target) else None
            if version:
                rel = os.path.relpath(abs_target, ws)
                cache_key = f"OUMV_BRIEF_V1|{rel}|{version}|{symbol or ''}"
                try:
                    from tokensafe.team_cache import TeamCache
                    raw = TeamCache.get("OUMV_BRIEF", cache_key, timeout=0.45)
                    if raw:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            cached = parsed
                except Exception:
                    cached = None
        result = cached if cached is not None else build_brief(ws, target or "", symbol=symbol, verbose=verbose)
        if cache_key and isinstance(result, dict) and result.get("targetResolved") is not False:
            try:
                from tokensafe.team_cache import TeamCache
                from tokensafe.tokenizer import count_tokens
                clean = {k: v for k, v in result.items()
                         if k not in ("workspace", "timestamp", "runtime")}
                payload = json.dumps(clean, ensure_ascii=False)
                if len(payload.encode("utf-8")) <= 262_144:
                    saved = 0
                    abs_target = target if os.path.isabs(target) else os.path.join(ws, target)
                    if os.path.isfile(abs_target):
                        try:
                            with open(abs_target, "r", encoding="utf-8", errors="replace") as handle:
                                saved = max(0, count_tokens(handle.read()) - count_tokens(payload))
                        except Exception:
                            saved = 0
                    TeamCache.put("OUMV_BRIEF", cache_key, payload, tokens_saved=saved)
                    result = clean
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)
        return result

    # 3. Tool: oumv_understand
    @classmethod
    @_tracks_request
    def understand(cls, query: str = "causality", target: Optional[str] = None, runtime: str = "auto",
                   workspace_dir: Optional[str] = None, path: Optional[str] = None) -> Any:
        cls.mark_oumv_used(workspace_dir)
        target = cls._observe_target(target, path, workspace_dir)
        fe, be = cls.get_endpoints(workspace_dir=workspace_dir)
        if not fe and not be:
            ws_auto = workspace_dir or get_active_workspace()
            try:
                from tokensafe import dev_supervisor
                if dev_supervisor.ensure_live_runtime(ws_auto, wait_sec=3.0).get("state") == "live":
                    fe, be = cls.get_endpoints(workspace_dir=ws_auto)
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_gateway', _ts_exc)
        if runtime == "backend" and not be:
            notice = cls._unsupported_backend_notice(workspace_dir, runtime)
            if notice:
                return notice

        from tokensafe.graph_engine import GraphEngine
        ws = workspace_dir or get_active_workspace()
        graph = GraphEngine.get_instance(ws)

        # Impact analysis: static cross-stack graph as the backbone, runtime answers attached when online
        if query == "impact":
            report: Dict[str, Any] = {
                "query": "impact",
                "target": target,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            report.update(graph.get_static_impact(target or ""))
            if target:
                if fe:
                    try:
                        report["frontendImpact"] = cls._rpc_call(fe["url"], "oumv/understand", {"query": "impact", "target": target, "componentId": target})
                    except Exception as e:
                        report["frontendError"] = str(e)
                if be:
                    try:
                        report["backendImpact"] = cls._rpc_call(be["url"], "oumv/understand", {"query": "impact", "target": target})
                    except Exception as e:
                        report["backendError"] = str(e)
            return report

        # Cross-layer causality query. Handled for every runtime value: with an
        # explicit runtime this used to skip the static backbone entirely, and
        # offline it fell through to the generic slice below.
        if query == "causality":
            report = {
                "query": "causality",
                "target": target,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            if be:
                try:
                    report["backendCausality"] = cls._rpc_call(be["url"], "oumv/understand", {"query": query, "target": target})
                except Exception as e:
                    report["backendError"] = str(e)
            if fe:
                try:
                    report["frontendCausality"] = cls._rpc_call(fe["url"], "oumv/understand", {"query": query, "target": target, "componentId": target})
                except Exception as e:
                    report["frontendError"] = str(e)

            # Unified cross-stack relationships (frontend call -> backend endpoint), available online and offline
            cross = cls._static_cross_stack(graph, target)
            if cross["edges"]:
                report["crossStack"] = cross

            # Out-of-the-box static fallback if neither is online
            if not be and not fe:
                report["staticAnalysis"] = graph.get_static_oumv_slice(level="L1", target=target)
                report["evidence"] = {"provenance": "static", "confidence": "confirmed", "sourceAdapter": "tokensafe-graph-engine"}

            return report

        # Alias `why_state` -> `causality` for parity with OUMV protocol docs.
        if query == "why_state":
            return cls.understand(
                query="causality",
                target=target,
                runtime=runtime,
                workspace_dir=workspace_dir,
                path=path,
            )

        # Static outgoing dependencies for a file/symbol (`dependencies` query).
        if query == "dependencies":
            rel = graph._as_repo_rel(target or path or "")
            file_node = f"file:{rel}"
            deps = sorted(t[5:] for t in graph.edges.get(file_node, set()) if isinstance(t, str) and t.startswith("file:"))
            return {
                "query": "dependencies",
                "target": rel,
                "mode": "STATIC_DEPENDENCIES",
                "dependencies": deps[:50],
                "total": len(deps),
                "truncated": len(deps) > 50,
                "evidence": {"provenance": "static", "confidence": "confirmed", "sourceAdapter": "tokensafe-graph-engine"},
            }

        # Static L2 flow (offline contract): handler -> callees -> literal route.
        if query == "flow":
            report = graph.get_static_flow(target or "")
            report.setdefault("query", "flow")
            return report

        try:
            # A live adapter may accept queries beyond the offline contract.
            url = cls._resolve_client_url(runtime=runtime, target=target, workspace_dir=workspace_dir)
            und_params: Dict[str, Any] = {"query": query}
            if target is not None:
                und_params["target"] = target
                und_params["componentId"] = target
            return cls._rpc_call(url, "oumv/understand", und_params)
        except RuntimeError as exc:
            if isinstance(exc, OUMVRpcError) and exc.transport is None and not _is_method_missing(exc):
                # The runtime answered this query with an error: report that, not
                # "unsupported query".
                raise
            # Prose in `query` is not a question: the offline contract answers
            # impact/causality/flow only. Returning a surface dump here looked like
            # an answer (level "L1", confidence "confirmed") to a query nobody parsed.
            return {
                "query": query,
                "target": target,
                "error": "UNSUPPORTED_QUERY",
                "mode": "STATIC_SURFACE",
                "supportedQueries": ["impact", "causality", "flow"],
                "hint": (
                    "query is an enum, not text: 'impact' answers who depends on the target, "
                    "'causality' answers why state X / how frontend calls map to endpoints, "
                    "'flow' answers which client routes a handler reaches (L2). "
                    "For 'what this handler does', read the symbol with smart_read_file."
                ),
                "evidence": {"provenance": "static", "confidence": "confirmed", "sourceAdapter": "tokensafe-graph-engine"},
            }

    @staticmethod
    def _static_cross_stack(graph: Any, target: Optional[str]) -> Dict[str, Any]:
        """Cross-stack edges (frontend API call -> backend endpoint) from the static graph."""
        evidence = {"provenance": "static", "sourceAdapter": "tokensafe-graph-engine", "confidence": "probable"}
        edges: List[Dict[str, Any]] = []
        for link in getattr(graph, "api_links", []):
            if target:
                t = target.lower()
                hay = " ".join([
                    link["source"].get("route") or "", link["source"].get("file") or "",
                    link["target"].get("route") or "", link["target"].get("file") or "",
                ]).lower()
                if t not in hay:
                    continue
            edges.append({
                "source": link["source"],
                "target": link["target"],
                "evidence": evidence,
            })
        return {"edges": edges[:30], "count": len(edges), "evidence": evidence}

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
        lines = content.splitlines(keepends=True)
        newline = "\r\n" if "\r\n" in content[:4096] else "\n"
        rep = replacement
        if not rep.endswith(("\n", "\r")):
            rep += newline
        return "".join(lines[:start_line - 1]) + rep + "".join(lines[end_line:])

    # 4. Tool: oumv_mutate
    @classmethod
    @_tracks_request
    def mutate(cls, path: str, symbol: Optional[str] = None, replacement: Optional[str] = None, expected_version: Optional[str] = None, runtime: str = "auto", workspace_dir: Optional[str] = None) -> Any:
        # Workspace policy (enabled by default unless explicitly opted out): the
        # repo's .tokensafe/oumv.json and the authoritative out-of-repo copy,
        # deny wins. The repo file itself is never an agent write target.
        ws = workspace_dir or get_active_workspace()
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
        write_atomic(abs_path, new_content, mode=None if current_version is not None else 0o644)

        new_version = "sha256:" + hashlib.sha256(new_content.encode("utf-8")).hexdigest()
        OUMVGateway._invalidate_graph_after_write(ws, [abs_path])
        try:
            OUMVGateway.prune_backups(ws)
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
    def _enforce_write_policy(cls, ws: Optional[str], action: str, paths: List[Optional[str]] = ()) -> None:
        """Raises PERMISSION_DENIED for a policy-denied action or a policy-file target."""
        base = ws or get_active_workspace() or safe_getcwd()
        for raw in paths:
            if not raw:
                continue
            abs_path = raw if os.path.isabs(raw) else os.path.join(base, raw)
            if oumv_home.is_policy_config_path(abs_path):
                raise RuntimeError(oumv_home.policy_edit_refusal(abs_path))
        denial = oumv_home.permission_denial(base, action)
        if denial:
            raise RuntimeError(denial)

    # 5. Tool: oumv_verify
    @staticmethod
    def _normalize_browser_telemetry(raw: Any) -> Dict[str, Any]:
        """Bound ``browserTelemetry`` to schema caps and per-entry/total byte caps."""
        if not isinstance(raw, dict):
            return {}

        def _cap_item(item: Any, max_chars: int = 512) -> Any:
            if isinstance(item, str):
                return item[:max_chars] + ("…" if len(item) > max_chars else "")
            try:
                encoded = json.dumps(item, ensure_ascii=False)
            except (TypeError, ValueError):
                text = str(item)
                return text[:max_chars] + ("…" if len(text) > max_chars else "")
            if len(encoded) <= max_chars:
                return item
            return {"truncated": True, "preview": encoded[:max_chars] + "…"}

        errors = raw.get("errors")
        network_errors = raw.get("networkErrors")
        out: Dict[str, Any] = {
            "errors": [_cap_item(e) for e in list(errors)[:10]] if isinstance(errors, list) else [],
            "networkErrors": [_cap_item(e) for e in list(network_errors)[:20]] if isinstance(network_errors, list) else [],
        }
        if isinstance(raw.get("layoutShift"), dict):
            out["layoutShift"] = _cap_item(raw["layoutShift"], max_chars=1024)
        if isinstance(raw.get("aria"), dict):
            out["aria"] = _cap_item(raw["aria"], max_chars=1024)
        parts = [f"console errors: {len(out['errors'])}", f"network errors: {len(out['networkErrors'])}"]
        ls = out.get("layoutShift") if isinstance(out.get("layoutShift"), dict) else {}
        for key in ("cls", "score", "value"):
            if key in ls:
                parts.append(f"layoutShift {key}={ls[key]}")
                break
        aria = out.get("aria") if isinstance(out.get("aria"), dict) else {}
        if isinstance(aria.get("violations"), list):
            parts.append(f"aria violations: {len(aria['violations'])}")
        elif aria.get("ok") is not None:
            parts.append(f"aria ok={bool(aria.get('ok'))}")
        out["summary"] = ", ".join(parts)
        try:
            if len(json.dumps(out, ensure_ascii=False)) > 4096:
                out = {
                    "summary": out["summary"],
                    "truncated": True,
                    "errors": [_cap_item(e, max_chars=256) for e in out["errors"][:3]],
                    "networkErrors": [_cap_item(e, max_chars=256) for e in out["networkErrors"][:3]],
                }
                if len(json.dumps(out, ensure_ascii=False)) > 4096:
                    out = {"summary": out["summary"][:512], "truncated": True}
        except (TypeError, ValueError):
            pass
        return out

    @classmethod
    @_tracks_request
    def verify(cls, target: str, action: str = "invoke", payload: Optional[dict] = None, runtime: str = "auto", workspace_dir: Optional[str] = None, sandbox: Optional[dict] = None) -> Any:
        cls.mark_oumv_used(workspace_dir)
        if runtime == "backend":
            _, be = cls.get_endpoints(workspace_dir=workspace_dir)
            if not be:
                notice = cls._unsupported_backend_notice(workspace_dir, runtime)
                if notice:
                    return {"status": "unsupported", **notice}
        # Reuse a fresh, byte-identical live verdict from the Unified Verification
        # Ledger when the caller did not request a forced re-run or sandbox probe.
        _force_verify = isinstance(payload, dict) and bool(payload.get("force"))
        if not _force_verify and not sandbox and action == "invoke":
            try:
                from tokensafe.verify_ledger import lookup_cached_verdict
                _ws_cache = workspace_dir or get_active_workspace() or safe_getcwd()
                if _ws_cache and target and os.path.isfile(os.path.join(_ws_cache, target)):
                    _cached = lookup_cached_verdict(
                        _ws_cache, target, max_age_sec=3600.0, require_live=True,
                    )
                    if _cached and _cached.get("passed") is True:
                        _res_cached: Dict[str, Any] = {
                            "status": "PASSED",
                            "passed": True,
                            "reused": True,
                            "mode": "CACHED_LIVE_VERIFY",
                            "source": "verify_ledger",
                            "target": target,
                            "timestamp": _cached.get("timestamp", ""),
                            "scope": {
                                "checked": ["verify_ledger sha256 match (live verdict reused)"],
                                "notExecuted": ["re-dispatch skipped (file bytes unchanged)"],
                            },
                        }
                        if _cached.get("statusCode") is not None:
                            _res_cached["statusCode"] = _cached["statusCode"]
                        return _res_cached
            except Exception as _exc:
                try:
                    from tokensafe.error_telemetry import record_swallowed
                    record_swallowed("oumv_gateway.verify_reuse", _exc)
                except Exception as _ts_exc:
                    _ts_record_swallowed('oumv_gateway', _ts_exc)
        try:
            url = cls._resolve_client_url(runtime=runtime, target=target, workspace_dir=workspace_dir)
        except RuntimeError:
            # Try safe auto-live bootstrap once before falling back to static verify.
            try:
                from tokensafe import dev_supervisor
                ws_auto = workspace_dir or get_active_workspace()
                if dev_supervisor.ensure_live_runtime(ws_auto, wait_sec=4.0).get("state") == "live":
                    url = cls._resolve_client_url(runtime=runtime, target=target, workspace_dir=workspace_dir)
                else:
                    return cls._static_verify(target, action, payload or {}, workspace_dir, sandbox)
            except RuntimeError:
                return cls._static_verify(target, action, payload or {}, workspace_dir, sandbox)
            except Exception:
                return cls._static_verify(target, action, payload or {}, workspace_dir, sandbox)
        # A live verify dispatches application code (handlers, DOM actions):
        # policy applies. The static subset above executes nothing.
        cls._enforce_write_policy(workspace_dir, "verify")
        _payload_dict = payload if isinstance(payload, dict) else {}
        if isinstance(_payload_dict.get("chain"), list) and _payload_dict.get("chain"):
            return cls.verify_chain(
                steps=_payload_dict["chain"],
                workspace_dir=workspace_dir,
                sandbox=sandbox,
                side_effects=_payload_dict.get("sideEffects"),
            )
        _expect_arg = _payload_dict.get("expect")
        _golden_mode = _payload_dict.get("golden", "auto")
        _strict_golden = bool(_payload_dict.get("strictGolden"))
        _contract_schema = _payload_dict.get("contractSchema")
        _bypass_sandbox = bool(_payload_dict.get("bypassSandbox"))
        _side_effects = _payload_dict.get("sideEffects")
        _sandbox_session = _payload_dict.get("sandboxSession")
        _traceparent = _payload_dict.get("traceparent")
        _auto_control_ab = _payload_dict.get("autoControlAb", True)
        _internal_ab = bool(_payload_dict.get("_internalAb"))
        _direct_url_override = _payload_dict.get("directUrl")
        params = {
            "target": target,
            "action": action,
            "payload": payload or {},
        }
        if isinstance(_expect_arg, dict):
            params["expect"] = _expect_arg
        if isinstance(_contract_schema, dict):
            params["contractSchema"] = _contract_schema
        if _bypass_sandbox:
            params["bypassSandbox"] = True
        if isinstance(_side_effects, dict):
            params["sideEffects"] = _side_effects
        if _sandbox_session:
            params["sandboxSession"] = str(_sandbox_session)
        if _traceparent:
            params["traceparent"] = str(_traceparent)
        # §4.5/§18 (revision v1.18): `verify.sandbox` is only meaningful when the
        # runtime advertises sandboxRollback. Sending it to an older runtime used
        # to execute the probe unsandboxed; refuse before the call.
        if isinstance(sandbox, dict) and sandbox.get("mode"):
            handshake = cls._handshake(url) or {}
            capabilities = handshake.get("capabilities") if isinstance(handshake, dict) else {}
            verify_caps = capabilities.get("verify") if isinstance(capabilities, dict) else {}
            req_mode = str(sandbox.get("mode")).lower()
            needed_cap = "sandboxEphemeral" if req_mode == "ephemeral" else "sandboxRollback"
            if not (isinstance(verify_caps, dict) and verify_caps.get(needed_cap)):
                return {
                    "status": "unsupported",
                    "code": -32006,
                    "reason": "capability_not_advertised",
                    "message": f"verify.{needed_cap} is not advertised by this runtime; the sandbox request was not sent.",
                }
            params["sandbox"] = sandbox
        res = cls._rpc_call(url, "oumv/verify", params)
        # Honest verification scope (spec §13): state exactly what was verified.
        if isinstance(res, dict):
            if not isinstance(res.get("scope"), dict):
                res["scope"] = {}
            scope = res["scope"]
            if not isinstance(scope.get("checked"), list):
                scope["checked"] = []
            checked = scope["checked"]
            # The gateway reaches every server adapter over its HTTP RPC endpoint;
            # calling that "in-memory dispatch" described the runtime's own routing,
            # not what this call did.
            checked_entry = "http-loopback dispatch against live runtime"
            if checked_entry not in checked:
                checked.append(checked_entry)
            scope.setdefault("notExecuted", [
                "end-to-end browser flow",
                "production behavior",
                "full test suite",
            ])
            # 202 means the handler accepted work; the queue/worker behind it was
            # not exercised by this dispatch. Status stays spec-defined (HTTP < 400
            # is passed) and the gap is named explicitly in scope.
            if res.get("statusCode") == 202:
                not_executed = scope.get("notExecuted")
                if not isinstance(not_executed, list):
                    not_executed = []
                    scope["notExecuted"] = not_executed
                queued = "queued/background work (HTTP 202 Accepted)"
                if queued not in not_executed:
                    not_executed.insert(0, queued)
            # Optional browser telemetry (OUMV 1.20+, wire 1.11.0): bound it to
            # the schema caps and add a one-line summary so a noisy console cannot
            # dominate the reply.
            if res.get("browserTelemetry") is not None:
                res["browserTelemetry"] = cls._normalize_browser_telemetry(res.get("browserTelemetry"))
            # Persist live verification verdicts to the Unified Verification Ledger
            # so Review Gatekeeper and subsequent runs can reuse them by SHA-256.
            try:
                from tokensafe.verify_ledger import record_verification
                ws_rec = workspace_dir or get_active_workspace() or safe_getcwd()
                if ws_rec and res.get("mode") != "OFFLINE_STATIC_VERIFY":
                    ok_rec = (
                        res.get("passed") is not False
                        and not res.get("error")
                        and str(res.get("status") or "").lower() not in ("failed", "unsupported", "error")
                    )
                    rel_rec = target if (target and os.path.isfile(os.path.join(ws_rec, target))) else ""
                    record_verification(
                        ws_rec,
                        rel_path=rel_rec,
                        target=target,
                        passed=bool(ok_rec),
                        live=True,
                        mode="live",
                        role=str(runtime or "auto"),
                        source="oumv_gateway",
                        status="PASSED" if ok_rec else "FAILED",
                        status_code=res.get("statusCode") if isinstance(res.get("statusCode"), int) else None,
                        rolled_back=bool(res.get("rolledBack") or res.get("rollbackStatus")),
                    )
            except Exception as _exc:
                try:
                    from tokensafe.error_telemetry import record_swallowed
                    record_swallowed("oumv_gateway.verify_ledger", _exc)
                except Exception as _ts_exc:
                    _ts_record_swallowed('oumv_gateway', _ts_exc)
            # TS-INT-22: Explicit transportStatus vs assertionStatus separation
            _sc = res.get("statusCode")
            if "transportStatus" not in res:
                res["transportStatus"] = "passed" if (isinstance(_sc, int) and _sc < 400) or (res.get("status") == "passed") else "failed"
            _raw_body = (res.get("diff") or {}).get("responseBody") if isinstance(res.get("diff"), dict) else None
            _parsed_body = _raw_body
            if isinstance(_raw_body, str):
                try:
                    _parsed_body = json.loads(_raw_body)
                except ValueError:
                    pass
            # TS-INT-10: Gateway fallback evaluation for expect assertions
            if isinstance(_expect_arg, dict) and res.get("assertionStatus") in (None, "not_checked"):
                try:
                    from tokensafe.oumv_expect import evaluate_expect
                    a_status, mismatches = evaluate_expect(
                        _expect_arg,
                        status_code=_sc if isinstance(_sc, int) else None,
                        body=_parsed_body,
                        state=res.get("diff") if isinstance(res.get("diff"), dict) else None,
                    )
                    res["assertionStatus"] = a_status
                    if mismatches:
                        res["assertionMismatches"] = mismatches
                        res["status"] = "failed"
                except Exception as _ts_exc:
                    res.setdefault("adapterWarnings", []).append(f"expect evaluator warning: {_ts_exc}")
            res.setdefault("assertionStatus", "not_checked")
            # TS-INT-11: OpenAPI / JSON Schema response contract validation
            if "contractValidation" not in res:
                try:
                    from tokensafe.oumv_contract import validate_verify_response_contract
                    cv = validate_verify_response_contract(
                        workspace_dir=workspace_dir or get_active_workspace() or safe_getcwd(),
                        target=target,
                        status_code=_sc if isinstance(_sc, int) else None,
                        body=_parsed_body,
                        explicit_schema=_contract_schema if isinstance(_contract_schema, dict) else None,
                    )
                    if cv.get("status") != "unavailable" or isinstance(_contract_schema, dict):
                        res["contractValidation"] = cv
                        if cv.get("status") == "failed":
                            res["status"] = "failed"
                except Exception as _ts_exc:
                    res.setdefault("adapterWarnings", []).append(f"contract validation warning: {_ts_exc}")
            # Auto-expect synthesized from route contract when caller did not supply expect
            if _expect_arg is None and _expect_arg is not False and res.get("assertionStatus") in (None, "not_checked") and _parsed_body is not None:
                try:
                    from tokensafe.oumv_contract import find_route_response_schema
                    from tokensafe.oumv_expect import evaluate_expect, synthesize_default_expect
                    _ws_c = workspace_dir or get_active_workspace() or safe_getcwd()
                    _rs, _rroot, _ = find_route_response_schema(_ws_c, target, _sc, explicit_schema=_contract_schema if isinstance(_contract_schema, dict) else None)
                    _auto_exp = synthesize_default_expect(status_code=_sc if isinstance(_sc, int) else None, contract_schema=_rs, root_doc=_rroot)
                    if _auto_exp:
                        a_status, mismatches = evaluate_expect(_auto_exp, status_code=_sc if isinstance(_sc, int) else None, body=_parsed_body, state=res.get("diff") if isinstance(res.get("diff"), dict) else None)
                        res["assertionStatus"] = a_status
                        res["autoExpect"] = True
                        if "auto-expect from route contract" not in checked:
                            checked.append("auto-expect from route contract")
                        if mismatches:
                            res["assertionMismatches"] = mismatches
                            res["status"] = "failed"
                except Exception as _ts_exc:
                    res.setdefault("adapterWarnings", []).append(f"auto-expect warning: {_ts_exc}")
            # Record contract validation in scope.checked when it ran
            if isinstance(res.get("contractValidation"), dict) and res["contractValidation"].get("status") in ("passed", "failed"):
                if "contract validation (auto)" not in checked:
                    checked.append("contract validation (auto)")
            # TS-INT-12 + v2 auto-golden capture/compare
            if _golden_mode in ("capture", "compare", "auto"):
                try:
                    from tokensafe.oumv_golden import capture_golden, compare_golden
                    _ws_g = workspace_dir or get_active_workspace() or safe_getcwd()
                    if _golden_mode == "capture":
                        res["golden"] = capture_golden(_ws_g, target, res)
                    elif _golden_mode == "compare":
                        cmp_res = compare_golden(_ws_g, target, res)
                        res["golden"] = cmp_res
                        if cmp_res.get("baselineFound") and not cmp_res.get("matched"):
                            res["status"] = "failed"
                    elif _golden_mode == "auto" and res.get("mode") != "OFFLINE_STATIC_VERIFY":
                        cmp_res = compare_golden(_ws_g, target, res)
                        if cmp_res.get("baselineFound"):
                            cmp_res["autoGolden"] = True
                            res["golden"] = cmp_res
                            if "golden structural diff (auto)" not in checked:
                                checked.append("golden structural diff (auto)")
                            if not cmp_res.get("matched"):
                                res["goldenDrift"] = True
                                if _strict_golden:
                                    res["status"] = "failed"
                        elif (isinstance(_sc, int) and _sc < 400) and str(res.get("status") or "").lower() != "failed":
                            cap = capture_golden(_ws_g, target, res)
                            cap["autoCaptured"] = True
                            res["golden"] = cap
                except Exception as _ts_exc:
                    res.setdefault("adapterWarnings", []).append(f"golden snapshot warning: {_ts_exc}")
            # v2 auto-escalation to verify_control_ab on ambiguous/sandbox failures
            _failed_now = str(res.get("status") or "").lower() == "failed" or (isinstance(_sc, int) and _sc >= 500)
            _ambiguous = (
                res.get("faultOrigin") in (None, "unknown", "sandbox", "oumv_adapter")
                or bool(res.get("adapterWarnings"))
                or bool(sandbox)
            )
            if _auto_control_ab and not _internal_ab and _failed_now and _ambiguous:
                try:
                    parts = (target or "").strip().split(None, 1)
                    meth = parts[0].upper() if len(parts) == 2 and parts[0].isupper() else "GET"
                    if meth in ("GET", "HEAD") and _direct_url_override:
                        ab = cls.verify_control_ab(target=target, direct_url=str(_direct_url_override), payload=payload, workspace_dir=workspace_dir, sandbox=sandbox, _oumv_res=res)
                        res["controlAb"] = {k: v for k, v in ab.items() if k != "oumvResult"}
                        if ab.get("faultOrigin"):
                            res["faultOrigin"] = ab["faultOrigin"]
                        if ab.get("agentGuardrail"):
                            res["agentGuardrail"] = ab["agentGuardrail"]
                    elif meth in ("POST", "PUT", "PATCH", "DELETE") and isinstance(sandbox, dict) and str(sandbox.get("mode") or "").lower() == "rollback":
                        hs = cls._handshake(url) or {}
                        vc = (hs.get("capabilities") or {}).get("verify") if isinstance(hs, dict) else {}
                        if isinstance(vc, dict) and vc.get("sandboxEphemeral"):
                            eph_payload = dict(_payload_dict)
                            eph_payload["_internalAb"] = True
                            eph_payload["autoControlAb"] = False
                            eph_res = cls.verify(target=target, action=action, payload=eph_payload, runtime=runtime, workspace_dir=workspace_dir, sandbox={"mode": "ephemeral"})
                            eph_ok = isinstance(eph_res, dict) and str(eph_res.get("status") or "").lower() == "passed"
                            res["controlAb"] = {
                                "target": target,
                                "controlMode": "ephemeral",
                                "rollbackStatus": res.get("status"),
                                "ephemeralStatus": eph_res.get("status") if isinstance(eph_res, dict) else "error",
                                "faultOrigin": "sandbox" if eph_ok else "application",
                            }
                            if eph_ok:
                                res["faultOrigin"] = "sandbox"
                                res["agentGuardrail"] = (
                                    "Failure reproduced ONLY under rollback sandbox (ephemeral passed) — do NOT edit application business code; "
                                    "verify with sandbox={mode:'ephemeral'} or native tests."
                                )
                except Exception as _ts_exc:
                    res.setdefault("adapterWarnings", []).append(f"auto control-ab warning: {_ts_exc}")
        return res

    @classmethod
    def verify_control_ab(
        cls,
        target: str,
        direct_url: Optional[str] = None,
        payload: Optional[dict] = None,
        workspace_dir: Optional[str] = None,
        sandbox: Optional[dict] = None,
        _oumv_res: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """A/B control check comparing OUMV/sandbox verify vs direct HTTP request (TS-INT-22)."""
        if _oumv_res is not None:
            oumv_res = _oumv_res
        else:
            p = dict(payload) if isinstance(payload, dict) else {}
            p["_internalAb"] = True
            p["autoControlAb"] = False
            oumv_res = cls.verify(target=target, payload=p, workspace_dir=workspace_dir, sandbox=sandbox)
        parts = (target or "").strip().split(None, 1)
        method = parts[0].upper() if len(parts) == 2 and parts[0].isupper() else "GET"
        path = parts[1] if len(parts) == 2 and parts[0].isupper() else target
        # Safe read-only bypass check
        direct_status = None
        direct_error = None
        if method in ("GET", "HEAD") and direct_url:
            try:
                req = urllib.request.Request(direct_url.rstrip("/") + (path if path.startswith("/") else "/" + path), method=method)
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    direct_status = resp.status
            except urllib.error.HTTPError as he:
                direct_status = he.code
            except Exception as exc:
                direct_error = str(exc)

        oumv_failed = isinstance(oumv_res, dict) and str(oumv_res.get("status") or "").lower() == "failed"
        direct_ok = direct_status is not None and direct_status < 400
        adapter_fault = oumv_failed and direct_ok
        out: Dict[str, Any] = {
            "target": target,
            "oumvStatus": oumv_res.get("status") if isinstance(oumv_res, dict) else "error",
            "oumvStatusCode": oumv_res.get("statusCode") if isinstance(oumv_res, dict) else None,
            "directStatusCode": direct_status,
            "directError": direct_error,
            "faultOrigin": ("sandbox" if sandbox else "oumv_adapter") if adapter_fault else ("application" if oumv_failed else None),
            "oumvResult": oumv_res,
        }
        if adapter_fault:
            out["agentGuardrail"] = (
                "Failure reproduced ONLY under OUMV adapter/sandbox — do NOT edit application business code; "
                "verify with native tests or bypass sandbox."
            )
        return out

    @classmethod
    def verify_chain(
        cls,
        steps: List[Dict[str, Any]],
        workspace_dir: Optional[str] = None,
        sandbox: Optional[dict] = None,
        side_effects: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """Distributed cross-service verify propagating X-OUMV-Sandbox-Session and traceparent."""
        import uuid as _uuid
        session_id = f"oumv-{_uuid.uuid4().hex[:16]}"
        traceparent = f"00-{_uuid.uuid4().hex}-{_uuid.uuid4().hex[:16]}-01"
        chain_results: List[Dict[str, Any]] = []
        merged_diffs: List[Dict[str, Any]] = []
        merged_se: List[Dict[str, Any]] = []
        first_fault: Optional[str] = None
        all_passed = True
        for step in steps:
            if not isinstance(step, dict):
                continue
            svc = str(step.get("service") or "").strip()
            tgt = str(step.get("target") or "").strip()
            if not tgt:
                continue
            step_payload = dict(step.get("payload") or {}) if isinstance(step.get("payload"), dict) else {}
            step_payload["sandboxSession"] = session_id
            step_payload["traceparent"] = traceparent
            if isinstance(step.get("expect"), dict):
                step_payload["expect"] = step["expect"]
            se = step.get("sideEffects") if isinstance(step.get("sideEffects"), dict) else side_effects
            if isinstance(se, dict):
                step_payload["sideEffects"] = se
            rt = f"service:{svc}" if svc else "auto"
            sres = cls.verify(target=tgt, payload=step_payload, runtime=rt, workspace_dir=workspace_dir, sandbox=sandbox)
            st = str(sres.get("status") or "failed").lower() if isinstance(sres, dict) else "failed"
            if st != "passed":
                all_passed = False
            fo = sres.get("faultOrigin") if isinstance(sres, dict) else None
            if fo and not first_fault:
                first_fault = str(fo)
            entry: Dict[str, Any] = {
                "service": svc or "default",
                "target": tgt,
                "status": "passed" if st == "passed" else ("unsupported" if st == "unsupported" else "failed"),
            }
            if isinstance(sres, dict):
                if isinstance(sres.get("statusCode"), int):
                    entry["statusCode"] = sres["statusCode"]
                if fo:
                    entry["faultOrigin"] = fo
                dbd = sres.get("dbDiff")
                if isinstance(dbd, dict):
                    entry["dbDiff"] = dbd
                    for td in dbd.get("tableDiffs") or []:
                        if isinstance(td, dict):
                            prefixed = dict(td)
                            prefixed["table"] = f"{svc}:{td.get('table')}" if svc else str(td.get("table") or "")
                            merged_diffs.append(prefixed)
                se_cap = sres.get("sideEffectsCaptured")
                if isinstance(se_cap, list) and se_cap:
                    entry["sideEffectsCaptured"] = se_cap
                    merged_se.extend(se_cap)
            chain_results.append(entry)
        out: Dict[str, Any] = {
            "status": "passed" if all_passed and chain_results else "failed",
            "sandboxSession": session_id,
            "traceparent": traceparent,
            "distributedChain": chain_results,
            "diff": {"chainSteps": len(chain_results)},
        }
        if merged_diffs:
            out["dbDiff"] = {"rollback": bool(sandbox and sandbox.get("mode") == "rollback"), "tableDiffs": merged_diffs}
        if merged_se:
            out["sideEffectsCaptured"] = merged_se
        if first_fault:
            out["faultOrigin"] = first_fault
        return out

    @classmethod
    def _static_verify(cls, target: str, action: str, payload: dict, workspace_dir: Optional[str], sandbox: Optional[dict]) -> Dict[str, Any]:
        """Offline verify: only what the static index can prove, labelled as such.

        A live runtime dispatches actions in memory; without one the gateway can
        still check the preconditions — the file exists, it parses, the OCC token
        matches, a named symbol is declared, and the route/symbol is present in
        the static surface. Those checks are named in ``scope.checked``; anything
        that needs execution is listed in ``scope.notExecuted``.
        """
        ws = os.path.abspath(workspace_dir or get_active_workspace() or safe_getcwd())
        raw = (target or "").strip()
        checks: Dict[str, Any] = {}
        checked: List[str] = []
        not_executed: List[str] = [
            "in-memory dispatch (no live OUMV runtime)",
            "end-to-end browser flow",
            "production behavior",
            "full test suite",
        ]
        failures: List[str] = []
        resolved_file = False
        found_static = False

        abs_path = raw if os.path.isabs(raw) else os.path.join(ws, raw)
        if raw and os.path.isfile(abs_path):
            # §12 boundary: verify is read-only, but reading a file outside the
            # workspace still leaks it to the caller. Refuse instead of hashing
            # and parsing whatever absolute path was passed.
            real_ws = os.path.realpath(ws)
            real_target = os.path.realpath(abs_path)
            if (real_target != real_ws and not real_target.startswith(real_ws + os.sep)) or cls._is_sensitive_path(ws, abs_path):
                return {
                    "status": "FAILED",
                    "mode": "OFFLINE_STATIC_VERIFY",
                    "target": raw,
                    "action": action,
                    "checks": {"boundary": {"path": raw, "insideWorkspace": False}},
                    "scope": {
                        "checked": ["workspace boundary"],
                        "notExecuted": not_executed,
                        "mode": "static",
                    },
                    "requiresRuntime": False,
                    "evidence": {
                        "provenance": "static",
                        "sourceAdapter": "tokensafe-graph-engine",
                        "confidence": "confirmed",
                    },
                    "hint": "verify reads only workspace files; pass a path inside the workspace.",
                }
            resolved_file = True
            abs_path = os.path.abspath(abs_path)
            rel = os.path.relpath(abs_path, ws).replace(os.sep, "/")
            if rel.startswith("../"):
                # Outside the workspace: keep the absolute path instead of a
                # traversal-looking relative one (verify is read-only).
                rel = abs_path.replace(os.sep, "/")
            checks["file"] = {"path": rel, "exists": True}
            checked.append("target file exists")
            current_version = cls._hash_version(abs_path)
            checks["currentVersion"] = current_version
            try:
                with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                    source = f.read()
            except OSError:
                source = ""
            if source and (is_background_job_path(rel) or contains_async_work_markers(source)):
                not_executed.insert(0, _ASYNC_SCOPE_NOTE)
            from tokensafe.syntax_guard import check_syntax
            checks["syntax"] = check_syntax(abs_path, source) if source else {"status": "skipped", "reason": "unreadable file"}
            checked.append("syntax check")
            if checks["syntax"].get("status") == "failed":
                failures.append(f"syntax check failed: {checks['syntax'].get('error') or 'parse error'}")
            expected = str(payload.get("expectedVersion") or "").strip()
            if expected:
                occ_ok = expected == current_version
                checks["occ"] = {"expected": expected, "current": current_version, "match": occ_ok}
                checked.append("OCC version")
                if not occ_ok:
                    failures.append(f"OCC version mismatch: expected {expected}, current is {current_version}")
            wanted_symbol = str(payload.get("symbol") or "").strip()
            if wanted_symbol:
                symbol_range = cls._resolve_symbol_range(ws, rel, wanted_symbol)
                checks["symbol"] = {
                    "name": wanted_symbol,
                    "found": bool(symbol_range),
                    "lines": list(symbol_range) if symbol_range else None,
                }
                checked.append("symbol presence")
                if not symbol_range:
                    failures.append(f"symbol '{wanted_symbol}' is not declared in {rel}")
            try:
                from tokensafe.graph_engine import GraphEngine
                surface = GraphEngine.get_instance(ws).get_static_oumv_slice(level="L1", target=rel)
                checks["staticSurface"] = {
                    "endpoints": len(surface.get("endpoints") or []),
                    "clientCalls": len(surface.get("clientCalls") or []),
                    "symbols": len(surface.get("matchingSymbols") or []),
                }
                checked.append("static surface (endpoints/client calls)")
            except Exception:
                checks["staticSurface"] = {"status": "unavailable"}
        elif raw:
            route_method = ""
            lookup = raw
            method_match = re.match(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(\S+)$", raw, re.IGNORECASE)
            if method_match:
                # The documented target format is 'POST /api/orders'; the static
                # index keys endpoints by path, so verify the method separately.
                route_method = method_match.group(1).upper()
                lookup = method_match.group(2)
            try:
                from tokensafe.graph_engine import GraphEngine
                surface = GraphEngine.get_instance(ws).get_static_oumv_slice(level="L1", target=lookup)
                endpoints = surface.get("endpoints") or []
                symbols = surface.get("matchingSymbols") or []
                if route_method and endpoints:
                    methods = sorted({str(item.get("method") or "").upper() for item in endpoints})
                    matched = [item for item in endpoints if str(item.get("method") or "").upper() == route_method]
                    checks["route"] = {
                        "path": lookup,
                        "method": route_method,
                        "methodMatch": bool(matched),
                        "availableMethods": methods,
                    }
                    checked.append("route method")
                    endpoints = matched
                found_static = bool(endpoints or symbols)
                checks["staticSurface"] = {
                    "endpoints": [
                        {"method": item.get("method"), "path": item.get("path") or item.get("route") or item.get("target")}
                        for item in endpoints[:10]
                    ],
                    "symbols": [
                        {"name": item.get("name"), "kind": item.get("kind"), "file": item.get("file")}
                        for item in symbols[:10]
                    ],
                }
                checked.append("static endpoint/symbol index lookup")
                candidate_files = []
                for item in list(endpoints or [])[:10] + list(symbols or [])[:10]:
                    rel_file = str(item.get("file") or "").replace("\\", "/")
                    if rel_file and rel_file not in candidate_files:
                        candidate_files.append(rel_file)
                async_hit = any(is_background_job_path(name) for name in candidate_files)
                if not async_hit:
                    for rel_file in candidate_files[:3]:
                        candidate = rel_file if os.path.isabs(rel_file) else os.path.join(ws, rel_file)
                        try:
                            if os.path.isfile(candidate) and os.path.getsize(candidate) <= 2 * 1024 * 1024:
                                with open(candidate, "r", encoding="utf-8", errors="replace") as fh:
                                    if contains_async_work_markers(fh.read()):
                                        async_hit = True
                                        break
                        except OSError:
                            continue
                if async_hit:
                    not_executed.insert(0, _ASYNC_SCOPE_NOTE)
            except Exception as exc:
                checks["staticSurface"] = {"status": "unavailable", "reason": str(exc)}

        if isinstance(payload, dict) and payload and raw.startswith(("/", "POST ", "PUT ", "PATCH ")):
            try:
                from tokensafe.schema_constraints import validate_payload_against_schema
                sc_res = validate_payload_against_schema(ws, raw, payload)
                if sc_res.get("status") != "unavailable":
                    checks["schemaConstraints"] = sc_res
                    checked.append("static schema constraints")
                    if sc_res.get("status") == "failed":
                        for v in sc_res.get("violations", []):
                            failures.append(f"schema constraint violation: {v.get('message')}")
            except Exception as _ts_exc:
                _ts_record_swallowed("oumv_gateway.schema_constraints", _ts_exc)

        checks["action"] = {
            "requested": action,
            "executed": False,
            "reason": "in-memory action dispatch requires a live OUMV runtime",
        }

        sandbox_note = None
        if isinstance(sandbox, dict) and sandbox.get("mode"):
            sandbox_note = {
                "requested": sandbox.get("mode"),
                "status": "unavailable offline",
                "reason": "sandbox rollback runs inside the live runtime's transaction",
            }
            not_executed.insert(0, "sandbox rollback")

        if failures:
            status = "FAILED"
            hint = "Static checks failed and need no runtime to reproduce; fix them, then re-run verify."
        elif resolved_file or found_static:
            # Not "PASSED": nothing was executed, and agents read a bare PASSED as
            # "the behaviour works".
            status = "STATIC_PASSED"
            hint = (
                "Static checks only. Start the runtime (`tokensafe dev` or `tokensafe run-backend ...`) "
                "for in-memory dispatch and surface diffs."
            )
        else:
            status = "UNKNOWN"
            hint = (
                "Target is not in the static index — that is not proof of absence (dynamic routes, "
                "generated files). Start the runtime for a real dispatch, or pass a file path."
            )

        unknowns: List[Dict[str, str]] = [
            {
                "area": "runtime_execution",
                "reason": item,
                "requires": "live_runtime" if "runtime" in item or "sandbox" in item or "async" in item else "test_execution",
            }
            for item in not_executed
        ]
        if status == "UNKNOWN":
            unknowns.insert(0, {
                "area": "static_target_missing",
                "reason": "Target was not found in the static graph index (could be dynamic or generated).",
                "requires": "live_runtime",
            })

        result: Dict[str, Any] = {
            "status": status,
            "mode": "OFFLINE_STATIC_VERIFY",
            "target": raw,
            "action": action,
            "checks": checks,
            "scope": {"checked": checked, "notExecuted": not_executed, "mode": "static"},
            "unknowns": unknowns,
            "requiresRuntime": True,
            "evidence": {
                "provenance": "static",
                "sourceAdapter": "tokensafe-graph-engine",
                # A target the static index does not contain proves nothing;
                # "confirmed" there was a claim the data did not support.
                "confidence": "unknown" if status == "UNKNOWN" else "confirmed",
            },
            "hint": hint,
        }
        if sandbox_note:
            result["sandbox"] = sandbox_note
        if failures:
            result["failures"] = failures
        return result

    # 6. Tool: oumv_graph — unified cross-stack intelligence graph (spec §11)
    @classmethod
    def graph(
        cls,
        query: str = "overview",
        target: Optional[str] = None,
        workspace_dir: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Any:
        """Unified & federated graph over static + contract + runtime evidence."""
        ws = workspace_dir or get_active_workspace()
        q = (query or "overview").strip()

        # Refuse unguarded full scans of multi-repo containers (prevents 30s timeouts).
        if ws and q != "federated":
            try:
                from tokensafe.mcp._shared import _multi_repo_children
                children = _multi_repo_children(ws)
            except Exception:
                children = []
            if len(children) >= 2:
                return {
                    "mode": "UNIFIED_CROSS_STACK_GRAPH",
                    "error": "MULTI_REPO_CONTAINER",
                    "workspace": ws,
                    "repos": children,
                    "hint": "This directory is a folder of multiple repositories. Pass workspace_dir='<repo>' for one repo or query='federated'.",
                }

        fe, be = cls.get_endpoints(workspace_dir=workspace_dir)
        svcs = cls.list_services(workspace_dir=workspace_dir)
        from tokensafe.cross_stack import (
            build_federated_graph,
            build_unified_graph,
            discover_federated_repos,
            impact_from_graph,
            who_depends_on,
        )

        if q == "federated":
            g = build_federated_graph(workspace_dir=ws, services=svcs, rpc_call=cls._rpc_call)
        elif q == "who_depends_on":
            full = build_unified_graph(workspace_dir=ws, fe=fe, be=be, services=svcs, rpc_call=cls._rpc_call)
            return who_depends_on(target or "", full)
        elif q == "impact":
            full = build_unified_graph(workspace_dir=ws, fe=fe, be=be, services=svcs, rpc_call=cls._rpc_call)
            return impact_from_graph(target or "", full)
        elif ws and discover_federated_repos(ws):
            g = build_federated_graph(workspace_dir=ws, services=svcs, rpc_call=cls._rpc_call)
        else:
            g = build_unified_graph(workspace_dir=ws, fe=fe, be=be, services=svcs, rpc_call=cls._rpc_call)

        if target:
            t = target.lower()
            g["nodes"] = [n for n in g.get("nodes", []) if t in str(n).lower()]
            g["edges"] = [e for e in g.get("edges", []) if t in (str(e.get("source", "")) + str(e.get("target", ""))).lower()]
            g["filteredBy"] = target

        lim = max(1, min(int(limit or 50), 200))
        off = max(0, int(offset or 0))
        all_nodes = g.get("nodes") or []
        all_edges = g.get("edges") or []
        total_nodes = len(all_nodes)
        total_edges = len(all_edges)
        if total_nodes > lim or total_edges > lim or off > 0:
            g["nodes"] = all_nodes[off:off + lim]
            g["edges"] = all_edges[off:off + lim]
            g["totalNodes"] = total_nodes
            g["totalEdges"] = total_edges
            g["truncated"] = (off + lim < total_nodes) or (off + lim < total_edges)
            if g["truncated"]:
                g["nextCursor"] = off + lim
        return g

    # 7. Tool: oumv index — repo-wide symbol search (spec §14, optional extension)
    _INDEX_MATCH_CAP = 50

    @classmethod
    def index(cls, query: str, kinds: Optional[List[str]] = None, limit: int = 25, workspace_dir: Optional[str] = None) -> Dict[str, Any]:
        """Repo-wide symbol search over the static code graph (spec `oumv/index`).

        Closes the largest remaining agent token sink: without it, "where is X
        defined / who calls Y" needs raw grep. Ranking: exact name > prefix >
        qualified-suffix > substring; reverse-edge count (who imports/calls this
        symbol) breaks ties. Falls back to the FTS5 content index when the graph
        holds nothing for the query, and labels that fallback honestly.
        """
        from tokensafe.graph_engine import GraphEngine
        ws = workspace_dir or get_active_workspace() or safe_getcwd()
        q = (query or "").strip()
        if not q:
            return {
                "workspace": ws,
                "query": query,
                "error": "VALIDATION_FAILED",
                "hint": "query is required (a symbol name, Type.member, or substring)",
            }
        kind_filter = {k.strip().lower() for k in (kinds or []) if str(k).strip()}

        graph = GraphEngine.get_instance(ws)
        q_lower = q.lower()
        scored: List[Tuple[int, int, str, Any]] = []  # (rank, -refs, sym_key, sym)
        for key, sym in getattr(graph, "symbols", {}).items():
            name = (sym.name or "").lower()
            if not name:
                continue
            if q_lower == name:
                rank = 0
            elif name.startswith(q_lower):
                rank = 1
            elif key.lower().endswith("." + q_lower) or key.lower().endswith("::" + q_lower) or name.endswith("." + q_lower):
                rank = 2
            elif q_lower in name or q_lower in (sym.signature or "").lower():
                rank = 3
            else:
                continue
            if kind_filter and sym.kind.lower() not in kind_filter:
                continue
            refs = len(getattr(graph, "rev_edges", {}).get(key, ()) or ())
            scored.append((rank, -refs, key, sym))

        scored.sort(key=lambda item: (item[0], item[1], item[2]))
        matches = [
            {
                "resourceId": f"{sym.kind}:{sym.name}@{sym.file_path}",
                "name": sym.name,
                "kind": sym.kind,
                "file": sym.file_path,
                "lines": [int(sym.line_start or 0), int(sym.line_end or 0)],
                "signature": (sym.signature or "").strip(),
                "refs": -neg_refs,
                "match": {0: "exact", 1: "prefix", 2: "qualified-suffix", 3: "substring"}[rank],
            }
            for rank, neg_refs, _key, sym in scored[:limit]
        ]
        provenance = "static-graph"
        note = ""
        fts_corpus_files: Optional[int] = None
        fts_total = 0
        if not matches:
            provenance = "fts-content-index"
            try:
                from tokensafe.fts_index import CodeFTSIndex
                fts = CodeFTSIndex(ws)
                fts_corpus_files = fts.indexed_file_count()
                if fts_corpus_files <= 0:
                    note = (
                        "symbol index had no match and the FTS corpus is empty; "
                        "run `tokensafe index` to build it, or pass a symbol name"
                    )
                elif kind_filter and "text" not in kind_filter:
                    note = (
                        "no symbol matched; content fallback skipped because "
                        "kinds excludes 'text'"
                    )
                else:
                    fts_rows = fts.search(q, limit=max(limit * 4, 50)) or []
                    deduped = _dedupe_fts_rows(fts_rows)
                    fts_total = len(deduped)
                    matches = deduped[:limit]
                    if fts_rows and not deduped:
                        note = (
                            "all content matches were locale catalogs, generated "
                            "code or docs/assets"
                        )
            except Exception as exc:
                matches = []
                note = f"content fallback unavailable: {exc}"
        matches = matches[: cls._INDEX_MATCH_CAP]
        result = {
            "workspace": ws,
            "query": q,
            "matches": matches,
            "totalMatches": len(scored) if provenance == "static-graph" else fts_total,
            "truncated": (len(scored) if provenance == "static-graph" else fts_total) > len(matches),
            "provenance": provenance,
            "evidence": {
                "provenance": "static",
                "confidence": "confirmed",
                "sourceAdapter": "tokensafe-graph-engine" if provenance == "static-graph" else "tokensafe-fts-index",
            },
        }
        if fts_corpus_files is not None:
            result["corpusFiles"] = fts_corpus_files
        if note:
            result["note"] = note
        return result

    # 8. Tool: oumv preview — dry-run diff before commit (spec `oumv/previewEdit`)
    @classmethod
    @_tracks_request
    def preview(cls, path: str, symbol: Optional[str] = None, replacement: Optional[str] = None,
                expected_version: Optional[str] = None, batch: Optional[List[dict]] = None,
                runtime: str = "auto", workspace_dir: Optional[str] = None) -> Any:
        """Dry-run an edit: returns the would-be result WITHOUT writing anything.

        Delegates to a live runtime implementing `oumv/previewEdit` when one is
        connected. Without a live runtime, only the honest subset is served
        offline: a whole-file replacement preview (real unified diff against the
        current bytes + syntax check). Symbol-level offline preview is refused
        instead of guessing a diff the runtime never computed.
        """
        ws = workspace_dir or get_active_workspace() or safe_getcwd()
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
        try:
            url = cls._resolve_client_url(runtime=runtime, target=path, workspace_dir=workspace_dir)
            res = cls._rpc_call(url, "oumv/previewEdit", params)
            if isinstance(res, dict):
                res.setdefault("mode", "LIVE_RUNTIME_PREVIEW")
            return res
        except OUMVRpcError as e:
            if e.transport == "refused":
                cls._forget_endpoint(url)
                return cls.preview(path, symbol=symbol, replacement=replacement,
                                   expected_version=expected_version, batch=batch,
                                   runtime=runtime, workspace_dir=workspace_dir)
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

    # 9. Tool: oumv build — run the runtime's build/test command (spec §14.3)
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

    # 10. Tool: oumv cancel — cooperative cancellation by requestId (spec §3)
    @classmethod
    def cancel(cls, request_id: Optional[str] = None, target: Optional[str] = None,
               runtime: str = "auto", workspace_dir: Optional[str] = None) -> Any:
        """Proxies `oumv/cancel`.

        Cancellation is cooperative and best-effort: the runtime answers
        `{"cancelled": bool}` — a request that already finished is not an error.
        There is no offline fallback, because a cancellation no runtime received
        is not a cancellation.
        """
        cls.mark_oumv_used(workspace_dir)
        request_id = (request_id or "").strip()
        target = (target or "").strip()
        if not request_id and not target:
            raise ValueError("cancel needs requestId or target='last'")
        url: Optional[str] = None
        if not request_id:
            if target.lower() != "last":
                raise ValueError("cancel target must be 'last' (or pass requestId)")
            found = cls.last_inflight(workspace_dir)
            if not found:
                return {
                    "cancelled": False,
                    "requestId": None,
                    "reason": "no OUMV request is in flight for this workspace",
                }
            request_id, url = found
        else:
            url = cls._inflight_url(workspace_dir, request_id)
        params: Dict[str, Any] = {"requestId": request_id}
        if not url:
            url = cls._resolve_client_url(runtime=runtime, workspace_dir=workspace_dir)
        try:
            res = cls._rpc_call(url, "oumv/cancel", params)
        except OUMVRpcError as e:
            if not _is_method_missing(e):
                raise
            raise OUMVUnsupportedMethodError(str(e), code=e.code)
        if isinstance(res, dict):
            res.setdefault("requestId", request_id)
            if "evidence" not in res:
                res["evidence"] = {"provenance": "runtime", "confidence": "confirmed", "sourceAdapter": "live-devserver"}
        return res

    @classmethod
    def cancel_inflight(cls, request_id: str) -> Optional[Any]:
        """Forwards `oumv/cancel` for `request_id` if it is in flight in any workspace.

        Used by the MCP transport when the client sends `notifications/cancelled`
        (or a call times out): the transport knows the requestId it assigned, not
        the workspace key. Returns the runtime's answer, or None when nothing with
        that id is in flight (the call never reached a runtime). Never raises.
        """
        rid = str(request_id or "").strip()
        if not rid:
            return None
        with _INFLIGHT_LOCK:
            url = next((per_ws[rid]["url"] for per_ws in _INFLIGHT.values() if rid in per_ws), None)
        if not url:
            return None
        try:
            return cls._rpc_call(url, "oumv/cancel", {"requestId": rid})
        except Exception:
            return None

    @classmethod
    def inflight(cls, workspace_dir: Optional[str] = None) -> List[Dict[str, Any]]:
        """In-flight requests of this workspace, oldest first (snapshot)."""
        key = cls._ws_key(workspace_dir)
        with _INFLIGHT_LOCK:
            return [
                {"requestId": rid, "url": e["url"], "method": e["method"], "startedAt": e["startedAt"]}
                for rid, e in _INFLIGHT.get(key, {}).items()
            ]

    @classmethod
    def last_inflight(cls, workspace_dir: Optional[str] = None) -> Optional[Tuple[str, str]]:
        """(requestId, url) of the most recent in-flight request, or None."""
        items = cls.inflight(workspace_dir)
        if not items:
            return None
        return items[-1]["requestId"], items[-1]["url"]

    @classmethod
    def _inflight_url(cls, workspace_dir: Optional[str], request_id: str) -> Optional[str]:
        with _INFLIGHT_LOCK:
            entry = _INFLIGHT.get(cls._ws_key(workspace_dir), {}).get(request_id)
            return entry["url"] if entry else None

    @staticmethod
    def _hash_version(abs_path: str) -> Optional[str]:
        import hashlib as _hashlib
        if not os.path.isfile(abs_path):
            return None
        with open(abs_path, "rb") as f:
            return "sha256:" + _hashlib.sha256(f.read()).hexdigest()

    @classmethod
    def diagnose(
        cls,
        target: Optional[str] = None,
        workspace_dir: Optional[str] = None,
        max_tokens: int = 900,
    ) -> Dict[str, Any]:
        """1-call Runtime Root-Cause Diagnose packet (<= 900 tokens).

        Correlates L4 runtime traces across frontend/backend by W3C
        `traceparent`, collects errors / HTTP >= 400 responses, and pairs with
        static `understand(causality)` in one compact response.
        """
        from tokensafe.tokenizer import count_tokens
        ws = workspace_dir or get_active_workspace() or safe_getcwd()
        packet: Dict[str, Any] = {
            "workspace": ws,
            "target": target,
            "errors": [],
            "correlatedTraces": [],
            "causality": None,
        }
        try:
            obs = cls.observe(level="L4", target=target, workspace_dir=ws)
            traces = []
            if isinstance(obs, dict):
                traces = obs.get("traces") or (obs.get("data") or {}).get("traces") or []
                if not traces and isinstance(obs.get("payload"), dict):
                    traces = obs["payload"].get("traces") or []
            by_tp: Dict[str, List[Dict[str, Any]]] = {}
            for tr in traces:
                if not isinstance(tr, dict):
                    continue
                status = tr.get("status") or tr.get("statusCode") or 0
                if tr.get("error") or (isinstance(status, int) and status >= 400):
                    packet["errors"].append({
                        "url": tr.get("url") or tr.get("path"),
                        "status": status,
                        "error": str(tr.get("error") or "")[:160],
                        "traceparent": tr.get("traceparent"),
                    })
                tp = str(tr.get("traceparent") or "").strip()
                if tp:
                    by_tp.setdefault(tp, []).append({
                        "url": tr.get("url") or tr.get("path"),
                        "status": status,
                        "source": tr.get("source") or tr.get("layer") or "runtime",
                    })
            for tp, items in list(by_tp.items())[:5]:
                if len(items) >= 2:
                    packet["correlatedTraces"].append({"traceparent": tp, "hops": items[:4]})
        except Exception as exc:
            packet["observeNote"] = str(exc)[:140]
        if target:
            try:
                packet["causality"] = cls.understand(query="causality", target=target, workspace_dir=ws)
            except Exception as exc:
                packet["causalityNote"] = str(exc)[:140]
        packet["errors"] = packet["errors"][:5]
        # Bound packet size strictly
        while count_tokens(json.dumps(packet, ensure_ascii=False)) > max_tokens:
            if packet["causality"] is not None:
                packet["causality"] = {"truncated": True}
            elif len(packet["errors"]) > 2:
                packet["errors"].pop()
            elif packet["correlatedTraces"]:
                packet["correlatedTraces"].pop()
            else:
                break
        return packet

_DEFAULT_HANDSHAKE_OBJ = OUMVGateway.__dict__["_handshake"]
_DEFAULT_RPC_CALL_OBJ = OUMVGateway.__dict__["_rpc_call"]
_DEFAULT_RPC_SEND_OBJ = OUMVGateway.__dict__["_rpc_send"]
