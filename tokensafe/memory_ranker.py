"""Pure-stdlib BM25F ranking, MMR-lite diversification, anti-crowding & Zero-Inject Gate.

Shared by ``project_memory.ProjectMemory.recall`` and ``transcript_recall`` so
every retrieval path applies the same lightweight ranking, coverage diversity,
and epistemic silence threshold without third-party dependencies or embeddings.
"""

from __future__ import annotations

import math
import os
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

DEFAULT_MEMORY_MIN_SCORE = 1.2

_TOKEN_RE = re.compile(r"[a-zа-яё0-9][a-zа-яё0-9._/+#:-]*", re.IGNORECASE)

_STOPWORDS: Set[str] = {
    "the", "and", "for", "that", "with", "was", "were", "has", "have", "had",
    "this", "from", "but", "not", "you", "your", "are", "what", "when", "where",
    "how", "why", "did", "does", "can", "could", "should", "would", "there",
    "their", "then", "than", "into", "over", "under", "about", "after", "before",
    "use", "using", "used", "file", "files", "code", "line", "lines",
    "session", "sessions", "log", "logs", "give", "show", "me", "please",
    "my", "get", "all", "new", "changes", "check", "fix", "help", "run",
    "make", "tell", "find", "need", "want", "list", "dump", "export",
    "что", "как", "для", "или", "это", "все", "при", "под", "над", "без",
    "его", "ее", "их", "они", "мы", "вы", "она", "он", "оно", "так", "там",
    "тут", "где", "когда", "почему", "если", "уже", "еще", "ещё", "быть",
}

DEFAULT_FIELD_WEIGHTS: Dict[str, float] = {
    "topic": 1.5,
    "files": 1.4,
    "text": 1.0,
    "why": 0.8,
}


