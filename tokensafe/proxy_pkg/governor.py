"""Governor clamping, stream usage options, and cache telemetry for the proxy."""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import hashlib
import os
import re
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.proxy_pkg._shared import fget, fset


_CACHE_STATE_MAX_KEYS = 512


_CACHE_OBS_MIN_INTERVAL_S = 30.0


_last_cache_obs_ts = 0.0


_SESSION_CACHE_WARM: Dict[Tuple[str, str, str], bool] = {}


_COLD_CACHE_PENDING: Dict[Tuple[str, str, str], bool] = {}


_FROZEN_FROM: Dict[Tuple[str, str, str], int] = {}
_SESSION_LAST_TS: Dict[Tuple[str, str, str], float] = {}
# Messages of a conversation whose thinking the upstream refused and no longer gets.
_THINKING_DROPPED: Dict[Tuple[str, str, str], int] = {}
_SESSION_TTL_1H: Dict[Tuple[str, str, str], bool] = {}
# What the clamp decided last: (settings it was decided for, level).
_SESSION_EFFORT: Dict[Tuple[str, str, str], Tuple[str, int]] = {}


_CACHE_STATE_LOCK = threading.Lock()


_cache_obs_lock = threading.Lock()


def _bound_cache_state() -> None:
    """Caps the cache-observation dicts (oldest insertion evicted first).

    They are keyed by (key fingerprint, model, session); a daemon that sees
    many sessions would otherwise grow them for the process lifetime. Caller
    holds `_CACHE_STATE_LOCK`."""
    limit = fget("_CACHE_STATE_MAX_KEYS", _CACHE_STATE_MAX_KEYS)
    for state in (
        fget("_SESSION_CACHE_WARM", _SESSION_CACHE_WARM),
        fget("_COLD_CACHE_PENDING", _COLD_CACHE_PENDING),
        fget("_FROZEN_FROM", _FROZEN_FROM),
        fget("_SESSION_LAST_TS", _SESSION_LAST_TS),
        fget("_SESSION_TTL_1H", _SESSION_TTL_1H),
        _THINKING_DROPPED,
        fget("_SESSION_EFFORT", _SESSION_EFFORT),
    ):
        overflow = len(state) - limit
        if overflow > 0:
            for key in list(state)[:overflow]:
                state.pop(key, None)


def _note_cache_result(
    key: Tuple[str, str, str], provider: str, upstream_url: str, *,
    cached: int, cache_written: int, prompt_tokens: int, message_count: int,
    retention: str = "", routed: bool = False,
) -> None:
    """Records what the last reply said about the prompt cache of a conversation.

    No cached token on a first request, or after the cache expired, means the
    prefix was just written: the next turn reads it, so it must not change.
    Only a miss inside the lifetime shows an upstream that does not cache."""
    now = time.time()
    auto_ttl = os.environ.get("TOKENSAFE_CACHE_TTL", "auto").strip().lower() == "auto"
    official = (urllib.parse.urlsplit(upstream_url).hostname or "").lower() == "api.anthropic.com"
    with _CACHE_STATE_LOCK:
        previous = _SESSION_LAST_TS.get(key)
        idle = None if previous is None else now - previous
        ttl = provider_cache_ttl_seconds(
            provider, key[1], ttl_1h_active=bool(_SESSION_TTL_1H.get(key)), retention=retention)
        if (
            provider == "anthropic" and official and auto_ttl
            and idle and idle > 240.0 and cached == 0 and prompt_tokens + cache_written >= 20000
        ):
            _SESSION_TTL_1H[key] = True
        _SESSION_LAST_TS[key] = now
        if not routed:
            warm = cached > 0 or cache_written > 0 or idle is None or idle >= ttl
            _SESSION_CACHE_WARM[key] = warm
            if warm:
                _FROZEN_FROM[key] = message_count
            else:
                _FROZEN_FROM.pop(key, None)
                if prompt_tokens >= 50000:
                    _COLD_CACHE_PENDING[key] = True
        _bound_cache_state()


def _conversation_digest(messages: List[Dict[str, Any]]) -> str:
    """Which conversation of a session this is: a digest of its first user turn."""
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            text = content if isinstance(content, str) else "".join(
                str(b.get("text") or "") for b in content or [] if isinstance(b, dict)
            )
            return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]
    return ""


_DEEP_REASONING_RE = re.compile(
    r"\b(architect|architecture|design|plan|audit|security|migrate|migration|investigate|refactor|root\s+cause)\b"
    r"|архитектур|план|аудит|расследован|безопасност|рефактор",
    re.IGNORECASE,
)


