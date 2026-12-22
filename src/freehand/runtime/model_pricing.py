"""Model pricing tables and model-name lookup. Standard library only, Python 3.12+.

The module owns the built-in per-token price table, keyed by the model's own name without a gateway or provider
prefix, and the models.json fallback cache. The agent facade keeps the historical names as aliases.
"""
from __future__ import annotations

import json
from typing import Any

try:
    from . import auth as _auth
except ImportError:
    import auth as _auth


def _per_million(inp: float, cached: float, write: float, out: float) -> dict[str, float]:
    return {"input": inp / 1e6, "cached_input": cached / 1e6, "cache_write": write / 1e6, "output": out / 1e6}


# * USD per token, the prices the model sees in its status line; unknown models show no cost rather than a wrong one.
# * Official standard rates (developers.openai.com/api/docs/pricing, read 2026-10-11): input, cached input, cache write,
# * output. A request with more than LONG_CONTEXT_ABOVE input tokens is billed entirely at its "long" rates.
# * Benchmark runs pin flat gpt-6-astra rates instead (integrations/harbor.py). Prices change: pricing_per_token
# * in a session's config.json overrides this table.
LONG_CONTEXT_ABOVE = 272_000
KEEPALIVE_PRICE_HOSTS = {
    "api.openai.com": ("openai", "gpt-", "o"),
    "generativelanguage.googleapis.com": ("google", "gemini-"), "api.deepseek.com": ("deepseek", "deepseek-"),
    "api.moonshot.ai": ("moonshot", "kimi-"), "api.moonshot.cn": ("moonshot", "kimi-"),
    "dashscope-intl.aliyuncs.com": ("alibaba", "qwen"), "dashscope.aliyuncs.com": ("alibaba", "qwen"),
    "api.z.ai": ("zai", "glm-"), "open.bigmodel.cn": ("zhipu", "glm-"),
    "api.minimax.io": ("minimax", "minimax-"), "api.minimaxi.com": ("minimax", "minimax-"),
    "api.x.ai": ("xai", "grok-"), "api.mistral.ai": ("mistral", "mistral-"),
}
PRICING: dict[str, dict[str, Any]] = {
    "gpt-6.2-astra": {**_per_million(8, 0.40, 10, 40), "long": _per_million(16, 0.80, 20, 60)},
    "gpt-6.2-sol": {**_per_million(2, 0.10, 2.50, 10), "long": _per_million(4, 0.20, 5, 15)},
    "gpt-6.1-sol": {**_per_million(2, 0.10, 2.50, 10), "long": _per_million(4, 0.20, 5, 15)},
    "gpt-6.1-terra": {**_per_million(1, 0.05, 1.25, 5), "long": _per_million(2, 0.10, 2.50, 7.50)},
    "gpt-6-astra": {**_per_million(10, 1, 12.50, 50), "long": _per_million(20, 2, 25, 75)},
    "gpt-6-sol": {**_per_million(2, 0.20, 2.50, 10), "long": _per_million(4, 0.40, 5, 15)},
    "gpt-6-luna": {**_per_million(0.10, 0.01, 0.125, 0.50), "long": _per_million(0.20, 0.02, 0.25, 0.75)},
    "gpt-5.6-sol": {**_per_million(4, 0.40, 5, 20), "long": _per_million(8, 0.80, 10, 30)},   # * promotional price
    "gpt-5.6-terra": {**_per_million(2, 0.20, 2.50, 12), "long": _per_million(4, 0.40, 5, 18)},
    "gpt-5.6-luna": {**_per_million(0.20, 0.02, 0.25, 1.20), "long": _per_million(0.40, 0.04, 0.50, 1.80)},
    # * Anthropic list prices (read 2026-10-06): input, cache read, 5-minute cache write, output.
    "claude-fable-5-2": _per_million(8, 0.20, 10, 40),
    "claude-fable-5-1": _per_million(10, 0.25, 12.50, 50),
    "claude-fable-5": _per_million(10, 1, 12.50, 50),
    "claude-opus-5-5": _per_million(4, 0.20, 5, 20),
    "claude-opus-5": _per_million(5, 0.50, 6.25, 25),
    "claude-opus-4-8": _per_million(5, 0.50, 6.25, 25),
    "claude-opus-4-7": _per_million(5, 0.50, 6.25, 25),
    "claude-opus-4-6": _per_million(5, 0.50, 6.25, 25),
    "claude-sonnet-4-6": _per_million(3, 0.30, 3.75, 15),
    "claude-sonnet-5-5": _per_million(2, 0.20, 2.50, 10),
    "claude-sonnet-5": _per_million(2, 0.20, 2.50, 10),
    "claude-haiku-5-5": {**_per_million(0.10, 0.01, 0.125, 0.50), "long": _per_million(0.50, 0.05, 0.625, 2.50),
                         "long_above": 100_000},
    "claude-haiku-4-5": _per_million(1, 0.10, 1.25, 5),
    "claude-sonnet-4-5": _per_million(3, 0.30, 3.75, 15),
    "claude-opus-4-5": _per_million(5, 0.50, 6.25, 25),
    # * Google Gemini, DeepSeek, Moonshot/Kimi, Z.ai/GLM, MiniMax, xAI: input, cache read, cache write, output.
    "gemini-4-neon": _per_million(3.00, 0.15, 3.00, 15.00),
    "gemini-4-hydrogen": _per_million(1.50, 0.075, 1.50, 7.50),
    "gemini-4-carbon": _per_million(2.00, 0.10, 2.00, 10.00),
    "gemini-4-argon": _per_million(2.00, 0.10, 2.00, 10.00),
    "gemini-2.5-pro": {**_per_million(1.25, 0.125, 1.25, 10), "long": _per_million(2.50, 0.25, 2.50, 15),
                       "long_above": 200_000},
    "gemini-2.5-flash": _per_million(0.30, 0.03, 0.30, 2.50),
    "gemini-2.5-flash-lite": _per_million(0.10, 0.01, 0.10, 0.40),
    "deepseek-v4-pro": _per_million(0.66, 0.022, 0.66, 1.98),
    "deepseek-v4.1-flash": _per_million(0.15, 0.003, 0.15, 0.60),
    "deepseek-v4-flash": _per_million(0.15, 0.003, 0.15, 0.60),
    "deepseek-chat": _per_million(0.28, 0.028, 0.28, 0.42),
    "deepseek-reasoner": _per_million(0.28, 0.028, 0.28, 0.42),
    "kimi-k3.1-pro": _per_million(2.00, 0.20, 2.00, 10.00),
    "kimi-k3": _per_million(2.00, 0.20, 3.00, 10.00),
    "kimi-k2.7-code": _per_million(0.60, 0.10, 0.60, 3.50),
    "kimi-k2.6": _per_million(0.60, 0.10, 0.60, 3.00),
    "qwen3.8-max": _per_million(2.00, 0.25, 2.50, 6.00),
    "qwen3.8-flash": _per_million(0.15, 0.016, 0.20, 0.47),
    "glm-5.3": _per_million(1.40, 0.26, 1.40, 4.40),
    "glm-5": _per_million(1.00, 0.20, 1.00, 3.20),
    "glm-4.7": _per_million(0.60, 0.11, 0.60, 2.20),
    "minimax-m3": {**_per_million(0.30, 0.06, 0.30, 1.20), "long": _per_million(0.60, 0.12, 0.60, 2.40),
                   "long_above": 512_000},
    "minimax-m3.1-flash": _per_million(0.15, 0.015, 0.15, 0.60),
    "mistral-large-4": _per_million(0.70, 0.07, 0.70, 2.10),
    "gpt-oss-120b": _per_million(0.15, 0.075, 0.15, 0.60),
    "grok-4.7": {**_per_million(2.00, 0.50, 2.00, 6.00), "long": _per_million(4.00, 1.00, 4.00, 12.00),
                 "long_above": 200_000},
    "grok-4": _per_million(3.00, 0.75, 3.00, 15.00),
}


