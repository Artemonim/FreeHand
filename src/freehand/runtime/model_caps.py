"""Normalize model discovery and read capabilities for one protocol and endpoint, including in Harbor."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

if __package__:
    from . import auth
else:
    import auth


LEVELS = ("none", "low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORTS = ("low", "medium", "high", "xhigh", "max")
THINKING_TYPES = ("only", "toggle", "none")


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def valid_limit(value: Any) -> int | None:
    return value if type(value) is int and 0 < value <= 100_000_000 else None


def _modalities(value: Any) -> list[str] | None:
    if isinstance(value, list) and value and all(isinstance(m, str) and m for m in value):
        return sorted(set(value))
    return None


def _levels(value: Any) -> list[str] | None:
    if isinstance(value, str):
        value = value.split()
        if not value:
            return None
    if not isinstance(value, list):
        return None
    # * An explicit empty list forbids adjustment. Unrecognized levels leave room for a catalog fallback.
    known = list(dict.fromkeys(level for level in value if level in LEVELS))
    return known if known or not value else None


def _option_levels(options: Any) -> list[str] | None:
    if not isinstance(options, list):
        return None
    values: list[Any] = []
    known = not options
    toggle = False
    for option in options:
        option = _mapping(option)
        if option.get("type") == "effort" and isinstance(option.get("values"), list):
            known = True
            values.extend(option["values"])
        elif option.get("type") == "toggle":
            known = toggle = True
            values.append("none")
    if toggle and not any(level in DEFAULT_EFFORTS for level in values):
        # * The picker represents a simple on/off switch as none/high.
        values.append("high")
    return _levels(values) if known else None


def clean(entry: Any) -> dict[str, Any]:
    """Validate only canonical cache fields and return independent lists."""
    value = _mapping(entry)
    result: dict[str, Any] = {}
    if window := valid_limit(value.get("context_window")):
        result["context_window"] = window
    if inputs := _modalities(value.get("input_modalities")):
        result["input_modalities"] = inputs
    if type(value.get("reasoning")) is bool:
        result["reasoning"] = value["reasoning"]
    thinking = value.get("thinking_type", value.get("thinking_mode"))
    if thinking in THINKING_TYPES:
        result["thinking_type"] = thinking
    levels = _levels(value.get("reasoning_efforts"))
    if levels is not None:
        if thinking == "only":
            levels = [level for level in levels if level != "none"]
        result["reasoning_efforts"] = levels
    default = value.get("default_effort")
    if default in LEVELS and (levels is None or default in levels) and not (thinking == "only" and default == "none"):
        result["default_effort"] = default
    return result


def _reasoning(raw: dict[str, Any]) -> dict[str, Any]:
    reasoning = _mapping(raw.get("reasoning"))
    effort = _mapping(reasoning.get("effort"))
    think = _mapping(raw.get("think_efforts"))
    kinds = (raw.get("thinking_type"), raw.get("thinking_mode"), raw.get("supports_thinking_type"),
             reasoning.get("type"))
    thinking = next((kind for kind in kinds if kind in THINKING_TYPES), None)
    if thinking is None and raw.get("supports_reasoning") is False:
        thinking = "none"

    levels = None
    for candidate in (raw.get("reasoning_efforts"), effort.get("valid"),
                      effort.get("valid_efforts"), think.get("valid_efforts")):
        levels = _levels(candidate)
        if levels is not None:
            break
    if levels is None:
        levels = _option_levels(raw.get("reasoning_options"))
    defaults = (raw.get("default_effort"), effort.get("default"),
                effort.get("default_effort"), think.get("default_effort"))
    default = next((level for level in defaults if level in LEVELS), None)

    # * An OpenRouter parameter indicates support without enumerating the levels accepted by this model.
    flags = (raw.get("supports_reasoning"), raw.get("reasoning"))
    supported = next((flag for flag in flags if type(flag) is bool), None)
    if supported is None:
        params = raw.get("supported_parameters")
        published = {p for p in params if isinstance(p, str) and p.strip()} if isinstance(params, list) else set()
        if (thinking in ("only", "toggle") or levels or effort
                or published.intersection(("reasoning", "include_reasoning", "reasoning_effort"))):
            supported = True
        elif thinking == "none" or published:
            supported = False
    return {"reasoning": supported, "thinking_type": thinking, "reasoning_efforts": levels, "default_effort": default}


def extract(raw: Any) -> dict[str, Any]:
    """Accept both discovery formats without persisting provider payloads or aliases."""
    item = _mapping(raw)
    window = (valid_limit(item.get("context_window")) or valid_limit(item.get("context_length"))
              or valid_limit(_mapping(item.get("limit")).get("context")) or valid_limit(item.get("max_model_len"))
              or valid_limit(item.get("input_token_limit"))
              or valid_limit(_mapping(item.get("top_provider")).get("context_length")))
    inputs = (_modalities(item.get("input_modalities")) or _modalities(_mapping(item.get("modalities")).get("input"))
              or _modalities(_mapping(item.get("architecture")).get("input_modalities")))
    return clean({"context_window": window, "input_modalities": inputs, **_reasoning(item)})


def source_key(provider: str | None, api_base: str | None) -> str:
    """Use route identity without importing providers while they initialize."""
    if __package__:
        from . import routes
    else:
        import routes
    base = routes.normalized_api_base(api_base)
    return f"{provider}|{base}" if isinstance(provider, str) and provider and base else ""


def source_models(sources: Any, key: str) -> dict[str, Any]:
    source = _mapping(_mapping(sources).get(key)) if key else {}
    return _mapping(source.get("models"))


@lru_cache(maxsize=1)
def _read_sources(path: Path, stamp: tuple[int, int, int]) -> dict[str, Any]:
    """An atomic replacement can preserve the old file's size and modification time."""
    cache = json.loads(path.read_text(encoding="utf-8"))
    return _mapping(_mapping(cache).get("sources"))


def _models(provider: str | None, api_base: str | None) -> dict[str, Any]:
    key = source_key(provider, api_base)
    if not key:
        return {}
    try:
        path = (auth.home_path() / "models.json").absolute()
        stat = path.stat()
        return source_models(_read_sources(path, (stat.st_mtime_ns, stat.st_size, stat.st_ino)), key)
    except (OSError, ValueError, RecursionError):
        return {}


def lookup(provider: str | None, api_base: str | None, model: str) -> dict[str, Any]:
    """Read only this endpoint's discovery entry for the exact model ID."""
    return clean(_models(provider, api_base).get(model)) if isinstance(model, str) and model else {}


def has_model(provider: str | None, api_base: str | None, model: str) -> bool:
    """An ID-only listing confirms availability even when it carries no usable metadata."""
    return isinstance(model, str) and bool(model) and model in _models(provider, api_base)
