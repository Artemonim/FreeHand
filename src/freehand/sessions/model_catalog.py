"""Model catalog, models.json cache and context-window lookups for settings and sessions.

The freehand.session facade keeps the historical names as aliases. The module reads and writes models.json
under the shared settings lock and uses the runtime model tables for pricing and model-name normalization.
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
from datetime import date
from typing import Any

from freehand import modelmetadata
from freehand.runtime import auth, model_caps, prompt_cache, providers, routes
from freehand.runtime.model_pricing import base_model
from freehand.sessions import settings as _settings
from freehand.sessions import store as _store

DEFAULT_CATALOG_URL = "https://models.dev/api.json"
MODELS_TTL_S = 24 * 3600
MODEL_DATE_SUFFIX = re.compile(r"-(?:[0-9]{4}|[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})\Z")
# * Context windows reported by GET /v1/models on the ChatGPT plan, 2026-10-11; the cache in models.json is preferred.
CONTEXT_WINDOWS = {"gpt-6.2-astra": 1050000, "gpt-6.2-sol": 1050000, "gpt-6.1-terra": 1050000,
                   "gpt-6.1-sol": 500000, "gpt-6-astra": 272000, "gpt-6-sol": 272000, "gpt-6-luna": 272000,
                   "gpt-5.6-sol": 272000, "gpt-5.6-terra": 272000, "gpt-5.6-luna": 272000,
                   # * Anthropic documented model context windows, 2026-11
                   "claude-fable-5-2": 1000000, "claude-fable-5-1": 1000000, "claude-fable-5": 1000000,
                   "claude-opus-5-5": 1000000,
                   "claude-opus-5": 1000000, "claude-opus-4-8": 1000000, "claude-opus-4-7": 1000000,
                   "claude-opus-4-6": 1000000, "claude-sonnet-4-6": 1000000, "claude-sonnet-5-5": 1000000,
                   "claude-sonnet-5": 1000000, "claude-haiku-5-5": 1000000, "claude-haiku-4-5": 200000,
                   "claude-sonnet-4-5": 200000, "claude-opus-4-5": 200000,
                   # * Mainstream third-party models when GET /models omits a context window.
                   "gemini-4-neon": 1048576, "gemini-4-hydrogen": 1048576, "gemini-4-carbon": 1048576,
                   "gemini-4-argon": 1048576, "gemini-3.8-flash": 1048576, "gemini-3.1-pro-preview": 1048576,
                   "gemini-2.5-pro": 1048576, "gemini-2.5-flash": 1048576,
                   "deepseek-v4-pro": 1048576, "deepseek-v4.1-flash": 1048576, "deepseek-v4-flash": 1048576,
                   "deepseek-chat": 128000, "deepseek-reasoner": 128000,
                   "kimi-k3.1-pro": 1048576, "kimi-k3": 1048576, "kimi-k2.7-code": 262144, "kimi-k2.6": 262144,
                   "qwen4-max": 1000000, "qwen3.8-max": 1000000, "qwen3.8-flash": 1000000,
                   "glm-5.3": 1048576, "glm-5.3-flash": 1048576, "glm-5": 200000, "glm-4.7": 200000,
                   "MiniMax-M3": 1000000, "MiniMax-M3.1-Flash": 1048576, "minimax-m3": 1000000,
                   "minimax-m3.1-flash": 1048576, "mistral-large-4": 1048576, "mistral-large-4-0": 1048576,
                   "devstral-2512": 262144, "gpt-oss-120b": 131072,
                   "grok-4.7": 500000, "grok-4.6": 500000, "grok-4.5": 500000, "grok-4": 256000}


def models_cache() -> dict[str, Any]:
    try:
        data = json.loads((auth.home_path() / "models.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


_normalized_api_base = routes.normalized_api_base
_model_source_key = modelmetadata.scoped_source_key
_valid_context_window = model_caps.valid_limit


def same_endpoint(left: dict, right: dict) -> bool:
    """Compare protocol and normalized address, including the provider's implicit endpoint."""
    provider = left.get("provider") or providers.RESPONSES
    if provider != (right.get("provider") or providers.RESPONSES):
        return False
    if left.get("api_base") == right.get("api_base"):
        return True
    source = _model_source_key(provider, left.get("api_base"))
    return bool(source) and source == _model_source_key(provider, right.get("api_base"))


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _discovered_models(data: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    if isinstance(data.get("models"), list):
        items, id_field, names = data["models"], "slug", ("display_name", "name")
    elif isinstance(data.get("data"), list):
        items, id_field, names = data["data"], "id", ("name", "display_name")
    else:
        raise ValueError("Expected a model list.")
    models = []
    for item in items:
        if not isinstance(item, dict):
            continue
        slug = item.get(id_field)
        if not isinstance(slug, str) or not slug:
            continue
        model = {"slug": slug, **model_caps.extract(item)}
        if id_field == "id":
            # * Callers of the data format can index both fields even when the server only supplies an ID.
            model["display_name"] = None
            model.setdefault("context_window", None)
        for field in names:
            if isinstance(item.get(field), str) and item[field]:
                model["display_name"] = item[field]
                break
        if id_field == "slug" and isinstance(item.get("visibility"), str):
            model["visibility"] = item["visibility"]
        fields = {k: model[k] for k in ("display_name", "context_window", "visibility") if model.get(k) is not None}
        # * Only the legacy models format publishes top-level modalities to the shared catalog.
        if id_field == "slug" and "input_modalities" in item:
            fields.update(model_caps.clean({"input_modalities": item["input_modalities"]}))
        models.append((model, fields))
    return models


def _merge_discovery(previous: dict[str, Any], model: dict[str, Any]) -> dict[str, Any]:
    """Retain partial discoveries, but discard stale controls when the server rules them out."""
    merged = {**previous, **{k: v for k, v in model.items() if v is not None}}
    supported = model.get("reasoning")
    was_disabled = previous.get("thinking_type") == "none"
    if "thinking_type" not in model and (supported is False or (supported is True and was_disabled)):
        merged.pop("thinking_type", None)
    if (supported is False or model.get("thinking_type") == "none") and "reasoning_efforts" not in model:
        merged.pop("reasoning_efforts", None)
        merged.pop("default_effort", None)
    elif model.get("reasoning_efforts") == [] and "default_effort" not in model:
        merged.pop("default_effort", None)
    labels = {k: merged[k] for k in ("display_name", "visibility") if isinstance(merged.get(k), str)}
    return {**labels, **model_caps.clean(merged)}


def refresh_models(token: str | None, api_base: str, provider: str = providers.RESPONSES,
                   timeout: float = 60) -> list[dict[str, Any]]:
    """Cache discovery capabilities by protocol and endpoint in $FREEHAND_HOME/models.json."""
    data = _mapping(auth.get_json(f"{api_base.rstrip('/')}/models", token, timeout=timeout))
    discovered = _discovered_models(data)
    key = _model_source_key(provider, api_base)
    with _settings.settings_lock():
        cache = models_cache()
        known = _mapping(cache.get("models"))
        sources = _mapping(cache.get("sources"))
        source = _mapping(sources.get(key))
        scoped = _mapping(source.get("models"))
        # * Merge independently so a partial reply never imports another service's limits into this source.
        for m, fields in discovered:
            slug = m["slug"]
            scoped[slug] = _merge_discovery(_mapping(scoped.get(slug)), m)
            prev = _mapping(known.get(slug))
            # * Preserve a neutral catalog window for services without their own discovery data.
            if not key or (prev.get("context_window") is not None and prev.get("context_window_source") is None):
                fields.pop("context_window", None)
            elif "context_window" in fields:
                fields["context_window_source"] = key
            known[slug] = {**prev, **fields}
        now = time.time()
        cache.update(fetched=now, models=known)
        if key:
            sources[key] = {**source, "fetched": now, "models": scoped}
            cache["sources"] = sources
        _store.atomic_write_json(auth.home() / "models.json", cache)
    return [model for model, _ in discovered]


def sync_catalog(url: str | None = None, timeout: float = 15.0) -> int:
    """Sync model context windows and per-token pricing from an external JSON catalog (default: models.dev/api.json)
    into models.json, including output limits and capabilities. Returns the number of updated model entries;
    returns 0 if catalog sync is disabled."""
    settings = _settings.load_settings()
    target = url if url is not None else settings.get("model_catalog_url", DEFAULT_CATALOG_URL)
    if not target:
        return 0
    raw = auth.get_json(str(target), timeout=timeout)
    if not isinstance(raw, dict):
        return 0
    updates: dict[str, dict[str, Any]] = modelmetadata.build(raw)
    efforts = modelmetadata.build_efforts(raw)
    scoped_prices: dict[str, dict[str, Any]] = {}
    for source, prov in raw.items():
        models = prov.get("models") if isinstance(prov, dict) else None
        if not isinstance(models, dict):
            continue
        api = prov.get("api")
        host = urllib.parse.urlsplit(api).hostname if isinstance(api, str) else None
        for slug, info in models.items():
            if not isinstance(info, dict):
                continue
            entry: dict[str, Any] = {}
            if info.get("name"):
                entry["display_name"] = str(info["name"])
            cost = info.get("cost") if isinstance(info.get("cost"), dict) else None
            if cost and isinstance(cost.get("input"), (int, float)) and isinstance(cost.get("output"), (int, float)):
                inp = float(cost["input"]) / 1e6
                out = float(cost["output"]) / 1e6
                cr = float(cost.get("cache_read") if isinstance(cost.get("cache_read"), (int, float)) else 0.0) / 1e6
                cw_raw = cost.get("cache_write")
                cw = float(cw_raw) / 1e6 if isinstance(cw_raw, (int, float)) else inp
                entry["pricing"] = {"input": inp, "cached_input": cr, "cache_write": cw, "output": out}
                # * Bare aliases in the general cost table can point to a different billing service.
                if all(prompt_cache.amount(cost.get(key)) is not None for key in ("input", "output")):
                    scoped = {"input": inp, "output": out}
                    if prompt_cache.amount(cost.get("cache_read")) is not None:
                        scoped["cached_input"] = cr
                    if prompt_cache.amount(cw_raw) is not None:
                        scoped["cache_write"] = cw
                    scoped_prices.setdefault(host or source, {})[slug] = scoped
            if entry:
                for key in dict.fromkeys((str(slug), str(slug).rsplit("/", 1)[-1])):
                    updates.setdefault(key, {}).update(entry)
    if not updates:
        return 0
    with _settings.settings_lock():
        cache = models_cache()
        known = _mapping(cache.get("models"))
        for slug, entry in updates.items():
            known[slug] = {**_mapping(known.get(slug)), **entry}
            if "context_window" in entry:
                known[slug].pop("context_window_source", None)
        now = time.time()
        cache.update(fetched=now, catalog_synced=now, models=known, efforts=efforts or cache.get("efforts") or {},
                     prompt_cache_pricing=scoped_prices or cache.get("prompt_cache_pricing") or {})
        _store.atomic_write_json(auth.home() / "models.json", cache)
    return len(updates)


def models_stale() -> bool:
    return time.time() - float(models_cache().get("fetched") or 0) > MODELS_TTL_S


def _model_tables(cache: dict[str, Any] | None, provider: str | None, api_base: str | None,
                  sources: dict | None = None) -> tuple[dict, dict, str | None]:
    """The requested source and flat catalog. A caller with no scope sees the entire legacy table."""
    if cache is None:
        full = models_cache()
        cache = _mapping(full.get("models"))
        sources = full.get("sources")
    if not provider and not api_base:
        return {}, cache, None
    sources = _mapping(sources)
    key = _model_source_key(provider, api_base, sources)
    return model_caps.source_models(sources, key), cache, key


def _undated_model(model: str) -> str | None:
    """Only one complete calendar suffix may stand in for a dated model's base name."""
    if not isinstance(model, str):
        return None
    match = MODEL_DATE_SUFFIX.search(model)
    if not match:
        return None
    digits = match.group().replace("-", "")
    try:
        date(int(digits[:-4] or "2024"), int(digits[-4:-2]), int(digits[-2:]))
    except ValueError:
        return None
    return model[:match.start()]


def _context_window(model: str, scoped: dict, known: dict, source: str | None) -> int | None:
    if not isinstance(model, str):
        return None

    def lookup(name: str) -> int | None:
        bm = base_model(name)
        for table in (scoped, known):
            for slug in (name, bm):
                entry = _mapping(table.get(slug))
                if source is not None and entry.get("context_window_source") not in (None, source):
                    continue
                window = modelmetadata.clean(entry).get("context_window")
                if window:
                    return window
        return (CONTEXT_WINDOWS.get(name) or CONTEXT_WINDOWS.get(bm) or CONTEXT_WINDOWS.get(bm.lower())
                or modelmetadata.lookup(name).get("context_window") or modelmetadata.lookup(bm).get("context_window"))

    exact = lookup(model)
    if exact:
        return exact
    undated = _undated_model(model)
    return lookup(undated) if undated else None


def context_window(model: str, *, cache: dict[str, Any] | None = None, provider: str | None = None,
                   api_base: str | None = None) -> int | None:
    return _context_window(model, *_model_tables(cache, provider, api_base))


def model_metadata(model: str, *, cache: dict[str, Any] | None = None, provider: str | None = None,
                   api_base: str | None = None, sources: dict | None = None,
                   include_sourced: bool = True) -> dict[str, Any]:
    scoped, known, source = _model_tables(cache, provider, api_base, sources)
    if source is None and not include_sourced:
        source = ""
    metadata = modelmetadata.lookup(model) or modelmetadata.lookup(base_model(model))
    metadata.update(modelmetadata.clean(known.get(model)))
    metadata.update(modelmetadata.clean(scoped.get(model)))
    metadata["context_window"] = _context_window(model, scoped, known, source)
    return modelmetadata.clean(metadata)
