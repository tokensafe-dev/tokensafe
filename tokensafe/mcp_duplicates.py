"""Duplicate MCP registrations: hygiene, not token savings.

The same server declared twice inside one host does not double the bill — the
schema is identical — but it doubles the mount, makes ``tools/list`` ambiguous
and turns one disable click into a no-op. ``doctor`` lists the duplicates and
names the entry to drop; ``doctor --fix`` moves it into ``disabledMcpServers``
(after a ``.backup`` copy), and ``--dry-run`` only prints.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from typing import Any, Dict, List, Optional

from tokensafe.burn_monitor import _duplicate_tail

# When one server is declared in several files of the same host, the documented
# Antigravity registry wins over its legacy twin.
_KEEP_PREFERENCE = (os.path.join(".gemini", "antigravity", "mcp_config.json"),)


def _fingerprint(cfg: Any) -> str:
    """Identity of the launched process: command basename + args.

    A plugin-declared server is mounted under ``<plugin>_<server>`` while the
    same server sits in the user config under its plain name; the names differ
    but the command is identical, which is what makes it a duplicate."""
    if not isinstance(cfg, dict):
        return ""
    command = str(cfg.get("command") or "").strip()
    if not command:
        return ""
    args = cfg.get("args") if isinstance(cfg.get("args"), list) else []
    norm: List[str] = []
    for arg in args:
        text = str(arg)
        base = os.path.basename(text)
        # The same interpreter through two absolute paths is the same server.
        norm.append(base if os.path.isabs(text) and base.startswith("python") else text)
    head = os.path.basename(command) if os.path.isabs(command) else command
    return json.dumps([head, norm], ensure_ascii=False)


def _keep_rank(path: str) -> int:
    for idx, marker in enumerate(_KEEP_PREFERENCE):
        if path.replace("\\", "/").endswith(marker.replace("\\", "/")):
            return idx
    return len(_KEEP_PREFERENCE)


def _short_path(path: str) -> str:
    """Last two path components, so two mcp_config.json files stay tellable apart."""
    norm = path.replace("\\", "/").rstrip("/")
    parts = [p for p in norm.split("/") if p]
    return "/".join(parts[-2:]) if len(parts) >= 2 else norm


def _label(source: Dict[str, Any]) -> str:
    path = str(source.get("path") or "")
    if source.get("kind") == "plugin":
        return f"plugin {os.path.basename(os.path.dirname(path))}"
    return _short_path(path)


def find_duplicates(sources: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Groups the sources of one host; two sources for one process is a duplicate."""
    by_host: Dict[str, List[Dict[str, Any]]] = {}
    for source in sources or []:
        if isinstance(source, dict) and source.get("host"):
            by_host.setdefault(str(source["host"]), []).append(source)

    duplicates: List[Dict[str, Any]] = []
    for host, items in sorted(by_host.items()):
        items = [dict(item, name=str(item.get("name") or "")) for item in items if item.get("name")]
        parent = list(range(len(items)))

        def find(idx: int) -> int:
            while parent[idx] != idx:
                parent[idx] = parent[parent[idx]]
                idx = parent[idx]
            return idx

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        seen_keys: Dict[str, int] = {}
        for idx, item in enumerate(items):
            keys = [f"name:{item['name']}"]
            if item.get("raw_name"):
                keys.append(f"name:{item['raw_name']}")
            fp = _fingerprint(item.get("cfg"))
            if fp:
                keys.append(f"fp:{fp}")
            for key in keys:
                if key in seen_keys:
                    union(seen_keys[key], idx)
                else:
                    seen_keys[key] = idx

        clusters: Dict[int, List[Dict[str, Any]]] = {}
        for idx, item in enumerate(items):
            clusters.setdefault(find(idx), []).append(item)
        for cluster in clusters.values():
            unique: List[Dict[str, Any]] = []
            for item in cluster:
                if not any(g.get("path") == item.get("path") and g.get("name") == item.get("name")
                           for g in unique):
                    unique.append(item)
            if len({str(g.get("path") or "") for g in unique}) < 2:
                continue
            ordered = sorted(unique, key=lambda g: (_keep_rank(str(g.get("path") or "")),
                                                    str(g.get("path") or "")))
            # `tokensafe` in a user config is the canonical registration (3.2);
            # a plugin-declared copy is the one that has to go.
            tokensafe_configs = [g for g in ordered
                                 if g.get("kind") != "plugin" and g.get("name") == "tokensafe"]
            plugins = [g for g in ordered if g.get("kind") == "plugin"]
            configs = [g for g in ordered if g.get("kind") != "plugin"]
            if tokensafe_configs:
                keep = tokensafe_configs[0]
                drop = next((g for g in ordered
                             if g is not keep and g.get("kind") == "plugin"), None)
                if drop is None:
                    drop = next(g for g in ordered if g is not keep)
            elif plugins and configs:
                # A plugin's server cannot be disabled on its own: keep the
                # plugin copy and drop the reversible config entry.
                keep = plugins[0]
                drop = sorted(configs,
                              key=lambda g: (_keep_rank(str(g.get("path") or "")),
                                             str(g.get("path") or "")))[-1]
            else:
                keep = ordered[0]
                drop = ordered[1]
            remedy = _remedy(keep, drop)
            duplicates.append({
                "host": host,
                "name": keep.get("name"),
                "sources": ordered,
                "keep": keep,
                "drop": drop,
                "remedy": remedy,
            })
    return duplicates


