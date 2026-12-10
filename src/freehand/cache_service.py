"""Prompt cache route selection, provider requests and the service-owned probe job."""
from __future__ import annotations

import hashlib
import json
import re
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from freehand import connections, modelmetadata, session, ui
from freehand.runtime import cache_probe, prompt_cache, providers
from freehand.runtime.agent import DEFAULT_CONFIG, LONG_CONTEXT_ABOVE, PRICING, Agent, base_model, plan_signs

MAX_MODELS = 20
MAX_INSTANCES = 60
CHAT_EXTRAS = {"temperature", "top_p", "top_k", "min_p", "seed", "frequency_penalty", "presence_penalty", "stop"}
OPENROUTER_BASE = "https://openrouter.ai/api/v1"
OPENROUTER_TIMEOUT_S = 3
OPENROUTER_RATE_TTL_S = 60
OPENROUTER_MISS_TTL_S = 10
OPENROUTER_METADATA_LIMIT = 1024 * 1024
OPENROUTER_TIERS = (None, "default", "flex", "priority", "fast", "ultrafast")
OPENROUTER_PRICES = {"prompt", "completion", "input_cache_read", "input_cache_write", "input_cache_write_1h",
                     "internal_reasoning", "request"}
OPENROUTER_OTHER_PRICES = {"image", "image_token", "image_output", "audio", "audio_output", "input_audio_cache",
                           "web_search"}
OPENROUTER_PRICE_CONDITIONS = {"min_prompt_tokens", "utc_start", "utc_end", "utc_days"}
OPENROUTER_EXTRAS = {"provider", "route", "service_tier", "usage", "top_a", "repetition_penalty", "logit_bias",
                     "logprobs", "top_logprobs", "user", "verbosity"}
PROBE_MESSAGE = "Reply with one word: received."


class Conflict(ValueError):
    """A requested operation conflicts with the current job or available routes."""


class _NoMetadataRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # ! Do not forward the configured bearer token to a redirected URL.
        return None


def _open_metadata(request: Request, *, timeout: float) -> Any:
    return build_opener(_NoMetadataRedirect()).open(request, timeout=timeout)


def _openrouter(config: dict) -> bool:
    if config["provider"] != providers.CHAT:
        return False
    address = str(config.get("api_base") or "")
    base = urlsplit(address)
    return (base.scheme == "https" and base.netloc.lower() in ("openrouter.ai", "openrouter.ai:443")
            and base.path.rstrip("/") == "/api/v1" and "?" not in address and "#" not in address)


def _metadata_rate(value: Any) -> float | None:
    if type(value) not in (str, int, float):
        return None
    try:
        rate = providers.usd_amount(float(value))
    except (ValueError, OverflowError):
        return None
    return rate if rate is not None and rate <= 2**53 - 1 else None


def _endpoint_slug(value: str) -> str:
    slug = value.lower()
    return slug[:-len("/fast")] + "/priority" if slug.endswith("/fast") else slug


