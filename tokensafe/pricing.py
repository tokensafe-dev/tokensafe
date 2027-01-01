"""Provider price table shared by every spend report in the engine.

Prices are a pinned snapshot, not a live feed. A model that is not in the
table produces ``priced: false`` and a zero dollar figure instead of an
invented number, because an unlabelled guess is worse than an admitted gap.

Rates are USD per 1M tokens and follow how providers publish them:

``input_miss``   fresh prompt tokens, billed at the full input rate
``input_hit``    cache-read tokens (0.1x of the miss rate or less)
``input_write``  cache-write tokens (usually 1.25x on Anthropic, 1x elsewhere)
``output``       completion tokens

Override order: ``$TOKENSAFE_DATA_DIR/pricing.json`` (or the default data dir)
wins over the built-in table, then ``TOKENSAFE_AGENT_PRICES_JSON`` keeps the
old agent-loop override working. Both use the same shape::

    {"snapshot": "2026-12-10",
     "models": {"claude-sonnet": {"input_miss": 3.0, "input_hit": 0.3,
                                  "input_write": 3.75, "output": 15.0}}}

Keys are prefixes: the longest key that appears in the normalized model name
wins, so ``claude-sonnet-4-5-20250929`` resolves through ``claude-sonnet``.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional, Tuple

from tokensafe.paths import resolve_data_dir

PRICE_SNAPSHOT = "2026-12-10"



def _claude(miss: float, output: float, hit: Optional[float] = None) -> Dict[str, float]:
    return {"input_miss": miss, "input_hit": miss / 10 if hit is None else hit,
            "input_write": miss * 1.25, "output": output}


# Only families whose published list prices were verified for this snapshot. A
# bare family name covers versions this table has not seen yet.
DEFAULT_MODELS: Tuple[Tuple[str, Dict[str, float]], ...] = (
    ("claude-sonnet", _claude(3.0, 15.0)),
    ("claude-sonnet-5", _claude(2.0, 10.0)),
    ("claude-sonnet-5-5", _claude(2.0, 10.0, hit=0.10)),
    ("claude-sonnet-5-6", _claude(2.0, 10.0, hit=0.10)),
    ("claude-haiku", _claude(1.0, 5.0)),
    # Prompts up to 100k tokens; LONG_PROMPTS has the rest.
    ("claude-haiku-5-5", _claude(0.10, 0.50)),
    ("claude-opus", _claude(5.0, 25.0)),
    ("claude-opus-4-0", _claude(15.0, 75.0)),
    ("claude-opus-4-1", _claude(15.0, 75.0)),
    ("claude-opus-4-2025", _claude(15.0, 75.0)),
    ("claude-opus-5-5", _claude(4.0, 20.0, hit=0.20)),
    ("claude-opus-5-6", _claude(4.0, 20.0, hit=0.20)),
    ("claude-fable-5", _claude(10.0, 50.0)),
    ("claude-fable-5-1", _claude(10.0, 50.0, hit=0.25)),
    ("claude-fable-5-2", _claude(8.0, 40.0, hit=0.20)),
    ("claude-mythos-5", _claude(10.0, 50.0)),
    ("claude-mythos-5-1", _claude(10.0, 50.0, hit=0.25)),
    ("claude-mythos-5-2", _claude(8.0, 40.0, hit=0.20)),
    # DeepSeek bills a cache hit at 0.07 and has no separate write premium.
    ("deepseek-chat", {"input_miss": 0.27, "input_hit": 0.07, "input_write": 0.27, "output": 1.10}),
    ("deepseek-flash", {"input_miss": 0.27, "input_hit": 0.07, "input_write": 0.27, "output": 1.10}),
)

_RATE_KEYS = ("input_miss", "input_hit", "input_write", "output")


def config_path() -> str:
    """The user-editable price file, next to the other engine data."""
    return os.path.join(resolve_data_dir(), "pricing.json")


def _clean_rates(raw: Any) -> Optional[Dict[str, float]]:
    if not isinstance(raw, dict):
        return None
    rates: Dict[str, float] = {}
    for key in _RATE_KEYS:
        try:
            rates[key] = float(raw.get(key, 0.0) or 0.0)
        except (TypeError, ValueError):
            rates[key] = 0.0
    if not any(rates.values()):
        return None
    # A missing write rate falls back to the miss rate: providers that do not
    # charge a write premium bill cache creation like fresh input.
    if not rates["input_write"]:
        rates["input_write"] = rates["input_miss"]
    return rates


def _file_models() -> Dict[str, Dict[str, float]]:
    path = config_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, dict):
        return {}
    clean: Dict[str, Dict[str, float]] = {}
    for name, raw in models.items():
        rates = _clean_rates(raw)
        if rates:
            clean[str(name).strip().lower()] = rates
    return clean


def _env_models() -> Dict[str, Dict[str, float]]:
    raw = os.environ.get("TOKENSAFE_AGENT_PRICES_JSON", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    clean: Dict[str, Dict[str, float]] = {}
    for name, rates in parsed.items():
        cleaned = _clean_rates(rates)
        if cleaned:
            clean[str(name).strip().lower()] = cleaned
    return clean


def table() -> Dict[str, Dict[str, float]]:
    """Merged table: built-in families, then the file, then the env override."""
    merged: Dict[str, Dict[str, float]] = {name: dict(rates) for name, rates in DEFAULT_MODELS}
    merged.update(_file_models())
    merged.update(_env_models())
    return merged


def snapshot() -> str:
    """The pinned snapshot date, or the one the config file declares."""
    try:
        with open(config_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and data.get("snapshot"):
            return str(data["snapshot"])
    except (OSError, ValueError):
        pass
    return PRICE_SNAPSHOT


# Model -> (prompt tokens, multiplier): a request whose prompt is longer pays the
# multiplier on every rate. Cache reads and writes count towards the length.
LONG_PROMPTS: Dict[str, Tuple[int, float]] = {"claude-haiku-5-5": (100_000, 5.0)}


def price_for(model: str, prompt_tokens: int = 0) -> Optional[Dict[str, float]]:
    """Rates for a model name, resolved by the longest matching prefix.

    ``prompt_tokens`` is the length of one request's prompt, never a total over
    several requests. Rates the user set apply to every length."""
    key = (model or "").strip().lower()
    if not key:
        return None
    # A rate the user set for a family also covers versions listed below it.
    builtin = dict(DEFAULT_MODELS)
    for models in (_env_models(), _file_models(), builtin):
        matches = [name for name in models if name and (name in key or name in key.replace(".", "-"))]
        if matches:
            name = max(matches, key=len)
            rates = dict(models[name])
            if models is builtin and name in LONG_PROMPTS:
                limit, factor = LONG_PROMPTS[name]
                if prompt_tokens > limit:
                    rates = {kind: rate * factor for kind, rate in rates.items()}
            return rates
    return None


def usd(
    model: str,
    input_miss_tokens: int,
    cache_hit_tokens: int,
    output_tokens: int,
    cache_write_tokens: int = 0,
    prompt_tokens: int = 0,
) -> Dict[str, Any]:
    """Cost for one usage bucket. ``priced`` is False when the model is unknown.

    ``prompt_tokens``: see price_for(); leave it out for a sum of requests."""
    price = price_for(model, prompt_tokens)
    if not price:
        return {"usd": 0.0, "priced": False, "price_snapshot": snapshot()}
    cost = (
        max(0, int(input_miss_tokens)) / 1_000_000 * price["input_miss"]
        + max(0, int(cache_hit_tokens)) / 1_000_000 * price["input_hit"]
        + max(0, int(cache_write_tokens)) / 1_000_000 * price["input_write"]
        + max(0, int(output_tokens)) / 1_000_000 * price["output"]
    )
    return {"usd": round(cost, 6), "priced": True, "price_snapshot": snapshot()}


def cost_of(model: str, fresh: int, cached: int, write: int, output: int) -> Dict[str, Any]:
    """Named-argument wrapper for spend reports."""
    return usd(model, fresh, cached, output, write)
