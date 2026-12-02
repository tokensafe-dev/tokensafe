"""Local GUI control panel for TokenSafe.

``tokensafe panel`` starts a loopback HTTP server and serves a single-page
control panel: savings analytics, engine/OMUV versions, per-project OUMV
wiring and permissions, and an allowlisted command runner. No new runtime
dependencies: stdlib server, plain HTML/CSS/JS assets shipped in the wheel.
"""

from __future__ import annotations

import ipaddress
import os
import subprocess
import sys

from . import discovery
from .server import create_server

_REMOTE_ENV = "TOKENSAFE_PANEL_ALLOW_REMOTE"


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
        except Exception:
            pass


def run(port: int = 7788, host: str = "127.0.0.1", open_browser: bool = True,
        project: str = "", verbose: bool = False) -> int:
    host = (host or "127.0.0.1").strip()
    if not _is_loopback(host) and os.environ.get(_REMOTE_ENV, "").strip().lower() not in ("1", "true", "yes", "on"):
        print(f"\n  \033[31m✗ panel binds to {host}, which is not loopback.\033[0m")
        print(f"  Set {_REMOTE_ENV}=1 only if you understand the exposure.\n")
        return 2

    discovery.set_session_root(os.getcwd())
    if project:
        try:
            discovery.add_project(project)
        except ValueError as exc:
            print(f"\n  \033[31m✗ {exc}\033[0m\n")
            return 2

    try:
        server, actual_port = create_server(host, int(port), verbose=verbose)
    except OSError as exc:
        print(f"\n  \033[31m✗ could not start the panel server: {exc}\033[0m\n")
        return 1

    url = f"http://{host}:{actual_port}/"
    print("\n  \033[1m\033[36m⚡ TOKENSAFE CONTROL PANEL\033[0m")
    print(f"  Panel:   \033[36m{url}\033[0m")
    print(f"  Project: {os.getcwd()}")
    print("  \033[2mCtrl+C stops the panel. Loopback only.\033[0m\n", flush=True)

    def _warm() -> None:
        try:
            from . import data
            data.overview()
            data.projects_list()
        except Exception:
            pass

    import threading
    threading.Thread(target=_warm, name="panel-warm", daemon=True).start()

    if open_browser:
        import threading
        timer = threading.Timer(0.25, _open_browser, args=(url,))
        timer.daemon = True
        timer.start()

    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        print("\n  panel stopped.\n")
    finally:
        server.server_close()
    return 0


__all__ = ["run", "discovery"]