def _endpoint_rates(payload: Any, preferences: Any) -> cache_probe.Rates | None:
    data = payload.get("data") if isinstance(payload, dict) else None
    endpoints = data.get("endpoints") if isinstance(data, dict) else None
    if not isinstance(endpoints, list):
        return None
    only = preferences.get("only") if isinstance(preferences, dict) else None
    if not isinstance(only, list) or not all(isinstance(slug, str) and re.fullmatch(r"[\w/-]+", slug) for slug in only):
        only = []
    # * Prefix matches include tier and regional variants whose eligibility can depend on other settings.
    only = [_endpoint_slug(slug) for slug in only]
    maxima: dict[str, float] = {}
    allowed = OPENROUTER_PRICES | OPENROUTER_OTHER_PRICES
    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            return None
        tag = endpoint.get("tag")
        if only and isinstance(tag, str) and tag.strip():
            slug = _endpoint_slug(tag)
            if not any(slug == name or slug.startswith(name + "/") for name in only):
                continue
        supported = endpoint.get("supported_parameters")
        if supported is not None and (not isinstance(supported, list)
                                      or not any(cap in supported for cap in ("max_tokens", "max_completion_tokens"))):
            return None
        pricing = endpoint.get("pricing")
        if not isinstance(pricing, dict) or not {"prompt", "completion"} <= pricing.keys():
            return None
        overrides = pricing.get("overrides", [])
        if not isinstance(overrides, list) or pricing.keys() - (allowed | {"overrides", "discount"}):
            return None
        discount = pricing.get("discount")
        if discount is not None:
            discount = _metadata_rate(discount)
            if discount is None or discount > 1:
                return None
        rates: dict[str, float] = {}
        # * Tier fallback and conditional prices can apply after the estimate. Keep the maxima across the pool.
        for row in (pricing, *overrides):
            if not isinstance(row, dict):
                return None
            if row is not pricing and row.keys() - (allowed | OPENROUTER_PRICE_CONDITIONS):
                return None
            for key in OPENROUTER_PRICES & row.keys():
                rate = _metadata_rate(row[key])
                if rate is None:
                    return None
                rates[key] = max(rates.get(key, 0.), rate)
        for key in ("input_cache_read", "input_cache_write"):
            if key not in pricing:
                rates[key] = max(rates.get(key, 0.), rates["prompt"])
        for key, rate in rates.items():
            maxima[key] = max(maxima.get(key, 0.), rate)
    if not maxima:
        return None
    prompt = maxima["prompt"]
    return cache_probe.Rates(prompt, maxima.get("input_cache_read", prompt),
                             max(maxima.get("input_cache_write", prompt), maxima.get("input_cache_write_1h", 0.)),
                             max(maxima["completion"], maxima.get("internal_reasoning", 0.)),
                             maxima.get("request", 0.))


class ProbeRequest:
    """The small provider request interface, independent of any session Agent."""

    cache_probe = True
    user_agent = Agent.user_agent

    def __init__(self, route: cache_probe.Route, sample: cache_probe.Request, stop: threading.Event,
                 clock: cache_probe.Clock) -> None:
        self.clock, self.stop = clock, stop
        self.cfg = {**route.config, "max_output_tokens": sample.max_output_tokens, "reasoning_effort": sample.effort,
                    "stream": True, "mid_turn_steering": False, "prompt_cache_key": True}
        self.provider = providers.get(self.cfg["provider"])
        self.prompt = sample.prefix
        self.items = [self.provider.user([{"type": "input_text", "text": PROBE_MESSAGE}])]
        self.tools: list[dict] = []
        self.request_ends: list[int] = []
        self.meta = {"session_id": sample.instance_id}
        self.sent_at: float | None = None
        self.ttft_s: float | None = None
        self.stream_usage: dict[str, Any] | None = None

    def _check_cancel(self) -> None:
        # * Drain a sent request for billing. The queue stops immediately between requests.
        if self.sent_at is None and self.stop.is_set():
            raise InterruptedError

    def probe_sending(self) -> None:
        self._check_cancel()
        self.sent_at = self.clock.monotonic()

    def sending(self, *_: Any) -> None:
        pass

    def _on_stream(self, kind: str, data: dict[str, Any]) -> None:
        response = data.get("response")
        if isinstance(response, dict) and isinstance(response.get("usage"), dict):
            self.probe_usage(response["usage"])
        if (self.ttft_s is None and self.sent_at is not None and data.get("delta") and
                kind in ("response.output_text.delta", "response.reasoning_summary_text.delta",
                         "response.reasoning_text.delta")):
            self.ttft_s = max(0., self.clock.monotonic() - self.sent_at)

    def probe_usage(self, usage: dict[str, Any]) -> None:
        self.stream_usage = usage

    def send(self) -> cache_probe.Reply:
        try:
            self._check_cancel()
            token, kind = Agent.credentials(self)
            if kind == "chatgpt":
                return cache_probe.Reply(None, error="output_cap_unsupported")
            if kind == "none" and self.cfg.get("auth") not in ("none", "auto"):
                return cache_probe.Reply(None, error="credentials_unavailable")
            self._check_cancel()
            reply = self.provider.send(self, token, kind)
        except providers.HTTPStatusError as exc:
            return cache_probe.Reply(self.sent_at, self.stream_usage, self.ttft_s, http_status=exc.status)
        except InterruptedError:
            return cache_probe.Reply(self.sent_at, self.stream_usage, self.ttft_s, error="cancelled")
        except Exception:
            return cache_probe.Reply(self.sent_at, self.stream_usage, self.ttft_s, error="transport")
        usage = dict(reply["usage"]) if isinstance(reply.get("usage"), dict) else None
        if usage is not None and providers.usd_amount(usage.get("cost_usd")) is None:
            reported = providers.usd_amount(usage.get("cost"))
            if reported is not None:
                usage["cost_usd"] = reported
        error = None
        if reply.get("refusal"):
            error = "refused"
        elif reply.get("status") == "incomplete":
            reason = (reply.get("incomplete_details") or {}).get("reason")
            if reason not in ("length", "max_tokens", "max_output_tokens"):
                error = "incomplete"
        return cache_probe.Reply(self.sent_at, usage, self.ttft_s, error=error)


