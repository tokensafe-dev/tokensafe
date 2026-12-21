"""Governor clamping, stream usage options, and cache telemetry for the proxy."""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.proxy_pkg._shared import fget, fset


_CACHE_STATE_MAX_KEYS = 512


_CACHE_OBS_MIN_INTERVAL_S = 30.0


_last_cache_obs_ts = 0.0


_SESSION_CACHE_WARM: Dict[Tuple[str, str], bool] = {}


_COLD_CACHE_PENDING: Dict[Tuple[str, str], bool] = {}


_FROZEN_FROM: Dict[Tuple[str, str, str], int] = {}


_CACHE_STATE_LOCK = threading.Lock()


_cache_obs_lock = threading.Lock()


def _bound_cache_state() -> None:
    """Caps the cache-observation dicts (oldest insertion evicted first).

    They are keyed by (key fingerprint, model); a daemon that sees rotating
    keys or many models used to grow them for the process lifetime. Caller
    holds `_CACHE_STATE_LOCK`."""
    limit = fget("_CACHE_STATE_MAX_KEYS", _CACHE_STATE_MAX_KEYS)
    for state in (
        fget("_SESSION_CACHE_WARM", _SESSION_CACHE_WARM),
        fget("_COLD_CACHE_PENDING", _COLD_CACHE_PENDING),
        fget("_FROZEN_FROM", _FROZEN_FROM),
    ):
        overflow = len(state) - limit
        if overflow > 0:
            for key in list(state)[:overflow]:
                state.pop(key, None)


_DEEP_REASONING_RE = re.compile(
    r"\b(architect|architecture|design|plan|audit|security|migrate|migration|investigate|refactor|root\s+cause)\b"
    r"|архитектур|план|аудит|расследован|безопасност|рефактор",
    re.IGNORECASE,
)


def _apply_effort_clamp(
    payload: Dict[str, Any],
    messages: List[Dict[str, Any]],
    provider: str,
) -> Optional[str]:
    """Clamps reasoning/thinking effort on routine or tool-continuation turns.

    Z.ai Coding Plan defaults `thinking: enabled` (without explicit effort) to
    `max` effort, inflating expensive output tokens (x16-x24). Tool-result
    continuation turns clamp to `low`; routine non-architectural turns clamp
    to `medium`. Opt-out via TOKENSAFE_EFFORT_CLAMP=0.
    """
    mode = os.environ.get("TOKENSAFE_EFFORT_CLAMP", "1").strip().lower()
    if mode in ("0", "false", "no", "off"):
        return None
    strict = mode == "strict"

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
    if last_role == "tool":
        target_effort = "low"
    elif not is_deep:
        target_effort = "medium"
    else:
        return None

    if provider == "anthropic":
        thinking_cfg = payload.get("_tokensafe_thinking_cfg") or payload.get("thinking")
        out_cfg = payload.get("_tokensafe_output_config") or payload.get("output_config")
        model_l = str(payload.get("model") or "").lower()
        # Only touch payloads that use thinking/effort or GLM/Claude models.
        if thinking_cfg is None and out_cfg is None and "glm" not in model_l and "claude" not in model_l:
            return None
        out_cfg_dict = dict(out_cfg) if isinstance(out_cfg, dict) else {}
        cur_effort = str(out_cfg_dict.get("effort") or "").strip().lower()
        if cur_effort and cur_effort not in ("high", "max", "xhigh", "ultra", "auto", "adaptive") and not strict:
            return None
        if cur_effort == "high" and not strict and last_role != "tool":
            return None
        out_cfg_dict["effort"] = target_effort
        payload["_tokensafe_output_config"] = out_cfg_dict
        return target_effort

    if "reasoning_effort" in payload:
        cur_re = str(payload.get("reasoning_effort") or "").strip().lower()
        if cur_re in ("", "high", "xhigh", "max") or strict:
            payload["reasoning_effort"] = target_effort
            return target_effort
    return None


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
    if provider not in STREAM_USAGE_PROVIDERS:
        return False
    if os.environ.get("TOKENSAFE_STREAM_USAGE", "1") in ("0", "false", "False"):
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

