"""Compact view of ``detect_project_stack`` output for agent-facing responses.

``oumv(action='status')`` used to embed the detector's full result: every
package row with ``adapter: null``, the same "no supported framework" reason on
each tooling package, and a ``detected_files`` list that repeats the package
paths. On a 10-package monorepo that was ~3k tokens, most of it rows an agent
cannot act on. This view keeps every actionable row verbatim and folds the rest
into one line per role. The detector output itself is untouched: path→package
classification and config generation still read the full ``packages`` list.
"""
from __future__ import annotations

from typing import Any, Dict, List

# Rows an agent can do something with through OUMV (supported now, or one step
# away such as `needs-vite`/`manual`). Everything else is summarized.
_ACTIONABLE_ROLES = ("frontend", "backend")
_ROW_KEYS = ("role", "path", "framework", "provider", "adapter", "vite", "oumvSupported", "status", "reason")


def _compact_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: row[k] for k in _ROW_KEYS if k in row and row[k] is not None}


def compact_detected_stack(stack: Dict[str, Any]) -> Dict[str, Any]:
    """Returns a token-lean copy of a detected stack (input is not modified).

    Kept verbatim: ``workspace``, ``frontend``, ``backend``, ``package_managers``
    and every frontend/backend package row (minus null fields). Folded:
    ``package`` / ``library`` / ``worker`` rows become one entry per role with
    the paths and a single reason; ``detected_files`` is dropped when every
    manifest is already named by a package path.
    """
    if not isinstance(stack, dict):
        return stack
    out: Dict[str, Any] = {
        key: stack[key]
        for key in ("workspace", "frontend", "backend", "package_managers")
        if key in stack
    }
    packages = stack.get("packages") or []
    actionable_paths = {
        str(r.get("path") or ".")
        for r in packages
        if isinstance(r, dict) and str(r.get("role") or "package") in _ACTIONABLE_ROLES
    }
    rows: List[Dict[str, Any]] = []
    folded: Dict[str, Dict[str, Any]] = {}
    for row in packages:
        if not isinstance(row, dict):
            continue
        role = str(row.get("role") or "package")
        if role in _ACTIONABLE_ROLES:
            rows.append(_compact_row(row))
            continue
        # Dual-manifest dirs (e.g. go.mod + package.json) already appear in `packages`.
        if str(row.get("path") or ".") in actionable_paths and not row.get("oumvSupported"):
            continue
        group = folded.setdefault(role, {"count": 0, "paths": [], "oumvSupported": False})
        group["count"] += 1
        group["paths"].append(row.get("path"))
        if row.get("oumvSupported"):
            group["oumvSupported"] = True
        reason = row.get("reason")
        if reason and "reason" not in group:
            group["reason"] = reason
    out["packages"] = rows
    if folded:
        out["otherPackages"] = folded

    detected = list(stack.get("detected_files") or [])
    package_dirs = {str(row.get("path") or ".") for row in packages if isinstance(row, dict)}
    unexplained = []
    for rel in detected:
        rel_s = str(rel).replace("\\", "/")
        parent = rel_s.rsplit("/", 1)[0] if "/" in rel_s else "."
        if parent not in package_dirs:
            unexplained.append(rel)
    if unexplained:
        out["detected_files"] = unexplained
    return out
