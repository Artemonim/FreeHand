"""Profile schema and lookup for a resolved model route."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

try:
    from . import providers
except ImportError:
    import providers

TTL_FIELDS = ("manual_ttl_s", "measured_ttl_s", "min_ttl_s", "max_ttl_s", "keepalive_max_tokens")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
PROFILE_FIELDS = {*TTL_FIELDS, "sliding", "keepalive_effort", "keepalive_effort_level", "avg_latency_s", "measured_at",
                  "instances_summary"}


@dataclass(frozen=True)
class KeepAliveOptions:
    auto_tools: bool = True
    min_context_tokens: int = 30_000
    ping_interval_ratio: float = 0.8
    idle_cost_ratio: float = 0.8
    idle_max_duration_s: int | None = 1800
    idle_max_pings: int = 6

    def public(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def parse(cls, data: Any) -> KeepAliveOptions:
        if not isinstance(data, dict) or data.keys() - cls.__dataclass_fields__.keys():
            raise ValueError("prompt_cache.keepalive must be an object with known fields")
        if "auto_tools" in data and type(data["auto_tools"]) is not bool:
            raise ValueError("prompt_cache.keepalive.auto_tools must be boolean")
        for key in ("min_context_tokens", "idle_max_duration_s", "idle_max_pings"):
            if key not in data or (key == "idle_max_duration_s" and data[key] is None):
                continue
            if type(data[key]) is not int or not 0 < data[key] <= 2**31 - 1:
                raise ValueError(f"prompt_cache.keepalive.{key} must be a positive integer")
        for key in ("ping_interval_ratio", "idle_cost_ratio"):
            if key in data and (amount(data[key]) is None or not 0 < data[key] <= 0.8):
                raise ValueError(f"prompt_cache.keepalive.{key} must be greater than zero and at most 0.8")
        return cls(**data)


def amount(value: Any) -> float | None:
    return providers.usd_amount(value)


def valid_key(key: Any) -> bool:
    return (isinstance(key, str) and 0 < len(key) <= 512 and key == key.strip()
            and key.isprintable() and all(not 0xd800 <= ord(char) <= 0xdfff for char in key))


def validate_profile(profile: Any) -> None:
    if not isinstance(profile, dict) or profile.keys() - PROFILE_FIELDS:
        raise ValueError("prompt_cache profiles must be objects with known fields")
    for key in TTL_FIELDS:
        value = profile.get(key)
        if value is not None and (type(value) is not int or not 0 < value <= 2**53 - 1):
            raise ValueError(f"prompt_cache.{key} must be a positive integer or null")
    lo, mid, hi = (profile.get(key) for key in ("min_ttl_s", "measured_ttl_s", "max_ttl_s"))
    bounds = [value for value in (lo, mid, hi) if value is not None]
    if bounds != sorted(bounds):
        raise ValueError("prompt_cache TTL bounds must contain the measured TTL in increasing order")
    if profile.get("sliding") is not None and type(profile["sliding"]) is not bool:
        raise ValueError("prompt_cache.sliding must be boolean or null")
    if profile.get("keepalive_effort") not in (None, "minimal", "none", "same"):
        raise ValueError("prompt_cache.keepalive_effort must be minimal, none, same or null")
    if profile.get("keepalive_effort_level") not in (None, *EFFORT_LEVELS):
        raise ValueError("prompt_cache.keepalive_effort_level must be a supported reasoning level or null")
    if profile.get("avg_latency_s") is not None and amount(profile["avg_latency_s"]) is None:
        raise ValueError("prompt_cache.avg_latency_s must be a finite non-negative number or null")
    measured_at = profile.get("measured_at")
    if measured_at is not None:
        try:
            if not isinstance(measured_at, str) or "T" not in measured_at:
                raise ValueError
            timestamp = measured_at[:-1] + "+00:00" if measured_at.endswith("Z") else measured_at
            datetime.fromisoformat(timestamp)
        except ValueError:
            raise ValueError("prompt_cache.measured_at must be an ISO 8601 timestamp or null") from None
    summary = profile.get("instances_summary", [])
    if not isinstance(summary, list) or any(not isinstance(item, dict) for item in summary):
        raise ValueError("prompt_cache.instances_summary must be a list of objects")
    try:
        json.dumps(summary, allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        raise ValueError("prompt_cache.instances_summary must contain finite JSON values") from None


def profiles(block: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(block, dict) or block.keys() - {"profiles", "keepalive"}:
        raise ValueError("prompt_cache must be an object containing profiles or keepalive options")
    KeepAliveOptions.parse(block.get("keepalive", {}))
    values = block.get("profiles", {})
    if not isinstance(values, dict) or any(not valid_key(key) for key in values):
        raise ValueError("prompt_cache.profiles must be keyed by model or route")
    for profile in values.values():
        validate_profile(profile)
    return values


def route_key(config: dict[str, Any]) -> str:
    """The same resolved route has the same key before and after a connection is activated."""
    provider = providers.get(config.get("provider"))
    model = config["model"]
    gateway = config.get("gateway") or {}
    extra = config.get("request_extra")
    extra = extra if isinstance(extra, dict) else {}
    base = str(config.get("api_base") or provider.api_base).rstrip("/")
    mode = config.get("auth") or "auto"
    if mode == "auto" and (provider.name != providers.RESPONSES or base != provider.api_base.rstrip("/")):
        mode = "api_key"
    route = extra.get("route")
    if provider.name == providers.RESPONSES:
        tier = config.get("service_tier")
        if isinstance(tier, str) and tier:
            route = (route, tier)
    elif provider.name == providers.CHAT and urlsplit(base).hostname == "openrouter.ai":
        tier = extra.get("service_tier")
        if tier in ("default", "flex", "priority", "fast", "ultrafast"):
            # * Keep persisted OpenRouter tier keys and leave the request's spelling intact.
            route = (route, "priority" if tier == "fast" else tier)
    identity = (provider.name, base, mode, config.get("api_key_env") or provider.api_key_env,
                str(gateway.get("api_base") or "").rstrip("/"), providers.deployment(model, config.get("accounts")),
                extra.get("provider"), route)
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=True).encode("ascii")).hexdigest()
    return f"route:{digest}:{model}"


def effective_ttl(profile: dict[str, Any]) -> int | None:
    return profile.get("manual_ttl_s") or profile.get("min_ttl_s") or profile.get("measured_ttl_s")


def keepalive_effort(profile: dict[str, Any], config: dict[str, Any], catalog_path: Path | None) -> str:
    category = profile.get("keepalive_effort") or "same"
    if category != "minimal":
        return category
    measured = profile.get("keepalive_effort_level")
    if measured in EFFORT_LEVELS:
        return measured

    try:
        catalog = json.loads(catalog_path.read_text(encoding="utf-8")) if catalog_path is not None else {}
    except (OSError, ValueError, RecursionError):
        catalog = {}
    tables = catalog.get("efforts") if isinstance(catalog, dict) else None
    model, base = config["model"], config.get("api_base")
    try:
        # * Installed sessions use the same offline route lookup as the probe.
        from .. import modelmetadata
    except ImportError:
        # * A copied runtime can still use exact host/model metadata from its local catalog.
        host = urlsplit(str(base or "")).hostname
        scoped = tables.get(host) if isinstance(tables, dict) else None
        saved = scoped.get(model) if isinstance(scoped, dict) else None
        levels = saved.split() if isinstance(saved, str) else None
    else:
        levels = modelmetadata.efforts([modelmetadata.clean_efforts(tables), modelmetadata.bundled_efforts()],
                                        base, model)
    if levels is None and providers.get(config.get("provider")).name == providers.ANTHROPIC:
        return "low"
    return next((level for level in levels or () if level in EFFORT_LEVELS), "same")


def resolve_profile(block: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """An exact route profile overrides an explicitly configured model-wide default."""
    values = block.get("profiles", {})
    default = values.get(config["model"], {})
    exact = values.get(route_key(config))
    if exact is None:
        return dict(default)
    return {"manual_ttl_s": default.get("manual_ttl_s"), **exact}
