"""TokenSafe Multi-Server MCP Gateway CLI (`tokensafe gateway`).

Wraps N third-party MCP servers (20K-45K tok of declared schemas) behind the
2 meta-tools of ``MCPMultiplexer`` (``mcp_discover`` + ``mcp_call`` ~220 tok)
with lazy child-process spawning and automatic structural output compaction
(``fold_tool_text`` including ``JsonTabularReducer`` and ``DomCompactor``).

Config path (default): ``<data_dir>/gateway.json``
Catalog cache:         ``<data_dir>/gateway_catalog.json``
"""
from __future__ import annotations

from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
from collections import deque
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.atomic_io import write_text_atomic
from tokensafe.mcp_proxy import GATEWAY_META_TOOLS, MCPMultiplexer, fold_tool_text
from tokensafe.paths import resolve_data_dir
from tokensafe.stdio_io import ensure_utf8_stdio

DEFAULT_GATEWAY_CONFIG = "gateway.json"
DEFAULT_CATALOG_CACHE = "gateway_catalog.json"
DEFAULT_CHILD_TIMEOUT_S = 30.0
_STDERR_MAX_BYTES = 4096
_SKIP_SERVER_NAMES = frozenset({"tokensafe", "tokensafe-gateway", "tokensafe_gateway"})


def default_gateway_config_path() -> str:
    return os.path.join(resolve_data_dir(), DEFAULT_GATEWAY_CONFIG)


def default_catalog_cache_path() -> str:
    return os.path.join(resolve_data_dir(), DEFAULT_CATALOG_CACHE)


