"""
TokenSafe Multi-Agent Live Burn Monitor & Cache-Break ROI Engine.

Provides:
1. Provider/model token multipliers and Z.ai Peak-Hours awareness.
2. Cache-aware ROI gate (evaluate_fold_roi) shared by proxy folding stages
   (result_ledger.py, thinking_fold.py) so mutating a warm KV-cache prefix
   only fires when expected future savings outweigh the cache-break cost.
3. Fast tail-reading Live Burn Monitor across ZCode, Claude Code, Antigravity,
   Codex, Cursor, and Kimi transcripts/logs (works with or without the proxy).
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import datetime
import glob
import hashlib
import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.tokenizer import count_tokens

# (M_input, M_cache, M_output) per 10,000 tokens (Z.ai) or relative cost ratio.
_MODEL_MULTIPLIERS: List[Tuple[str, Tuple[float, float, float]]] = [
    ("glm-5.3-flash", (1.15, 0.28, 4.0)),
    ("glm-5.3", (6.9, 1.7, 24.0)),
    ("glm-5.4", (4.6, 1.1, 16.0)),
    ("glm-5", (4.6, 1.1, 16.0)),
    ("claude-opus", (5.0, 0.50, 25.0)),
    ("claude-sonnet", (3.0, 0.30, 15.0)),
    ("claude-haiku", (0.80, 0.08, 4.0)),
    ("claude", (1.25, 0.10, 5.0)),
    ("deepseek-reasoner", (0.55, 0.14, 2.19)),
    ("deepseek-chat", (0.27, 0.07, 1.10)),
    ("deepseek", (1.0, 0.10, 2.0)),
    ("gpt-5-mini", (0.25, 0.025, 2.0)),
    ("gpt-5", (1.25, 0.125, 10.0)),
    ("gpt-4.1-mini", (0.40, 0.10, 1.6)),
    ("gpt-4.1", (2.0, 0.50, 8.0)),
    ("gpt-4", (1.0, 0.50, 4.0)),
    ("o1", (1.0, 0.50, 4.0)),
    ("o3", (1.0, 0.25, 4.0)),
    ("o4", (1.0, 0.25, 4.0)),
    ("gemini-2.5-flash", (0.30, 0.075, 2.5)),
    ("gemini-2.5-pro", (1.25, 0.31, 10.0)),
    ("gemini", (1.0, 0.25, 4.0)),
]

_DEFAULT_MULTIPLIERS = (1.0, 0.25, 4.0)
_ZAI_MODELS = ("glm-5.3", "glm-5.4", "glm-5.3-flash", "glm-5")
_RATE_LIMIT_CODES = ("1310", "1308", "1302")


def get_model_multipliers(model: str = "", provider: str = "") -> Tuple[float, float, float]:
    """Returns (M_input, M_cache, M_output) multipliers for a model/provider."""
    m = (model or "").strip().lower()
    p = (provider or "").strip().lower()
    for prefix, mults in _MODEL_MULTIPLIERS:
        if prefix in m:
            return mults
    if "anthropic" in p:
        return (1.25, 0.10, 5.0)
    if "deepseek" in p:
        return (1.0, 0.10, 2.0)
    if "openai" in p or "gemini" in p:
        return (1.0, 0.25, 4.0)
    return _DEFAULT_MULTIPLIERS


def is_zai_peak_hour(now: Optional[datetime.datetime] = None) -> bool:
    """True during Z.ai Peak Hours: Mon-Fri 14:00-18:00 SST (UTC+8)."""
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    sst = now.astimezone(datetime.timezone(datetime.timedelta(hours=8)))
    return sst.weekday() < 5 and 14 <= sst.hour < 18


def estimate_zai_credits(
    uncached_input: int,
    cache_read: int,
    output_tokens: int,
    model: str = "glm-5.4",
    peak: Optional[bool] = None,
) -> float:
    """Estimates Z.ai Coding Plan credit consumption using the official formula."""
    m_in, m_cache, m_out = get_model_multipliers(model)
    raw = (
        max(0, uncached_input) * m_in
        + max(0, cache_read) * m_cache
        + max(0, output_tokens) * m_out
    ) / 10000.0
    if peak is None:
        peak = is_zai_peak_hour()
    return round(raw if peak else raw * 0.5, 2)


def _msg_tokens(msg: Any) -> int:
    if not isinstance(msg, dict):
        return 0
    total = 0
    content = msg.get("content")
    if isinstance(content, str):
        total += count_tokens(content)
    elif isinstance(content, list):
        for blk in content:
            if isinstance(blk, dict):
                btype = blk.get("type")
                if btype == "tool_use":
                    total += count_tokens(str(blk.get("name") or "") + str(blk.get("input") or ""))
                elif btype == "tool_result":
                    sub = blk.get("content")
                    if isinstance(sub, str):
                        total += count_tokens(sub)
                    elif isinstance(sub, list):
                        for sb in sub:
                            if isinstance(sb, dict) and isinstance(sb.get("text"), str):
                                total += count_tokens(sb["text"])
                else:
                    txt = blk.get("text") or blk.get("thinking") or ""
                    if isinstance(txt, str):
                        total += count_tokens(txt)
    for tc in msg.get("tool_calls") or []:
        if isinstance(tc, dict):
            fn = tc.get("function") or {}
            total += count_tokens(str(fn.get("name") or "") + str(fn.get("arguments") or ""))
    for tb in msg.get("_tokensafe_thinking") or []:
        if isinstance(tb, dict):
            total += count_tokens(str(tb.get("text") or tb.get("thinking") or ""))
    return total


_REM_TURNS_CACHE: Tuple[float, int] = (0.0, 16)


def estimate_remaining_turns(session_id: str = "", current_turns: int = 0) -> int:
    """Rolling median remaining-turn estimate from local usage_sessions (60s TTL).

    Replaces the static `remaining_turns=8` constant so ROI fold decisions stay
    accurate across long 40-100 turn sessions. Fails open to 16, clamped [6, 40].
    """
    global _REM_TURNS_CACHE
    now = time.time()
    cached_ts, median_total = _REM_TURNS_CACHE
    if (now - cached_ts) > 60.0:
        samples: List[int] = []
        try:
            import sqlite3
            from tokensafe.paths import resolve_data_dir
            db_path = os.path.join(resolve_data_dir(), "metrics.db")
            if os.path.isfile(db_path):
                conn = sqlite3.connect(db_path, timeout=0.5)
                try:
                    rows = conn.execute(
                        "SELECT llm_turns FROM usage_sessions WHERE llm_turns > 1 "
                        "ORDER BY rowid DESC LIMIT 40"
                    ).fetchall()
                    samples = sorted(int(r[0]) for r in rows if r and r[0])
                finally:
                    conn.close()
        except Exception as _ts_exc:
            _ts_record_swallowed("burn_monitor", _ts_exc)
        if samples:
            mid = len(samples) // 2
            median_total = samples[mid] if len(samples) % 2 else (samples[mid - 1] + samples[mid]) // 2
            median_total = max(12, min(80, median_total))
        else:
            median_total = 16
        _REM_TURNS_CACHE = (now, median_total)
    rem = max(6, median_total - max(0, int(current_turns)))
    return min(40, rem)


def evaluate_fold_roi(
    messages: List[Dict[str, Any]],
    earliest_fold_idx: int,
    saved_tokens: int,
    model: str = "",
    provider: str = "",
    cache_warm: Optional[bool] = None,
    remaining_turns: Optional[int] = 8,
    force_fold: bool = False,
    frozen_from: Optional[int] = None,
) -> Dict[str, Any]:
    """Evaluates whether mutating history at `earliest_fold_idx` beats the KV-cache break cost.

    Compares:
      cache_break_cost = suffix_tokens * (M_in - M_cache)
      expected_savings = saved_tokens * M_cache * remaining_turns
    Cold prefixes (force_fold=True, cache_warm=False, or small <20k sessions when
    cache_warm is unknown) fold unconditionally.
    `frozen_from` is the index the warm prefix is frozen at (the message count
    of the last warm request): a fold starting there rewrites no cached
    block, so its break cost is zero.
    """
    if remaining_turns is None:
        cur_turns = sum(1 for m in messages if isinstance(m, dict) and m.get("role") == "assistant")
        remaining_turns = estimate_remaining_turns(current_turns=cur_turns)
    m_in, m_cache, _ = get_model_multipliers(model, provider)
    suffix_tokens = sum(_msg_tokens(m) for m in messages[earliest_fold_idx + 1 :])
    total_tokens = sum(_msg_tokens(m) for m in messages)

    if force_fold:
        is_warm = False
    elif cache_warm is not None:
        is_warm = bool(cache_warm)
    else:
        is_warm = total_tokens >= 20000

    cache_break_cost = round(suffix_tokens * max(0.0, m_in - m_cache), 2) if is_warm else 0.0
    if is_warm and frozen_from is not None and earliest_fold_idx >= frozen_from:
        # Everything folded here sits past the cached prefix.
        cache_break_cost = 0.0
    expected_savings = round(max(0, saved_tokens) * max(0.05, m_cache) * max(1, remaining_turns), 2)
    should_fold = (not is_warm) or (expected_savings > cache_break_cost)

    return {
        "should_fold": should_fold,
        "cache_warm": is_warm,
        "suffix_tokens": suffix_tokens,
        "total_tokens": total_tokens,
        "saved_tokens": saved_tokens,
        "cache_break_cost": cache_break_cost,
        "expected_savings": expected_savings,
        "m_in": m_in,
        "m_cache": m_cache,
        "frozen_from": frozen_from,
    }


def plan_epoch_rollover(
    messages: List[Dict[str, Any]],
    model: str = "",
    provider: str = "",
    cache_warm: Optional[bool] = None,
    frozen_from: Optional[int] = None,
    keep_recent: int = 4,
    remaining_turns: Optional[int] = None,
    force_fold: bool = False,
    session_id: str = "proxy_session",
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Coordinated KV-Cache Epoch Rollover (Layer 2 Proxy, v5.25).

    Runs result_ledger, user_image_fold, and thinking_fold together as ONE
    coordinated batch: evaluates `evaluate_fold_roi()` ONCE against the joint
    `(earliest_fold_idx, total_saved_tokens)`. If ROI-positive, commits all
    folds atomically in a single turn so the warm KV-cache prefix breaks at
    most once per epoch instead of on every separate stage.

    Kill switch: TOKENSAFE_EPOCH_ROLLOVER=0.
    """
    if not messages or os.environ.get("TOKENSAFE_EPOCH_ROLLOVER", "1").strip().lower() in ("0", "false", "no", "off"):
        return messages, {"applied": False, "saved_tokens": 0}

    import copy
    work = copy.deepcopy(messages)
    total_saved = 0
    earliest_idx: Optional[int] = None
    breakdown: Dict[str, int] = {}

    # Dry-run all folding stages with record_metrics=False/record=False so deferred
    # rollovers NEVER fabricate measured savings events in SQLite.
    try:
        from tokensafe.result_ledger import collapse_superseded_reads, fold_tool_results, fold_user_images
        work, s_sup = collapse_superseded_reads(
            work, frozen_from=frozen_from, keep_recent=keep_recent, record_metrics=False, session_id=session_id
        )
        if s_sup.get("saved_tokens"):
            total_saved += int(s_sup["saved_tokens"])
            breakdown["superseded_reads"] = int(s_sup.get("collapsed") or 0)
        work, s_led = fold_tool_results(
            work, model=model, provider=provider, cache_warm=False, force_fold=True,
            frozen_from=frozen_from, record_metrics=False, session_id=session_id,
        )
        if s_led.get("saved_tokens"):
            total_saved += int(s_led["saved_tokens"])
            breakdown["tool_ledger"] = int(s_led.get("folded") or 0)
        work, s_img = fold_user_images(
            work, model=model, provider=provider, cache_warm=False, force_fold=True,
            frozen_from=frozen_from, record_metrics=False, session_id=session_id,
        )
        if s_img.get("saved_tokens"):
            total_saved += int(s_img["saved_tokens"])
            breakdown["user_images"] = int(s_img.get("folded") or 0)
    except Exception:
        pass

    try:
        from tokensafe.thinking_fold import fold_aged_thinking
        work, s_thk = fold_aged_thinking(
            work, model=model, provider=provider, cache_warm=False, force_fold=True,
            frozen_from=frozen_from, record=False, session_id=session_id,
        )
        if s_thk.get("saved_tokens"):
            total_saved += int(s_thk["saved_tokens"])
            breakdown["thinking"] = int(s_thk.get("folded") or 0)
    except Exception:
        pass

    if total_saved <= 0:
        return messages, {"applied": False, "saved_tokens": 0}

    for idx in range(min(len(messages), len(work))):
        if messages[idx] != work[idx]:
            earliest_idx = idx
            break
    if earliest_idx is None:
        return messages, {"applied": False, "saved_tokens": 0}

    roi = evaluate_fold_roi(
        messages,
        earliest_fold_idx=earliest_idx,
        saved_tokens=total_saved,
        model=model,
        provider=provider,
        cache_warm=cache_warm,
        remaining_turns=remaining_turns,
        force_fold=force_fold,
        frozen_from=frozen_from,
    )
    if not roi.get("should_fold"):
        return messages, {"applied": False, "saved_tokens": 0, "roi": roi, "deferred_tokens": total_saved}

    return work, {
        "applied": True,
        "saved_tokens": total_saved,
        "earliest_fold_idx": earliest_idx,
        "breakdown": breakdown,
        "roi": roi,
    }


