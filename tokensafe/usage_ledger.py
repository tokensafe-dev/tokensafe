"""Incremental output-usage ledger for host transcripts.

The Stop hook must stay cheap: a transcript grows every turn, so this module
reads only the bytes appended since the previous update and stores the running
totals plus the byte offset in the metrics DB.

Only provider-reported numbers are stored. Hosts whose transcripts carry no
usage object are not written here at all (their output stays "unknown" rather
than an estimate). Callers pass the host name explicitly; nothing is inferred
from the file name.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import math
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from tokensafe.metrics import MetricsTracker

_CLAUDE_LIKE = frozenset({"claude", "claude_code", "claude-code", "kimi", "kimi_code"})


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _model_name(value: Any) -> str:
    """Model ids arrive as a string or as the host's `{modelId, providerId}` dict."""
    if isinstance(value, dict):
        value = value.get("modelId") or value.get("model") or value.get("name") or ""
    return str(value or "")


def _tokens(value: Any) -> int:
    from tokensafe.tokenizer import count_tokens

    try:
        return int(count_tokens(json.dumps(value, ensure_ascii=False)))
    except Exception:
        return 0


def _request_composition(request: Any) -> Optional[Dict[str, int]]:
    """Splits one request's prompt into the parts a host actually sent.

    Only the request knows the answer: tool schemas, the system prompt,
    conversation history and tool results are separate fields before the
    provider flattens them, and a 500k prompt is unreadable without that split.
    ZCode keeps the tools inside `request.body` but the messages beside it
    (`request.messages`), so both levels are read. Returns None when the request
    carries neither messages nor tools, so the caller stores a total only.
    """
    if not isinstance(request, dict):
        return None
    body = request.get("body") if isinstance(request.get("body"), dict) else request
    messages = body.get("messages")
    if not isinstance(messages, list):
        messages = request.get("messages")
    tools = body.get("tools")
    system = body.get("system")
    if not isinstance(messages, list) and not isinstance(tools, list):
        return None
    schema_tokens = _tokens(tools) if isinstance(tools, list) and tools else 0
    # The system prompt is re-sent on every turn like history: it is a fixed
    # cost per request, not a one-off.
    history_tokens = _tokens(system) if system else 0
    tool_result_tokens = 0
    for message in messages if isinstance(messages, list) else []:
        tokens = _tokens(message)
        role = str(message.get("role") or "") if isinstance(message, dict) else ""
        if role == "tool" or (isinstance(message, dict) and message.get("tool_call_id")):
            tool_result_tokens += tokens
        else:
            history_tokens += tokens
    return {
        "schema_tokens": schema_tokens,
        "history_tokens": history_tokens,
        "tool_result_tokens": tool_result_tokens,
    }


def _ms_epoch_to_iso(value: Any) -> str:
    """ZCode session records timestamp in epoch milliseconds."""
    try:
        ms = int(value)
        if ms > 10**11:
            from datetime import datetime, timezone
            return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (TypeError, ValueError):
        pass
    return str(value or "")