def _pricing(config: dict, cache: dict, model: str) -> dict:
    override = config.get("pricing_per_token")
    if isinstance(override, dict):
        return override
    if config.get("gateway") or config.get("service_tier") not in (None, "default"):
        return {}
    service = session.service_of(config["provider"], config["api_base"])
    host = urlsplit(config["api_base"]).hostname
    if not service or service in ("openrouter", "azure", "azure-claude", "bedrock", "bedrock-openai"):
        return {}
    name = base_model(model)
    direct = {"openai": ("gpt-",), "anthropic": ("claude-",), "gemini": ("gemini-",), "deepseek": ("deepseek-",),
              "kimi": ("kimi-",), "kimi-cn": ("kimi-",), "qwen": ("qwen",), "qwen-cn": ("qwen",),
              "zai": ("glm-",), "zhipu": ("glm-",), "minimax": ("minimax-",), "minimax-cn": ("minimax-",),
              "xai": ("grok-",)}
    builtin = PRICING.get(name, {}) if model.lower() == name and name.startswith(direct.get(service, ())) else {}
    tables = cache.get("prompt_cache_pricing")
    tables = tables if isinstance(tables, dict) else {}
    sources = [host, *(name for suffix, name in modelmetadata.HOST_PROVIDERS if host == suffix)]
    for source in sources:
        entries = tables.get(source)
        rated = entries.get(model) if isinstance(entries, dict) else None
        if not isinstance(rated, dict):
            continue
        rates = rated.copy()
        if "cache_write" not in rates:
            if "cache_write" in builtin:
                rates["cache_write"] = max(rates["input"], builtin["cache_write"])
            elif config["provider"] == providers.ANTHROPIC:
                continue
        if "long" in builtin and "long" not in rates:
            # * A flat catalog price cannot replace a long-context tariff and its billing threshold.
            rates.update(long=builtin["long"], long_above=builtin.get("long_above", LONG_CONTEXT_ABOVE))
        return rates
    return builtin


def _reduced_effort(config: dict, efforts: list[str]) -> str | None:
    effort, provider = config.get("reasoning_effort"), config["provider"]
    if not efforts or effort in (None, "none", "off", "minimal") or effort not in efforts:
        return None
    lowest = efforts[0]
    if lowest == effort:
        return None
    if provider == providers.ANTHROPIC and providers.claude_name(config["model"]).startswith(
            providers.NO_ADAPTIVE_THINKING):
        return None
    if provider == providers.CHAT:
        host, _, slug = providers._chat_target(config.get("api_base"), config["model"])
        if providers._chat_effort(effort, host, slug) == providers._chat_effort(lowest, host, slug):
            return None
    return lowest


