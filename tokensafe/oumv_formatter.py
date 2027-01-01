"""Compact OUMV MCP Response Formatter & Delta-Observe Engine (v5.26.0).

Default format is ultra-compact VALID JSON (zero indent, stripped safe empty
noise arrays & None values) so every existing JSON-parsing client/test stays
100% compatible while cutting 25-45% token overhead.

Optional formats:
- ``format="tabular"`` — valid JSON encoding uniform dict lists (>=3 rows) as
  ``{"_cols": [...], "_rows": [[...], ...]}``.
- ``format="text"``    — flat TOCP key-value / TSV text for maximum density.

Also provides per-session ``apply_delta_observe`` so repeated ``observe`` L1/L2
calls on the same target return ``unchanged`` (~15 tok) or only the diff
(``added`` / ``removed`` / ``modified``).
"""
from __future__ import annotations

from collections import OrderedDict
import json
import threading
from typing import Any, Dict, List, Optional, Tuple

_STRIP_EMPTY_KEYS = frozenset({
    "warnings",
    "publicProps",
    "moduleState",
    "diagnostics",
    "notices",
    "hints",
    "errors",
})

_DELTA_LOCK = threading.Lock()
_DELTA_CACHE: "OrderedDict[Tuple[str, str, str, str], Dict[str, Any]]" = OrderedDict()
_DELTA_MAX_KEYS = 256


def reset_delta_observe_cache() -> None:
    """Clear per-session Delta-Observe snapshot cache (primarily for tests)."""
    with _DELTA_LOCK:
        _DELTA_CACHE.clear()


def _prune_json(obj: Any, is_root: bool = False) -> Any:
    if isinstance(obj, list):
        return [_prune_json(v) for v in obj]
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            if v is None:
                continue
            pv = _prune_json(v)
            if k in _STRIP_EMPTY_KEYS and (pv == [] or pv == {} or pv == ""):
                continue
            out[k] = pv
        return out
    return obj


def _tabularize_list(items: List[Any]) -> Any:
    if len(items) < 3 or not all(isinstance(x, dict) for x in items):
        return items
    keys: List[str] = []
    seen = set()
    for row in items:
        for k in row.keys():
            if k not in seen:
                seen.add(k)
                keys.append(k)
    if not keys or len(keys) > 16:
        return items
    # Require >= 60% schema overlap
    present = sum(len(row) for row in items)
    if present / (len(items) * len(keys)) < 0.60:
        return items
    rows = [[row.get(k) for k in keys] for row in items]
    return {"_cols": keys, "_rows": rows}


def _tabularize_obj(obj: Any) -> Any:
    if isinstance(obj, list):
        tab = _tabularize_list([_tabularize_obj(x) for x in obj])
        return tab
    if isinstance(obj, dict):
        return {k: _tabularize_obj(v) for k, v in obj.items()}
    return obj


def _render_text(obj: Any, indent: int = 0) -> str:
    pad = "  " * indent
    if isinstance(obj, dict):
        lines: List[str] = []
        for k, v in obj.items():
            if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
                tab = _tabularize_list(v)
                if isinstance(tab, dict) and "_cols" in tab:
                    cols = tab["_cols"]
                    lines.append(f"{pad}{k} ({len(tab['_rows'])}): " + " | ".join(str(c) for c in cols))
                    for r in tab["_rows"]:
                        lines.append(f"{pad}  " + " | ".join("" if c is None else str(c) for c in r))
                    continue
            if isinstance(v, (dict, list)):
                if not v:
                    continue
                if isinstance(v, list) and all(not isinstance(x, (dict, list)) for x in v):
                    lines.append(f"{pad}{k}: " + ", ".join(str(x) for x in v))
                else:
                    lines.append(f"{pad}{k}:")
                    lines.append(_render_text(v, indent + 1))
            else:
                lines.append(f"{pad}{k}: {v}")
        return "\n".join(lines)
    if isinstance(obj, list):
        return "\n".join(f"{pad}- {_render_text(x, indent + 1).lstrip()}" if isinstance(x, (dict, list)) else f"{pad}- {x}" for x in obj)
    return f"{pad}{obj}"


