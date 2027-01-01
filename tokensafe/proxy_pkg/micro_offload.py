"""Stateless Micro-Context Offload & Local SLM Auto-Discovery (Tier 0 / Tier 1).

Fixes the mathematical dead zone of naive model switching (sending 150k history
cold to Haiku/Mini/Flash costs MORE than keeping warm cache on the frontier
model): instead constructs a tight <= 3,000-token stateless micro-payload
(compact system + State Ledger + last user goal + trailing tool turn + minimal
tool subset) and routes eligible mechanical turns to:

- Tier 0 (0% cloud quota): auto-discovered Local SLM (Ollama, LM Studio, MLX /
  llama.cpp / vLLM on localhost, or `TOKENSAFE_LOCAL_SLM_URL`)
- Tier 1 (3-10% cost): ultra-cheap API model with independent micro-context

Never touches `frozen_from` of the primary frontier model. Fail-open everywhere.
In normal operation (gear 0) it is off unless `TOKENSAFE_MICRO_OFFLOAD=1` is set: the
worker sees the last few messages and a handful of tools, so the turn after a
file read could no longer edit that file.
Kill switches: `TOKENSAFE_MICRO_OFFLOAD=0`, `TOKENSAFE_LOCAL_SLM=0`.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.burn_monitor import _msg_tokens, get_model_multipliers
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
from tokensafe.proxy_pkg.governor import (
    _DEEP_REASONING_RE,
    _WRITE_TOOL_MARKERS,
    _candidate_fast_model,
    _tool_msg_has_error,
    is_fast_model_blacklisted,
)
from tokensafe.tokenizer import count_tokens

LOCAL_SLM_ENDPOINTS = (
    ("ollama", "http://127.0.0.1:11434/v1"),
    ("lmstudio", "http://127.0.0.1:1234/v1"),
    ("mlx_llamacpp", "http://127.0.0.1:8080/v1"),
)
_PREFERRED_MODEL_SUBSTRS = (
    "qwen3-coder", "qwen2.5-coder", "qwen-coder", "deepseek-coder",
    "codestral", "deepseek-r1", "deepseek", "coder", "llama", "gemma", "mistral",
)
_DISCOVERY_CACHE_LOCK = threading.Lock()
_DISCOVERY_CACHE: Tuple[float, Optional[Dict[str, str]]] = (0.0, None)
_DISCOVERY_TTL_S = 60.0
_PROBE_TIMEOUT_S = 0.15

_SECURITY_CRITICAL_RE = re.compile(
    r"\b(auth|oauth|jwt|password|secret|crypto|encrypt|payment|billing|migration|sql\s+inject|xss|csrf|vuln)\b",
    re.IGNORECASE,
)


_MAX_PROMPT_TOKENS = 500


def micro_offload_enabled() -> bool:
    raw = os.environ.get("TOKENSAFE_MICRO_OFFLOAD", "1")
    return raw.strip().lower() not in ("0", "false", "no", "off")


def local_slm_enabled() -> bool:
    raw = os.environ.get("TOKENSAFE_LOCAL_SLM", "1")
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _slm_opener():
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


_SLM_OPENER = _slm_opener()


def _validate_slm_base_url(raw: str) -> str:
    raw = str(raw or "").strip()
    if not raw:
        return ""
    import ipaddress
    import urllib.parse
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return ""
    host = parsed.hostname.lower().strip("[]")
    allow_remote = os.environ.get("TOKENSAFE_ALLOW_REMOTE_SLM", "").strip().lower() in ("1", "true", "yes", "on")
    if not allow_remote:
        is_loop = host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost")
        if not is_loop:
            try:
                is_loop = ipaddress.ip_address(host).is_loopback
            except ValueError:
                is_loop = False
        if not is_loop:
            return ""
    path = parsed.path.rstrip("/")
    for suffix in ("/chat/completions", "/completions", "/models"):
        if path.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
    if not path:
        path = "/v1"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", "")).rstrip("/")


def _configured_local_slm_url() -> str:
    env_url = os.environ.get("TOKENSAFE_LOCAL_SLM_URL", "").strip()
    if env_url:
        return _validate_slm_base_url(env_url)
    try:
        from tokensafe.config_store import read_config
        cfg_url = str(read_config().get("local_slm_url") or "").strip()
        if cfg_url:
            return _validate_slm_base_url(cfg_url)
    except Exception as exc:
        _ts_record_swallowed("proxy_pkg.micro_offload", exc)
    return ""


def _pick_best_model_id(models_json: Any) -> str:
    items: List[str] = []
    if isinstance(models_json, dict):
        data = models_json.get("data")
        if isinstance(data, list):
            for entry in data:
                if isinstance(entry, dict) and entry.get("id"):
                    items.append(str(entry["id"]))
        models = models_json.get("models")
        if not items and isinstance(models, list):
            for entry in models:
                if isinstance(entry, dict) and (entry.get("name") or entry.get("id")):
                    items.append(str(entry.get("name") or entry.get("id")))
    if not items:
        return ""
    for pref in _PREFERRED_MODEL_SUBSTRS:
        for mid in items:
            if pref in mid.lower():
                return mid
    return items[0]


def reset_local_slm_cache() -> None:
    global _DISCOVERY_CACHE
    with _DISCOVERY_CACHE_LOCK:
        _DISCOVERY_CACHE = (0.0, None)


def discover_local_slm(*, force: bool = False) -> Optional[Dict[str, str]]:
    """Auto-discover a running local OpenAI-compatible SLM endpoint (cached 60s)."""
    global _DISCOVERY_CACHE
    if not local_slm_enabled():
        return None
    now = time.time()
    if not force:
        with _DISCOVERY_CACHE_LOCK:
            ts, cached = _DISCOVERY_CACHE
            if (now - ts) < _DISCOVERY_TTL_S:
                return dict(cached) if cached else None

    candidates: List[Tuple[str, str]] = []
    explicit = _configured_local_slm_url()
    if explicit:
        candidates.append(("custom", explicit))
    candidates.extend(LOCAL_SLM_ENDPOINTS)

    found: Optional[Dict[str, str]] = None
    for kind, base_url in candidates:
        url = f"{base_url}/models"
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with _SLM_OPENER.open(req, timeout=_PROBE_TIMEOUT_S) as resp:
                if getattr(resp, "status", 200) != 200:
                    continue
                body = json.loads(resp.read(256 * 1024).decode("utf-8", errors="replace"))
            model_id = _pick_best_model_id(body)
            if model_id:
                found = {"kind": kind, "base_url": base_url, "model": model_id}
                break
        except Exception:
            continue

    with _DISCOVERY_CACHE_LOCK:
        _DISCOVERY_CACHE = (now, found)
    return dict(found) if found else None


def _text_of_message(msg: Dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for blk in content:
            if isinstance(blk, dict):
                txt = blk.get("text") or blk.get("content") or ""
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def _last_user_text(messages: List[Dict[str, Any]]) -> str:
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            txt = _text_of_message(m)
            if txt.strip():
                return txt
    return ""


def _only_readonly_tools(tools: Any) -> bool:
    if not isinstance(tools, list) or not tools:
        return True
    for t in tools:
        if not isinstance(t, dict):
            continue
        raw_fn = t.get("function")
        fn: Dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else t
        tname = str(fn.get("name") or "").strip().lower()
        if any(mk in tname for mk in _WRITE_TOOL_MARKERS):
            return False
    return True


def classify_offload_eligibility(
    payload: Dict[str, Any],
    messages: List[Dict[str, Any]],
    gear: int = 0,
) -> Dict[str, Any]:
    """Decide whether this turn is safe to run on a stateless Micro-Context worker."""
    if not micro_offload_enabled() or not messages:
        return {"eligible": False, "reason": "disabled"}

    eff_gear = max(0, min(3, int(gear or 0)))
    if eff_gear == 0 and not os.environ.get("TOKENSAFE_MICRO_OFFLOAD", "").strip():
        return {"eligible": False, "reason": "primary_required"}
    last_msg = messages[-1] if isinstance(messages[-1], dict) else {}
    last_role = str(last_msg.get("role") or "")
    user_txt = _last_user_text(messages)
    recent_user_txt = "\n".join(
        _text_of_message(m)
        for m in [m for m in messages if isinstance(m, dict) and m.get("role") == "user"][-3:]
    )
    has_err = last_role == "tool" and _tool_msg_has_error(last_msg)
    is_deep = bool(_DEEP_REASONING_RE.search(user_txt))
    is_sec = bool(_SECURITY_CRITICAL_RE.search(recent_user_txt))
    readonly_tools = _only_readonly_tools(payload.get("tools"))

    # Never offload security-critical turns or active tool errors to tiny micro-context.
    if is_sec:
        return {"eligible": False, "reason": "security_critical"}
    if has_err:
        return {"eligible": False, "reason": "tool_error"}
    # A micro-context has no room for a long prompt, and the user's words are never trimmed.
    dialogue = [m for m in messages if isinstance(m, dict) and m.get("role") != "system"]
    prompts = [user_txt, *(_text_of_message(m) for m in dialogue[-3:] if m.get("role") == "user")]
    if any(count_tokens(p) > _MAX_PROMPT_TOKENS for p in prompts):
        return {"eligible": False, "reason": "long_prompt"}
    # Reserve Shield (Gear 3): preserve final 10% frontier quota for everything non-security/non-error.
    if eff_gear >= 3:
        return {"eligible": True, "reason": "reserve_shield", "tier_pref": "local_first"}
    if is_deep:
        return {"eligible": False, "reason": "deep_reasoning"}
    # Gear 2 (Endurance): offload clean tool continuations & short routine turns.
    if eff_gear >= 2 and (last_role == "tool" or readonly_tools or len(user_txt) < 500):
        return {"eligible": True, "reason": "endurance_offload", "tier_pref": "local_first"}
    # Gear 1 (Eco): offload clean tool continuations & read-only research.
    if eff_gear == 1 and (last_role == "tool" or readonly_tools):
        return {"eligible": True, "reason": "eco_offload", "tier_pref": "local_first"}
    # Gear 0 (Cruise): strictly clean mechanical tool continuation or read-only research.
    if last_role == "tool" and len(user_txt) < 600:
        return {"eligible": True, "reason": "clean_tool_continuation", "tier_pref": "local_or_fast"}
    if readonly_tools and len(user_txt) < 600:
        return {"eligible": True, "reason": "readonly_research", "tier_pref": "local_or_fast"}
    return {"eligible": False, "reason": "primary_required"}


def _clip_to_tokens(text: str, max_tokens: int) -> str:
    if not text or max_tokens <= 0:
        return ""
    if count_tokens(text) <= max_tokens:
        return text
    # Approximate cut refined proportionally to stay under budget.
    ratio = max_tokens / max(1, count_tokens(text))
    cut = max(1, int(len(text) * ratio * 0.92))
    if cut >= len(text):
        return text
    if cut < 80:
        return text[:cut]
    head = int(cut * 0.72)
    tail = cut - head
    return f"{text[:head].rstrip()}\n... [micro-context trimmed] ...\n{text[-tail:].lstrip()}"


def _referenced_tool_names(tail_msgs: List[Dict[str, Any]]) -> set[str]:
    names: set[str] = set()
    for m in tail_msgs:
        for tc in m.get("tool_calls") or []:
            if isinstance(tc, dict):
                fn = tc.get("function") or {}
                if fn.get("name"):
                    names.add(str(fn["name"]))
    return names


def build_micro_context(
    payload: Dict[str, Any],
    messages: List[Dict[str, Any]],
    *,
    target_model: str,
    max_tokens: int = 3000,
) -> Dict[str, Any]:
    """Build a compact stateless <= `max_tokens` payload for Tier-0 / Tier-1 worker."""
    user_goal = _last_user_text(messages)
    # Gather compact active file hints from historical tool calls (no bodies!).
    seen_files: List[str] = []
    for m in messages[-12:]:
        if not isinstance(m, dict):
            continue
        for tc in m.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            raw_args = (tc.get("function") or {}).get("arguments")
            if isinstance(raw_args, str) and "{" in raw_args:
                try:
                    parsed = json.loads(raw_args)
                except ValueError:
                    continue
            elif isinstance(raw_args, dict):
                parsed = raw_args
            else:
                continue
            if isinstance(parsed, dict):
                for key in ("path", "file_path", "file"):
                    val = parsed.get(key)
                    if isinstance(val, str) and val not in seen_files:
                        seen_files.append(val)
                        if len(seen_files) >= 8:
                            break

    ledger_lines = ["You are a fast, precise coding assistant executing a micro-context turn."]
    if seen_files:
        ledger_lines.append("Active files: " + ", ".join(seen_files[:8]))
    if user_goal:
        ledger_lines.append("User goal: " + user_goal)
    micro_msgs: List[Dict[str, Any]] = [{"role": "system", "content": "\n".join(ledger_lines)}]

    # Keep trailing messages while preserving complete assistant(tool_calls) -> tool siblings.
    non_sys = [m for m in messages if isinstance(m, dict) and m.get("role") != "system"]
    cut = max(0, len(non_sys) - 3)
    while cut > 0 and non_sys[cut].get("role") == "tool":
        cut -= 1
    tail = [dict(m) for m in non_sys[cut:]]
    # Drop any still-orphaned leading tool messages (no preceding assistant tool_calls).
    while tail and tail[0].get("role") == "tool":
        tail.pop(0)
    if not tail and non_sys:
        tail = [dict(non_sys[-1])]
    per_msg_budget = max(400, (max_tokens - 600) // max(1, len(tail)))
    for m in tail:
        content = m.get("content")
        if m.get("role") == "user":
            pass
        elif isinstance(content, str):
            m["content"] = _clip_to_tokens(content, per_msg_budget)
        elif isinstance(content, list):
            new_blocks = []
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                    nb = dict(blk)
                    nb["text"] = _clip_to_tokens(blk["text"], per_msg_budget)
                    new_blocks.append(nb)
                else:
                    new_blocks.append(blk)
            m["content"] = new_blocks
        micro_msgs.append(m)

    micro_payload: Dict[str, Any] = {
        "model": target_model,
        "messages": micro_msgs,
        "stream": bool(payload.get("stream", False)),
    }
    if "temperature" in payload:
        micro_payload["temperature"] = payload["temperature"]
    if "max_tokens" in payload and isinstance(payload["max_tokens"], int):
        micro_payload["max_tokens"] = min(payload["max_tokens"], 1536)

    # Include only minimal referenced or read-only tools.
    raw_tools = payload.get("tools")
    if isinstance(raw_tools, list) and raw_tools:
        wanted = _referenced_tool_names(tail)
        slim_tools: List[Any] = []
        for t in raw_tools:
            if not isinstance(t, dict):
                continue
            fn = t.get("function") if isinstance(t.get("function"), dict) else t
            tname = str(fn.get("name") or "")
            if tname in wanted or not any(mk in tname.lower() for mk in _WRITE_TOOL_MARKERS):
                slim_tools.append(t)
                if len(slim_tools) >= 6:
                    break
        if slim_tools:
            micro_payload["tools"] = slim_tools

    return micro_payload


def select_micro_offload_target(
    payload: Dict[str, Any],
    messages: List[Dict[str, Any]],
    provider: str,
    *,
    gear: int = 0,
    cache_warm: bool = False,
    key_fp: str = "",
    max_micro_tokens: int = 3000,
    local_slm: Optional[Dict[str, str]] = None,
    probe_local: bool = True,
) -> Optional[Dict[str, Any]]:
    """Select the cheapest safe Micro-Context worker (Tier 0 Local SLM or Tier 1 fast API).

    Returns dict `{tier, kind, model, base_url, micro_tokens, full_tokens, savings_ratio}`
    or None when staying on the primary frontier model is cheaper or safer.
    """
    elig = classify_offload_eligibility(payload, messages, gear=gear)
    if not elig.get("eligible"):
        return None
    primary = str(payload.get("model") or "").strip()
    if not primary:
        return None

    full_tok = sum(_msg_tokens(m) for m in messages)
    # Micro-Context Offload only triggers when history exceeds `max_micro_tokens`
    # (so compacting to <=3k actually beats full/warm-cache cost) or under Reserve Shield.
    if full_tok <= max_micro_tokens and int(gear or 0) < 3:
        return None
    if int(gear or 0) == 0 and len(messages) < 4:
        return None
    micro_tok = min(full_tok, max_micro_tokens)
    est_out = 450

    # Tier 0: Local SLM (0% cloud quota!)
    slm = local_slm if local_slm is not None else (discover_local_slm() if probe_local else None)
    if slm and slm.get("model") and not is_fast_model_blacklisted(key_fp, slm["model"]):
        return {
            "tier": 0,
            "kind": slm.get("kind", "local"),
            "model": slm["model"],
            "base_url": slm.get("base_url", ""),
            "micro_tokens": micro_tok,
            "full_tokens": full_tok,
            "savings_ratio": 1.0,
            "reason": elig["reason"],
        }

    # Tier 1: Fast API model evaluated with MICRO-CONTEXT cost (fixes >12k dead zone!)
    fast = _candidate_fast_model(primary)
    if not fast or is_fast_model_blacklisted(key_fp, fast):
        return None
    p_in, p_cache, p_out = get_model_multipliers(primary, provider)
    f_in, _f_cache, f_out = get_model_multipliers(fast, provider)
    primary_cost = full_tok * (p_cache if cache_warm else p_in) + est_out * p_out
    micro_cost = micro_tok * f_in + est_out * f_out
    if primary_cost <= 0 or micro_cost >= primary_cost * 0.85:
        return None
    return {
        "tier": 1,
        "kind": "fast_api",
        "model": fast,
        "base_url": "",
        "micro_tokens": micro_tok,
        "full_tokens": full_tok,
        "savings_ratio": round(1.0 - (micro_cost / primary_cost), 4),
        "reason": elig["reason"],
    }


def call_local_slm_chat(
    slm: Dict[str, str],
    messages: List[Dict[str, str]],
    *,
    max_tokens: int = 400,
    timeout_s: float = 8.0,
) -> Optional[str]:
    """Send a compact chat completion request to a local OpenAI-compatible SLM."""
    base_url = _validate_slm_base_url(str(slm.get("base_url") or ""))
    model = str(slm.get("model") or "")
    if not base_url or not model:
        return None
    body = json.dumps({
        "model": model,
        "messages": messages,
        "max_tokens": int(max_tokens),
        "temperature": 0.1,
        "stream": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with _SLM_OPENER.open(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace"))
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    except Exception as exc:
        _ts_record_swallowed("proxy_pkg.micro_offload", exc)
    return None