def provider_cache_ttl_seconds(
    provider: str = "",
    model: str = "",
    ttl_1h_active: bool = False,
    retention: str = "",
) -> float:
    """Estimated upstream KV-cache TTL minus safety margin for proactive pre-compaction."""
    p = (provider or "").strip().lower()
    m = (model or "").strip().lower()
    ret = (retention or "").strip().lower()
    if "deepseek" in m or p == "deepseek":
        # Also behind its Anthropic-dialect address; kept on disk for hours.
        return 3540.0
    if p == "anthropic" or "claude" in m:
        return 3540.0 if ttl_1h_active else 290.0
    if "glm" in m or "z.ai" in p or "zai" in p:
        return 290.0
    if p == "openai" or m.startswith(("gpt-", "o1", "o3", "o4", "codex")):
        return 86000.0 if ret == "24h" else 540.0
    if p == "gemini" or "gemini" in m:
        return 290.0
    return 290.0


_EFFORT_LOW, _EFFORT_MEDIUM, _EFFORT_UNCLAMPED = 0, 1, 2


def _session_effort_level(
    session_key: Tuple[str, str, str], settings: str, level: int, cold: bool
) -> int:
    """The level for this turn, never below what the session already had.

    Anthropic drops the cached conversation whenever the thinking budget or the
    effort changes, which costs more than a shorter thought saves. So a session
    moves up at most twice and comes down only when the cache is cold anyway or
    when `settings` (the client's own values, the gear) changed."""
    with _CACHE_STATE_LOCK:
        previous = _SESSION_EFFORT.get(session_key)
        if previous is not None and previous[0] == settings and not cold:
            level = max(level, previous[1])
        _SESSION_EFFORT[session_key] = (settings, level)
        _bound_cache_state()
    return level


