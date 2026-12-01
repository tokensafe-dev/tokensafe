"""Game-asset slicers: Godot scenes/resources, Unity YAML assets and .meta files.

These files are declarative trees, not code: a 4,000-line `.tscn` is 100% payload
and AST folding cannot help. The slicer returns a structural digest (node tree or
document list) and, with a symbol, the exact block for one node/object — the same
contract as the other `format_parsers` reducers. No engine is executed; the
syntax is stable text (Godot 4 `[section]` documents, Unity 2019+ YAML).
"""

import os
import re
from typing import Any, Dict, List, Optional, Tuple

GODOT_SCENE_EXTS = (".tscn",)
GODOT_RESOURCE_EXTS = (".tres",)
UNITY_ASSET_EXTS = (".unity", ".prefab")
UNITY_META_EXTS = (".meta",)
GAME_ASSET_EXTS = GODOT_SCENE_EXTS + GODOT_RESOURCE_EXTS + UNITY_ASSET_EXTS + UNITY_META_EXTS

_GODOT_HEADER_RE = re.compile(r"^\[(gd_scene|gd_resource)([^\]]*)\]", re.MULTILINE)
_GODOT_SECTION_RE = re.compile(r"^\[(ext_resource|sub_resource|node|resource)([^\]]*)\]", re.MULTILINE)
_ATTR_RE = re.compile(r'(\w+)="([^"]*)"')
_GODOT_SCRIPT_LINE_RE = re.compile(r'^script\s*=\s*ExtResource\("([^"]+)"\)', re.MULTILINE)

_UNITY_DOC_RE = re.compile(r"^--- !u!(\d+) &(\d+)", re.MULTILINE)
_UNITY_NAME_RE = re.compile(r"^\s*m_Name:\s*(.+?)\s*$", re.MULTILINE)
_UNITY_SCRIPT_RE = re.compile(r"m_Script:\s*\{[^}]*guid:\s*([0-9a-fA-F]+)")
_UNITY_GUID_RE = re.compile(r"^guid:\s*([0-9a-fA-F]+)\s*$", re.MULTILINE)
_UNITY_TOP_KEY_RE = re.compile(r"^([A-Za-z_][\w]*):", re.MULTILINE)

# Unity class ids worth naming in a digest (the rest collapse into a count).
_UNITY_CLASS_NAMES = {
    "1": "GameObject",
    "4": "Transform",
    "224": "RectTransform",
    "114": "MonoBehaviour",
    "33": "MeshFilter",
    "23": "MeshRenderer",
    "212": "SpriteRenderer",
    "222": "CanvasRenderer",
    "223": "Canvas",
    "2": "Component",
}