_MCP_TOOL_RE = re.compile(r"^mcp__(?P<owner>[^_].*?)__(?P<tool>.+)$")

# The schema warning fires on money: at a high cache hit rate a big schema can
# be cheap and a small one on an expensive model can be the real rent. An
# unpriced model has no money figure, so a token floor stays as the fallback.
DEFAULT_TOOL_SCHEMA_MIN_USD = 0.50
_UNPRICED_SCHEMA_TOKEN_FLOOR = 15000


def tool_schema_owner(tool_name: str) -> str:
    """The server that pays for a declared tool schema.

    Hosts namespace MCP tools as ``mcp__<server>__<tool>`` and plugin tools as
    ``mcp__plugin_<plugin>_<server>__<tool>``. Plugin and server names both
    contain underscores, so the last ``__`` split is the only reliable
    separator; the owner is kept whole (``plugin_documents_documents``) instead
    of guessing where the plugin name ends. Everything host-native lands in the
    ``host`` bucket: its schema is rent too, just not a server's."""
    raw = str(tool_name or "").strip()
    match = _MCP_TOOL_RE.match(raw)
    if match:
        owner = match.group("owner").strip()
        if owner:
            return owner
    if raw.startswith("mcp__"):
        # Degenerate `mcp__solo` (no second `__`): keep what follows the prefix.
        tail = raw[len("mcp__"):].strip()
        if tail:
            return tail
    return "host"