def cached_pricing(model: str) -> dict[str, Any] | None:
    """Per-token pricing from models.json (populated by `freehand models --sync`), when not in PRICING."""
    try:
        data = json.loads((_auth.home() / "models.json").read_text(encoding="utf-8"))
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, dict):
            return None
        bm = base_model(model)
        for key in (model, bm, bm.lower()):
            entry = models.get(key)
            if isinstance(entry, dict) and isinstance(entry.get("pricing"), dict):
                return entry["pricing"]
    except (OSError, ValueError):
        pass
    return None


def base_model(model: Any) -> str:
    """The model's own name without a gateway or provider prefix, for the built-in tables: gw-gpt-6-astra ->
    gpt-6-astra, deepseek/deepseek-reasoner -> deepseek-reasoner, my-gateway-claude-opus-5-5 -> claude-opus-5-5."""
    name = str(model or "").split("@", 1)[0]
    slug = name.rsplit("/", 1)[-1].split(":", 1)[0]
    low = slug.lower()
    if low in PRICING:
        return low
    for fam in ("claude-", "gemini-", "deepseek-", "kimi-", "qwen", "glm-", "minimax-", "grok-"):
        i = low.find(fam)
        if i >= 0:
            return low[i:]
    return max((k for k in PRICING if low.endswith("-" + k)), key=len, default=slug)