def load_gateway_config(config_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    path = config_path or default_gateway_config_path()
    if not os.path.exists(path):
        return {}
    with open(path, "rb") as fh:
        data = fh.read()
    if not data.strip():
        return {}
    try:
        raw = json.loads(data.decode("utf-8-sig"))
    except ValueError as exc:
        # Not {}: a migration would then save over the servers listed in it.
        raise ValueError(f"Gateway config {path} is not valid JSON ({exc}). Fix or remove that file.") from exc
    servers = raw.get("servers") if isinstance(raw, dict) else None
    if not isinstance(servers, dict):
        servers = raw.get("mcpServers") if isinstance(raw, dict) else None
    if not isinstance(servers, dict):
        return {}
    return {
        str(name): dict(spec)
        for name, spec in servers.items()
        if isinstance(spec, dict) and spec.get("command")
    }


def load_catalog_cache(catalog_path: Optional[str] = None) -> Dict[str, List[Dict[str, Any]]]:
    path = catalog_path or default_catalog_cache_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            return {
                str(k): v
                for k, v in raw.items()
                if isinstance(v, list)
            }
    except Exception as exc:
        _ts_record_swallowed("mcp_gateway", exc)
    return {}


def save_catalog_cache(catalog: Dict[str, List[Dict[str, Any]]], catalog_path: Optional[str] = None) -> str:
    path = catalog_path or default_catalog_cache_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    write_text_atomic(path, json.dumps(catalog, ensure_ascii=False, indent=2))
    return path


class _ChildMCPClient:
    """Lazy stdio JSON-RPC 2.0 client for a single downstream MCP server."""

    def __init__(self, name: str, spec: Dict[str, Any]):
        self.name = name
        self.spec = spec
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._next_id = 1
        self._initialized = False
        self._stdout_q: "queue.Queue[Optional[str]]" = queue.Queue(maxsize=1024)
        self._stdout_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._stderr_lock = threading.Lock()
        self._stderr_buf: "deque[bytes]" = deque()
        self._stderr_bytes = 0

    def _timeout_s(self) -> float:
        raw = self.spec.get("timeout")
        if raw is None:
            raw = os.environ.get("TOKENSAFE_GATEWAY_TIMEOUT_S", str(DEFAULT_CHILD_TIMEOUT_S))
        try:
            val = float(raw)
            return val if val > 0 else DEFAULT_CHILD_TIMEOUT_S
        except (TypeError, ValueError):
            return DEFAULT_CHILD_TIMEOUT_S

    def recent_stderr(self) -> str:
        with self._stderr_lock:
            return b"".join(self._stderr_buf).decode("utf-8", errors="replace").strip()

    def _stderr_reader(self, proc: subprocess.Popen) -> None:
        stream = proc.stderr
        if stream is None:
            return
        try:
            while True:
                line = stream.readline(4096)
                if not line:
                    break
                data = line.encode("utf-8", errors="replace")
                with self._stderr_lock:
                    self._stderr_buf.append(data)
                    self._stderr_bytes += len(data)
                    while self._stderr_bytes > _STDERR_MAX_BYTES and self._stderr_buf:
                        dropped = self._stderr_buf.popleft()
                        self._stderr_bytes -= len(dropped)
        except Exception:
            pass

    def _stdout_reader(self, proc: subprocess.Popen, out_q: "queue.Queue[Optional[str]]") -> None:
        stream = proc.stdout
        try:
            if stream is not None:
                while True:
                    line = stream.readline()
                    if not line:
                        break
                    out_q.put(line)
        except Exception:
            pass
        finally:
            out_q.put(None)

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _cleanup_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        self._stdout_thread = None
        self._stderr_thread = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                if os.name == "posix":
                    import signal as _sig
                    try:
                        os.killpg(os.getpgid(proc.pid), _sig.SIGTERM)
                    except OSError:
                        proc.terminate()
                else:
                    proc.terminate()
                proc.wait(timeout=1.5)
        except Exception:
            try:
                if os.name == "posix":
                    import signal as _sig
                    try:
                        os.killpg(os.getpgid(proc.pid), _sig.SIGKILL)
                    except OSError:
                        proc.kill()
                else:
                    proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
        for stream_name in ("stdin", "stdout", "stderr"):
            stream = getattr(proc, stream_name, None)
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def _start_locked(self) -> None:
        if self.is_running():
            return
        if self._proc is not None:
            self._cleanup_locked()
        cmd = [str(self.spec["command"])] + [str(a) for a in (self.spec.get("args") or [])]
        env = os.environ.copy()
        extra_env = self.spec.get("env")
        if isinstance(extra_env, dict):
            for k, v in extra_env.items():
                env[str(k)] = str(v)
        cwd = self.spec.get("cwd") or None
        with self._stderr_lock:
            self._stderr_buf.clear()
            self._stderr_bytes = 0
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            cwd=cwd,
            start_new_session=(os.name == "posix"),
        )
        out_q: "queue.Queue[Optional[str]]" = queue.Queue(maxsize=1024)
        self._proc = proc
        self._stdout_q = out_q
        self._initialized = False
        try:
            self._stderr_thread = threading.Thread(
                target=self._stderr_reader, args=(proc,), daemon=True,
            )
            self._stdout_thread = threading.Thread(
                target=self._stdout_reader, args=(proc, out_q), daemon=True,
            )
            self._stderr_thread.start()
            self._stdout_thread.start()
        except Exception:
            self._cleanup_locked()
            raise

    def _send_locked(self, payload: Dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            self._cleanup_locked()
            raise RuntimeError(f"MCP child '{self.name}' stdin is closed")
        try:
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            stderr_tail = self.recent_stderr()
            self._cleanup_locked()
            suffix = f" (stderr: {stderr_tail[-300:]})" if stderr_tail else ""
            raise RuntimeError(f"MCP child '{self.name}' write failed: {exc}{suffix}") from exc

    def _recv_id_locked(self, target_id: int) -> Dict[str, Any]:
        if self._proc is None:
            raise RuntimeError(f"MCP child '{self.name}' is not running")
        timeout_s = self._timeout_s()
        deadline = time.monotonic() + timeout_s
        out_q = self._stdout_q
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stderr_tail = self.recent_stderr()
                self._cleanup_locked()
                suffix = f" (stderr: {stderr_tail[-300:]})" if stderr_tail else ""
                raise TimeoutError(
                    f"MCP child '{self.name}' timed out after {timeout_s:.1f}s waiting for id={target_id}{suffix}"
                )
            try:
                line = out_q.get(timeout=remaining)
            except queue.Empty as exc:
                stderr_tail = self.recent_stderr()
                self._cleanup_locked()
                suffix = f" (stderr: {stderr_tail[-300:]})" if stderr_tail else ""
                raise TimeoutError(
                    f"MCP child '{self.name}' timed out after {timeout_s:.1f}s waiting for id={target_id}{suffix}"
                ) from exc
            if line is None:
                stderr_tail = self.recent_stderr()
                self._cleanup_locked()
                suffix = f" (stderr: {stderr_tail[-300:]})" if stderr_tail else ""
                raise RuntimeError(f"MCP child '{self.name}' closed stdout unexpectedly{suffix}")
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and type(msg.get("id")) is int and msg.get("id") == target_id:
                return msg

    def request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            self._start_locked()
            if not self._initialized and method != "initialize":
                init_id = self._next_id
                self._next_id += 1
                self._send_locked({
                    "jsonrpc": "2.0",
                    "id": init_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "tokensafe-gateway", "version": "1.0.0"},
                    },
                })
                init_resp = self._recv_id_locked(init_id)
                if isinstance(init_resp, dict) and "error" in init_resp:
                    err = init_resp["error"]
                    emsg = err.get("message") if isinstance(err, dict) else str(err)
                    raise RuntimeError(f"MCP child '{self.name}' initialize failed: {emsg}")
                self._send_locked({"jsonrpc": "2.0", "method": "notifications/initialized"})
                self._initialized = True

            req_id = self._next_id
            self._next_id += 1
            msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                msg["params"] = params
            self._send_locked(msg)
            return self._recv_id_locked(req_id)

    def close(self) -> None:
        with self._lock:
            self._cleanup_locked()