def format_oumv_payload(action: str, payload: Any, fmt: str = "json") -> str:
    """Format an OUMV MCP response according to ``fmt`` ('json'|'tabular'|'text')."""
    mode = str(fmt or "json").strip().lower()
    pruned = _prune_json(payload, is_root=True)
    if mode == "text":
        return _render_text(pruned)
    if mode == "tabular":
        return json.dumps(_tabularize_obj(pruned), ensure_ascii=False, separators=(",", ":"))
    return json.dumps(pruned, ensure_ascii=False, separators=(",", ":"))


def _item_id(item: Any) -> Optional[str]:
    if not isinstance(item, dict):
        return None
    for key in ("id", "ref", "selector", "name", "route", "path", "symbol", "key"):
        val = item.get(key)
        if val is not None and val != "":
            return f"{key}:{val}"
    return None


def _diff_list(old_list: List[Any], new_list: List[Any]) -> Optional[Dict[str, List[Any]]]:
    """Changes between two lists by item id; None when ids cannot tell the items apart.

    An item without an id, two items sharing one, or a pure reorder would otherwise
    be reported as a change that names nothing."""
    old_map = {_item_id(x): x for x in old_list}
    new_map = {_item_id(x): x for x in new_list}
    if None in old_map or None in new_map or len(old_map) != len(old_list) or len(new_map) != len(new_list):
        return None
    added = [new_map[k] for k in new_map if k not in old_map]
    removed = [old_map[k] for k in old_map if k not in new_map]
    modified = [new_map[k] for k in new_map if k in old_map and new_map[k] != old_map[k]]
    if not (added or removed or modified):
        return None
    return {"added": added, "removed": removed, "modified": modified}


def apply_delta_observe(
    session_id: str,
    workspace: str,
    target: str,
    level: str,
    res: Any,
    full: bool = False,
) -> Any:
    """Return compact unchanged/diff response on repeat L1/L2 observe calls."""
    lvl = str(level or "").strip().upper()
    if full or lvl not in ("L1", "L2") or not isinstance(res, dict):
        if isinstance(res, dict) and lvl in ("L1", "L2"):
            key = (str(session_id or ""), str(workspace or ""), str(target or ""), lvl)
            with _DELTA_LOCK:
                _DELTA_CACHE[key] = _prune_json(res)
                _DELTA_CACHE.move_to_end(key)
                while len(_DELTA_CACHE) > _DELTA_MAX_KEYS:
                    _DELTA_CACHE.popitem(last=False)
        return res

    key = (str(session_id or ""), str(workspace or ""), str(target or ""), lvl)
    cur = _prune_json(res)
    with _DELTA_LOCK:
        prev = _DELTA_CACHE.get(key)
        _DELTA_CACHE[key] = cur
        _DELTA_CACHE.move_to_end(key)
        while len(_DELTA_CACHE) > _DELTA_MAX_KEYS:
            _DELTA_CACHE.popitem(last=False)

    if prev is None:
        return res

    if cur == prev:
        out: Dict[str, Any] = {"delta": "unchanged", "target": target, "level": lvl}
        ver = cur.get("version") or (cur.get("file", {}).get("version") if isinstance(cur.get("file"), dict) else None)
        if ver:
            out["version"] = ver
        return out

    added: Dict[str, Any] = {}
    removed: Dict[str, Any] = {}
    modified: Dict[str, Any] = {}
    for k in sorted(set(prev.keys()) | set(cur.keys())):
        if k not in prev:
            added[k] = cur[k]
        elif k not in cur:
            removed[k] = prev[k]
        elif prev[k] != cur[k]:
            ld = _diff_list(prev[k], cur[k]) if isinstance(prev[k], list) and isinstance(cur[k], list) else None
            if ld is not None:
                if ld["added"]:
                    added[k] = ld["added"]
                if ld["removed"]:
                    removed[k] = ld["removed"]
                if ld["modified"]:
                    modified[k] = ld["modified"]
            else:
                modified[k] = cur[k]

    delta_obj: Dict[str, Any] = {"delta": "changed", "target": target, "level": lvl}
    ver = cur.get("version") or (cur.get("file", {}).get("version") if isinstance(cur.get("file"), dict) else None)
    if ver:
        delta_obj["version"] = ver
    if added:
        delta_obj["added"] = added
    if removed:
        delta_obj["removed"] = removed
    if modified:
        delta_obj["modified"] = modified

    # Honest pass-through: only emit delta if strictly smaller than full payload.
    if len(json.dumps(delta_obj, ensure_ascii=False, separators=(",", ":"))) < len(json.dumps(cur, ensure_ascii=False, separators=(",", ":"))):
        return delta_obj
    return res