def _apply_effort_clamp(
    payload: Dict[str, Any],
    messages: List[Dict[str, Any]],
    provider: str,
    gear: int = 0,
    session_key: Optional[Tuple[str, str, str]] = None,
    cold: bool = False,
) -> Optional[str]:
    """Clamps reasoning/thinking effort on routine or tool-continuation turns.

    Gear-aware across Anthropic, OpenAI Chat & Responses, Gemini, DeepSeek, and
    Z.ai GLM. Safety rule: NEVER clamp when the latest tool output reports an
    error, failure, traceback, exception, or conflict (unless Reserve Shield).
    With `session_key`, the level holds from turn to turn on Anthropic.
    Opt-out via TOKENSAFE_EFFORT_CLAMP=0.
    """
    mode = os.environ.get("TOKENSAFE_EFFORT_CLAMP", "1").strip().lower()
    if mode in ("0", "false", "no", "off"):
        return None
    strict = mode == "strict"
    eff_gear = max(0, min(3, int(gear or 0)))

    last_msg = messages[-1] if messages and isinstance(messages[-1], dict) else {}
    last_role = str(last_msg.get("role") or "")
    last_user_text = ""
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, str):
                last_user_text = c
            elif isinstance(c, list):
                last_user_text = " ".join(
                    str(b.get("text") or "") for b in c if isinstance(b, dict) and b.get("text")
                )
            break

    is_deep = bool(_DEEP_REASONING_RE.search(last_user_text)) or len(last_user_text) >= 600
    has_err = last_role == "tool" and _tool_msg_has_error(last_msg)
    if has_err and eff_gear < 3:
        level = _EFFORT_UNCLAMPED
    elif last_role == "tool" or eff_gear >= 2:
        level = _EFFORT_LOW
    elif not is_deep or eff_gear == 1:
        level = _EFFORT_MEDIUM
    else:
        level = _EFFORT_UNCLAMPED
    if session_key is not None and provider == "anthropic":
        settings = repr((mode, eff_gear, [
            payload.get(k) for k in (
                "_tokensafe_thinking_cfg", "thinking", "_tokensafe_output_config", "output_config")
        ]))
        level = _session_effort_level(session_key, settings, level, cold)
    if level == _EFFORT_UNCLAMPED:
        return None
    if level == _EFFORT_LOW:
        target_effort = "low"
        target_budget = 256 if eff_gear >= 3 else 512
    else:
        target_effort = "medium"
        target_budget = 1024 if eff_gear == 1 else 2048

    if provider == "gemini":
        gen_cfg = payload.get("generationConfig")
        if isinstance(gen_cfg, dict) and isinstance(gen_cfg.get("thinkingConfig"), dict):
            tc = gen_cfg["thinkingConfig"]
            changed = False
            cur_b = tc.get("thinkingBudget")
            if cur_b is None or (isinstance(cur_b, (int, float)) and not isinstance(cur_b, bool) and cur_b > target_budget) or strict:
                tc["thinkingBudget"] = target_budget
                changed = True
            if "thinkingLevel" in tc:
                lvl = "LOW" if target_effort == "low" else "MEDIUM"
                if str(tc.get("thinkingLevel") or "").upper() != lvl:
                    tc["thinkingLevel"] = lvl
                    changed = True
            return target_effort if changed else None
        return None

    if provider == "anthropic":
        thinking_cfg = payload.get("_tokensafe_thinking_cfg") or payload.get("thinking")
        out_cfg = payload.get("_tokensafe_output_config") or payload.get("output_config")
        model_l = str(payload.get("model") or "").lower()
        clamped_any = False
        if isinstance(thinking_cfg, dict) and thinking_cfg.get("type") == "enabled":
            cur_budget = thinking_cfg.get("budget_tokens")
            if isinstance(cur_budget, int) and not isinstance(cur_budget, bool) and (cur_budget > target_budget or (strict and cur_budget != target_budget)):
                _new_b = max(1024, target_budget)
                if _new_b != cur_budget:
                    new_think = dict(thinking_cfg)
                    new_think["budget_tokens"] = _new_b
                    payload["_tokensafe_thinking_cfg"] = new_think
                    if isinstance(payload.get("thinking"), dict):
                        payload["thinking"] = new_think
                    cur_max = payload.get("max_tokens")
                    if isinstance(cur_max, int) and not isinstance(cur_max, bool) and cur_max <= new_think["budget_tokens"]:
                        payload["max_tokens"] = new_think["budget_tokens"] + 1024
                    clamped_any = True
        if thinking_cfg is None and out_cfg is None and "glm" not in model_l and "claude" not in model_l:
            return target_effort if clamped_any else None
        out_cfg_dict = dict(out_cfg) if isinstance(out_cfg, dict) else {}
        cur_effort = str(out_cfg_dict.get("effort") or "").strip().lower()
        if cur_effort and cur_effort not in ("high", "max", "xhigh", "ultra", "auto", "adaptive") and not strict and eff_gear < 2:
            return target_effort if clamped_any else None
        if cur_effort == "high" and not strict and target_effort == "medium" and eff_gear < 1:
            return target_effort if clamped_any else None
        out_cfg_dict["effort"] = target_effort
        payload["_tokensafe_output_config"] = out_cfg_dict
        return target_effort

    clamped = False
    if "reasoning_effort" in payload or eff_gear >= 1:
        cur_re = str(payload.get("reasoning_effort") or "").strip().lower()
        if (cur_re in ("", "high", "xhigh", "max") or strict) and ("reasoning_effort" in payload or str(payload.get("model") or "").lower().startswith(("o1", "o3", "o4", "gpt-5", "deepseek-reasoner"))):
            payload["reasoning_effort"] = target_effort
            clamped = True
    if isinstance(payload.get("reasoning"), dict):
        cur_r = str(payload["reasoning"].get("effort") or "").strip().lower()
        if cur_r in ("", "high", "xhigh", "max") or strict:
            payload["reasoning"]["effort"] = target_effort
            clamped = True
    # The client's output limit is never lowered: the reply after a tool result is
    # often the large file write, and a cut-off write costs a full retry.
    return target_effort if clamped else None


_TOOL_ERROR_RE = re.compile(
    r"(?:\berror\b|\bfailed\b|\bfailure\b|\btraceback\b|\bexception\b|"
    r"\bconflict_detected\b|\bassertionerror\b|syntaxerror|typeerror|"
    r"exit code [1-9]|✗\s*fail)",
    re.IGNORECASE,
)


def _tool_msg_has_error(msg: Dict[str, Any]) -> bool:
    c = msg.get("content")
    text = c if isinstance(c, str) else " ".join(
        str(b.get("text") or b.get("content") or "") for b in (c or []) if isinstance(b, dict)
    )
    return bool(_TOOL_ERROR_RE.search(text))


# --- Automatic Fail-Safe Model Tier Routing (v5.25) ---
_FAST_MODEL_MAP: List[Tuple[str, str]] = [
    ("claude-opus-4", "claude-haiku-4-5-20251001"),
    ("claude-sonnet-4", "claude-haiku-4-5-20251001"),
    ("gpt-5", "gpt-5-mini"),
    ("gpt-4.1", "gpt-4.1-mini"),
    ("gemini-2.5-pro", "gemini-2.5-flash"),
    ("deepseek-reasoner", "deepseek-chat"),
    ("glm-5.4", "glm-5.3-flash"),
    ("glm-5.3", "glm-5.3-flash"),
]
_FAST_MODEL_BLACKLIST: set = set()
_FAST_MODEL_BLACKLIST_LOCK = threading.Lock()


