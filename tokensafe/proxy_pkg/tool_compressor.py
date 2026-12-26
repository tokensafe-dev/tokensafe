"""Deterministic Wire Tool-Schema Compressor for TokenSafe HTTP Proxy (Stage 5.6).

Compresses verbose third-party MCP and host tool schemas in ``payload["tools"]``
by 30-55% while preserving every structural contract field (``name``, ``type``,
``enum``, ``required``, ``items``, ``anyOf``, ``oneOf``, ``additionalProperties``)
and skipping ``apply_edits`` / ``rename_symbol`` verbatim.

KV-cache invariant:
- Each tool is compressed independently via a pure deterministic function and
  memoized by ``sha256(canonical_tool_json)``. Same tool input -> byte-identical
  output on every turn of every session.
- Deduplicates exact duplicate tool names (keeping the first canonical entry).

Kill switch: ``TOKENSAFE_WIRE_TOOL_COMPRESS=0`` (default ON).
"""
from __future__ import annotations

from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
from collections import OrderedDict
import hashlib
import json
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.tokenizer import count_tokens

CACHE_MAX_TOOLS = 2048
SEEN_EVENT_MAX = 256
SKIP_TOOL_NAMES = frozenset({
    "apply_edits", "rename_symbol", "smart_read_file", "scoped_search",
    "explore", "repo_map", "oumv", "session_context", "run_helper", "ops",
    "review_gatekeeper", "edit_file", "delete_range", "move_range",
})
TOP_DESC_TRIGGER_CHARS = 160
TOP_DESC_MAX_CHARS = 220
PROP_DESC_MAX_CHARS = 90