def get_memory_min_score(override: Optional[float] = None) -> float:
    """Resolve Epistemic Zero-Inject Gate threshold."""
    if override is not None:
        try:
            return max(0.0, float(override))
        except (TypeError, ValueError):
            pass
    raw = str(os.environ.get("TOKENSAFE_MEMORY_MIN_SCORE") or "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_MEMORY_MIN_SCORE


def tokenize_query(text: str) -> List[str]:
    """Tokenize EN/RU text, paths, identifiers, and ports for BM25F."""
    out: List[str] = []
    for raw in _TOKEN_RE.findall(str(text or "").lower()):
        tok = raw.strip(".,;:()[]{}")
        if not tok:
            continue
        if len(tok) <= 1 and not tok.isdigit():
            continue
        if tok in _STOPWORDS:
            continue
        out.append(tok)
    return out


def _field_tokens(value: Any) -> List[str]:
    if isinstance(value, (list, tuple)):
        joined = " ".join(str(v or "") for v in value)
    else:
        joined = str(value or "")
    return tokenize_query(joined)


def bm25f_score(
    query_tokens: Sequence[str],
    docs_fields: Sequence[Dict[str, Any]],
    field_weights: Optional[Dict[str, float]] = None,
    k1: float = 1.2,
    b: float = 0.75,
) -> List[float]:
    """Compute non-negative BM25F + query-coverage scores for each document.

    Uses smooth IDF ``log(1 + (max(n, 5) - df + 0.5) / (df + 0.5))`` so tiny
    project stores (1-3 decisions) still clear the Zero-Inject Gate on exact
    matches while zero-overlap queries always score ``0.0``.
    """
    q_unique = list(dict.fromkeys(str(t) for t in query_tokens if t))
    if not q_unique or not docs_fields:
        return [0.0] * len(docs_fields)

    weights = field_weights or DEFAULT_FIELD_WEIGHTS
    n = len(docs_fields)
    eff_n = max(n, 5)

    # Pre-tokenize fields and compute weighted document lengths + document freq.
    doc_weighted_tf: List[Dict[str, float]] = []
    doc_lengths: List[float] = []
    df: Dict[str, int] = {}

    for fields in docs_fields:
        wtf: Dict[str, float] = {}
        wlen = 0.0
        for fname, weight in weights.items():
            if weight <= 0.0:
                continue
            toks = _field_tokens(fields.get(fname, ""))
            if not toks:
                continue
            wlen += weight * len(toks)
            for tok in toks:
                wtf[tok] = wtf.get(tok, 0.0) + weight
        doc_weighted_tf.append(wtf)
        doc_lengths.append(wlen)
        for tok in wtf:
            df[tok] = df.get(tok, 0) + 1

    avgdl = (sum(doc_lengths) / n) if n else 1.0
    if avgdl <= 0.0:
        avgdl = 1.0

    idf: Dict[str, float] = {}
    for tok in q_unique:
        freq = df.get(tok, 0)
        if freq:
            idf[tok] = math.log(1.0 + (eff_n - freq + 0.5) / (freq + 0.5))

    scores: List[float] = []
    q_len = float(len(q_unique))
    for wtf, wlen in zip(doc_weighted_tf, doc_lengths):
        matched = 0
        raw = 0.0
        norm = 1.0 - b + b * (wlen / avgdl)
        for tok in q_unique:
            tf = wtf.get(tok, 0.0)
            if tf <= 0.0:
                continue
            matched += 1
            denom = tf + k1 * norm
            raw += idf.get(tok, 0.0) * (tf * (k1 + 1.0)) / (denom or 1.0)
        if matched == 0:
            scores.append(0.0)
        else:
            coverage = matched / q_len
            scores.append(raw + 0.8 * coverage)
    return scores


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / float(len(a | b))


def diversify_greedy(
    scored_items: Sequence[Tuple[float, Any]],
    *,
    limit: int,
    group_fn: Callable[[Any], str],
    tokens_fn: Callable[[Any], Set[str]],
    max_per_group: int = 2,
    sim_penalty: float = 0.45,
) -> List[Tuple[float, Any]]:
    """Greedy MMR-lite coverage selector over ``(score, item)`` pairs.

    Prefers spreading slots across distinct groups (files, topics, or sessions)
    and penalizes high Jaccard token overlap with already-selected items.
    """
    cap = max(1, int(limit or 1))
    remaining = [(float(s), item, tokens_fn(item), str(group_fn(item) or "")) for s, item in scored_items]
    remaining.sort(key=lambda row: row[0], reverse=True)
    if not remaining:
        return []

    selected: List[Tuple[float, Any]] = []
    selected_tokens: List[Set[str]] = []
    group_counts: Dict[str, int] = {}

    while remaining and len(selected) < cap:
        best_idx = 0
        best_adj = -1e18
        has_under_cap = any(
            (not grp) or group_counts.get(grp, 0) < max_per_group
            for _, _, _, grp in remaining
        )
        for idx, (score, _item, toks, grp) in enumerate(remaining):
            over_cap = bool(grp) and group_counts.get(grp, 0) >= max_per_group
            if over_cap and has_under_cap:
                continue
            max_sim = max((_jaccard(toks, prev) for prev in selected_tokens), default=0.0)
            adj = score * (1.0 - sim_penalty * max_sim)
            if over_cap:
                adj *= 0.25
            if adj > best_adj:
                best_adj = adj
                best_idx = idx
        score, item, toks, grp = remaining.pop(best_idx)
        selected.append((score, item))
        selected_tokens.append(toks)
        if grp:
            group_counts[grp] = group_counts.get(grp, 0) + 1
    return selected


def apply_anti_crowding(
    items: Sequence[Any],
    *,
    limit: int,
    ring_fn: Callable[[Any], str],
) -> List[Any]:
    """Ensure ``A``-ring items occupy at most ``max(1, limit // 3)`` slots while ``U``/``T`` remain."""
    cap = max(1, int(limit or 1))
    all_items = list(items)
    if not all_items:
        return []
    ut_total = sum(1 for item in all_items if ring_fn(item) in ("U", "T"))
    if ut_total == 0:
        return all_items[:cap]

    max_a = max(1, cap // 3)
    selected: List[Any] = []
    a_picked = 0
    ut_remaining = ut_total
    for item in all_items:
        if len(selected) >= cap:
            break
        ring = ring_fn(item)
        if ring == "A":
            if a_picked >= max_a and ut_remaining > 0:
                continue
            a_picked += 1
        else:
            ut_remaining = max(0, ut_remaining - 1)
        selected.append(item)
    return selected