def blacklist_fast_model(key_fp: str, fast_model: str) -> None:
    """Blacklist a rejected fast model for the rest of the session (auto-fallback)."""
    with _FAST_MODEL_BLACKLIST_LOCK:
        _FAST_MODEL_BLACKLIST.add((str(key_fp or ""), str(fast_model or "")))


def is_fast_model_blacklisted(key_fp: str, fast_model: str) -> bool:
    with _FAST_MODEL_BLACKLIST_LOCK:
        return (str(key_fp or ""), str(fast_model or "")) in _FAST_MODEL_BLACKLIST


def clear_fast_model_blacklist() -> None:
    with _FAST_MODEL_BLACKLIST_LOCK:
        _FAST_MODEL_BLACKLIST.clear()


def _candidate_fast_model(primary_model: str, override_fast: str = "") -> Optional[str]:
    if override_fast:
        return override_fast if override_fast != primary_model else None
    low = (primary_model or "").strip().lower()
    if not low or any(tag in low for tag in ("haiku", "mini", "flash", "nano", "lite")):
        return None
    for prefix, fast in _FAST_MODEL_MAP:
        if low.startswith(prefix) and fast != primary_model:
            return fast
    return None


_WRITE_TOOL_MARKERS = (
    "edit", "write", "apply_edits", "mutate", "bash", "shell", "run_command",
    "exec", "delete", "create", "patch", "rename", "move_range", "run_tests",
)


def _is_readonly_research_request(
    payload: Dict[str, Any],
    last_msg: Dict[str, Any],
    last_user_text: str,
) -> bool:
    """True when the request only exposes read-only tools and has no deep intent/error."""
    tools = payload.get("tools")
    if not isinstance(tools, list) or not tools:
        return False
    if str(last_msg.get("role") or "") == "tool" and _tool_msg_has_error(last_msg):
        return False
    if _DEEP_REASONING_RE.search(last_user_text) or len(last_user_text) >= 600:
        return False
    for t in tools:
        if not isinstance(t, dict):
            continue
        raw_fn = t.get("function")
        fn: Dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else t
        tname = str(fn.get("name") or "").strip().lower()
        if any(marker in tname for marker in _WRITE_TOOL_MARKERS):
            return False
    return True


def select_fast_model(
    payload: Dict[str, Any],
    messages: List[Dict[str, Any]],
    provider: str,
    *,
    cache_warm: bool = False,
    key_fp: str = "",
    override_fast: str = "",
) -> Optional[str]:
    """Automatic fail-safe model tier routing (default ON; kill switch TOKENSAFE_MODEL_ROUTING=0).

    Routes ONLY mechanical tool-continuation turns or read-only research turns
    with NO error/traceback, NO deep-reasoning intent, and ONLY when expected
    total turn cost (input + expected output) on the fast model is at least 10%
    cheaper than the primary model.
    """
    mode = os.environ.get("TOKENSAFE_MODEL_ROUTING", "auto").strip().lower()
    if mode in ("0", "false", "no", "off"):
        return None
    primary = str(payload.get("model") or "").strip()
    if not primary or not messages:
        return None
    last_msg = messages[-1] if isinstance(messages[-1], dict) else {}
    last_role = str(last_msg.get("role") or "")
    if last_role == "tool" and _tool_msg_has_error(last_msg):
        return None
    last_user_text = ""
    for m in reversed(messages):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            last_user_text = c if isinstance(c, str) else " ".join(
                str(b.get("text") or "") for b in (c or []) if isinstance(b, dict)
            )
            break
    is_clean_tool_turn = last_role == "tool" and not _DEEP_REASONING_RE.search(last_user_text) and len(last_user_text) < 600
    is_readonly_turn = _is_readonly_research_request(payload, last_msg, last_user_text)
    if not (is_clean_tool_turn or is_readonly_turn):
        return None

    fast = _candidate_fast_model(primary, override_fast=override_fast)
    if not fast or is_fast_model_blacklisted(key_fp, fast):
        return None

    # Output-aware & cache-aware cost gate: include BOTH prompt cost and expected
    # output cost (output is 3x-24x more expensive than input/cache-read).
    try:
        from tokensafe.burn_monitor import _msg_tokens, get_model_multipliers
        prompt_tok = sum(_msg_tokens(m) for m in messages)
        p_in, p_cache, p_out = get_model_multipliers(primary, provider)
        f_in, _f_cache, f_out = get_model_multipliers(fast, provider)
        est_out = 450 if last_role == "tool" else 700
        primary_cost = prompt_tok * (p_cache if cache_warm else p_in) + est_out * p_out
        fast_cost = prompt_tok * f_in + est_out * f_out
        if fast_cost >= primary_cost * 0.90:
            return None
    except Exception:
        return None
    return fast


