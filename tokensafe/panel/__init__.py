"""Local GUI control panel for TokenSafe.

``tokensafe panel`` starts a loopback HTTP server and serves a single-page
control panel: savings analytics, engine/OMUV versions, per-project OUMV
wiring and permissions, and an allowlisted command runner. No new runtime
dependencies: stdlib server, plain HTML/CSS/JS assets shipped in the wheel.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import ipaddress
import json
import os
import signal
import subprocess
import sys
import time

from . import discovery
from .server import ASSETS_DIR, PortInUseError, create_server

_REMOTE_ENV = "TOKENSAFE_PANEL_ALLOW_REMOTE"
_STATE_ENV = "TOKENSAFE_PANEL_STATE"
_STATE_KIND = "tokensafe-panel"


def state_path(explicit: str = "") -> str:
    """Where a running panel advertises its port; shells and ``--status`` read it."""
    from ..oumv_home import tokensafe_home
    chosen = explicit or os.environ.get(_STATE_ENV, "") or os.path.join(
        tokensafe_home(), "data", "panel.json")
    return os.path.abspath(os.path.expanduser(chosen))


def read_state(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _pid_of(state: dict) -> int:
    try:
        return int(state.get("pid") or 0)
    except (TypeError, ValueError):
        return 0


def _probe(url: str, timeout: float = 0.4) -> dict:
    """Ask the advertised URL who it is; {} means nothing answers there."""
    if not url:
        return {}
    import urllib.request
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/healthz", timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8") or "{}")
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def live_state(path: str) -> dict:
    """State of a panel that still answers. A pid alone proves nothing (it gets reused)."""
    state = read_state(path)
    health = _probe(str(state.get("url") or ""))
    if not health.get("ok") or health.get("kind") != _STATE_KIND:
        return {}
    if _pid_of({"pid": health.get("pid")}) not in (0, _pid_of(state)):
        return {}
    return state


def clear_state(path: str, force: bool = False) -> None:
    """Remove the advertisement - but never another process's live record."""
    if not force:
        state = read_state(path)
        if state and _pid_of(state) != os.getpid():
            return
    try:
        os.unlink(path)
    except OSError:
        pass


def _write_state(path: str, host: str, port: int, project: str) -> None:
    try:
        from .. import __version__
    except Exception:
        __version__ = ""
    record = {
        "schema": 1, "kind": _STATE_KIND, "pid": os.getpid(),
        "host": host, "port": int(port), "url": f"http://{host}:{int(port)}/",
        "assets_dir": os.path.abspath(ASSETS_DIR),
        "project": project, "started_at": round(time.time(), 3),
        "version": __version__,
    }
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        os.replace(tmp, path)
    except OSError:
        pass


def status(state_file: str = "") -> dict:
    path = state_path(state_file)
    record = read_state(path)
    live = live_state(path)
    return {
        "state_file": path,
        "running": bool(live),
        "url": live.get("url") or record.get("url") or "",
        "pid": _pid_of(live or record),
        "assets_dir": live.get("assets_dir") or record.get("assets_dir") or "",
        "project": live.get("project") or record.get("project") or "",
        "version": live.get("version") or record.get("version") or "",
    }


def stop(state_file: str = "", timeout: float = 3.0) -> tuple:
    """Stop the panel this state file points at. Returns (stopped, message)."""
    path = state_path(state_file)
    record = live_state(path)
    if not record:
        clear_state(path, force=True)
        return False, "no panel is running"
    pid = _pid_of(record)
    if pid > 0:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            else:
                os.kill(pid, signal.SIGTERM)
        except (OSError, subprocess.SubprocessError):
            pass
    url = str(record.get("url") or "")
    deadline = time.time() + max(timeout, 0.5)
    while time.time() < deadline and _probe(url):
        time.sleep(0.1)
    if _probe(url) and pid > 0 and os.name != "nt":
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    clear_state(path, force=True)
    return True, f"panel stopped ({url})"