def group_tool_schemas(tools: Any) -> Dict[str, Dict[str, int]]:
    """Splits a declared ``request.body.tools`` array by owning server.

    The whole array used to be stringified for one total, which answered "how
    much" but never "who". Per-tool serialisation keeps every token attributed
    to the server whose schema it is, so a warning can name the top spenders."""
    grouped: Dict[str, Dict[str, int]] = {}
    if not isinstance(tools, list):
        return grouped
    for tool in tools:
        name = tool.get("name") if isinstance(tool, dict) else ""
        owner = tool_schema_owner(str(name or ""))
        try:
            tokens = len(json.dumps(tool, ensure_ascii=False)) // 4
        except (TypeError, ValueError):
            tokens = 0
        entry = grouped.setdefault(owner, {"tools": 0, "tokens": 0, "names": []})
        entry["tools"] += 1
        entry["tokens"] += tokens
        # Bare names let the warn stage spot one tool declared by two servers.
        match = _MCP_TOOL_RE.match(str(name or ""))
        bare = match.group("tool") if match else str(name or "")
        if bare and len(entry["names"]) < 64:
            entry["names"].append(bare)
    return grouped


def duplicate_tool_names(by_server: Any) -> Dict[str, List[str]]:
    """Tool names declared by more than one MCP server, mapped to their owners.

    Two servers declaring `search` cost the schema twice. Whether the model also
    has to guess between descriptions depends on the host namespacing the tools;
    `_duplicate_tail` writes the sentence that is true for the snapshot at hand."""
    seen: Dict[str, List[str]] = {}
    if not isinstance(by_server, dict):
        return {}
    for owner, entry in by_server.items():
        if owner == "host" or not isinstance(entry, dict):
            continue
        for name in entry.get("names") or []:
            owners = seen.setdefault(str(name), [])
            if str(owner) not in owners:
                owners.append(str(owner))
    return {name: owners for name, owners in seen.items() if len(owners) > 1}


def _duplicate_tail(duplicates: Dict[str, List[str]]) -> str:
    """What the collision actually costs, and the only lever that removes it.

    When every owner is a plugin-provided server (`plugin_<plugin>_<server>`) the
    host namespaces the tools (`mcp__plugin_..._get_view`), so the model is not
    guessing between descriptions — the real cost is one copy of the schema per
    server. A plugin's MCP server cannot be disabled on its own, so the lever is
    the whole plugin, which also takes its skills with it.
    """
    owners = [owner for names in duplicates.values() for owner in names]
    if owners and all(owner.startswith("plugin_") for owner in owners):
        return (". Each copy is paid on every request, and a plugin-provided "
                "server cannot be disabled on its own: dropping one means "
                "disabling its plugin (and its skills).")
    return (". The schema is paid twice and the model has to guess which "
            "description applies; keep one of them.")