def _stream_usage_providers() -> frozenset:
    """Providers that accept `stream_options.include_usage`.

    `generic` is an OpenAI-compatible server we know nothing about. Asking it
    is the default (without the usage chunk the cold-cache detector is blind),
    and `TOKENSAFE_STREAM_USAGE_GENERIC=0` is the escape hatch for the ones
    that answer 400 on the unknown field."""
    names = {"openai", "deepseek", "gemini", "generic"}
    if os.environ.get("TOKENSAFE_STREAM_USAGE_GENERIC", "1").strip().lower() in (
        "0", "false", "no", "off",
    ):
        names.discard("generic")
    return frozenset(names)


STREAM_USAGE_PROVIDERS = _stream_usage_providers()


def _ensure_stream_usage(payload: Dict[str, Any], provider: str) -> bool:
    """Asks a streaming OpenAI-dialect request to end with a usage chunk.

    Providers omit usage on `stream: true` unless `stream_options.include_usage`
    is set, which leaves the cold-cache detector blind exactly when it matters.
    Anthropic streams carry usage in `message_delta` already, so they are skipped.
    Returns True when the payload was changed.
    """
    if not isinstance(payload, dict) or not payload.get("stream"):
        return False
    if provider not in _stream_usage_providers():
        return False
    if os.environ.get("TOKENSAFE_STREAM_USAGE", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    stream_opts = payload.get("stream_options")
    if not isinstance(stream_opts, dict):
        stream_opts = {}
    if stream_opts.get("include_usage"):
        return False
    stream_opts["include_usage"] = True
    payload["stream_options"] = stream_opts
    return True


def _record_cache_obs(tracker, provider: str, mutation_kinds: List[str],
                      input_tokens: int, cache_read: int, cache_write: int,
                      model: str = "", output_tokens: int = 0,
                      input_is_uncached: Optional[bool] = None,
                      session_id: str = "proxy_session") -> None:
    """CACHE_OBS: per-response KV-cache observation (zero-savings telemetry).

    Lets the dashboard PROVE cache stability: average cache-hit ratio on
    requests where history-mutation stages fired vs clean requests. Clean
    samples are throttled; every mutated request is recorded — that is the
    signal this metric exists for."""
    global _last_cache_obs_ts
    mutated = bool(mutation_kinds)
    if not mutated:
        # Check-and-set under a lock: two concurrent clean requests used to
        # both pass the throttle and record duplicate samples.
        now = time.time()
        with _cache_obs_lock:
            last_ts = fget("_last_cache_obs_ts", _last_cache_obs_ts)
            if (now - last_ts) < fget("_CACHE_OBS_MIN_INTERVAL_S", _CACHE_OBS_MIN_INTERVAL_S):
                return
            _last_cache_obs_ts = now
            fset("_last_cache_obs_ts", now)
    est_credits = None
    if "glm" in (model or "").lower():
        try:
            from tokensafe.burn_monitor import estimate_zai_credits
            if input_is_uncached is None:
                input_is_uncached = (provider == "anthropic")
            uncached = int(input_tokens or 0) if input_is_uncached else max(0, int(input_tokens or 0) - int(cache_read or 0))
            est_credits = estimate_zai_credits(uncached, int(cache_read or 0), int(output_tokens or 0), model=model)
        except Exception:
            est_credits = None
    try:
        details: Dict[str, Any] = {
            "provider": str(provider),
            "input": int(input_tokens or 0),
            "cache_read": int(cache_read or 0),
            "cache_write": int(cache_write or 0),
            "mutations": list(mutation_kinds or []),
        }
        if model:
            details["model"] = str(model)
        if output_tokens:
            details["output"] = int(output_tokens)
        if est_credits is not None:
            details["est_credits"] = est_credits
        tracker.record_event(
            session_id=session_id,
            event_type="CACHE_OBS",
            original_tokens=0,
            optimized_tokens=0,
            details=details,
            measurement="measured",
        )
    except Exception as _ts_exc:
        _ts_record_swallowed('proxy_pkg.governor', _ts_exc)

