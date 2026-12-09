"""Which directive bullets can apply to this workspace?

`build_directives()` in adapter_core can drop the long stack-specific bullets.
The hook decides from the routing brief it already built plus a cheap directory
probe, so no extra scan is added to SessionStart.
"""

from __future__ import annotations

import os
import re
from typing import Dict, Iterable, List, Optional, Sequence

_CATALOG_DIRS = ("messages", "locales", "i18n", "translations")
_OUMV_READY = re.compile(r"OUMV (?:SUPPORTED|ready)")
_OUMV_LIVE = re.compile(r"runtime:\s*LIVE", re.IGNORECASE)


def _roots(cwd: str, extra_roots: Optional[Iterable[str]]) -> List[str]:
    seen, roots = set(), []
    for root in [cwd] + list(extra_roots or []):
        if not root:
            continue
        real = os.path.realpath(os.path.abspath(str(root)))
        if real in seen or not os.path.isdir(real):
            continue
        seen.add(real)
        roots.append(real)
    return roots


def directive_facts(
    routing: str,
    cwd: str,
    extra_roots: Optional[Sequence[str]] = None,
) -> Dict[str, bool]:
    """Flags for `adapter_core.build_directives(**facts)`."""
    roots = _roots(cwd, extra_roots)
    live = bool(_OUMV_LIVE.search(routing or ""))
    # A container of repos is multi-root in everything but the root count: its
    # brief routes per child, so every conditional bullet stays applicable.
    if len(roots) > 1 or "folder of" in (routing or "") or "other workspace roots" in (routing or ""):
        return {"oumv": True, "multi_root": True, "catalogs": True, "live": live}
    catalogs = any(
        os.path.isdir(os.path.join(root, name))
        for root in roots
        for name in _CATALOG_DIRS
    )
    return {
        "oumv": bool(_OUMV_READY.search(routing or "")) or live,
        "multi_root": False,
        "catalogs": catalogs,
        "live": live,
    }
