"""
TokenSafe JSON Array -> Columnar / TOON-like Compact Table Reducer (v5.25.0).

API, GitHub MCP, Supabase/SQL, Linear, and Stripe responses repeat field names
across every object in an array (60-85% pure key overhead). This reducer turns
homogeneous object arrays (>= 5 items, >= 60% key overlap, > 1200 bytes) into a
compact schema + pipe-delimited table with 1-level nested flattening, omitted
all-empty columns, cell truncation (>120 chars), and a reversible `#hash`
stash anchor.

Honest pass-through: returns (text, False) if savings < 25%.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.stash import stash_block
from tokensafe.tokenizer import count_tokens

_WRAPPER_KEYS = (
    "data", "items", "results", "rows", "records", "issues", "pulls",
    "entries", "messages", "nodes", "edges", "events", "list",
)


def _flatten_row(obj: Dict[str, Any]) -> Dict[str, Any]:
    flat: Dict[str, Any] = {}
    for k, v in obj.items():
        if isinstance(v, dict) and 0 < len(v) <= 6 and all(not isinstance(sv, (dict, list)) for sv in v.values()):
            for sk, sv in v.items():
                flat[f"{k}.{sk}"] = sv
        else:
            flat[k] = v
    return flat


def _extract_array(parsed: Any) -> Tuple[Optional[List[Dict[str, Any]]], str]:
    if isinstance(parsed, list):
        if len(parsed) >= 5 and all(isinstance(x, dict) for x in parsed):
            return parsed, "$"
        return None, ""
    if isinstance(parsed, dict):
        # Prefer known wrapper keys containing a list of dicts
        for wk in _WRAPPER_KEYS:
            val = parsed.get(wk)
            if isinstance(val, list) and len(val) >= 5 and all(isinstance(x, dict) for x in val):
                return val, f"$.{wk}"
        # Fallback: single dict list key with >= 5 dicts
        candidates = [
            (k, v) for k, v in parsed.items()
            if isinstance(v, list) and len(v) >= 5 and all(isinstance(x, dict) for x in v)
        ]
        if len(candidates) == 1:
            return candidates[0][1], f"$.{candidates[0][0]}"
    return None, ""


def _fmt_cell(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, (list, dict)):
        s = json.dumps(val, ensure_ascii=False, separators=(",", ":"))
    else:
        s = str(val)
    s = s.replace("\r\n", " ").replace("\n", " ").replace("|", "\\|").strip()
    if len(s) > 120:
        s = s[:119] + "…"
    return s


class JsonTabularReducer:
    """Converts large homogeneous JSON object arrays into compact pipe tables."""

    @classmethod
    def reduce(cls, text: str, *, min_bytes: int = 1200) -> Tuple[str, bool]:
        if not text:
            return text, False
        raw = text.strip()
        if len(raw.encode("utf-8", errors="replace")) <= min_bytes:
            return text, False
        if not raw.startswith(("[", "{")):
            return text, False
        try:
            parsed = json.loads(raw)
        except Exception:
            return text, False

        rows, path_label = _extract_array(parsed)
        if not rows:
            return text, False

        flat_rows = [_flatten_row(r) for r in rows]
        all_keys: List[str] = []
        key_counts: Dict[str, int] = {}
        for fr in flat_rows:
            for k in fr.keys():
                if k not in key_counts:
                    all_keys.append(k)
                    key_counts[k] = 0
                key_counts[k] += 1

        if not all_keys:
            return text, False

        # Require >= 60% average key overlap across rows (homogeneous schema)
        avg_overlap = sum(key_counts.values()) / (len(flat_rows) * len(all_keys))
        if avg_overlap < 0.60:
            return text, False

        # Separate non-empty vs all-empty/null columns
        kept_cols: List[str] = []
        empty_cols: List[str] = []
        for k in all_keys:
            has_val = any(fr.get(k) not in (None, "", [], {}) for fr in flat_rows)
            if has_val:
                kept_cols.append(k)
            else:
                empty_cols.append(k)

        if not kept_cols:
            return text, False

        lines = [
            f"[TokenSafe JSON Table: {path_label} — {len(flat_rows)} rows × {len(kept_cols)} cols]"
            + (f" (omitted empty cols: {', '.join(empty_cols[:10])})" if empty_cols else "")
        ]
        # Include wrapper metadata scalars (e.g. total, page, has_more) concisely
        if isinstance(parsed, dict) and path_label.startswith("$."):
            top_key = path_label[2:]
            meta = {
                k: v for k, v in parsed.items()
                if k != top_key and not isinstance(v, (dict, list))
            }
            if meta:
                lines.append("meta: " + json.dumps(meta, ensure_ascii=False, separators=(",", ":")))

        lines.append(" | ".join(kept_cols))
        for fr in flat_rows:
            lines.append(" | ".join(_fmt_cell(fr.get(k)) for k in kept_cols))

        _, marker = stash_block(text, source="json_tabular")
        lines.append(marker)
        out = "\n".join(lines)

        orig_tok = count_tokens(text)
        new_tok = count_tokens(out)
        if new_tok >= orig_tok * 0.75:
            return text, False
        return out, True