def _parse_zcode(line: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """ZCode usage from either of its two JSONL shapes.

    1. `~/.zcode/cli/rollout/model-io-*.jsonl`: usage sits on the response object.
    2. The session transcript ZCode hands the Stop hook (also what
       `~/.zcode/cli/db/db.sqlite` exports): assistant `message` records whose
       `step-finish` parts carry `tokens {input, output, cache{read, write}}`.
       The ledger only knew shape 1, so every ZCode session it read ended with
       offset > 0 and llm_turns = 0 / input_tokens = 0.
    """
    resp = line.get("response")
    if not isinstance(resp, dict):
        return _parse_zcode_session_record(line)
    usage = resp.get("usage")
    if not isinstance(usage, dict):
        return None
    out = _int(usage.get("outputTokens") or usage.get("output_tokens"))
    inp = _int(usage.get("inputTokens") or usage.get("input_tokens"))
    cache = _int(usage.get("cacheReadTokens") or usage.get("cacheReadInputTokens"))
    write = _int(usage.get("cacheWriteTokens") or usage.get("cacheCreationInputTokens"))
    if not (out or inp or cache):
        return None
    req = line.get("request") if isinstance(line.get("request"), dict) else {}
    # ZCode reports the whole prompt in inputTokens; the cache fields are the
    # cached subsets, so the rest is what the provider bills at full price.
    return {
        "input": inp,
        "cache_read": cache,
        "cache_write": write,
        "context": inp,
        "miss": max(0, inp - cache - write),
        "output": out,
        "composition": _request_composition(req),
        "reasoning_chars": len(str(resp.get("reasoningText") or "")),
        "visible_chars": len(str(resp.get("text") or "")),
        "tool_calls": len(resp.get("toolCalls") or []),
        # A verification or title call is a small prompt of its own.
        "side_call": str(line.get("querySource") or "main_turn") != "main_turn",
        "model": _model_name(line.get("model") or resp.get("model") or req.get("model")),
        "ts": str(line.get("timestamp") or line.get("ts") or ""),
    }


def _parse_zcode_session_record(line: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """ZCode session transcript: one assistant `message` record = one model call."""
    if str(line.get("record_type") or "") != "message":
        # `turn_usage` rows repeat the same tokens as the step-finish parts at
        # turn granularity — reading them too would double-count every call.
        return None
    data = line.get("data") if isinstance(line.get("data"), dict) else {}
    if str(data.get("role") or "") != "assistant":
        return None
    steps: List[Dict[str, Any]] = []
    tool_calls = 0
    reasoning_chars = 0
    visible_chars = 0
    for part in line.get("parts") if isinstance(line.get("parts"), list) else []:
        pd = part.get("data") if isinstance(part, dict) else None
        if not isinstance(pd, dict):
            continue
        kind = pd.get("type")
        if kind == "step-finish":
            steps.append(pd)
        elif kind == "tool":
            tool_calls += 1
        elif kind == "reasoning":
            reasoning_chars += len(str(pd.get("text") or ""))
        elif kind == "text":
            visible_chars += len(str(pd.get("text") or ""))
    inp = out = cache_read = cache_write = 0
    for step in steps:
        toks = step.get("tokens") if isinstance(step.get("tokens"), dict) else {}
        cache = toks.get("cache") if isinstance(toks.get("cache"), dict) else {}
        inp += _int(toks.get("input"))
        out += _int(toks.get("output"))
        cache_read += _int(cache.get("read"))
        cache_write += _int(cache.get("write"))
    if not (inp or out or cache_read):
        toks = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
        cache = toks.get("cache") if isinstance(toks.get("cache"), dict) else {}
        inp = _int(toks.get("input"))
        out += _int(toks.get("output"))
        cache_read = _int(cache.get("read"))
        cache_write = _int(cache.get("write"))
        if not (inp or out or cache_read):
            return None
    time_block = data.get("time") if isinstance(data.get("time"), dict) else {}
    _t_raw = (
        time_block.get("completed") if time_block.get("completed") is not None else time_block.get("started")
    ) if time_block else None
    return {
        "input": inp,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "context": inp,
        "miss": max(0, inp - cache_read - cache_write),
        "output": out,
        "composition": None,
        "reasoning_chars": reasoning_chars,
        "visible_chars": visible_chars,
        "tool_calls": tool_calls,
        "model": _model_name(data.get("modelId") or data.get("model") or line.get("model")),
        "ts": _ms_epoch_to_iso(_t_raw if _t_raw is not None else line.get("time_created")),
    }


def _parse_claude_like(line: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Claude Code / Kimi transcript: usage on `message`, content blocks split
    visible text, thinking, and tool_use."""
    msg = line.get("message") if isinstance(line.get("message"), dict) else line
    if not isinstance(msg, dict):
        return None
    usage = msg.get("usage")
    if not isinstance(usage, dict):
        return None
    out = _int(usage.get("output_tokens"))
    inp = _int(usage.get("input_tokens"))
    cache = _int(usage.get("cache_read_input_tokens"))
    cache_write = _int(usage.get("cache_creation_input_tokens"))
    if not (out or inp or cache):
        return None
    reasoning = 0
    visible = 0
    tools = 0
    content = msg.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "thinking":
                reasoning += len(str(block.get("thinking") or ""))
            elif kind == "text":
                visible += len(str(block.get("text") or ""))
            elif kind in ("tool_use", "toolUse"):
                tools += 1
    # Claude-style usage splits the prompt: input_tokens is the uncached part,
    # cache_read/cache_creation are billed differently, so the context is their sum.
    return {
        "input": inp,
        "cache_read": cache,
        "cache_write": cache_write,
        "context": inp + cache + cache_write,
        "miss": inp,
        "output": out,
        "reasoning_chars": reasoning,
        "visible_chars": visible,
        "tool_calls": tools,
        "model": str(msg.get("model") or line.get("model") or ""),
        "side_call": bool(line.get("isSidechain")),
        "ts": str(line.get("timestamp") or ""),
    }


def _parse_codex(line: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Codex rollout: usage sits on `event_msg` records of type `token_count`."""
    payload = line.get("payload") if isinstance(line.get("payload"), dict) else {}
    if str(payload.get("type") or "") != "token_count":
        return None
    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    usage = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else {}
    if not usage:
        return None
    total_in = _int(usage.get("input_tokens"))
    cache = _int(usage.get("cached_input_tokens"))
    out = _int(usage.get("output_tokens"))
    if not (total_in or out):
        return None
    # Codex reports the whole prompt in input_tokens and the cached subset next
    # to it, the same convention as ZCode.
    return {
        "input": total_in,
        "cache_read": cache,
        "cache_write": 0,
        "context": total_in,
        "miss": max(0, total_in - cache),
        "output": out,
        "reasoning_chars": 0,
        "visible_chars": 0,
        "tool_calls": 0,
        "model": str(payload.get("model") or line.get("model") or ""),
        "ts": str(line.get("timestamp") or ""),
    }


def _parse_antigravity(line: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Antigravity: one `PLANNER_RESPONSE` record per model call."""
    if str(line.get("type") or "") != "PLANNER_RESPONSE":
        return None
    inp = _int(line.get("input_tokens"))
    cache = _int(line.get("cache_read_tokens"))
    write = _int(line.get("cache_creation_input_tokens"))
    out = _int(line.get("output_tokens"))
    if not (inp or cache or out):
        return None
    # Antigravity's input_tokens is the uncached part; the context is their sum.
    return {
        "input": inp,
        "cache_read": cache,
        "cache_write": write,
        "context": inp + cache + write,
        "miss": inp,
        "output": out,
        "reasoning_chars": len(str(line.get("thinking") or "")),
        "visible_chars": len(str(line.get("content") or "")),
        "tool_calls": len(line.get("tool_calls") or []) if isinstance(line.get("tool_calls"), list) else 0,
        "model": str(line.get("model") or ""),
        # Antigravity timestamps each record `created_at`; `timestamp` is absent,
        # which left every turn_inputs / usage_turns row with ts = "".
        "ts": str(line.get("created_at") or line.get("timestamp") or ""),
    }


def _parser_for(agent: str):
    key = (agent or "").strip().lower()
    if key == "zcode":
        return _parse_zcode
    if key in _CLAUDE_LIKE:
        return _parse_claude_like
    if key == "codex":
        return _parse_codex
    if key in ("antigravity", "gemini"):
        return _parse_antigravity
    return None


def update_from_transcript(
    transcript_path: str,
    agent: str,
    session_id: str,
    tracker: Optional[MetricsTracker] = None,
) -> Optional[Dict[str, Any]]:
    """Reads only the bytes appended since the last call and upserts totals.

    Idempotent: a second call with no new bytes leaves the counters untouched.
    Returns the updated row, or None when the host/source cannot report usage.
    """
    if not transcript_path or not session_id:
        return None
    parser = _parser_for(agent)
    if parser is None:
        return None
    try:
        size = os.path.getsize(transcript_path)
    except OSError:
        return None

    tracker = tracker or MetricsTracker()
    prev = tracker.get_usage_session(session_id) or {}
    offset = _int(prev.get("offset"))
    rotated = False
    if size < offset:
        # Transcript was rotated or rewritten: start the counters over.
        offset = 0
        prev = {}
        rotated = True

    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read()
    except OSError:
        return None

    # Only complete lines are consumed; a half-written tail is retried next time.
    last_newline = chunk.rfind(b"\n")
    if last_newline < 0:
        return None
    body = chunk[: last_newline + 1]
    new_offset = offset + last_newline + 1

    totals = {
        "llm_turns": _int(prev.get("llm_turns")),
        "tool_calls": _int(prev.get("tool_calls")),
        "input_tokens": _int(prev.get("input_tokens")),
        "cache_read_tokens": _int(prev.get("cache_read_tokens")),
        "cache_write_tokens": _int(prev.get("cache_write_tokens")),
        "output_tokens": _int(prev.get("output_tokens")),
        "reasoning_chars": _int(prev.get("reasoning_chars")),
        "visible_chars": _int(prev.get("visible_chars")),
        "peak_context_tokens": _int(prev.get("peak_context_tokens")),
        "last_context_tokens": _int(prev.get("last_context_tokens")),
        "compactions": _int(prev.get("compactions")),
        "miss_tokens": _int(prev.get("miss_tokens")),
        "miss_events": _int(prev.get("miss_events")),
    }
    model = str(prev.get("model") or "")
    turn_rows: List[Dict[str, Any]] = []
    input_rows: List[Dict[str, Any]] = []
    dropped_from = 0

    for raw in body.splitlines():
        if not raw.strip():
            continue
        try:
            line = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(line, dict):
            continue
        parsed = parser(line)
        if not parsed:
            continue
        totals["llm_turns"] += 1
        totals["tool_calls"] += parsed["tool_calls"]
        totals["input_tokens"] += parsed["input"]
        totals["cache_read_tokens"] += parsed["cache_read"]
        totals["cache_write_tokens"] += _int(parsed.get("cache_write"))
        totals["output_tokens"] += parsed["output"]
        # One row per model call: the session totals above cannot be split by
        # model or turn, and the spend report needs both buckets and model.
        turn_rows.append({
            "turn_index": totals["llm_turns"] - 1,
            "ts": str(parsed.get("ts") or ""),
            "model": str(parsed.get("model") or model or ""),
            "fresh": _int(parsed.get("miss")),
            "cache_read": _int(parsed.get("cache_read")),
            "cache_write": _int(parsed.get("cache_write")),
            "output": _int(parsed.get("output")),
        })
        # What that request was made of. `measured` means the body carried the
        # messages and tools; `estimated` keeps only the provider's prompt size,
        # and the parts are 0 = unknown rather than 0 = absent.
        composition = parsed.get("composition")
        # The billed prompt is `context` where the parser knows it: the Claude-like
        # `input` is the uncached part (context = input + cache read + write),
        # Antigravity likewise, while ZCode's input already is the whole prompt.
        prompt_tokens = _int(parsed.get("context")) or _int(parsed.get("input"))
        if composition or prompt_tokens:
            composition = composition or {}
            input_rows.append({
                "turn_index": totals["llm_turns"] - 1,
                "ts": str(parsed.get("ts") or ""),
                "total_tokens": prompt_tokens,
                "schema_tokens": _int(composition.get("schema_tokens")),
                "history_tokens": _int(composition.get("history_tokens")),
                "tool_result_tokens": _int(composition.get("tool_result_tokens")),
                "output_tokens": _int(parsed.get("output")),
                "source": "measured" if parsed.get("composition") else "estimated",
            })
        totals["reasoning_chars"] += parsed["reasoning_chars"]
        totals["visible_chars"] += parsed["visible_chars"]
        context = _int(parsed.get("context"))
        miss = _int(parsed.get("miss"))
        # A subagent or a helper call has its own, smaller prompt: it says nothing
        # about how full the main conversation is.
        if context and not parsed.get("side_call"):
            # A host compaction rewrites the prompt: the next request comes back
            # at a fraction of the previous context and is billed uncached once.
            if totals["last_context_tokens"] >= 50_000 and context < totals["last_context_tokens"] * 0.5:
                totals["compactions"] += 1
                dropped_from = totals["last_context_tokens"]
            totals["last_context_tokens"] = context
            totals["peak_context_tokens"] = max(totals["peak_context_tokens"], context)
        if miss:
            totals["miss_tokens"] += miss
            if miss > 20_000:
                totals["miss_events"] += 1
        if parsed["model"]:
            model = parsed["model"]

    if dropped_from and totals["last_context_tokens"] < dropped_from * 0.5:
        # Hosts without PreCompact/PostCompact hooks only reveal a compaction by
        # the smaller prompt. Arm a one-shot recovery digest for the next
        # session-start/prompt injection, unless the prompt has grown back since.
        try:
            from tokensafe.compaction_recovery import mark_pending
            mark_pending(
                session_id,
                transcript_path=transcript_path,
                agent=agent,
                reason="context_drop",
            )
        except Exception as _ts_exc:
            _ts_record_swallowed('usage_ledger', _ts_exc)

    tracker.upsert_usage(
        session_id=session_id,
        agent=agent,
        model=model,
        source="measured",
        llm_turns=totals["llm_turns"],
        tool_calls=totals["tool_calls"],
        input_tokens=totals["input_tokens"],
        cache_read_tokens=totals["cache_read_tokens"],
        cache_write_tokens=totals["cache_write_tokens"],
        output_tokens=totals["output_tokens"],
        reasoning_chars=totals["reasoning_chars"],
        visible_chars=totals["visible_chars"],
        offset=new_offset,
        peak_context_tokens=totals["peak_context_tokens"],
        last_context_tokens=totals["last_context_tokens"],
        compactions=totals["compactions"],
        miss_tokens=totals["miss_tokens"],
        miss_events=totals["miss_events"],
    )
    if rotated:
        # The transcript was rewritten from the start: per-turn rows from the
        # old file no longer describe this session.
        tracker.clear_usage_turns(session_id)
    if turn_rows:
        tracker.record_usage_turns(session_id, agent, turn_rows)
        try:
            _proxy_live = False
            if (agent or "").strip().lower() in ("claude_code", "codex", "claude", "openai"):
                import time as _time
                from tokensafe.paths import resolve_data_dir
                _pm = os.path.join(resolve_data_dir(), ".proxy_active")
                try:
                    _proxy_live = (_time.time() - os.path.getmtime(_pm) < 120.0)
                except OSError:
                    _proxy_live = False
            if not _proxy_live:
                from tokensafe.quota_autopilot import record_turns_batch as _qa_batch
                _qa_batch(turn_rows, provider=agent, session_id=session_id)
        except Exception as _ts_exc:
            _ts_record_swallowed('usage_ledger', _ts_exc)
    if input_rows:
        tracker.record_turn_inputs(session_id, input_rows)
    return {
        "session_id": session_id,
        "agent": agent,
        "model": model,
        "source": "measured",
        **totals,
        "offset": new_offset,
    }


def backfill_from_transcripts(limit: int = 50, tracker: Optional[MetricsTracker] = None) -> Dict[str, Any]:
    """Seeds/updates the ledger from transcripts that already exist on disk.

    This is what makes calibration possible without waiting for the Stop hook to
    accumulate history: the same incremental reader is applied to the newest
    host transcripts, and re-running it is a no-op (offsets are stored).
    """
    from tokensafe.transcript_analyzer import discover_transcript_paths

    tracker = tracker or MetricsTracker()
    updated = 0
    skipped = 0
    by_agent: Dict[str, int] = {}
    for agent, path, _mtime in discover_transcript_paths(limit=limit):
        stem = os.path.splitext(os.path.basename(path))[0]
        session_id = f"{agent}:{stem}"
        row = update_from_transcript(path, agent, session_id, tracker=tracker)
        if row:
            updated += 1
            by_agent[agent] = by_agent.get(agent, 0) + 1
        else:
            skipped += 1
    return {
        "sessions": updated + skipped,
        "updated": updated,
        "skipped": skipped,
        "by_agent": by_agent,
    }


def _percentile(values: List[float], p: float) -> float:
    """Linear-interpolation percentile (p in 0..100)."""
    if not values:
        return 0.0
    vals = sorted(values)
    if len(vals) == 1:
        return float(vals[0])
    rank = (len(vals) - 1) * (p / 100.0)
    lo = int(rank)
    hi = min(lo + 1, len(vals) - 1)
    frac = rank - lo
    return vals[lo] + (vals[hi] - vals[lo]) * frac


def compute_output_budgets(
    rows: Optional[List[Dict[str, Any]]] = None,
    tracker: Optional[MetricsTracker] = None,
) -> Dict[str, Any]:
    """p50/p90 of output per model call, grouped by agent.

    The budget is the p90 rounded up to the next hundred, with a 500 floor:
    a turn above it is genuinely unusual for that agent, not the median.
    Steps-only sessions (no usage object) never contribute.
    """
    tracker = tracker or MetricsTracker()
    rows = rows if rows is not None else tracker.get_usage_rows()
    groups: Dict[str, List[float]] = {}
    for row in rows:
        if (row.get("source") or "") != "measured":
            continue
        turns = _int(row.get("llm_turns"))
        output = _int(row.get("output_tokens"))
        if turns <= 0 or output <= 0:
            continue
        groups.setdefault(str(row.get("agent") or "unknown"), []).append(output / turns)

    agents: Dict[str, Dict[str, Any]] = {}
    for agent, values in sorted(groups.items()):
        p50 = _percentile(values, 50)
        p90 = _percentile(values, 90)
        agents[agent] = {
            "sessions": len(values),
            "p50": round(p50, 1),
            "p90": round(p90, 1),
            "budget": max(500, int(math.ceil(p90 / 100.0) * 100)),
        }
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "method": "p90 of output per model call across measured sessions (hundred-rounded, 500 floor)",
        "default": 2000,
        "agents": agents,
    }


def write_output_budgets(calibration: Dict[str, Any], path: str = "") -> str:
    """Atomically writes the calibration file burn_monitor reads per agent."""
    from tokensafe.paths import resolve_data_dir

    target = path or os.path.join(resolve_data_dir(), "output_budget.json")
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    tmp = f"{target}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(calibration, f, indent=2, ensure_ascii=False)
    os.replace(tmp, target)
    return target
