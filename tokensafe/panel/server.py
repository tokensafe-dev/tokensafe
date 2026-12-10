"""Zero-dependency HTTP server for the TokenSafe control panel.

Loopback only by default. Every API call must carry the per-run token printed
into the page (``X-Panel-Token``); mutations additionally require a same-origin
``Origin``/``Sec-Fetch-Site``. Static files are served from a fixed allowlist
built at startup, so there is no path joining and no traversal surface.
"""

from __future__ import annotations

import hmac
import json
import errno
import mimetypes
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

from . import actions, data, discovery, jobs

MAX_BODY = 64 * 1024
ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
_EXTRA_TYPES = {".woff2": "font/woff2", ".svg": "image/svg+xml", ".json": "application/json"}
_TEXT_ASSET_EXTS = {".html", ".css", ".js", ".txt", ".json", ".svg"}

class PortInUseError(OSError):
    """Raised when the requested panel port is already bound by another listener."""

    def __init__(self, port: int, pid: Optional[int] = None, cause: Optional[OSError] = None) -> None:
        self.port = int(port)
        self.pid = pid
        msg = f"port {self.port} is in use (pid {pid})" if pid else f"port {self.port} is in use"
        super().__init__(errno.EADDRINUSE, msg)
        if cause is not None:
            self.__cause__ = cause

    def __str__(self) -> str:
        # `OSError.__str__` prefixes "[Errno 48]"; the panel prints this line to a person.
        return str(self.args[1]) if len(self.args) > 1 else super().__str__()

def _find_port_owner_pid(port: int) -> Optional[int]:
    try:
        from . import live_state, state_path, _pid_of
        state = live_state(state_path())
        if state and int(state.get("port") or 0) == int(port):
            pid = _pid_of(state)
            if pid > 0:
                return pid
    except Exception:
        pass
    if os.name != "posix":
        return None
    try:
        proc = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{int(port)}", "-sTCP:LISTEN", "-t"],
            capture_output=True, text=True, timeout=1.5,
        )
        for line in (proc.stdout or "").splitlines():
            line = line.strip()
            if line.isdigit():
                return int(line)
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _load_assets() -> Dict[str, Tuple[bytes, str]]:
    assets: Dict[str, Tuple[bytes, str]] = {}
    roots = [("", ASSETS_DIR)]
    for prefix, base in roots:
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            full = os.path.join(base, name)
            if os.path.isdir(full):
                try:
                    for sub in sorted(os.listdir(full)):
                        path = os.path.join(full, sub)
                        if not os.path.isfile(path):
                            continue
                        key = f"{prefix}{name}/{sub}".replace("\\", "/")
                        assets[key] = _read_asset(path)
                except OSError:
                    continue
                continue
            if os.path.isfile(full):
                key = f"{prefix}{name}".replace("\\", "/")
                assets[key] = _read_asset(full)
    return assets


def _asset_paths_for(assets: Dict[str, Tuple[bytes, str]]) -> Dict[str, str]:
    paths: Dict[str, str] = {}
    for key in assets:
        ext = os.path.splitext(key)[1].lower()
        if ext not in _TEXT_ASSET_EXTS:
            continue
        candidate = os.path.join(ASSETS_DIR, *key.split("/"))
        if os.path.isfile(candidate):
            paths[key] = candidate
    return paths

def _read_asset(path: str) -> Tuple[bytes, str]:
    ext = os.path.splitext(path)[1].lower()
    ctype = _EXTRA_TYPES.get(ext) or mimetypes.guess_type(path)[0] or "application/octet-stream"
    with open(path, "rb") as handle:
        return handle.read(), ctype

class PanelHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, token: str, assets: Dict[str, Tuple[bytes, str]],
                 verbose: bool = False) -> None:
        super().__init__(address, handler)
        self.token = token
        self.assets = assets
        self.verbose = verbose
        self.started_at = time.time()
        self._asset_lock = threading.Lock()
        self._asset_paths = _asset_paths_for(assets)
        self._asset_stats: Dict[str, Tuple[int, int]] = {}
        for key, path in self._asset_paths.items():
            try:
                st = os.stat(path)
                self._asset_stats[key] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass

    def get_asset(self, key: str) -> Optional[Tuple[bytes, str]]:
        with self._asset_lock:
            entry = self.assets.get(key)
            if not entry:
                return None
            disk_path = self._asset_paths.get(key)
            if disk_path:
                try:
                    st = os.stat(disk_path)
                    sig = (st.st_mtime_ns, st.st_size)
                    if self._asset_stats.get(key) != sig:
                        entry = _read_asset(disk_path)
                        self.assets[key] = entry
                        self._asset_stats[key] = sig
                except OSError:
                    pass
            return entry


class PanelHandler(BaseHTTPRequestHandler):
    server_version = "TokenSafePanel/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # ---------------------------------------------------------------- plumbing

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "verbose", False):
            sys.stderr.write("[panel] " + fmt % args + "\n")

    @property
    def _server(self) -> PanelHTTPServer:
        return self.server  # type: ignore[return-value]

    def _allowed_origins(self) -> List[str]:
        host, port = self._server.server_address[:2]
        hosts = {str(host), "127.0.0.1", "localhost", "[::1]"}
        return [f"http://{name}:{port}" for name in hosts]

    def _valid_host(self) -> bool:
        """Reject DNS-rebinding Host headers (anything other than loopback/bound host)."""
        raw_host = (self.headers.get("Host") or "").strip().lower()
        if not raw_host:
            return True
        host, port = self._server.server_address[:2]
        allowed_hosts = {str(host).lower(), "127.0.0.1", "localhost", "[::1]", "::1"}
        allowed = set()
        for h in allowed_hosts:
            allowed.add(h)
            allowed.add(f"{h}:{port}")
        if raw_host not in allowed:
            self._error(403, "host header refused")
            return False
        return True

    def _common_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _write(self, body: bytes) -> None:
        """A browser tab closed mid-response is not a server error."""
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
        self._common_headers()
        self.end_headers()
        self._write(body)

    def _send_bytes(self, status: int, body: bytes, ctype: str, cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self._common_headers()
        self.end_headers()
        self._write(body)

    def _send_index(self) -> None:
        entry = self._server.get_asset("index.html")
        if not entry:
            self._send_json(500, {"error": "panel assets are missing from the installation"})
            return
        body, ctype = entry
        html = body.decode("utf-8").replace("__PANEL_TOKEN__", self._server.token)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html.encode("utf-8"))))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )
        self._common_headers()
        self.end_headers()
        self._write(html.encode("utf-8"))

    def _error(self, status: int, message: str) -> None:
        self._send_json(status, {"error": message})

    def _authorized(self, write: bool) -> bool:
        supplied = self.headers.get("X-Panel-Token", "")
        if not supplied or not hmac.compare_digest(str(supplied), self._server.token):
            self._error(403, "missing or invalid panel token")
            return False
        origin = self.headers.get("Origin")
        if write and origin and origin not in self._allowed_origins():
            self._error(403, "cross-origin request refused")
            return False
        fetch_site = self.headers.get("Sec-Fetch-Site")
        if write and fetch_site and fetch_site not in ("same-origin", "none"):
            self._error(403, "cross-site request refused")
            return False
        return True

    def _body(self) -> Optional[Dict[str, Any]]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > MAX_BODY:
            self._error(413, "request body too large")
            return None
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._error(400, "invalid JSON body")
            return None
        if not isinstance(value, dict):
            self._error(400, "JSON body must be an object")
            return None
        return value

    # -------------------------------------------------------------------- GET

    def do_GET(self) -> None:  # noqa: N802
        if not self._valid_host():
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        parts = [part for part in path.split("/") if part]

        if path in ("/", "/index.html"):
            self._send_index()
            return
        if path == "/favicon.ico":
            self._send_bytes(204, b"", "image/x-icon")
            return
        if path == "/healthz":
            # Unauthenticated on purpose: a desktop shell needs liveness, not data.
            self._send_json(200, {"ok": True, "kind": "tokensafe-panel", "pid": os.getpid()})
            return
        if parts and parts[0] == "assets":
            key = "/".join(parts[1:])
            entry = self._server.get_asset(key)
            if not entry:
                self._error(404, "not found")
                return
            body, ctype = entry
            cache = "public, max-age=86400" if ctype.startswith("font/") else "no-store"
            self._send_bytes(200, body, ctype, cache)
            return
        if not parts or parts[0] != "api":
            self._error(404, "not found")
            return
        if not self._authorized(write=False):
            return

        try:
            if parts[1:] == ["overview"]:
                self._send_json(200, data.overview())
                return
            if parts[1:] == ["team"]:
                self._send_json(200, data.team_dashboard())
                return
            if parts[1:] == ["projects"]:
                if (query.get("force") or ["0"])[0] in ("1", "true", "yes"):
                    data.invalidate_facts()
                    data.invalidate("projects")
                self._send_json(200, data.projects_list())
                return
            if parts[1:] == ["commands"]:
                self._send_json(200, {"commands": jobs.catalog()})
                return
            if parts[1:] == ["config"]:
                self._send_json(200, data.config_snapshot())
                return
            if parts[1:] == ["mcp"]:
                self._send_json(200, data.mcp_servers())
                return
            if len(parts) == 4 and parts[1] == "projects" and parts[3] == "oumv":
                project = self._project(parts[2])
                if project:
                    if (query.get("force") or ["0"])[0] in ("1", "true", "yes"):
                        actions.invalidate(project["path"])
                    self._send_json(200, actions.project_oumv(project["path"]))
                return
            if len(parts) == 5 and parts[1] == "projects" and parts[3] == "dev" and parts[4] == "log":
                project = self._project(parts[2])
                if project:
                    self._send_json(200, jobs.dev_log(project["path"]))
                return
            if len(parts) == 3 and parts[1] == "runs":
                since = int((query.get("since") or ["0"])[0] or 0)
                snapshot = jobs.view(parts[2], since)
                if snapshot is None:
                    self._error(404, "unknown run")
                else:
                    self._send_json(200, snapshot)
                return
            self._error(404, "not found")
        except ValueError as exc:
            self._error(400, str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            self._error(500, f"panel error: {exc}")

    # -------------------------------------------------------------------- POST

    def do_POST(self) -> None:  # noqa: N802
        if not self._valid_host():
            return
        parsed = urllib.parse.urlsplit(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        if not parts or parts[0] != "api":
            self._error(404, "not found")
            return
        if not self._authorized(write=True):
            return
        body = self._body()
        if body is None:
            return

        try:
            if parts[1:] == ["mcp", "disable"]:
                result = actions.disable_mcp(
                    str(body.get("name") or ""),
                    str(body.get("host") or ""),
                )
                self._send_json(200, result)
                return
            if parts[1:] == ["projects"]:
                path = str(body.get("path") or "").strip()
                if not path:
                    self._error(400, "path is required")
                    return
                try:
                    ref = discovery.add_project(path)
                except ValueError as exc:
                    self._error(400, str(exc))
                    return
                payload = dict(ref)
                payload.update(actions.project_facts(ref["path"]))
                self._send_json(200, {"project": payload})
                return
            if len(parts) == 4 and parts[1] == "projects" and parts[3] == "actions":
                project = self._project(parts[2])
                if not project:
                    return
                action = str(body.get("action") or "")
                params = body.get("params") if isinstance(body.get("params"), dict) else {}
                result = actions.run(project["path"], action, params)
                payload = dict(project)
                payload.update(actions.project_facts(project["path"]))
                self._send_json(200, {"ok": True, "result": result, "project": payload})
                return
            if parts[1:] == ["runs"]:
                job = jobs.start(
                    str(body.get("id") or ""),
                    project=body.get("project") or None,
                    params=body.get("params") if isinstance(body.get("params"), dict) else {},
                )
                self._send_json(200, {"run": job})
                return
            if len(parts) == 4 and parts[1] == "runs" and parts[3] == "cancel":
                ok = jobs.cancel(parts[2])
                self._send_json(200, {"cancelled": ok})
                return
            if parts[1:] == ["update-check"]:
                from tokensafe.version_checker import VersionChecker

                result = VersionChecker.check_version(force_fetch=True, timeout=3.0)
                data.invalidate()
                raw_state = str(result.get("state") or "")
                # A failed check is an error, never a smug "current".
                state = "error" if raw_state in ("offline", "error") else (
                    "available" if result.get("update_available") else "current")
                self._send_json(200, {"update": {
                    "state": state,
                    "latest_version": result.get("latest_version"),
                    "message": result.get("message"),
                    "checked_at": result.get("checked_at"),
                    "update_command": result.get("update_command"),
                    "source": result.get("source"),
                }, "versions": data.versions()})
                return
            self._error(404, "not found")
        except ValueError as exc:
            self._error(400, str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            self._error(500, f"panel error: {exc}")

    # --------------------------------------------------------------------- PUT

    def do_PUT(self) -> None:  # noqa: N802
        if not self._valid_host():
            return
        parsed = urllib.parse.urlsplit(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        if not parts or parts[0] != "api":
            self._error(404, "not found")
            return
        if not self._authorized(write=True):
            return
        body = self._body()
        if body is None:
            return

        try:
            if parts[1:] == ["config"]:
                updates: Dict[str, Any] = {}
                if "mcp_enforcement" in body:
                    mode = str(body.get("mcp_enforcement") or "").strip().lower()
                    if mode not in ("", "off", "advise", "deny"):
                        self._error(400, "mcp_enforcement must be off|advise|deny (or empty)")
                        return
                    updates["mcp_enforcement"] = mode or None
                if "verify_default" in body:
                    value = str(body.get("verify_default") or "").strip().lower()
                    if value not in ("", "auto", "off"):
                        self._error(400, "verify_default must be 'auto'|'off' (or empty)")
                        return
                    updates["verify_default"] = value or None
                if not updates:
                    self._send_json(200, data.config_snapshot())
                    return
                self._send_json(200, data.write_config(updates))
                return
            self._error(404, "not found")
        except ValueError as exc:
            self._error(400, str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            self._error(500, f"panel error: {exc}")

    # ------------------------------------------------------------------ DELETE

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._valid_host():
            return
        parsed = urllib.parse.urlsplit(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) != 3 or parts[0] != "api" or parts[1] != "projects":
            self._error(404, "not found")
            return
        if not self._authorized(write=True):
            return
        project = self._project(parts[2])
        if not project:
            return
        if not project.get("manual"):
            self._error(400, "only manually added projects can be removed")
            return
        removed = discovery.remove_project(project["path"])
        self._send_json(200, {"removed": removed})

    # ------------------------------------------------------------------- utils

    def _project(self, project_id: str) -> Optional[Dict[str, Any]]:
        project = discovery.find_by_id(project_id)
        if not project or not project.get("exists"):
            self._error(404, "unknown project")
            return None
        return project


def create_server(host: str, port: int, verbose: bool = False, *,
                  port_fallback: bool = False) -> Tuple[PanelHTTPServer, int]:
    assets = _load_assets()
    last_error: Optional[OSError] = None
    requested = int(port)
    if requested == 0:
        candidates = [0]
    elif port_fallback:
        candidates = [requested] + [requested + offset for offset in range(1, 21)]
    else:
        candidates = [requested]
    for candidate in candidates:
        try:
            server = PanelHTTPServer((host, candidate), PanelHandler,
                                     token=secrets.token_urlsafe(24), assets=assets, verbose=verbose)
            return server, int(server.server_address[1])
        except OSError as exc:
            if not port_fallback and requested != 0 and exc.errno in (errno.EADDRINUSE, 10048):
                raise PortInUseError(requested, _find_port_owner_pid(requested), exc) from exc
            last_error = exc
            continue
    raise last_error or OSError("no free port for the panel")