class GameAssetSlicer:
    """Structural digest + symbol slices for game-engine asset text formats."""

    @staticmethod
    def detect(path: str) -> Optional[str]:
        lower = (path or "").lower()
        if lower.endswith(GODOT_SCENE_EXTS):
            return "godot_scene"
        if lower.endswith(GODOT_RESOURCE_EXTS):
            return "godot_resource"
        if lower.endswith(UNITY_ASSET_EXTS):
            return "unity_asset"
        if lower.endswith(UNITY_META_EXTS):
            return "unity_meta"
        return None

    @staticmethod
    def slice_file(path: str, symbol: str = "") -> Tuple[str, Dict[str, Any]]:
        kind = GameAssetSlicer.detect(path)
        if not kind:
            return "", {}
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError:
            return "", {}
        info: Dict[str, Any] = {"kind": kind, "mode": "symbol" if symbol else "overview"}
        if kind in ("godot_scene", "godot_resource"):
            text, stats = GameAssetSlicer.slice_godot(content, kind, symbol)
        elif kind == "unity_asset":
            text, stats = GameAssetSlicer.slice_unity(content, symbol)
        else:
            text, stats = GameAssetSlicer.slice_unity_meta(content, symbol)
        info.update(stats)
        return text, info

    # --- Godot -----------------------------------------------------------
    @staticmethod
    def _godot_blocks(content: str) -> List[Tuple[str, str, Dict[str, str], str]]:
        """Splits a Godot text file into (section, raw_block, attrs, body) tuples."""
        lines = content.splitlines()
        starts: List[Tuple[int, str, str]] = []
        for index, line in enumerate(lines):
            match = _GODOT_SECTION_RE.match(line)
            if match:
                starts.append((index, match.group(1), match.group(2)))
        blocks: List[Tuple[str, str, Dict[str, str], str]] = []
        for pos, (start, section, attrs_text) in enumerate(starts):
            end = starts[pos + 1][0] if pos + 1 < len(starts) else len(lines)
            raw = "\n".join(lines[start:end]).rstrip()
            body = "\n".join(lines[start + 1:end])
            blocks.append((section, raw, dict(_ATTR_RE.findall(attrs_text)), body))
        return blocks

    @staticmethod
    def slice_godot(content: str, kind: str, symbol: str = "") -> Tuple[str, Dict[str, Any]]:
        blocks = GameAssetSlicer._godot_blocks(content)
        header_match = _GODOT_HEADER_RE.search(content)
        header_attrs = dict(_ATTR_RE.findall(header_match.group(2))) if header_match else {}
        ext_resources = [(attrs.get("type", "?"), attrs.get("path", ""), attrs.get("id", ""))
                         for section, _raw, attrs, _body in blocks if section == "ext_resource"]
        nodes = [(attrs.get("name", "?"), attrs.get("type", ""), attrs.get("parent", ""), raw, body)
                 for section, raw, attrs, body in blocks if section == "node"]
        sub_resources = [attrs.get("type", "?") for section, _raw, attrs, _body in blocks
                         if section == "sub_resource"]

        if symbol:
            wanted = symbol.strip()
            for section, raw, attrs, body in blocks:
                if section == "node" and attrs.get("name") == wanted:
                    return raw, {"nodes": len(nodes), "matched": "node"}
                if section in ("sub_resource", "resource") and attrs.get("id") == wanted:
                    return raw, {"nodes": len(nodes), "matched": section}
            for prop, _raw, _attrs, body in [(m.group(1), None, None, None)
                                            for m in re.finditer(r"^(\w+)\s*=", content, re.MULTILINE)]:
                if prop == wanted:
                    line = next(ln for ln in content.splitlines() if ln.strip().startswith(f"{prop} "))
                    return line.strip(), {"nodes": len(nodes), "matched": "property"}
            return f"(no node, sub-resource or property named '{wanted}' in this {kind})", {
                "nodes": len(nodes), "matched": None,
            }

        script_by_id = {}
        for rtype, rpath, rid in ext_resources:
            if rtype == "Script":
                script_by_id[rid] = rpath

        out: List[str] = []
        out.append(f"// [TokenSafe Game Asset Slice: {kind} | {len(nodes)} nodes, "
                   f"{len(ext_resources)} ext resources, {len(sub_resources)} sub resources]")
        head = f"{kind}"
        if header_attrs.get("format"):
            head += f" format={header_attrs['format']}"
        if header_attrs.get("load_steps"):
            head += f" load_steps={header_attrs['load_steps']}"
        if header_attrs.get("type"):
            head += f" type={header_attrs['type']}"
        out.append(head)
        if ext_resources:
            out.append("ext_resources:")
            for rtype, rpath, rid in ext_resources[:8]:
                out.append(f"  - {rtype} {rpath} (id {rid})")
            if len(ext_resources) > 8:
                out.append(f"  ... (+{len(ext_resources) - 8} more external resources)")
        if sub_resources:
            counts: Dict[str, int] = {}
            for rtype in sub_resources:
                counts[rtype] = counts.get(rtype, 0) + 1
            summary = ", ".join(f"{count}x {rtype}" for rtype, count in sorted(counts.items()))
            out.append(f"sub_resources: {summary}")
        if kind == "godot_resource" or not nodes:
            resource_body = next((body for section, _raw, _attrs, body in blocks if section == "resource"), "")
            props = [ln.strip() for ln in resource_body.splitlines() if ln.strip() and not ln.strip().startswith("[")]
            if props:
                out.append("resource properties:")
                for prop in props[:12]:
                    out.append(f"  {prop[:110]}")
                if len(props) > 12:
                    out.append(f"  ... (+{len(props) - 12} more properties)")
        if nodes:
            out.append("node tree:")
            depth_of: Dict[str, int] = {}
            for name, ntype, parent, _raw, body in nodes:
                if parent in ("", "."):
                    depth = 0
                else:
                    depth = depth_of.get(parent, 0) + 1
                depth_of[name] = depth
                script_match = _GODOT_SCRIPT_LINE_RE.search(body)
                script = script_by_id.get(script_match.group(1), script_match.group(1)) if script_match else ""
                label = f"{name} [{ntype}]" if ntype else name
                if script:
                    label += f" script={script}"
                out.append("  " * depth + f"- {label}")
            if len(nodes) > 40:
                keep = out[: 12 + 40]
                out = keep + [f"... (+{len(nodes) - 40} more nodes folded)"]
        return "\n".join(out), {"nodes": len(nodes), "ext_resources": len(ext_resources)}

    # --- Unity -----------------------------------------------------------
    @staticmethod
    def _unity_documents(content: str) -> List[Tuple[str, str, str]]:
        """Returns (class_id, anchor_id, raw_document) tuples."""
        matches = list(_UNITY_DOC_RE.finditer(content))
        docs: List[Tuple[str, str, str]] = []
        for pos, match in enumerate(matches):
            end = matches[pos + 1].start() if pos + 1 < len(matches) else len(content)
            docs.append((match.group(1), match.group(2), content[match.start():end].rstrip()))
        return docs

    @staticmethod
    def slice_unity(content: str, symbol: str = "") -> Tuple[str, Dict[str, Any]]:
        docs = GameAssetSlicer._unity_documents(content)
        names: Dict[str, str] = {}
        for class_id, _anchor, raw in docs:
            if class_id == "1":
                name_match = _UNITY_NAME_RE.search(raw)
                if name_match:
                    names[name_match.group(1).strip()] = raw
        if symbol:
            wanted = symbol.strip()
            raw = names.get(wanted)
            if raw:
                return raw, {"documents": len(docs), "matched": "GameObject"}
            return f"(no GameObject named '{wanted}' in this asset)", {"documents": len(docs), "matched": None}

        counts: Dict[str, int] = {}
        for class_id, _anchor, _raw in docs:
            label = _UNITY_CLASS_NAMES.get(class_id, f"!u!{class_id}")
            counts[label] = counts.get(label, 0) + 1
        summary = ", ".join(f"{count}x {label}" for label, count in sorted(counts.items(), key=lambda kv: -kv[1]))
        out: List[str] = [
            f"// [TokenSafe Game Asset Slice: unity_asset | {len(docs)} documents: {summary or 'none'}]"
        ]
        for class_id, anchor, raw in docs[:40]:
            label = _UNITY_CLASS_NAMES.get(class_id, f"!u!{class_id}")
            line = f"- &{anchor} {label}"
            name_match = _UNITY_NAME_RE.search(raw) if class_id in ("1", "4", "224", "114") else None
            if name_match:
                line += f" \"{name_match.group(1).strip()}\""
            script_match = _UNITY_SCRIPT_RE.search(raw)
            if script_match:
                line += f" script=guid:{script_match.group(1)[:12]}"
            out.append(line)
        if len(docs) > 40:
            out.append(f"... (+{len(docs) - 40} more YAML documents folded)")
        return "\n".join(out), {"documents": len(docs), "game_objects": len(names)}

    @staticmethod
    def slice_unity_meta(content: str, symbol: str = "") -> Tuple[str, Dict[str, Any]]:
        guid_match = _UNITY_GUID_RE.search(content)
        top_keys = _UNITY_TOP_KEY_RE.findall(content)
        importers = [key for key in top_keys if key.endswith("Importer")]
        if symbol:
            wanted = symbol.strip()
            for line in content.splitlines():
                if line.strip().startswith(f"{wanted}:"):
                    return line.strip(), {"matched": wanted}
            return f"(no '{wanted}' key in this .meta)", {"matched": None}
        out = [
            "// [TokenSafe Game Asset Slice: unity_meta | "
            f"guid={guid_match.group(1) if guid_match else '?'} | importer={importers[0] if importers else '?'}]"
        ]
        for key in top_keys:
            if key in ("fileFormatVersion", "guid") or key.endswith("Importer"):
                for line in content.splitlines():
                    if line.startswith(f"{key}:"):
                        out.append(line.strip()[:120])
                        break
        settings = [key for key in top_keys if key not in ("fileFormatVersion", "guid") and not key.endswith("Importer")]
        if settings:
            out.append(f"settings: {', '.join(settings[:12])}"
                       + (f" ... (+{len(settings) - 12} more)" if len(settings) > 12 else ""))
        return "\n".join(out), {"keys": len(top_keys)}