class MCPGateway:
    """Lazy-spawning multi-server MCP multiplexer with structural output compaction."""

    def __init__(
        self,
        servers: Dict[str, Dict[str, Any]],
        catalog: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        catalog_path: Optional[str] = None,
    ):
        self.servers = dict(servers or {})
        self.catalog_path = catalog_path
        self._children: Dict[str, _ChildMCPClient] = {}
        self._lock = threading.Lock()
        initial_catalog = dict(catalog) if catalog is not None else load_catalog_cache(catalog_path)
        self.mux = MCPMultiplexer(catalog=initial_catalog, invoker=self._invoke_child)

    def _get_child(self, server_name: str) -> _ChildMCPClient:
        with self._lock:
            if server_name not in self.servers:
                raise KeyError(f"Unknown MCP server '{server_name}'")
            child = self._children.get(server_name)
            if child is None:
                child = _ChildMCPClient(server_name, self.servers[server_name])
                self._children[server_name] = child
            return child

    def child_is_running(self, server_name: str) -> bool:
        with self._lock:
            child = self._children.get(server_name)
            return bool(child and child.is_running())

    def discover_all(self, persist: bool = True) -> Dict[str, List[Dict[str, Any]]]:
        catalog: Dict[str, List[Dict[str, Any]]] = {}
        for name in sorted(self.servers.keys()):
            child = self._get_child(name)
            try:
                resp = child.request("tools/list", {})
                tools = ((resp.get("result") or {}).get("tools") or []) if isinstance(resp, dict) else []
                if isinstance(tools, list):
                    catalog[name] = tools
                    self.mux.register_tools(name, tools)
            except Exception as exc:
                _ts_record_swallowed("mcp_gateway", exc)
                catalog[name] = []
            finally:
                child.close()
        if persist:
            try:
                save_catalog_cache(catalog, self.catalog_path)
            except Exception as exc:
                _ts_record_swallowed("mcp_gateway", exc)
        return catalog

    def _invoke_child(self, server: str, tool: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        child = self._get_child(server)
        resp = child.request("tools/call", {"name": tool, "arguments": arguments or {}})
        if "error" in resp:
            err = resp["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            return {"isError": True, "content": [{"type": "text", "text": f"Error from {server}.{tool}: {msg}"}]}
        result = resp.get("result")
        if not isinstance(result, dict):
            return {"content": [{"type": "text", "text": str(result)}]}
        # Folding happens once in MCPMultiplexer.call_tool (avoid double-folding stash anchors).
        return result

    def handle_jsonrpc(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(msg, dict):
            return None
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        raw_params = msg.get("params")
        params: Dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

        if req_id is None:
            return None  # notification

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "tokensafe-gateway", "version": "1.0.0"},
                },
            }
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": list(GATEWAY_META_TOOLS)},
            }
        if method == "tools/call":
            tname = str(params.get("name") or "")
            raw_args = params.get("arguments")
            args: Dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
            if tname == "mcp_discover":
                q = str(args.get("query") or "")
                srv = args.get("server")
                try:
                    lim = int(args.get("limit") or 5)
                except (TypeError, ValueError):
                    lim = 5
                found = self.mux.discover(q, server=srv, limit=lim)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(found, ensure_ascii=False, separators=(",", ":"))}]
                    },
                }
            if tname == "mcp_call":
                srv = str(args.get("server") or "")
                tool = str(args.get("tool") or "")
                targs = args.get("arguments") if isinstance(args.get("arguments"), dict) else {}
                try:
                    res = self.mux.call_tool(srv, tool, targs)
                    return {"jsonrpc": "2.0", "id": req_id, "result": res}
                except Exception as exc:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": f"Gateway call failed ({srv}.{tool}): {exc}"}],
                        },
                    }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown gateway tool: {tname}"},
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def close(self) -> None:
        with self._lock:
            children = list(self._children.values())
            self._children.clear()
        for ch in children:
            ch.close()


