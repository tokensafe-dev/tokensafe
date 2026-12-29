"""Best-effort parent-process chain used to tell two host windows apart.

The MCP server is a child of the host process; a hook is a short-lived child
of the same host (or of its shell). When two Antigravity windows share one
workspace, their conversation markers are identical in tool+args, so the
per-call marker can tie. The parent chain is the tie-breaker: markers written
by a hook carry the chain, and the server compares it with its own.

This is intentionally best-effort: an unavailable `ps`/PowerShell, a launcher
between host and server, or a single Electron main process can collapse the
chains. Callers must fall back to `unknown`, never to another window's data.
"""

from __future__ import annotations

import os
import subprocess
import time
from typing import Dict, List, Optional, Tuple

_CHAIN_TTL_SEC = 60.0
_CACHE: Dict[int, Tuple[float, List[int]]] = {}


def _parent_of(pid: int) -> Optional[int]:
    try:
        pid_i = int(pid)
        # Zero-fork fast path for our own immediate parent.
        if pid_i == os.getpid():
            ppid = os.getppid()
            return ppid if ppid > 1 else None
        # Zero-fork fast path on Linux via /proc/<pid>/stat.
        if os.name == "posix" and os.path.isfile(f"/proc/{pid_i}/stat"):
            with open(f"/proc/{pid_i}/stat", "r", encoding="utf-8", errors="ignore") as fh:
                raw = fh.read()
            rparen = raw.rfind(")")
            if rparen > 0:
                fields = raw[rparen + 2:].split()
                if len(fields) >= 2:
                    value = int(fields[1])
                    return value if value > 1 else None
        if os.name == "nt":
            command = [
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid_i}').ParentProcessId",
            ]
            completed = subprocess.run(
                command, capture_output=True, text=True, timeout=1.0,
            )
        else:
            completed = subprocess.run(
                ["ps", "-o", "ppid=", "-p", str(pid_i)],
                capture_output=True, text=True, timeout=0.5,
            )
        lines = (completed.stdout or "").strip().splitlines()
        if not lines:
            return None
        value = int(lines[0].strip())
        return value if value > 1 else None
    except Exception:
        return None


def parent_chain(pid: Optional[int] = None, depth: int = 4) -> List[int]:
    """Return `[pid, parent, grandparent, ...]`, cached for a minute."""
    start = int(pid or os.getpid())
    if os.name == "nt":
        # PowerShell costs ~0.4-1s per level; two levels are enough to find
        # the host process without blowing the 10s hook budget.
        depth = min(int(depth), 2)
    now = time.time()
    cached = _CACHE.get(start)
    if cached and now - cached[0] < _CHAIN_TTL_SEC:
        return list(cached[1])
    chain = [start]
    seen = {start}
    current = start
    for _ in range(max(1, int(depth))):
        parent = _parent_of(current)
        if parent is None or parent in seen:
            break
        chain.append(parent)
        seen.add(parent)
        current = parent
    _CACHE[start] = (now, chain)
    return list(chain)