_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_TABLE_LINE_RE = re.compile(r"^\s*\|.*\|\s*$", re.MULTILINE)
_BOILERPLATE_PROP_RE = re.compile(
    r"^(?:optional\b[\s.,:;-]*(?:parameter|argument|field|flag)?\.?|the\s+[a-z0-9_\-]+\s+(?:parameter|argument|field|value)\.?|if\s+provided,?\s*)$",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

_CACHE_LOCK = threading.Lock()
_TOOL_CACHE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_RECORDED_SETS: "OrderedDict[Tuple[str, str], bool]" = OrderedDict()


def _enabled() -> bool:
    raw = os.environ.get("TOKENSAFE_WIRE_TOOL_COMPRESS", "1")
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def reset_tool_compressor_cache() -> None:
    """Clear in-memory schema compression caches (primarily for tests)."""
    with _CACHE_LOCK:
        _TOOL_CACHE.clear()
        _RECORDED_SETS.clear()


def _tool_name(tool: Any) -> str:
    if not isinstance(tool, dict):
        return ""
    fn = tool.get("function")
    if isinstance(fn, dict) and fn.get("name"):
        return str(fn["name"])
    return str(tool.get("name") or "")


def _compress_top_description(desc: Any) -> str:
    if not isinstance(desc, str):
        return ""
    text = desc.strip()
    if len(text) <= TOP_DESC_TRIGGER_CHARS:
        return text
    # Strip fenced examples and markdown tables first.
    cleaned = _FENCE_RE.sub("", text)
    cleaned = _TABLE_LINE_RE.sub("", cleaned)
    # Collapse whitespace and bullets.
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    # Drop trailing "Example:" / "Examples:" essay blocks.
    kept_lines: List[str] = []
    for ln in lines:
        if re.match(r"^(?:examples?|usage notes?|for example)\s*:", ln, re.IGNORECASE):
            break
        kept_lines.append(ln)
    joined = re.sub(r"\s+", " ", " ".join(kept_lines or lines)).strip()
    if len(joined) <= TOP_DESC_MAX_CHARS:
        return joined
    sentences = _SENTENCE_SPLIT_RE.split(joined)
    acc = ""
    for s in sentences:
        cand = s if not acc else f"{acc} {s}"
        if len(cand) <= TOP_DESC_MAX_CHARS:
            acc = cand
            if len(sentences) >= 2 and acc.count(".") >= 2:
                break
        else:
            break
    if acc and len(acc) >= 40:
        return acc.strip()
    cut = joined[: TOP_DESC_MAX_CHARS - 1].rsplit(" ", 1)[0].strip()
    return (cut or joined[: TOP_DESC_MAX_CHARS - 1]) + "…"


def _compress_prop_description(desc: Any) -> Optional[str]:
    if not isinstance(desc, str):
        return None
    text = re.sub(r"\s+", " ", desc).strip()
    if not text or _BOILERPLATE_PROP_RE.match(text):
        return None
    if len(text) <= PROP_DESC_MAX_CHARS:
        return text
    first = _SENTENCE_SPLIT_RE.split(text, maxsplit=1)[0].strip()
    if 12 <= len(first) <= PROP_DESC_MAX_CHARS:
        return first
    base = first if len(first) > PROP_DESC_MAX_CHARS else text
    cut = base[: PROP_DESC_MAX_CHARS - 1].rsplit(" ", 1)[0].strip()
    return (cut or base[: PROP_DESC_MAX_CHARS - 1]) + "…"


_LITERAL_VALUE_KEYS = frozenset({"enum", "const", "default"})
_SCHEMA_MAP_KEYS = frozenset({"properties", "$defs", "definitions", "patternProperties", "dependentSchemas"})

def _compress_schema_node(node: Any, prop_key: str = "") -> Any:
    if isinstance(node, list):
        return [_compress_schema_node(item) for item in node]
    if not isinstance(node, dict):
        return node
    out: Dict[str, Any] = {}
    for k, v in node.items():
        if k in _LITERAL_VALUE_KEYS:
            out[k] = v
            continue
        if k == "title" and prop_key and isinstance(v, str):
            if v.strip().lower().replace(" ", "_").replace("-", "_") == prop_key.lower().replace("-", "_"):
                continue
        if k == "description" and isinstance(v, str):
            short = _compress_prop_description(v)
            if short:
                out[k] = short
            continue
        if k in _SCHEMA_MAP_KEYS and isinstance(v, dict):
            out[k] = {
                pk: _compress_schema_node(pv, prop_key=pk if k == "properties" else "")
                for pk, pv in v.items()
            }
            continue
        if k in ("examples", "$comment"):
            continue
        out[k] = _compress_schema_node(v)
    return out


def _compress_single_tool(tool: Dict[str, Any]) -> Dict[str, Any]:
    name = _tool_name(tool)
    if name in SKIP_TOOL_NAMES:
        return json.loads(json.dumps(tool, ensure_ascii=False))
    raw_canon = json.dumps(tool, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(raw_canon.encode("utf-8", errors="replace")).hexdigest()
    with _CACHE_LOCK:
        hit = _TOOL_CACHE.get(digest)
        if hit is not None:
            _TOOL_CACHE.move_to_end(digest)
            return json.loads(json.dumps(hit, ensure_ascii=False))

    out = json.loads(raw_canon)
    if isinstance(out.get("function"), dict):
        fn = out["function"]
        if isinstance(fn.get("description"), str):
            fn["description"] = _compress_top_description(fn["description"])
        if isinstance(fn.get("parameters"), dict):
            fn["parameters"] = _compress_schema_node(fn["parameters"])
    else:
        if isinstance(out.get("description"), str):
            out["description"] = _compress_top_description(out["description"])
        if isinstance(out.get("input_schema"), dict):
            out["input_schema"] = _compress_schema_node(out["input_schema"])
        elif isinstance(out.get("parameters"), dict):
            out["parameters"] = _compress_schema_node(out["parameters"])

    with _CACHE_LOCK:
        _TOOL_CACHE[digest] = out
        _TOOL_CACHE.move_to_end(digest)
        while len(_TOOL_CACHE) > CACHE_MAX_TOOLS:
            _TOOL_CACHE.popitem(last=False)
    return json.loads(json.dumps(out, ensure_ascii=False))


def compress_wire_tools(
    tools: Optional[List[Any]],
    session_id: str = "proxy_session",
    record_metrics: bool = True,
) -> Tuple[Optional[List[Any]], Dict[str, Any]]:
    """Compress & deduplicate wire ``tools[]`` deterministically (KV-cache safe)."""
    stats: Dict[str, Any] = {
        "applied": False,
        "pool": len(tools) if isinstance(tools, list) else 0,
        "kept": len(tools) if isinstance(tools, list) else 0,
        "deduped": 0,
        "orig_tokens": 0,
        "new_tokens": 0,
        "saved_tokens": 0,
    }
    if not tools or not isinstance(tools, list) or not _enabled():
        return tools, stats

    orig_tok = count_tokens(json.dumps(tools, ensure_ascii=False, separators=(",", ":")))
    seen_names: set = set()
    compressed: List[Any] = []
    deduped = 0
    dropped_last_cc: Any = None
    last_idx = len(tools) - 1
    for idx, item in enumerate(tools):
        if not isinstance(item, dict):
            compressed.append(item)
            continue
        tname = _tool_name(item)
        if tname:
            if tname in seen_names:
                deduped += 1
                if idx == last_idx and "cache_control" in item:
                    dropped_last_cc = json.loads(json.dumps(item["cache_control"]))
                continue
            seen_names.add(tname)
        compressed.append(_compress_single_tool(item))
    if dropped_last_cc is not None and compressed and isinstance(compressed[-1], dict):
        if "cache_control" not in compressed[-1]:
            compressed[-1]["cache_control"] = dropped_last_cc

    new_tok = count_tokens(json.dumps(compressed, ensure_ascii=False, separators=(",", ":")))
    if new_tok >= orig_tok and deduped == 0:
        stats.update({"orig_tokens": orig_tok, "new_tokens": orig_tok, "saved_tokens": 0})
        return tools, stats

    saved = max(0, orig_tok - new_tok)
    stats.update({
        "applied": True,
        "kept": len(compressed),
        "deduped": deduped,
        "orig_tokens": orig_tok,
        "new_tokens": new_tok,
        "saved_tokens": saved,
    })

    if record_metrics and saved >= 50:
        set_sig = hashlib.sha256(
            json.dumps(sorted(seen_names), ensure_ascii=False).encode("utf-8", errors="replace")
        ).hexdigest()[:16]
        rec_key = (str(session_id or "proxy_session"), set_sig)
        should_record = False
        with _CACHE_LOCK:
            if rec_key not in _RECORDED_SETS:
                _RECORDED_SETS[rec_key] = True
                while len(_RECORDED_SETS) > SEEN_EVENT_MAX:
                    _RECORDED_SETS.popitem(last=False)
                should_record = True
        if should_record:
            try:
                from tokensafe.metrics import MetricsTracker
                MetricsTracker().record_event(
                    session_id=session_id,
                    event_type="WIRE_TOOL_COMPRESS",
                    original_tokens=orig_tok,
                    optimized_tokens=new_tok,
                    details={"pool": len(tools), "kept": len(compressed), "deduped": deduped},
                    measurement="measured",
                )
            except Exception as exc:
                _ts_record_swallowed("proxy_pkg.tool_compressor", exc)

    return compressed, stats