def _read_tail_lines(path: str, max_bytes: int = 65536) -> List[str]:
    """Reads up to the last `max_bytes` of a file safely and fast."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                chunk = f.read()
                nl = chunk.find(b"\n")
                if nl != -1:
                    chunk = chunk[nl + 1 :]
            else:
                chunk = f.read()
        return [ln for ln in chunk.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    except Exception:
        return []


def _parse_iso(ts: Optional[str]) -> Optional[float]:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _scan_zcode_tail(home: str, session_id: str = "", explicit_path: str = "",
                     require_match: bool = False, mark_guessed: bool = False) -> Optional[Dict[str, Any]]:
    rollout_dir = os.path.join(home, ".zcode", "cli", "rollout")
    if explicit_path and os.path.isfile(explicit_path) and "model-io-" in os.path.basename(explicit_path):
        candidates = [explicit_path]
    elif os.path.isdir(rollout_dir):
        candidates = glob.glob(os.path.join(rollout_dir, "model-io-*.jsonl"))
    else:
        return None
    if not candidates:
        return None

    now = time.time()
    active_parallel = 0
    best_path = None
    best_mtime = 0.0
    matched = bool(explicit_path and os.path.isfile(explicit_path) and "model-io-" in os.path.basename(explicit_path))
    for fp in candidates:
        try:
            mt = os.path.getmtime(fp)
            if now - mt <= 90.0:
                active_parallel += 1
            if session_id and session_id in os.path.basename(fp):
                best_path = fp
                best_mtime = mt
                matched = True
            elif not (session_id and best_path and session_id in os.path.basename(best_path)) and mt > best_mtime:
                best_mtime = mt
                best_path = fp
        except Exception as _ts_exc:
            _ts_record_swallowed('burn_monitor', _ts_exc)
            continue

    if not best_path or (now - best_mtime > 3600 and not explicit_path):
        return None
    # A named host session that does not own any rollout must not measure the
    # newest file from another process/window (the Antigravity 398k case).
    if require_match and session_id and not matched:
        return None

    lines = _read_tail_lines(best_path, max_bytes=131072)
    models_seen: List[str] = []
    last_in = last_cr = last_out = last_reason_chars = last_text_chars = 0
    last_request: Dict[str, Any] = {}
    prev_model = ""
    model_switches = 0
    zero_usage = 0
    tool_schema_tokens = 0
    tool_schema_by_server: Dict[str, Dict[str, int]] = {}
    turns = 0
    prev_ts: Optional[float] = None
    max_gap_s = 0.0

    for ln in lines[-20:]:
        try:
            obj = json.loads(ln)
        except Exception as _ts_exc:
            _ts_record_swallowed('burn_monitor', _ts_exc)
            continue
        turns += 1
        ts = _parse_iso(obj.get("startedAt") or obj.get("created_at") or obj.get("timestamp"))
        if ts is not None:
            if prev_ts is not None:
                max_gap_s = max(max_gap_s, ts - prev_ts)
            prev_ts = ts
        m_info = obj.get("model")
        m_id = (m_info.get("modelId") or m_info.get("id") or "") if isinstance(m_info, dict) else str(m_info or "")
        if m_id:
            if prev_model and m_id != prev_model:
                model_switches += 1
            prev_model = m_id
            models_seen.append(m_id)
        resp = obj.get("response") or {}
        u = resp.get("usage") or {}
        if "inputTokens" in u:
            raw_in = int(u.get("inputTokens") or 0)
            cr = int(u.get("cacheReadTokens") or u.get("cacheReadInputTokens") or u.get("cache_read_input_tokens") or 0)
            cw = int(u.get("cacheWriteTokens") or u.get("cacheCreationInputTokens") or u.get("cache_creation_input_tokens") or 0)
            out_t = int(u.get("outputTokens") or u.get("output_tokens") or 0)
            if ("cacheReadInputTokens" in u or "cache_read_input_tokens" in u) and "cacheReadTokens" not in u:
                in_t = raw_in + cr + cw
            else:
                in_t = raw_in
        else:
            raw_in = int(u.get("input_tokens") or 0)
            cr = int(u.get("cache_read_input_tokens") or 0)
            cw = int(u.get("cache_creation_input_tokens") or 0)
            in_t = raw_in + cr + cw
            out_t = int(u.get("output_tokens") or 0)
        if in_t == 0:
            zero_usage += 1
        else:
            last_in = in_t
            last_cr = cr
            last_out = out_t
        last_reason_chars = len(resp.get("reasoningText") or "")
        last_text_chars = len(resp.get("text") or "")
        req_body = (obj.get("request") or {}).get("body") or {}
        if isinstance(req_body, dict) and (req_body.get("messages") or req_body.get("tools")):
            last_request = obj.get("request") if isinstance(obj.get("request"), dict) else req_body
        if isinstance(req_body, dict) and isinstance(req_body.get("tools"), list) and not tool_schema_tokens:
            tool_schema_by_server = group_tool_schemas(req_body["tools"])
            tool_schema_tokens = sum(entry["tokens"] for entry in tool_schema_by_server.values())

    if not tool_schema_tokens:
        # One turn can append a single multi-megabyte JSON line (a long answer
        # with tool results), which fills the 20-line window on its own and
        # hides every earlier request. Look further back, but only at lines
        # that mention `tools` before paying for a json.loads.
        for ln in reversed(_read_tail_lines(best_path, max_bytes=2_000_000)):
            if '"tools"' not in ln:
                continue
            try:
                obj = json.loads(ln)
            except Exception as _ts_exc:
                _ts_record_swallowed('burn_monitor', _ts_exc)
                continue
            req_body = (obj.get("request") or {}).get("body") or {}
            tools = req_body.get("tools") if isinstance(req_body, dict) else None
            if isinstance(tools, list) and tools:
                tool_schema_by_server = group_tool_schemas(tools)
                tool_schema_tokens = sum(entry["tokens"] for entry in tool_schema_by_server.values())
                break

    # Check recent ZCode daily log for 1302/1308/1310 rate limits
    rate_limit_hits: Dict[str, int] = {}
    log_dir = os.path.join(home, ".zcode", "cli", "log")
    if os.path.isdir(log_dir):
        logs = sorted(glob.glob(os.path.join(log_dir, "zcode-*.jsonl")), key=os.path.getmtime, reverse=True)
        if logs:
            for ln in _read_tail_lines(logs[0], max_bytes=65536):
                if "model.request.failed" in ln or "rate_limit" in ln:
                    for code in _RATE_LIMIT_CODES:
                        if code in ln:
                            rate_limit_hits[code] = rate_limit_hits.get(code, 0) + 1

    cache_hit_pct = round((last_cr / last_in * 100.0), 1) if last_in > 0 else 100.0
    # What the last prompt was made of, from the same request body the schema
    # count came from. Empty when the tail carried no body: a warning must not
    # guess a composition it never read.
    try:
        from tokensafe.usage_ledger import _request_composition
        composition = _request_composition(last_request) or {}
    except Exception:
        composition = {}
    return {
        "agent": "zcode",
        "file_path": best_path,
        "model": prev_model,
        "turns_sampled": turns,
        "last_input_tokens": last_in,
        "last_cache_read_tokens": last_cr,
        "last_output_tokens": last_out,
        "cache_hit_pct": cache_hit_pct,
        "model_switches": model_switches,
        "zero_usage_turns": zero_usage,
        "reasoning_chars": last_reason_chars,
        "visible_chars": last_text_chars,
        "tool_schema_tokens": tool_schema_tokens,
        "tool_schema_by_server": tool_schema_by_server,
        "history_tokens": int(composition.get("history_tokens") or 0),
        "tool_result_tokens": int(composition.get("tool_result_tokens") or 0),
        # Names the provenance: these counts came from a real request body, not
        # from the static config estimate the environment auditor falls back to.
        "tool_schema_source": "live_request" if tool_schema_by_server else "",
        "active_parallel_sessions": active_parallel,
        "rate_limit_hits": rate_limit_hits,
        "max_gap_seconds": round(max_gap_s, 1),
        # True when this is the newest file for an anonymous caller, not a
        # file that provably belongs to the named session.
        "guessed_transcript": bool(mark_guessed and not matched),
    }


def _scan_claude_or_kimi_tail(transcript_path: str, agent: str) -> Optional[Dict[str, Any]]:
    if not transcript_path or not os.path.isfile(transcript_path):
        return None
    lines = _read_tail_lines(transcript_path, max_bytes=65536)
    last_in = last_cr = last_cw = last_out = 0
    prev_model = ""
    model_switches = 0
    turns = 0
    last_usage_ts: Optional[float] = None
    cache_ttl_s = 300.0

    for ln in lines[-30:]:
        try:
            obj = json.loads(ln)
        except Exception as _ts_exc:
            _ts_record_swallowed('burn_monitor', _ts_exc)
            continue
        if not isinstance(obj, dict):
            continue
        ts = _parse_iso(obj.get("timestamp") or obj.get("created_at"))
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        u = msg.get("usage") if isinstance(msg, dict) else None
        m_id = str((msg.get("model") if isinstance(msg, dict) else "") or obj.get("model") or "")
        if m_id:
            if prev_model and m_id != prev_model:
                model_switches += 1
            prev_model = m_id
        if isinstance(u, dict):
            turns += 1
            raw_in = int(u.get("input_tokens") or 0)
            cr = int(u.get("cache_read_input_tokens") or 0)
            cw = int(u.get("cache_creation_input_tokens") or 0)
            tot_in = raw_in + cr + cw
            if tot_in > 0:
                last_in = tot_in
                last_cr = cr
                last_cw = cw
                last_out = int(u.get("output_tokens") or 0)
                last_usage_ts = ts if ts is not None else last_usage_ts
            written = u.get("cache_creation")
            if isinstance(written, dict):
                if int(written.get("ephemeral_1h_input_tokens") or 0) > 0:
                    cache_ttl_s = 3600.0
                elif int(written.get("ephemeral_5m_input_tokens") or 0) > 0:
                    cache_ttl_s = 300.0

    # Only the silence since the last model call can have cost the cache: an
    # earlier gap was already paid for and re-warmed by the calls after it.
    idle_s = max(0.0, time.time() - last_usage_ts) if last_usage_ts is not None else 0.0
    if turns == 0 and not lines:
        return None
    cache_hit_pct = round((last_cr / last_in * 100.0), 1) if last_in > 0 else 100.0
    return {
        "agent": agent,
        "file_path": transcript_path,
        "model": prev_model,
        "turns_sampled": turns,
        "last_input_tokens": last_in,
        "last_cache_read_tokens": last_cr,
        "last_cache_write_tokens": last_cw,
        "last_output_tokens": last_out,
        "cache_hit_pct": cache_hit_pct,
        "model_switches": model_switches,
        "max_gap_seconds": round(idle_s, 1),
        "cache_ttl_seconds": cache_ttl_s,
        "active_parallel_sessions": 1,
        "rate_limit_hits": {},
    }


def _scan_generic_transcript_tail(transcript_path: str, agent: str) -> Optional[Dict[str, Any]]:
    if not transcript_path or not os.path.isfile(transcript_path):
        return None
    lines = _read_tail_lines(transcript_path, max_bytes=65536)
    turns = 0
    spills = 0
    total_chars = 0
    last_in = last_cr = 0
    prev_ts: Optional[float] = None
    max_gap_s = 0.0
    for ln in lines:
        total_chars += len(ln)
        try:
            step = json.loads(ln)
        except Exception as _ts_exc:
            _ts_record_swallowed('burn_monitor', _ts_exc)
            continue
        ts = _parse_iso(step.get("created_at") or step.get("timestamp"))
        if ts is not None:
            if prev_ts is not None:
                max_gap_s = max(max_gap_s, ts - prev_ts)
            prev_ts = ts
        if step.get("type") == "PLANNER_RESPONSE" or step.get("tool_calls") or step.get("role") == "assistant":
            turns += 1
        # Antigravity/Claude transcripts carry the real usage block; use it
        # instead of the character heuristic when present.
        try:
            raw_in = int(step.get("input_tokens") or step.get("inputTokens") or 0)
            cr = int(step.get("cache_read_tokens") or step.get("cacheReadTokens") or 0)
            if raw_in or cr:
                last_in, last_cr = raw_in + cr, cr
        except (TypeError, ValueError):
            pass
        content = step.get("content") or ""
        if isinstance(content, str) and "The output was large and was saved to:" in content:
            spills += 1
    return {
        "agent": agent,
        "file_path": transcript_path,
        "model": "",
        "turns_sampled": turns,
        "last_input_tokens": last_in or total_chars // 4,
        "last_cache_read_tokens": last_cr,
        "last_output_tokens": 0,
        "cache_hit_pct": 100.0,
        "model_switches": 0,
        "disk_spills": spills,
        "max_gap_seconds": round(max_gap_s, 1),
        "active_parallel_sessions": 1,
        "rate_limit_hits": {},
    }


def _is_host_session_id(session_id: str) -> bool:
    """True for a real host session id (not the hook's `hook_<agent>` placeholder)."""
    sid = (session_id or "").strip()
    return bool(sid) and not sid.startswith("hook_")


def _claude_transcript_for_session(home: str, session_id: str) -> str:
    """`~/.claude/projects/*/<session_id>.jsonl` for this exact session, or ''."""
    if not _is_host_session_id(session_id) or not re.fullmatch(r"[A-Za-z0-9_.-]+", session_id):
        return ""
    hits = [
        fp for fp in glob.glob(os.path.join(home, ".claude", "projects", "*", f"{session_id}.jsonl"))
        if os.path.isfile(fp)
    ]
    return max(hits, key=os.path.getmtime) if hits else ""


# Alerts derived from the measured context size: only meaningful when the
# snapshot provably belongs to the current session.
SIZE_BASED_CODES = frozenset({
    "context_handoff",
    "context_bloat",
    "cache_ttl_idle",
    "cold_restart",
    "cache_crash",
    # Names a size and a composition: a guessed transcript is another session's.
    "heavy_input",
})


def collect_live_burn_snapshot(
    agent: str = "auto",
    session_id: str = "",
    transcript_path: str = "",
    home_dir: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Collects a fast tail snapshot of the active session for any supported agent."""
    home = home_dir or os.path.expanduser("~")
    ag = (agent or "auto").lower()

    if ag == "zcode" or (transcript_path and "model-io-" in os.path.basename(transcript_path)):
        # The ZCode host owns the rollout folder; the newest file is its own.
        return _scan_zcode_tail(home, session_id=session_id, explicit_path=transcript_path,
                                require_match=False, mark_guessed=False)

    if ag in ("claude_code", "claude", "kimi", "kimi_code"):
        if transcript_path and os.path.isfile(transcript_path):
            return _scan_claude_or_kimi_tail(transcript_path, ag)
        if ag in ("claude_code", "claude"):
            own = _claude_transcript_for_session(home, session_id)
            if own:
                return _scan_claude_or_kimi_tail(own, "claude_code")
            if transcript_path or _is_host_session_id(session_id):
                # The host named this session (its transcript may simply not
                # exist yet on a fresh startup). The newest file in the folder
                # belongs to some other session: measuring it produced a
                # 321k-token handoff alert inside a brand-new session.
                return None
            proj_files = glob.glob(os.path.join(home, ".claude", "projects", "*", "*.jsonl"))
            if proj_files:
                newest = max(proj_files, key=os.path.getmtime)
                if time.time() - os.path.getmtime(newest) <= 3600:
                    snap = _scan_claude_or_kimi_tail(newest, "claude_code")
                    if snap is not None:
                        # Not provably this session: size-based alerts are off.
                        snap["guessed_transcript"] = True
                    return snap
        return None

    if transcript_path and os.path.isfile(transcript_path):
        return _scan_generic_transcript_tail(transcript_path, ag)

    if ag == "auto":
        # A named host session (mcp:*, hook_* …) must never fall back to the
        # newest rollout of another process; an anonymous caller gets it but
        # the snapshot is labelled guessed and the governor ignores it.
        named = bool(session_id) and _is_host_session_id(session_id)
        z = _scan_zcode_tail(home, session_id=session_id,
                             require_match=named, mark_guessed=not named)
        if z:
            return z
    return None


def _heavy_input_threshold() -> int:
    """Prompt size from which the composition is worth naming (default 100k)."""
    raw = os.environ.get("TOKENSAFE_HEAVY_INPUT_TOKENS", "")
    try:
        return max(10_000, int(raw)) if str(raw).strip() else 100_000
    except (TypeError, ValueError):
        return 100_000


def _output_budget_for(agent: str) -> int:
    """Resolves the output budget: global env, then per-agent env, then the
    calibration file written by `tokensafe usage --calibrate --write`."""
    raw = os.environ.get("TOKENSAFE_OUTPUT_BUDGET")
    if raw is not None and raw.strip():
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    if agent:
        key = "TOKENSAFE_OUTPUT_BUDGET_" + re.sub(r"[^A-Za-z0-9]+", "_", agent).upper()
        raw = os.environ.get(key)
        if raw is not None and raw.strip():
            try:
                return max(1, int(raw))
            except ValueError:
                pass
    try:
        from tokensafe.paths import resolve_data_dir

        path = os.path.join(resolve_data_dir(), "output_budget.json")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        entry = (data.get("agents") or {}).get(agent)
        if isinstance(entry, dict):
            value = entry.get("budget")
        elif entry is not None:
            value = entry
        else:
            value = data.get("default")
        if value is not None and int(value) > 0:
            return int(value)
    except Exception as _ts_exc:
        _ts_record_swallowed('burn_monitor', _ts_exc)
    return 2000


def _context_handoff_threshold() -> int:
    """Context size at which a fresh session is cheaper than the next compaction."""
    try:
        return max(1, int(os.environ.get("TOKENSAFE_CONTEXT_HANDOFF", "") or 300000))
    except (TypeError, ValueError):
        return 300000


def _tool_schema_min_usd() -> float:
    """The money per 1,000 model calls above which the schema rent is flagged."""
    raw = os.environ.get("TOKENSAFE_TOOL_SCHEMA_MIN_USD", "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TOOL_SCHEMA_MIN_USD
    return max(0.0, value)


def _schema_rent_usd(snapshot: Dict[str, Any], tool_tok: int) -> Optional[float]:
    """What the declared schemas cost per 1,000 model calls at the cache price.

    None means the figure is unknown: the model has no published price."""
    if int(tool_tok or 0) <= 0:
        return None
    try:
        from tokensafe.pricing import usd
        priced = usd(str(snapshot.get("model") or ""), input_miss_tokens=0,
                     cache_hit_tokens=int(tool_tok) * 1000, output_tokens=0,
                     prompt_tokens=int(snapshot.get("last_input_tokens") or 0))
    except Exception:
        return None
    return float(priced["usd"]) if priced.get("priced") else None


def evaluate_burn_warnings(
    snapshot: Optional[Dict[str, Any]],
    now: Optional[datetime.datetime] = None,
) -> List[Dict[str, str]]:
    """Evaluates structured burn warnings from a live snapshot."""
    if not snapshot:
        return []
    warnings: List[Dict[str, str]] = []
    model = str(snapshot.get("model") or "")
    m_lower = model.lower()
    in_tok = int(snapshot.get("last_input_tokens") or 0)
    # A measured 0% cache hit must stay 0 — `or 100.0` used to swallow the
    # exact case the cache_crash / cold_restart warnings exist to catch.
    cache_hit_raw = snapshot.get("cache_hit_pct")
    cache_hit = float(cache_hit_raw) if cache_hit_raw is not None else 100.0
    turns = int(snapshot.get("turns_sampled") or 0)
    switches = int(snapshot.get("model_switches") or 0)
    parallel = int(snapshot.get("active_parallel_sessions") or 0)
    reason_c = int(snapshot.get("reasoning_chars") or 0)
    vis_c = int(snapshot.get("visible_chars") or 0)
    tool_tok = int(snapshot.get("tool_schema_tokens") or 0)
    rl_hits = snapshot.get("rate_limit_hits") or {}
    max_gap = float(snapshot.get("max_gap_seconds") or 0.0)

    handoff_at = _context_handoff_threshold()
    if in_tok >= handoff_at:
        # One warning, not two: past the handoff line the compaction cost is the
        # message that matters (sess_ba3e8135 compacted at 874k and re-billed
        # 848k tokens in a single request).
        warnings.append({
            "code": "context_handoff",
            "message": (
                f"Session context is {in_tok:,} tokens; the host's next compaction rewrites the "
                f"prompt and re-bills it once. Write a short state file and start a fresh session."
            ),
        })
    elif in_tok >= 120000:
        warnings.append({
            "code": "context_bloat",
            "message": (
                f"Session context reached {in_tok:,} tokens — even cached turns burn high quota. "
                f"Consider starting a fresh session or compacting."
            ),
        })

    # 246 of 290 real gaps of 3 min - 1 h kept their cache: Claude Code writes
    # 1-hour entries, so the TTL comes from the usage block when it is there.
    if max_gap >= float(snapshot.get("cache_ttl_seconds") or 180.0) and in_tok >= 100000:
        warnings.append({
            "code": "cache_ttl_idle",
            "message": (
                f"{int(max_gap)}s of silence at a {in_tok:,}-token context: the provider's prompt cache "
                f"has almost certainly expired, so the next turn is billed fully uncached. "
                f"Compact before you resume."
            ),
        })

    if turns >= 2 and in_tok >= 50000 and cache_hit <= 0.0:
        warnings.append({
            "code": "cold_restart",
            "message": (
                f"The last turn re-sent {in_tok:,} tokens with a 0% cache hit — the provider re-billed "
                f"the whole history at full price. Start a fresh session or compact now."
            ),
        })

    if turns >= 2 and in_tok >= 20000 and cache_hit < 50.0:
        extra = " (triggered by mid-session model switch)" if switches > 0 else ""
        warnings.append({
            "code": "cache_crash",
            "message": (
                f"Prompt cache hit dropped to {cache_hit:.0f}% on {in_tok:,} input tokens{extra} — "
                f"uncached reads burn ~4x more quota."
            ),
        })

    if "glm-5.3" in m_lower and "flash" not in m_lower and is_zai_peak_hour(now):
        warnings.append({
            "code": "zai_peak_glm53",
            "message": (
                f"Running {model} during Z.ai Peak Hours (14:00-18:00 UTC+8, 2x rate vs off-peak). "
                f"GLM-5.4 is ~33% cheaper and GLM-5.3-Flash is ~6x cheaper."
            ),
        })

    if reason_c > 8000 and reason_c > max(1, vis_c) * 4:
        warnings.append({
            "code": "hidden_reasoning",
            "message": (
                f"Hidden thinking consumed {reason_c:,} chars vs {vis_c:,} visible chars on last turn "
                f"(output tokens carry the highest multiplier)."
            ),
        })

    out_tok = int(snapshot.get("last_output_tokens") or 0)
    out_budget = _output_budget_for(str(snapshot.get("agent") or ""))
    if out_tok >= max(1, out_budget):
        warnings.append({
            "code": "output_heavy",
            "message": (
                f"Last turn generated {out_tok:,} output tokens (budget {out_budget:,}) — "
                f"keep this turn terse and don't restate tool results."
            ),
        })

    if parallel >= 2:
        warnings.append({
            "code": "parallel_sessions",
            "message": (
                f"{parallel} active sessions are drawing from the same quota pool concurrently "
                f"(risk of 1302 concurrency throttling and multiplied burn)."
            ),
        })

    schema_usd = _schema_rent_usd(snapshot, tool_tok)
    # The trigger is money per 1,000 model calls, not a token sum: at a high
    # cache hit rate a big schema can be cheap. An unpriced model has no money
    # figure, so the token floor is the one signal that still works there.
    over_money = schema_usd is not None and schema_usd >= _tool_schema_min_usd()
    over_tokens = schema_usd is None and tool_tok >= _UNPRICED_SCHEMA_TOKEN_FLOOR
    if over_money or over_tokens:
        message = f"Declared tool schemas add ~{tool_tok:,} tokens on every turn"
        by_server = snapshot.get("tool_schema_by_server") or {}
        host_tokens = 0
        if isinstance(by_server, dict) and by_server:
            host_tokens = int((by_server.get("host") or {}).get("tokens") or 0)
            top = sorted(
                ((str(name), int(entry.get("tokens") or 0)) for name, entry in by_server.items()
                 if isinstance(entry, dict) and name != "host"),
                key=lambda item: item[1],
                reverse=True,
            )[:3]
            named = ", ".join(f"`{name}` ~{tokens:,}" for name, tokens in top if tokens > 0)
            parts = []
            if host_tokens:
                # The host's own tools cannot be disabled; naming them first
                # would send the user looking for a setting that does not exist.
                parts.append(f"host-native ~{host_tokens:,}")
            if named:
                parts.append("MCP: " + named)
            if parts:
                message += f" ({' + '.join(parts)})"
        if schema_usd is not None:
            limit = _tool_schema_min_usd()
            message += (f" — ~${schema_usd:.2f} per 1,000 model calls at the cache-priced "
                        f"read (limit ${limit:.2f}; TOKENSAFE_TOOL_SCHEMA_MIN_USD)")
            # A lever the user cannot pull is worse than no lever: when the
            # host's own tools already cost more than the limit, disabling every
            # MCP server still leaves the warning on (2026-12-14: 15,618 host
            # tokens ≈ $1.10 per 1,000 calls against a $0.50 limit).
            host_only_usd = _schema_rent_usd(snapshot, host_tokens) if host_tokens else None
            if host_only_usd is not None and host_only_usd >= limit:
                message += (f". host-native tools alone are ~${host_only_usd:.2f} per 1,000 "
                            f"calls, above the ${limit:.2f} limit: disabling MCP servers "
                            "cannot clear this")
            else:
                message += ". Disable unused MCP servers to cut baseline burn"
        else:
            message += (f" — the model has no published price, so the "
                        f"{_UNPRICED_SCHEMA_TOKEN_FLOOR:,}-token floor decides this warning "
                        "(TOKENSAFE_TOOL_SCHEMA_MIN_USD applies once it is priced)")
            if host_tokens >= _UNPRICED_SCHEMA_TOKEN_FLOOR:
                message += (f". host-native tools alone are ~{host_tokens:,} tokens, above the "
                            f"{_UNPRICED_SCHEMA_TOKEN_FLOOR:,} floor: disabling MCP servers "
                            "cannot clear this")
            else:
                message += ". Disable unused MCP servers to cut baseline burn"
        warnings.append({
            "code": "tool_schema_bloat",
            "message": message + ".",
        })

    duplicates = duplicate_tool_names(snapshot.get("tool_schema_by_server") or {})
    if duplicates:
        sample = ", ".join(
            f"`{name}` ({' + '.join(owners)})"
            for name, owners in sorted(duplicates.items())[:3])
        more = len(duplicates) - 3
        warnings.append({
            "code": "duplicate_tool_names",
            "message": (
                f"The same tool name is declared by more than one server: {sample}"
                + (f" and {more} more" if more > 0 else "")
                + _duplicate_tail(duplicates)
            ),
        })

    heavy_at = _heavy_input_threshold()
    if in_tok >= heavy_at:
        schema_tok = tool_tok
        counted_history = int(snapshot.get("history_tokens") or 0)
        result_tok = int(snapshot.get("tool_result_tokens") or 0)
        if schema_tok or counted_history or result_tok:
            # The split is measured from the request body only. Without it the
            # warning would name a cause it never read (which is how
            # "context is 134k" turned into "start a new session" for a
            # schema-sized problem and vice versa).
            # Hosts inline only the tail of the conversation (ZCode keeps the
            # prefix and sends an offset): what is neither schema nor a tool
            # result is history.
            history_tok = max(counted_history, in_tok - schema_tok - result_tok)
            parts = {
                "history": history_tok,
                "tool schemas": schema_tok,
                "tool results": result_tok,
            }
            top, top_tokens = max(parts.items(), key=lambda item: item[1])
            share = (top_tokens / in_tok) if in_tok else 0.0
            if top == "history" and share >= 0.6:
                action = "start a fresh session; every extra turn re-sends that history"
            elif top == "tool schemas" and share >= 0.4:
                action = "set TOKENSAFE_MCP_PROFILE=lean (6 tools instead of 12)"
            elif top == "tool results" and share >= 0.4:
                action = "re-read a stash with run_helper(action='expand') instead of the file"
            else:
                action = "watch turn_inputs: the part that grows is the one to cut"
            warnings.append({
                "code": "heavy_input",
                "message": (
                    f"Heavy input: the last request carried {in_tok:,} tokens, "
                    f"{top} {top_tokens:,} ({share:.0%}). To cut it, {action}."
                ),
            })

    if rl_hits:
        summary = ", ".join(f"{k}x{v}" for k, v in sorted(rl_hits.items()))
        warnings.append({
            "code": "rate_limit_recent",
            "message": f"Recent Z.ai rate/quota errors detected in logs ({summary}).",
        })

    return warnings


def _dedup_state_path() -> str:
    try:
        from tokensafe.paths import resolve_data_dir
        return os.path.join(resolve_data_dir(), "burn_alerts_state.json")
    except Exception:
        return os.path.join(os.path.expanduser("~"), ".tokensafe", "data", "burn_alerts_state.json")


def _dedup_ts(entry: Any) -> float:
    if isinstance(entry, dict):
        try:
            return float(entry.get("ts") or 0.0)
        except (TypeError, ValueError):
            return 0.0
    try:
        return float(entry or 0.0)
    except (TypeError, ValueError):
        return 0.0


# Context grows on every turn, so an exact figure never repeats and the same
# advice came back every few minutes. Below this growth it is the same warning.
_REPEAT_STEP_TOKENS = 25_000


def _repeat_key(warning: Dict[str, str]) -> str:
    """The warning's text with its size rounded down to a growth step."""
    message = str(warning.get("message") or "")
    if warning.get("code") not in SIZE_BASED_CODES:
        return message
    message = re.sub(r"^\d+s of silence", "silence", message)
    return re.sub(
        r"\d{1,3}(?:,\d{3})+",
        lambda m: f"~{int(m.group(0).replace(',', '')) // _REPEAT_STEP_TOKENS}",
        message,
    )


def get_burn_warnings(
    agent: str = "auto",
    session_id: str = "",
    transcript_path: str = "",
    cooldown_seconds: float = 300.0,
    home_dir: Optional[str] = None,
    source: str = "",
    repeat_cooldown_seconds: float = 1800.0,
    max_tokens: int = 0,
    max_cooldown_seconds: float = 21600.0,
) -> Optional[str]:
    """Returns a concise formatted burn alert banner (rate-limited per session+code), or None.

    `source` is the SessionStart source (startup/resume/clear/compact) when
    called from a SessionStart hook. A `startup` session whose own transcript
    is absent or empty has no context to measure, so size-based alerts are
    suppressed; resume/compact may warn, but only from their own transcript.

    Two dedupe layers: each code waits `cooldown_seconds`, and an identical
    banner (same numbers as the last one the model saw) stays quiet for
    `repeat_cooldown_seconds` — re-injecting the same block every cooldown
    tick only pays its tokens again. A code that keeps emitting the same
    message doubles its own wait per emission, up to `max_cooldown_seconds`
    (growth past `_REPEAT_STEP_TOKENS` resets the wait). `max_tokens` caps the banner: bullets are
    dropped from the end before the header is ever cut."""
    snap = collect_live_burn_snapshot(
        agent=agent, session_id=session_id, transcript_path=transcript_path, home_dir=home_dir
    )
    warnings = evaluate_burn_warnings(snap)
    suppress_size = bool((snap or {}).get("guessed_transcript"))
    if (source or "").strip().lower() == "startup":
        own = transcript_path or str((snap or {}).get("file_path") or "")
        try:
            empty = not own or not os.path.isfile(own) or os.path.getsize(own) == 0
        except OSError:
            empty = True
        if empty:
            suppress_size = True
    if suppress_size:
        warnings = [w for w in warnings if w.get("code") not in SIZE_BASED_CODES]
    if not warnings:
        return None

    now = time.time()
    state_path = _dedup_state_path()
    state: Dict[str, Any] = {}
    if cooldown_seconds > 0 and os.path.isfile(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                state = {k: v for k, v in loaded.items() if now - _dedup_ts(v) < 86400}
        except Exception:
            state = {}

    fresh: List[Dict[str, str]] = []
    sess_key = session_id or os.path.basename((snap or {}).get("file_path") or "default")
    pending: Dict[str, Any] = {}
    prev_codes: Dict[str, Dict[str, Any]] = {}
    for w in warnings:
        key = f"{sess_key}:{w['code']}"
        entry = state.get(key)
        prev_repeats = 0
        prev_msg = ""
        if isinstance(entry, dict):
            try:
                prev_repeats = int(entry.get("repeats") or 0)
            except (TypeError, ValueError):
                prev_repeats = 0
            prev_msg = str(entry.get("msg") or "")
        msg = _repeat_key(w)
        # An unchanged warning already emitted N times waits N doublings before
        # it nags again: the same advice at the same numbers earns no re-read.
        wait = cooldown_seconds
        if wait > 0 and prev_msg and prev_msg == msg and prev_repeats > 0:
            wait = wait * (2 ** min(prev_repeats, 8))
            if max_cooldown_seconds > 0:
                wait = min(wait, max_cooldown_seconds)
        if cooldown_seconds <= 0 or (now - _dedup_ts(entry)) >= wait:
            fresh.append(w)
            pending[key] = {"ts": now, "msg": msg, "repeats": prev_repeats}
            prev_codes[key] = {"repeats": prev_repeats, "msg": prev_msg}

    if not fresh:
        return None

    lines = ["🔥 **TokenSafe Live Burn Guard:**"]
    for w in fresh[:3]:
        lines.append(f"• {w['message']}")
    budget = int(max_tokens or os.environ.get("TOKENSAFE_BURN_WARN_MAX_TOKENS", "300") or 0)
    if budget > 0:
        while len(lines) > 2 and count_tokens("\n".join(lines)) > budget:
            lines.pop()
    banner = "\n".join(lines)
    shown = "\n".join(_repeat_key(w) for w in fresh[:len(lines) - 1])
    banner_hash = hashlib.md5(shown.encode("utf-8", "ignore")).hexdigest()
    banner_key = f"{sess_key}#banner"
    prev = state.get(banner_key)
    unchanged = (
        cooldown_seconds > 0
        and repeat_cooldown_seconds > 0
        and isinstance(prev, dict)
        and prev.get("hash") == banner_hash
        and (now - _dedup_ts(prev)) < repeat_cooldown_seconds
    )
    if not unchanged:
        # Only a warning the model actually sees counts toward its repeat count;
        # a suppressed banner leaves the streak where it was.
        for key, entry in pending.items():
            seen = prev_codes.get(key) or {}
            same = bool(seen.get("msg")) and seen.get("msg") == entry.get("msg")
            entry["repeats"] = int(seen.get("repeats") or 0) + 1 if same else 0
    if not unchanged:
        state.update(pending)
        if cooldown_seconds > 0:
            state[banner_key] = {"ts": now, "hash": banner_hash}
    if not unchanged and cooldown_seconds > 0:
        try:
            from tokensafe.atomic_io import write_text_atomic
            from tokensafe.bounded_flock import lock_file, unlock_file
            os.makedirs(os.path.dirname(state_path) or ".", exist_ok=True)
            with open(state_path + ".lock", "a+b") as _lf:
                _lk = lock_file(_lf, 1.0)
                try:
                    if _lk:
                        write_text_atomic(state_path, json.dumps(state), fsync=False)
                finally:
                    if _lk:
                        unlock_file(_lf, _lk)
        except Exception as _ts_exc:
            _ts_record_swallowed('burn_monitor', _ts_exc)
    return None if unchanged else banner