def _remedy(keep: Dict[str, Any], drop: Dict[str, Any]) -> str:
    if drop.get("kind") == "plugin":
        plugin = os.path.basename(os.path.dirname(str(drop.get("path") or "")))
        return (f"disable the '{plugin}' plugin (its server cannot be turned off on its own) "
                f"or keep it and drop the copy in {_short_path(str(keep.get('path') or ''))}")
    return (f"move '{drop.get('name')}' to disabledMcpServers in "
            f"{_short_path(str(drop.get('path') or ''))}")


def format_duplicates(duplicates: List[Dict[str, Any]]) -> str:
    """One block per duplicate: host, who declares it, what to drop."""
    if not duplicates:
        return "  none"
    lines: List[str] = []
    for dup in duplicates:
        owners = [f"{_label(s)} '{s.get('name')}'" for s in dup["sources"]]
        lines.append(f"  {dup['host']}: '{dup['name']}' declared by " + " + ".join(owners))
        lines.append(f"    -> {dup['remedy']}")
    owners = [("plugin_" + os.path.basename(os.path.dirname(str(s.get("path") or "")))
               if s.get("kind") == "plugin" else str(s.get("path") or ""))
              for dup in duplicates for s in dup["sources"]]
    tail = _duplicate_tail({"duplicate": owners}) if owners else ""
    lines.append("  Hygiene, not savings: the schema is paid once either way" + tail)
    return "\n".join(lines)


def disable_duplicate(dup: Dict[str, Any], dry_run: bool = False) -> tuple:
    """Drops the redundant source. Returns (ok, message). Never writes on dry_run."""
    drop = dup.get("drop") or {}
    path = str(drop.get("path") or "")
    name = str(drop.get("name") or "")
    if not path or not name:
        return False, "duplicate has no source to drop"

    if drop.get("kind") == "plugin":
        target = f"{path}.disabled-{time.strftime('%Y%m%d-%H%M%S')}"
        if dry_run:
            return True, f"[dry-run] would rename {path} -> {os.path.basename(target)}"
        try:
            os.replace(path, target)
            return True, f"Disabled duplicate plugin MCP manifest {path} -> {os.path.basename(target)}"
        except OSError as exc:
            return False, f"Could not disable {path}: {exc}"

    if path.endswith(".toml"):
        return False, f"{os.path.basename(path)} is TOML; disable '{name}' there by hand"

    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        return False, f"Could not read {path}: {exc}"
    if not isinstance(data, dict):
        return False, f"{os.path.basename(path)} is not a JSON object"

    moved = False
    servers = data.get("mcpServers")
    if isinstance(servers, dict) and name in servers:
        target = data.get("disabledMcpServers")
        if not isinstance(target, dict):
            target = {}
            data["disabledMcpServers"] = target
        target[name] = servers.pop(name)
        moved = True
    else:
        nested = data.get("mcp")
        inner = nested.get("servers") if isinstance(nested, dict) else None
        if isinstance(inner, dict) and name in inner:
            target = nested.get("disabledServers")
            if not isinstance(target, dict):
                target = {}
                nested["disabledServers"] = target
            target[name] = inner.pop(name)
            moved = True
    if not moved:
        return False, f"'{name}' is not declared in {os.path.basename(path)} anymore"

    if dry_run:
        return True, f"[dry-run] would move '{name}' to disabledMcpServers in {path}"
    try:
        shutil.copy2(path, path + ".backup")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError as exc:
        return False, f"Could not write {path}: {exc}"
    return True, (f"Moved duplicate MCP server '{name}' to disabledMcpServers in {path} "
                  f"(backup: {os.path.basename(path)}.backup)")


def fix_duplicates(duplicates: List[Dict[str, Any]], dry_run: bool = False) -> Dict[str, List[str]]:
    """Applies disable_duplicate to every duplicate; returns {'fixed','skipped'}."""
    fixed: List[str] = []
    skipped: List[str] = []
    for dup in duplicates or []:
        ok, msg = disable_duplicate(dup, dry_run=dry_run)
        (fixed if ok else skipped).append(msg)
    return {"fixed": fixed, "skipped": skipped}