def _is_tokensafe_server(name: str, spec: Dict[str, Any]) -> bool:
    if name.lower() in _SKIP_SERVER_NAMES:
        return True
    cmd = str(spec.get("command") or "").lower()
    args_list = [str(a).lower() for a in (spec.get("args") or [])]
    args = " ".join(args_list)
    if "tokensafe-mcp" in cmd or ("tokensafe" in cmd and ("mcp" in args or "gateway" in args)):
        return True
    if "-m" in args_list:
        idx = args_list.index("-m")
        if idx + 1 < len(args_list) and args_list[idx + 1] in ("tokensafe", "tokensafe.cli", "tokensafe.mcp_server", "tokensafe.mcp_gateway"):
            return True
    return False


def wrap_client_config(
    config_path: str,
    gateway_config_path: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Migrate third-party ``mcpServers`` entries into ``gateway.json`` behind one gateway entry."""
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"Client MCP config not found: {config_path}")
    with open(config_path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict) or not isinstance(cfg.get("mcpServers"), dict):
        raise ValueError(f"No 'mcpServers' object found in {config_path}")

    gw_path = gateway_config_path or default_gateway_config_path()
    existing_gw = load_gateway_config(gw_path)
    mcp_servers = cfg["mcpServers"]
    migrated: List[str] = []
    kept: Dict[str, Any] = {}
    new_gw_servers = dict(existing_gw)

    for name, spec in mcp_servers.items():
        if not isinstance(spec, dict) or _is_tokensafe_server(name, spec) or not spec.get("command"):
            kept[name] = spec
            continue
        if name in new_gw_servers and new_gw_servers[name] != spec:
            # Keep distinct conflicting server definition in client config instead of overwriting.
            kept[name] = spec
            continue
        new_gw_servers[name] = spec
        migrated.append(name)

    if migrated:
        import shutil as _sh
        _ts_bin = _sh.which("tokensafe")
        _abs_gw = os.path.abspath(gw_path)
        if _ts_bin:
            kept["tokensafe-gateway"] = {
                "command": _ts_bin,
                "args": ["gateway", "serve", "--config", _abs_gw],
            }
        else:
            kept["tokensafe-gateway"] = {
                "command": sys.executable,
                "args": ["-m", "tokensafe.cli", "gateway", "serve", "--config", _abs_gw],
            }

    result = {
        "dry_run": dry_run,
        "client_config": config_path,
        "gateway_config": gw_path,
        "migrated": migrated,
        "kept": sorted(kept.keys()),
        "backup": "",
    }
    if not dry_run and migrated:
        backup_path = f"{config_path}.bak"
        if not os.path.islink(backup_path) and not os.path.isfile(backup_path):
            shutil.copy2(config_path, backup_path)
        result["backup"] = backup_path if os.path.isfile(backup_path) else ""
        os.makedirs(os.path.dirname(gw_path) or ".", exist_ok=True)
        _gw_tmp = f"{gw_path}.tmp.{os.getpid()}"
        _gw_fd = os.open(_gw_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(_gw_fd, "w", encoding="utf-8") as _gw_fh:
            _gw_fh.write(json.dumps({"servers": new_gw_servers}, ensure_ascii=False, indent=2))
        os.replace(_gw_tmp, gw_path)
        new_cfg = dict(cfg)
        new_cfg["mcpServers"] = kept
        write_text_atomic(config_path, json.dumps(new_cfg, ensure_ascii=False, indent=2))
    return result


_OPT_OUT_MARKER = "gateway_absorb_optout"


def _gateway_optout_path() -> str:
    return os.path.join(resolve_data_dir(), _OPT_OUT_MARKER)


def gateway_auto_absorb_enabled() -> bool:
    """True unless explicitly opted out via env, config.json, or `gateway restore`."""
    raw = os.environ.get("TOKENSAFE_AUTO_GATEWAY", "")
    if raw.strip():
        return raw.strip().lower() not in ("0", "false", "no", "off")
    try:
        from tokensafe.config_store import read_config
        cfg_val = read_config().get("auto_gateway")
        if cfg_val is False:
            return False
    except Exception as exc:
        _ts_record_swallowed("mcp_gateway", exc)
    return not os.path.isfile(_gateway_optout_path())


def default_host_mcp_configs() -> Dict[str, List[str]]:
    """Known host MCP config JSON paths keyed by logical host name."""
    home = os.path.expanduser("~")
    return {
        "claude_code": [
            os.path.join(home, ".claude.json"),
            os.path.join(home, ".claude", "mcp.json"),
        ],
        "cursor": [os.path.join(home, ".cursor", "mcp.json")],
        "gemini": [os.path.join(home, ".gemini", "antigravity", "mcp_config.json")],
        "windsurf": [os.path.join(home, ".codeium", "windsurf", "mcp_config.json")],
        "zcode": [os.path.join(home, ".zcode", "mcp.json")],
    }


def _absorb_backup_path(config_path: str) -> str:
    return f"{config_path}.tokensafe-gateway-backup"


def _count_third_party_servers(mcp_servers: Dict[str, Any]) -> List[str]:
    third_party: List[str] = []
    for name, spec in mcp_servers.items():
        if not isinstance(spec, dict):
            continue
        if _is_tokensafe_server(name, spec):
            continue
        # Only stdio servers (with command) can be multiplexed safely by gateway.py.
        if spec.get("command"):
            third_party.append(name)
    return third_party


def absorb_host_mcp_configs(
    hosts: Optional[List[str]] = None,
    *,
    gateway_config_path: Optional[str] = None,
    dry_run: bool = False,
    min_servers: int = 2,
    host_map: Optional[Dict[str, List[str]]] = None,
    respect_optout: bool = False,
    discover: bool = False,
) -> Dict[str, Any]:
    """Zero-touch migration of third-party stdio MCP servers behind `tokensafe-gateway`.

    Backs up every touched file to `<file>.tokensafe-gateway-backup`, skips
    configs with fewer than `min_servers` third-party stdio servers, and never
    absorbs `tokensafe` or `tokensafe-gateway` itself.
    """
    summary: Dict[str, Any] = {
        "dry_run": dry_run,
        "skipped_reason": "",
        "gateway_config": gateway_config_path or default_gateway_config_path(),
        "absorbed": [],
        "total_migrated": 0,
        "errors": [],
    }
    if respect_optout and not gateway_auto_absorb_enabled():
        summary["skipped_reason"] = "opted_out"
        return summary

    target_map = host_map if host_map is not None else default_host_mcp_configs()
    want_hosts = {h.strip().lower() for h in hosts} if hosts else None
    gw_path = gateway_config_path or default_gateway_config_path()

    # Explicit `absorb` clears a prior `gateway restore` opt-out marker.
    if not dry_run and not respect_optout:
        try:
            opt_path = _gateway_optout_path()
            if os.path.isfile(opt_path):
                os.remove(opt_path)
        except OSError as exc:
            _ts_record_swallowed("mcp_gateway", exc)

    seen_paths: set[str] = set()
    for host, paths in target_map.items():
        if want_hosts and host.lower() not in want_hosts:
            continue
        for cfg_path in paths:
            real_p = os.path.realpath(cfg_path) if os.path.exists(cfg_path) else cfg_path
            if real_p in seen_paths or not os.path.isfile(cfg_path):
                continue
            seen_paths.add(real_p)
            try:
                with open(cfg_path, "r", encoding="utf-8") as fh:
                    cfg = json.load(fh)
            except Exception as exc:
                _ts_record_swallowed("mcp_gateway", exc)
                summary["errors"].append({"host": host, "path": cfg_path, "error": str(exc)})
                continue
            mcp_servers = cfg.get("mcpServers") if isinstance(cfg, dict) else None
            if not isinstance(mcp_servers, dict):
                continue
            candidates = _count_third_party_servers(mcp_servers)
            if len(candidates) < max(1, int(min_servers)):
                continue
            try:
                backup_p = _absorb_backup_path(cfg_path)
                if not dry_run and not os.path.isfile(backup_p):
                    shutil.copy2(cfg_path, backup_p)
                res = wrap_client_config(cfg_path, gateway_config_path=gw_path, dry_run=dry_run)
                if res.get("migrated"):
                    if not dry_run:
                        res["backup"] = backup_p
                    summary["absorbed"].append({"host": host, **res})
                    summary["total_migrated"] += len(res["migrated"])
            except Exception as exc:
                _ts_record_swallowed("mcp_gateway", exc)
                summary["errors"].append({"host": host, "path": cfg_path, "error": str(exc)})

    if discover and not dry_run and summary["total_migrated"] > 0:
        try:
            servers = load_gateway_config(gw_path)
            gw = MCPGateway(servers=servers)
            try:
                gw.discover_all(persist=True)
            finally:
                gw.close()
        except Exception as exc:
            _ts_record_swallowed("mcp_gateway", exc)
            summary["errors"].append({"host": "gateway", "path": gw_path, "error": str(exc)})
    return summary


def restore_host_mcp_configs(
    hosts: Optional[List[str]] = None,
    *,
    host_map: Optional[Dict[str, List[str]]] = None,
    mark_optout: bool = True,
) -> Dict[str, Any]:
    """Restore host MCP configs from `.tokensafe-gateway-backup` (or `.bak`)."""
    target_map = host_map if host_map is not None else default_host_mcp_configs()
    want_hosts = {h.strip().lower() for h in hosts} if hosts else None
    restored: List[Dict[str, str]] = []
    errors: List[Dict[str, str]] = []
    seen_paths: set[str] = set()

    for host, paths in target_map.items():
        if want_hosts and host.lower() not in want_hosts:
            continue
        for cfg_path in paths:
            _real_cfg = os.path.realpath(cfg_path)
            if _real_cfg in seen_paths:
                continue
            seen_paths.add(_real_cfg)
            backup_p = _absorb_backup_path(cfg_path)
            if not os.path.isfile(backup_p):
                alt = f"{cfg_path}.bak"
                if os.path.isfile(alt):
                    backup_p = alt
                else:
                    continue
            try:
                with open(backup_p, "r", encoding="utf-8") as fh:
                    raw = fh.read()
                json.loads(raw)  # validate JSON before overwriting host config
                write_text_atomic(cfg_path, raw)
                restored.append({"host": host, "path": cfg_path, "from": backup_p})
            except Exception as exc:
                _ts_record_swallowed("mcp_gateway", exc)
                errors.append({"host": host, "path": cfg_path, "error": str(exc)})

    if mark_optout:
        try:
            opt_path = _gateway_optout_path()
            os.makedirs(os.path.dirname(opt_path), exist_ok=True)
            write_text_atomic(opt_path, f"restored_at={int(time.time())}\n")
        except OSError as exc:
            _ts_record_swallowed("mcp_gateway", exc)

    return {"restored": restored, "errors": errors, "opt_out_saved": mark_optout}


def serve_gateway_stdio(config_path: Optional[str] = None, catalog_path: Optional[str] = None) -> None:
    ensure_utf8_stdio()
    servers = load_gateway_config(config_path)
    gw = MCPGateway(servers=servers, catalog_path=catalog_path)
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            try:
                resp = gw.handle_jsonrpc(msg)
            except Exception as exc:
                _ts_record_swallowed("mcp_gateway", exc)
                req_id = msg.get("id") if isinstance(msg, dict) else None
                resp = (
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32603, "message": f"Internal gateway error: {exc}"},
                    }
                    if req_id is not None
                    else None
                )
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        gw.close()