def _is_loopback(host: str) -> bool:
    if host in ("localhost", "127.0.0.1", "::1", "[::1]"):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _open_browser(url: str) -> None:
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        if os.name == "nt":
            os.startfile(url)  # type: ignore[attr-defined]
            return
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception as _ts_exc:
            _ts_record_swallowed('panel.__init__', _ts_exc)


def run(port: int = 7788, host: str = "127.0.0.1", open_browser: bool = True,
        project: str = "", verbose: bool = False, state_file: str = "",
        print_port: bool = False, port_fallback: bool = False) -> int:
    host = (host or "127.0.0.1").strip()
    if not _is_loopback(host) and os.environ.get(_REMOTE_ENV, "").strip().lower() not in ("1", "true", "yes", "on"):
        print(f"\n  \033[31m✗ panel binds to {host}, which is not loopback.\033[0m")
        print(f"  Set {_REMOTE_ENV}=1 only if you understand the exposure.\n")
        return 2

    # A shell that starts in $HOME is not "a project": registering it made the
    # facts scan walk the whole home directory, which makes macOS ask for access
    # to Photos, Music, Applications and every other protected folder at once.
    cwd = os.path.realpath(os.getcwd())
    home = os.path.realpath(os.path.expanduser("~"))
    from ..oumv_home import tokensafe_home
    own_state = os.path.realpath(os.path.join(tokensafe_home(), ""))
    session_root = None if cwd in (home, os.path.sep) or cwd.startswith(own_state) else cwd
    discovery.set_session_root(session_root)
    if project:
        try:
            discovery.add_project(project)
        except ValueError as exc:
            print(f"\n  \033[31m✗ {exc}\033[0m\n")
            return 2

    try:
        server, actual_port = create_server(host, int(port), verbose=verbose, port_fallback=port_fallback)
    except PortInUseError as exc:
        print(f"\n  \033[31m✗ {exc}\033[0m\n")
        return 3
    except OSError as exc:
        print(f"\n  \033[31m✗ could not start the panel server: {exc}\033[0m\n")
        return 1

    url = f"http://{host}:{actual_port}/"
    path = state_path(state_file)
    _write_state(path, host, actual_port, session_root or "")
    print("\n  \033[1m\033[36m⚡ TOKENSAFE CONTROL PANEL\033[0m")
    print(f"  Panel:   \033[36m{url}\033[0m")
    print(f"  Assets:  serving {os.path.abspath(ASSETS_DIR)} (pid {os.getpid()})")
    print(f"  Project: {session_root or '(none - open one from the panel, or run from a project)'}")
    print("  \033[2mCtrl+C stops the panel. Loopback only.\033[0m\n", flush=True)
    if print_port:
        print(f"TOKENSAFE_PANEL_PORT={actual_port}", flush=True)

    def _warm() -> None:
        try:
            from . import data
            data.overview()
            data.projects_list()
        except Exception as _ts_exc:
            _ts_record_swallowed('panel.__init__', _ts_exc)

    import threading
    threading.Thread(target=_warm, name="panel-warm", daemon=True).start()

    if open_browser:
        import threading
        timer = threading.Timer(0.25, _open_browser, args=(url,))
        timer.daemon = True
        timer.start()

    def _terminate(signum, frame):  # noqa: ARG001 - signal handler signature
        """SIGTERM must unwind through `finally`, or the state file goes stale."""
        raise KeyboardInterrupt

    previous_handler = None
    if os.name != "nt" and hasattr(signal, "SIGTERM"):
        try:
            previous_handler = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, _terminate)
        except (ValueError, OSError):
            previous_handler = None

    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        print("\n  panel stopped.\n")
    finally:
        if previous_handler is not None:
            try:
                signal.signal(signal.SIGTERM, previous_handler)
            except (ValueError, OSError):
                pass
        clear_state(path)
        server.server_close()
    return 0


__all__ = ["run", "discovery"]