def _route(cid: str, label: str, config: dict, model: str, cache: dict, effort_tables: list[dict]
           ) -> cache_probe.Route:
    limits = ("context_window", "max_output_tokens", "reasoning_effort", "request_extra", "service_tier")
    cfg = {"reasoning_effort": DEFAULT_CONFIG["reasoning_effort"], **config, "model": model}
    if cfg.get("gateway"):
        cfg.update(session.gateway_route(model, cfg["gateway"]))
    cfg.setdefault("model_defaults", {key: cfg.get(key) for key in limits})
    cfg.update(session.model_changes(cfg, model, models=cache.get("models") or {}, effort_tables=effort_tables))
    efforts = session.model_efforts(cfg, tables=effort_tables)
    cfg["reasoning_effort"] = session.fit_effort(cfg.get("reasoning_effort"), efforts)
    if model != config.get("model"):
        cfg.pop("pricing_per_token", None)
    limitation = None
    extra = cfg.get("request_extra") or {}
    openrouter = _openrouter(cfg)
    tier = extra.get("service_tier") if openrouter and isinstance(extra, dict) else None
    key = prompt_cache.route_key(cfg)
    if cfg["provider"] == providers.COPILOT or plan_signs(cfg):
        limitation = "output_cap_unsupported"
    elif not cfg.get("api_base"):
        limitation = "endpoint_unavailable"
    elif cfg["provider"] == providers.CHAT:
        allowed = CHAT_EXTRAS
        if openrouter:
            allowed = allowed | OPENROUTER_EXTRAS
        if not isinstance(extra, dict) or extra.keys() - allowed or tier not in OPENROUTER_TIERS:
            limitation = "custom_request_unsupported"
    rates = _pricing(cfg, cache, model) if not (limitation or openrouter) else {}
    long_above = rates.get("long_above", LONG_CONTEXT_ABOVE)
    if type(long_above) is not int or long_above < 0:
        long_above = LONG_CONTEXT_ABOVE
    # * Connection identity disambiguates choices, even when two saved connections describe the same route.
    fingerprint = (cid, key, cfg.get("reasoning_effort"), extra, cfg.get("service_tier"))
    choice = hashlib.sha256(json.dumps(fingerprint, sort_keys=True).encode("ascii")).hexdigest()
    return cache_probe.Route(choice, key, model, label, cfg, cfg.get("reasoning_effort"), _reduced_effort(cfg, efforts),
                             cache_probe.Rates.parse(rates), cache_probe.Rates.parse(rates.get("long")),
                             long_above, limitation)


