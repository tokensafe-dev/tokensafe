"""Background warm-up at SessionStart.

Two caches make the first real tool call slow: the code graph (a crawl) and the
FTS5 line index. The FTS index is never built by the MCP server, so the first
``scoped_search`` falls back to a bounded disk walk and pays seconds. Both caches
are built once and persisted, but building them inside the 10-second SessionStart
hook either loses the God-Nodes banner or makes the hook time out.

``warm_async`` spawns a detached child after the hook has returned; ``warm_now``
is that child: graph first, then the index, both best-effort and bounded. Repeat
roots are skipped for ``MARKER_TTL_SECONDS`` so a chatty host cannot pile up
children. Off with ``TOKENSAFE_STARTUP_WARM=0``, and off by default under the test
suite (``TOKENSAFE_TESTS=1``).
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import subprocess
import sys
import time
from typing import Dict, Optional

MARKER_TTL_SECONDS = 900
CHILD_BUDGET_SECONDS = 30.0
_MARKER_DIR = "warm"


def enabled() -> bool:
    raw = os.environ.get("TOKENSAFE_STARTUP_WARM", "").strip().lower()
    if raw:
        return raw not in ("0", "false", "no", "off")
    # Under the suite a hook runs as a subprocess of a test and inherits this
    # switch unset. Its detached child then crawled the real checkout next to
    # the running tests (minutes of CPU) and wrote a 100 MB index into a data
    # dir the test removes meanwhile, so the child re-created that dir after
    # the cleanup. A test that wants the child sets the switch to "1".
    return os.environ.get("TOKENSAFE_TESTS", "") != "1"


def _marker_path(root: str) -> str:
    import hashlib

    from tokensafe.paths import resolve_data_dir

    digest = hashlib.sha256(
        os.path.abspath(root).encode("utf-8", errors="replace")
    ).hexdigest()[:16]
    return os.path.join(resolve_data_dir(), _MARKER_DIR, f"{digest}.json")


def _recently_warmed(root: str) -> bool:
    try:
        with open(_marker_path(root), "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return (time.time() - float(payload.get("ts") or 0)) < MARKER_TTL_SECONDS
    except Exception:
        return False


def _write_marker(root: str, result: Dict[str, object]) -> None:
    path = _marker_path(root)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"ts": time.time(), "result": result}, handle)
        os.replace(tmp, path)
    except Exception as _ts_exc:
        _ts_record_swallowed('startup_warm', _ts_exc)


def _child_env() -> Dict[str, str]:
    """The child must be able to import tokensafe even from a repo checkout."""
    package_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = package_root + (os.pathsep + existing if existing else "")
    return env


def warm_async(root: Optional[str]) -> bool:
    """Starts the detached warm child. Never raises, never waits."""
    if not root or not enabled():
        return False
    try:
        target = os.path.abspath(root)
        if not os.path.isdir(target) or _recently_warmed(target):
            return False
    except Exception:
        return False
    try:
        kwargs: Dict[str, object] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
            "env": _child_env(),
        }
        if os.name == "posix":
            kwargs["start_new_session"] = True
        else:
            kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        subprocess.Popen(
            [sys.executable, "-m", "tokensafe.startup_warm", target], **kwargs
        )
        # Claim the root before the child finishes: a burst of hooks must not
        # fan out into one child per SessionStart.
        _write_marker(target, {"spawned": True})
        return True
    except Exception:
        return False


def warm_now(root: str, budget_s: float = CHILD_BUDGET_SECONDS) -> Dict[str, object]:
    """Builds the graph and the FTS index for ``root``; bounded and best-effort."""
    started = time.monotonic()
    result: Dict[str, object] = {"root": os.path.abspath(root), "graph": False, "fts_indexed": 0}
    try:
        from tokensafe.graph_engine import GraphEngine

        GraphEngine.get_instance(root)
        result["graph"] = True
    except Exception as exc:
        result["graph_error"] = str(exc)[:200]
    if time.monotonic() - started < budget_s:
        try:
            from tokensafe.fts_index import CodeFTSIndex

            stats = CodeFTSIndex(root).index_files()
            result["fts_indexed"] = int((stats or {}).get("updated_files") or 0)
        except Exception as exc:
            result["fts_error"] = str(exc)[:200]
    result["seconds"] = round(time.monotonic() - started, 2)
    _write_marker(root, result)
    return result


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return 2
    warm_now(args[0])
    from tokensafe.state_retention import prune_state_daily

    prune_state_daily()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