class CacheService:
    def __init__(self, cwd: Path, *, clock: cache_probe.Clock | None = None,
                 transport: Callable[[cache_probe.Route, cache_probe.Request, threading.Event], cache_probe.Reply]
                 | None = None, metadata_opener: Callable[..., Any] | None = None) -> None:
        self.cwd = cwd
        self.clock = clock if clock is not None else cache_probe.Clock()
        self.transport = transport if transport is not None else self.send
        self.metadata_opener = metadata_opener if metadata_opener is not None else _open_metadata
        self.metadata_lock = threading.Lock()
        self.metadata: dict[tuple[str, bytes], tuple[float, Future[Any]]] = {}
        self.lock = threading.RLock()
        self.discovered: dict[str, tuple[str, list[str]]] = {}
        self.choices: dict[str, tuple[str, str]] = {}
        self.job: cache_probe.Job | None = None
        self.closed = False

    def send(self, route: cache_probe.Route, sample: cache_probe.Request, stop: threading.Event) -> cache_probe.Reply:
        return ProbeRequest(route, sample, stop, self.clock).send()

    def busy(self) -> bool:
        with self.lock:
            return self.job is not None and self.job.status in ("running", "cancelling")

    def close(self) -> None:
        with self.lock:
            self.closed = True
            if self.job is not None:
                self.job.cancel()

    def _picker(self, cid: str, settings: dict) -> dict:
        selected = settings
        if cid != settings["active_connection"]:
            selected = deepcopy(settings)
            connections.activate(selected, cid)
        cfg = session.new_config(self.cwd, interactive=True, settings=selected)
        if cid == settings["active_connection"] and "pricing_per_token" in selected:
            cfg["pricing_per_token"] = selected["pricing_per_token"]
        return cfg

    def _known(self, cid: str, cfg: dict, settings: dict) -> list[str]:
        saved = settings["connections"][cid].get("models")
        discovered = self.discovered.get(cid)
        known = saved if isinstance(saved, list) and saved else (
            discovered[1] if discovered and discovered[0] == ui.models_scope(cfg) else [])
        return list(dict.fromkeys(name for name in (cfg.get("model"), *known) if prompt_cache.valid_key(name)
                                  and len(name) <= 400))

    def catalog(self, discover: str | None = None) -> dict:
        settings = connections.materialize(session.read_settings())
        if discover is not None:
            if discover not in settings["connections"]:
                raise ValueError("Connection not found.")
            cfg = self._picker(discover, settings)
            scope = ui.models_scope(cfg)
            try:
                names = ui.offered_models(cfg)
            except Exception as exc:
                code, _ = connections.discovery_error(exc)
                raise Conflict(f"Model discovery failed ({code}).") from None
            with self.lock:
                self.discovered[discover] = (scope, names)
            settings = connections.materialize(session.read_settings())
        cache = session.models_cache()
        metadata = cache.get("models") or {}
        effort_tables = [modelmetadata.clean_efforts(cache.get("efforts")), modelmetadata.bundled_efforts()]
        groups = []
        with self.lock:
            choices = {}
            for cid, connection in settings["connections"].items():
                cfg = self._picker(cid, settings)
                models = []
                for model in self._known(cid, cfg, settings):
                    route = _route(cid, connection["name"], cfg, model, cache, effort_tables)
                    choices[route.id] = (cid, model)
                    entry = metadata.get(model)
                    name = entry.get("display_name") if isinstance(entry, dict) else None
                    models.append({**route.public(), "display_name": name if isinstance(name, str) else model})
                groups.append({"id": cid, "label": connection["name"], "models": models,
                               "saved": bool(connection.get("models"))})
            self.choices = choices
        block = settings.get("prompt_cache", {})
        return {"connections": groups, "profiles": block.get("profiles", {}),
                "keepalive": prompt_cache.KeepAliveOptions.parse(block.get("keepalive", {})).public(),
                "defaults": vars(cache_probe.Options()).copy(), "limits": {"max_start_s": cache_probe.MAX_START_S}}

    def _select(self, ids: Any) -> list[cache_probe.Route]:
        if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_MODELS
                or any(not isinstance(key, str) or len(key) != 64 for key in ids) or len(set(ids)) != len(ids)):
            raise ValueError(f"Choose 1 to {MAX_MODELS} distinct model routes.")
        settings = connections.materialize(session.read_settings())
        cache = session.models_cache()
        effort_tables = [modelmetadata.clean_efforts(cache.get("efforts")), modelmetadata.bundled_efforts()]
        routes = []
        pickers: dict[str, dict] = {}
        with self.lock:
            for key in ids:
                cid, model = self.choices.get(key, (None, None))
                if cid not in settings["connections"]:
                    raise Conflict("Refresh the available model routes.")
                if cid not in pickers:
                    pickers[cid] = self._picker(cid, settings)
                cfg = pickers[cid]
                if model not in self._known(cid, cfg, settings):
                    raise Conflict("The model is no longer offered by this connection.")
                route = _route(cid, settings["connections"][cid]["name"], cfg, model, cache, effort_tables)
                if route.id != key:
                    raise Conflict("The model route changed. Refresh the available model routes.")
                routes.append(route)
        if len({route.profile_key for route in routes}) != len(routes):
            raise ValueError("Select each resolved model route only once.")
        return routes

    def _prepare(self, data: dict) -> tuple[list[cache_probe.Route], cache_probe.Options]:
        options = cache_probe.Options.parse(data.get("options", {}))
        routes = self._select(data.get("route_ids"))
        if len(routes) * options.instances > MAX_INSTANCES:
            raise ValueError(f"A probe may have at most {MAX_INSTANCES} instances.")
        if len(routes) > 1 and any(_openrouter(route.config) and not route.limitation for route in routes):
            with ThreadPoolExecutor(max_workers=len(routes)) as pool:
                routes = list(pool.map(self._priced_route, routes))
        else:
            routes = [self._priced_route(route) for route in routes]
        return routes, options

    def _priced_route(self, route: cache_probe.Route) -> cache_probe.Route:
        if route.limitation or not _openrouter(route.config):
            return route
        cfg = route.config
        model = providers.deployment(route.model, cfg.get("accounts"))
        mode = cfg.get("auth") or "auto"
        if (mode not in ("auto", "api_key", "none") or model.lower().startswith("openrouter/")
                or not re.fullmatch(r"[\w][\w.-]*/[\w][\w.-]*(?::(?:free|nitro|floor))?", model, re.ASCII)):
            return route
        # * These routing variants share the base model's endpoint list.
        model = model.removesuffix(":nitro").removesuffix(":floor")
        try:
            token = None if mode == "none" else providers.api_key(cfg.get("api_key_env") or providers.Chat.api_key_env)
            digest = hashlib.sha256((token or "").encode("utf-8")).digest()
        except (TypeError, ValueError):
            return route
        key = (model, digest)
        with self.metadata_lock:
            now = self.clock.monotonic()
            self.metadata = {cached_key: entry for cached_key, entry in self.metadata.items() if entry[0] > now}
            prior = self.metadata.get(key)
            if prior is None:
                future = Future()
                self.metadata[key] = (float("inf"), future)
            else:
                _, future = prior
        if prior is None:
            payload = self._fetch_openrouter_metadata(model, token)
            future.set_result(payload)
            with self.metadata_lock:
                ttl = OPENROUTER_RATE_TTL_S if payload is not None else OPENROUTER_MISS_TTL_S
                self.metadata[key] = (self.clock.monotonic() + ttl, future)
        payload = future.result()
        rates = _endpoint_rates(payload, (cfg.get("request_extra") or {}).get("provider"))
        return replace(route, rates=rates, rate_source="openrouter_endpoint_rates")

    def _fetch_openrouter_metadata(self, model: str, token: str | None) -> Any:
        headers = {"Accept": "application/json", "User-Agent": Agent.user_agent}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            request = Request(f"{OPENROUTER_BASE}/models/{model}/endpoints", headers=headers)
            with self.metadata_opener(request, timeout=OPENROUTER_TIMEOUT_S) as response:
                body = response.read(OPENROUTER_METADATA_LIMIT + 1)
            if len(body) <= OPENROUTER_METADATA_LIMIT:
                return json.loads(body)
        except Exception:
            # ! The response and exception may contain credentials or routing details.
            return None
        return None

    def estimate(self, data: dict) -> dict:
        routes, options = self._prepare(data)
        return {"models": cache_probe.estimate(routes, options)}

    def start(self, data: dict) -> dict:
        routes, options = self._prepare(data)
        if options.budget_usd is not None and any(not route.rates and not route.limitation for route in routes):
            raise ValueError("A USD budget requires a known estimate for each supported route.")
        with self.lock:
            if self.closed or self.busy():
                raise Conflict("A prompt cache probe is already running or the server is shutting down.")
            job = cache_probe.Job(routes, options, self.clock, self.transport)
            self.job = job
            snapshot = job.snapshot()
            threading.Thread(target=job.run, name="freehand-cache-probe", daemon=True).start()
        return {"job": snapshot}

    def status(self) -> dict:
        with self.lock:
            return {"job": self.job.snapshot() if self.job else None}

    def _job(self, job_id: Any) -> cache_probe.Job:
        if self.job is None or self.job.id != job_id:
            raise Conflict("The prompt cache probe has changed.")
        return self.job

    def cancel(self, data: dict) -> dict:
        with self.lock:
            self._job(data.get("job_id")).cancel()
            return self.status()

    def apply(self, data: dict) -> dict:
        with self.lock:
            job = self._job(data.get("job_id"))
            snapshot = job.snapshot()
            profiles = snapshot["profiles"]
            if self.busy() or not profiles:
                raise Conflict("There are no probe results to apply.")
            # * A profile's instance identifies its measured route even when connections share a profile key.
            levels = {item.id: item.route.reduced_effort for items in job.instances.values() for item in items}
            for profile in profiles.values():
                category = profile["keepalive_effort"]
                instance = profile["instances_summary"][0]["id"]
                profile["keepalive_effort_level"] = levels[instance] if category == "minimal" else None
            return {"profiles": session.save_prompt_cache_profiles(profiles)}

    def manual(self, data: dict) -> dict:
        if "manual_ttl_s" not in data:
            raise ValueError("Supply manual_ttl_s, or null to clear it.")
        value = {"manual_ttl_s": data["manual_ttl_s"]}
        prompt_cache.validate_profile(value)
        if "route_id" in data:
            route, = self._select([data["route_id"]])
            return {"profiles": session.save_prompt_cache_profiles({route.profile_key: value})}
        key = data.get("profile_key")
        if not prompt_cache.valid_key(key):
            raise ValueError("Select a prompt cache profile.")
        return {"profiles": session.save_prompt_cache_profiles({key: value}, existing_only=True)}
