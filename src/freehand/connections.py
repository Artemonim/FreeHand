"""Named model connections and the lossless upgrade from flat provider settings."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import re
from typing import Any, Iterator
import uuid
import urllib.error

from freehand import session
from freehand.runtime import auth, legacy, providers, routes
from freehand.workbench import WorkbenchError, endpoint, require, validate_advanced

SCHEMA_VERSION = 1
MAX_PROFILES = 100


def config_of(settings: dict) -> dict:
    keys = (*session.CONNECTION_SETTINGS, *legacy.PROFILE_FIELDS)
    return {k: deepcopy(settings[k]) for k in keys if k in settings}


def label(config: dict) -> str:
    if legacy.unsupported(config):
        return "Legacy connection"
    name, base, env = identity(config)[:3]
    found = session.service_of(name, base)
    if found and env == identity(session.SERVICES[found])[2]:
        return session.SERVICES[found]["label"]
    return "Current connection"


def identity(config: dict) -> tuple:
    name = config.get("provider") or providers.RESPONSES
    if legacy.unsupported(config):
        return ("legacy", name, "", None, config)
    prov = providers.get(name)
    base = str(config.get("api_base") or prov.api_base).rstrip("/")
    mode = config.get("auth") or "auto"
    if mode == "auto" and (name != providers.RESPONSES or base != prov.api_base.rstrip("/")):
        mode = "api_key"
    return name, base, providers.key_env(config, prov) or "", mode


def _require_slot(profiles: dict) -> None:
    require(len(profiles) < MAX_PROFILES, f"At most {MAX_PROFILES} connections may be saved.")


def _check_route(config: dict, *, repair_kimi_auth: bool = False) -> None:
    # * Hand-edited settings can include more options than the Web editor supports.
    require(config.get("provider") is None or isinstance(config["provider"], str), "Invalid connection provider.")
    if legacy.unsupported(config):
        return
    check_auth = not (repair_kimi_auth and providers.kimi_coding(config))
    for key in ("api_base", "api_key_env", "auth", "model", "reasoning_effort", "service_tier"):
        if key == "auth" and not check_auth:
            continue
        require(config.get(key) is None or isinstance(config[key], str), f"Invalid connection {key}.")
    require((config.get("provider") or providers.RESPONSES) in providers.PROVIDERS, "Unknown provider.")
    if check_auth:
        require(config.get("auth") in (None, "auto", "chatgpt", "api_key", "none"), "Unknown authentication method.")
        if config.get("auth") == "chatgpt":
            require(providers.official_responses(config), providers.CHATGPT_ENDPOINT_ERROR)
    options = config.get("model_options")
    require(options is None or isinstance(options, dict) and all(isinstance(v, dict) for v in options.values()),
            "Invalid connection model options.")


def _flat_default(data: dict, flat: dict) -> str:
    # * Match the entire snapshot. In particular, JSON distinguishes booleans from numbers in request_extra.
    profiles = data["connections"]
    target = json.dumps(flat, sort_keys=True, allow_nan=False)
    matches = [key for key, profile in profiles.items()
               if json.dumps(profile["config"], sort_keys=True, allow_nan=False) == target]
    if matches:
        current = data.get("active_connection")
        return current if current in matches else matches[0]
    _require_slot(profiles)
    # * A migration must not reconnect an unavailable service destination to a different endpoint.
    reserved = [choice.get("connection_id") for choice in (data.get("title_model"), data.get("context_summarizer"))
                if isinstance(choice, dict)]
    cid = "current"
    index = 0
    while cid in profiles or cid in reserved:
        index += 1
        cid = f"current_{index}"
    profiles[cid] = {"name": label(flat), "config": flat}
    return cid


def materialize(settings: dict, *, repair_kimi_auth: bool = False) -> dict:
    """Resolve old and current files to the same private, nested representation without writing anything."""
    data = deepcopy(settings)
    version = data.setdefault("connections_version", SCHEMA_VERSION)
    require(type(version) is int and version == SCHEMA_VERSION, "Unsupported connections_version in config.json.")
    profiles = data.setdefault("connections", {})
    require(isinstance(profiles, dict) and len(profiles) <= MAX_PROFILES,
            f"Expected an object with at most {MAX_PROFILES} connections.")
    for key, profile in profiles.items():
        require(isinstance(key, str) and key and isinstance(profile, dict) and isinstance(profile.get("name"), str)
                and isinstance(profile.get("config"), dict),
                "Each saved connection needs an ID, a name and a configuration object.")
        _check_route(profile["config"], repair_kimi_auth=repair_kimi_auth)
    cid = data.get("active_connection")
    require(cid is None or isinstance(cid, str), "Invalid active_connection in config.json.")
    flat = {key: data.pop(key) for key in (*session.CONNECTION_SETTINGS, *legacy.PROFILE_FIELDS) if key in data}
    if flat or (not profiles and cid is None and "connections_version" not in settings):
        _check_route(flat, repair_kimi_auth=repair_kimi_auth)
        saved = profiles.get(cid, {}).get("config")
        flat_id = _flat_default(data, flat)
        # * A selected legacy profile takes precedence over a supported flat copy, even a partial one.
        keep_saved = not legacy.unsupported(settings) and isinstance(saved, dict) and legacy.unsupported(saved)
        data["active_connection"] = cid if keep_saved else flat_id
    require(data.get("active_connection") in profiles, "Choose an existing active_connection in config.json.")
    return data


def activate(data: dict, cid: str) -> None:
    require(cid in data["connections"], "Connection not found.", 404)
    require(not legacy.unsupported(data["connections"][cid]["config"]), legacy.WARNING)
    data["connections"][cid]["config"].setdefault("provider", providers.RESPONSES)
    data["active_connection"] = cid


def select_for_session(settings: dict, value: str) -> dict:
    """Prefer an exact ID to any display name. Activation stays private to this launch."""
    require(value.strip() and not value.startswith("-"), "Supply a connection ID or name with --connection.")
    profiles = settings["connections"]
    cid = value
    if cid not in profiles:
        matches = [key for key, profile in profiles.items() if profile["name"] == value]
        require(matches, "Unknown connection. Check the ID or name in Settings → Models.")
        require(len(matches) == 1, "Ambiguous connection name. Use the connection ID instead.")
        cid = matches[0]
    data = deepcopy(settings)
    activate(data, cid)
    return data


def check_session_route(config: dict, source: dict, overrides: dict) -> None:
    """Validate the effective request settings, including overrides, before adopting a route."""
    require(not legacy.unsupported(config), legacy.WARNING)
    _check_route(config)
    base = config.get("api_base")
    require(base, "This provider needs an API address. Set --api-base or choose a configured connection.")
    require(session._normalized_api_base(base) and not re.search(r"[\s\x00-\x1f\\@?#]", base),
            "Use an HTTP(S) API address without credentials, query parameters or fragments.")
    require((config.get("model") or "").strip(), "Choose a model with --model or set a connection default.")
    validate_advanced({key: config.get(key) for key in ("api_key_env", "request_extra", "context_window",
                                                        "max_output_tokens", "service_tier", "image_limits")})
    # * A built-in destination can implicitly select the very same variable that the address change cleared.
    key = config.get("api_key_env")
    if (key and "api_key_env" not in overrides and config.get("auth") in ("auto", "api_key")
            and not legacy.unsupported(source) and not session.same_endpoint(source, config)):
        old = source.get("api_key_env") or ""
        require((key.upper() != old.upper() if os.name == "nt" else key != old),
                "Changing the endpoint would reuse the previous key. Name the destination key with --api-key-env.")


def session_route(cwd: Path, current: dict, key: str, value: Any, *, scope: str | None = None,
                  pending_effort: str | None = None) -> dict:
    """Resolve a complete, private route once. Only an explicit connection pick reads the profile store."""
    from freehand import model_catalog

    if key == "route":
        require(isinstance(value, dict) and {"connection_id", "model"} <= value.keys()
                and not value.keys() - {"connection_id", "model", "reasoning_effort"},
                "Choose a connection, a model and optionally a reasoning effort.")
        require(isinstance(value["connection_id"], str), "Choose a saved connection.")
        pending_effort = None
    else:
        require(key in ("model", "reasoning_effort"), "Unknown route setting.")
        value = {key: value}
    if "model" in value:
        model = value["model"]
        require(isinstance(model, str) and model.isprintable() and 0 < len(model.strip()) <= 1000,
                "Choose a single-line model ID (1–1000 characters).")
        value = {**value, "model": model.strip()}
    if key == "route":
        data = session.read_settings()
        activate(data, value["connection_id"])
        cfg = session.new_config(cwd, interactive=True, settings=data, overrides={"model": value["model"]})
    else:
        cfg = deepcopy(routes.snapshot(current))
        if key == "model":
            cfg.update(session.model_changes(cfg, value["model"]), model=value["model"])
    require(scope is None or scope == model_catalog.models_scope(cfg),
            "The connection changed. Reopen the model picker and choose again.", 409)
    offered = session.model_efforts(cfg)
    if "reasoning_effort" in value:
        require(value["reasoning_effort"] in offered,
                f"{cfg['model']} takes the effort {model_catalog.efforts_text(offered)}." if offered
                else f"The reasoning effort of {cfg['model']} cannot be set.")
        cfg["reasoning_effort"] = value["reasoning_effort"]
    elif pending_effort is not None:
        cfg["reasoning_effort"] = session.fit_effort(pending_effort, offered)
        value["reasoning_effort"] = cfg["reasoning_effort"]
    session.apply_chat_overrides(cfg, value)
    check_session_route(cfg, cfg, value)
    if key == "route" or providers.kimi_coding(cfg):
        require(not session.credentials_problem(cfg)
                and (cfg.get("auth") != "api_key" or credential(cfg)["ready"]),
                "Check the selected connection, model and credentials in Settings → Models.")
    return routes.snapshot(cfg)


def session_picker(cwd: Path) -> dict:
    """Offer saved services to an open chat without sending profile settings or key references to the page."""
    from freehand import model_catalog

    data = session.read_settings()
    items = []
    for cid, profile in data["connections"].items():
        if legacy.unsupported(profile["config"]):
            continue
        cfg = session.new_config(cwd, interactive=True, settings={**data, "active_connection": cid})
        can_list = (bool(profile.get("models")) or cfg["provider"] == providers.CHAT
                    or cfg.get("auth") == "auto" and not providers.official_responses(cfg)
                    or credential(cfg)["ready"])
        items.append({"id": cid, "name": profile["name"], "models_scope": model_catalog.models_scope(cfg),
                      "current": cfg.get("model"), "can_list": can_list})
    return {"items": items}


def switch_provider(settings: dict, name: str, extra: dict, *, normalized: bool = False) -> tuple[dict, list[str]]:
    data = deepcopy(settings) if normalized else materialize(settings)
    current = session.active_profile(data)
    config = {"provider": name, **{k: v for k, v in extra.items() if v is not None}}
    check_route(config)
    changed = identity(config) != identity(current)
    dropped = [k for k in session.PROVIDER_SETTINGS if k in current and k not in extra] if changed else []
    found = next((cid for cid, p in data["connections"].items()
                  if identity(p["config"]) == identity(config)), None)
    if found:
        check_route(data["connections"][found]["config"])
        activate(data, found)
    else:
        _require_slot(data["connections"])
        cid = uuid.uuid4().hex[:12]
        data["connections"][cid] = {"name": label(config), "config": config}
        activate(data, cid)
    return data, dropped


def credential(config: dict) -> dict:
    if legacy.unsupported(config):
        return {"source": "", "variable": "", "ready": False, "saved": False}
    prov = providers.get(config.get("provider") or providers.RESPONSES)
    mode = config.get("auth") or "auto"
    env = providers.key_env(config, prov) or ""
    source = ""
    if providers.kimi_coding(config) and (config.get("auth") not in (None, "auto", "api_key") or not env):
        return {"source": "", "variable": env, "ready": False, "saved": False}
    store = auth.Store(auth.home_path())
    saved = bool(store.api_keys().get(env))
    if mode == "none":
        source = "none"
    else:
        from freehand.runtime.agent import plan_signs
        if plan_signs(config):
            source = "sign-in" if store.has_login() else ""
        elif os.environ.get(env):
            source = "environment"
        elif saved:
            source = "saved"
    return {"source": source, "variable": env, "ready": bool(source), "saved": saved}


def service_preset(name: str, spec: dict) -> dict:
    config = {k: v for k, v in spec.items() if k != "label"}
    return {"id": name, "name": spec["label"], "config": {**config, "auth": "api_key"}}


def _kimi_repair(config: dict) -> dict | None:
    if legacy.unsupported(config) or not providers.kimi_coding(config):
        return None
    changes = {}
    if (config.get("provider") or providers.RESPONSES) != providers.CHAT:
        changes["provider"] = providers.CHAT
    if config.get("auth") not in (None, "auto", "api_key"):
        changes["auth"] = "api_key"
    env = config.get("api_key_env")
    if isinstance(env, str) and env.upper() == "MOONSHOT_API_KEY":
        changes["api_key_env"] = providers.KIMI_ENV
    model = config.get("model")
    if not str(model or "").strip():
        changes["model"] = session.SERVICES["kimi-coding"]["model"]
    elif providers.kimi_model_problem(model, config.get("api_base")):
        match = re.fullmatch(r"kimi-(k\d.*)", str(model).rsplit("/", 1)[-1], re.I)
        changes["model"] = match[1] if match else session.SERVICES["kimi-coding"]["model"]
    if not changes:
        return None
    message = ", ".join(f"{key} {config.get(key) or '(unset)'} → {value}" for key, value in changes.items())
    return {"config": {**config_of(config), **changes}, "message": message}


def overview() -> dict:
    data = session.read_settings()
    presets = [service_preset(name, spec) for name, spec in session.SERVICES.items()]
    items = []
    for cid, p in data["connections"].items():
        config = p["config"]
        item = {"id": cid, "name": p["name"], "config": config_of(config), "credential": credential(config),
                "warning": legacy.WARNING if legacy.unsupported(config) else None,
                "default_model": session.DEFAULT_MODELS.get(config.get("provider") or providers.RESPONSES),
                "models": p.get("models") if isinstance(p.get("models"), list) else None}
        if repair := _kimi_repair(config):
            item["repair"] = repair
        items.append(item)
    presets[:0] = [
        {"id": "custom", "name": "Custom compatible service", "config": {"provider": providers.CHAT,
         "auth": "api_key"}},
        {"id": "chatgpt", "name": "ChatGPT sign-in", "config": {"provider": providers.RESPONSES,
         "auth": "chatgpt"}},
        {"id": "ollama", "name": "Ollama (local)", "config": {"provider": providers.CHAT,
         "api_base": "http://localhost:11434/v1", "auth": "none"}},
        {"id": "lmstudio", "name": "LM Studio (local)", "config": {"provider": providers.CHAT,
         "api_base": "http://localhost:1234/v1", "auth": "none"}},
    ]
    return {"active": data["active_connection"], "items": items, "presets": presets}


def _check_kimi_route(config: dict) -> None:
    if providers.kimi_coding(config):
        require((config.get("provider") or providers.RESPONSES) == providers.CHAT, "Kimi Coding uses Chat Completions.")
        require(config.get("auth") in (None, "auto", "api_key"),
                "Kimi Coding requires API-key authentication (auto or api_key).")
        require(str(config.get("api_key_env")).upper() != "MOONSHOT_API_KEY",
                f"Kimi Coding requires its own API key (use {providers.KIMI_ENV}, not MOONSHOT_API_KEY).")
        if problem := providers.kimi_model_problem(config.get("model"), config.get("api_base")):
            raise WorkbenchError(problem)


def check_route(config: Any) -> None:
    require(isinstance(config, dict), "Expected a connection configuration object.")
    _check_route(config)
    _check_kimi_route(config)


def validate(config: Any) -> dict:
    require(isinstance(config, dict) and set(config) <= set(session.CONNECTION_SETTINGS),
            "Unknown connection setting.")
    require(len(json.dumps(config)) <= 100_000, "Connection is too large.")
    validate_advanced(config)
    config = {k: deepcopy(v) for k, v in config.items() if v is not None}
    config.setdefault("provider", providers.RESPONSES)
    _check_kimi_route(config)
    _check_route(config)
    if config.get("api_base"):
        require("{" not in str(config["api_base"]), "Enter a complete service address.")
        config["api_base"] = endpoint(config["api_base"])
    return config


def clean_models(models: Any) -> list[str]:
    """The model list a connection saves: nonempty IDs without control characters, de-duplicated in order,
    within the same bounds as the rest of a connection. The error names the limit and the offending count."""
    require(isinstance(models, list), "models is a list of model IDs.")
    clean = []
    seen: set[str] = set()
    for name in models:
        require(isinstance(name, str), "models is a list of model IDs.")
        name = name.strip()
        if not name:
            continue
        require(len(name) <= 1000, f"Each model ID is 1-1000 characters (got {len(name)}).")
        require(not any(ord(c) < 32 or ord(c) == 127 for c in name),
                "Each model ID must be a single line without control characters.")
        if name not in seen:
            seen.add(name)
            clean.append(name)
    require(len(clean) <= 1000, f"models is a list of up to 1000 model IDs (got {len(clean)}).")
    require(len(json.dumps(clean)) <= 100_000,
            f"models is a list whose JSON is up to 100000 characters (got {len(json.dumps(clean))}).")
    return clean


def saved_models(cfg: dict) -> list[str] | None:
    """A saved list belongs only to the original service."""
    profiles = session.load_settings().get("connections")
    profile = profiles.get(cfg.get("connection_id")) if isinstance(profiles, dict) else None
    models = profile.get("models") if isinstance(profile, dict) else None
    if not isinstance(models, list) or not models or not all(isinstance(m, str) and m for m in models):
        return None
    config = profile.get("config") if isinstance(profile, dict) else None
    if not isinstance(config, dict):
        return None
    if legacy.unsupported(cfg) or identity(cfg) != identity(config):
        return None
    return list(models)


@contextmanager
def _edit_connections() -> Iterator[dict]:
    try:
        with session.edit_settings() as data:
            yield data
    except session.SettingsError as exc:
        raise WorkbenchError(str(exc)) from None
    except OSError:
        raise WorkbenchError("Could not save the connection. A submitted credential change may already be saved; "
                             "check disk permissions and try again.", 500) from None


def mutate(request: dict) -> dict:
    operation = request.get("operation", "save")
    require(operation in ("save", "activate", "delete", "models"), "Unknown connection operation.")
    for flag in ("default", "remove_key", "confirm"):
        require(flag not in request or type(request[flag]) is bool, f"{flag} must be true or false.")
    cid = request.get("id")
    require(cid is None or isinstance(cid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", cid),
            "Invalid connection ID.")
    config = validate(request.get("config")) if operation == "save" else None
    if operation == "save":
        name = request.get("name")
        require(isinstance(name, str) and 0 < len(name.strip()) <= 80, "Name the connection (1–80 characters).")
        key = request.get("key")
        require(key is None or isinstance(key, str) and 0 < len(key.strip()) <= 20000, "Invalid API key.")
        require(not (key and request.get("remove_key")), "Choose either replacing or removing the key.")
    models = clean_models(request.get("models")) if operation == "models" else None
    if operation == "models":
        require(cid is not None, "Choose a connection.")
    check_required = False
    with _edit_connections() as data:
        profiles = data["connections"]
        if cid:
            require(cid in profiles, "Connection not found.", 404)
            if operation != "delete":
                require(not legacy.unsupported(profiles[cid]["config"]), legacy.WARNING)
        if operation == "save":
            if cid == data["active_connection"] or request.get("default") is True:
                require(config.get("model") or session.DEFAULT_MODELS.get(config["provider"]),
                        "Choose a default model before using this connection for new conversations.")
            if not cid:
                _require_slot(profiles)
            cid = cid or uuid.uuid4().hex[:12]
            previous = profiles.get(cid)
            # * A changed endpoint must not regain a previous key through a variable derived from the profile ID.
            if not config.get("api_key_env") and cid != "current":
                if previous is None:
                    config["api_key_env"] = f"FREEHAND_CONNECTION_{cid.upper()}_API_KEY"
                elif key or previous["config"].get("api_key_env"):
                    old = previous["config"]
                    variable = old.get("api_key_env") or ""
                    if session.same_endpoint(old, config) and variable.startswith("FREEHAND_CONNECTION_"):
                        config["api_key_env"] = variable
                    else:
                        config["api_key_env"] = f"FREEHAND_CONNECTION_{uuid.uuid4().hex[:12].upper()}_API_KEY"
            check_required = (previous is None or identity(previous["config"]) != identity(config)
                              or bool(key) or request.get("remove_key", False))
            if key or request.get("remove_key"):
                env = providers.key_env(config, providers.get(config["provider"]))
                # never under the provider's own name for another address: that would replace the provider's key
                require(env, "Name the environment variable that holds the key for this address.")
                if request.get("remove_key"):
                    require(previous and session.same_endpoint(previous["config"], config)
                            and identity(previous["config"])[2] == env,
                            "Remove the saved key separately before changing the address or key variable.", 409)
                changed = auth.Store().set_api_key(env, key.strip() if key else None)
                require(changed, "No saved key found. Refresh the connection before retrying.", 409)
            profile = {"name": name.strip(), "config": config}
            # a rename or model save keeps a saved list; any other hand-edited value is dropped here
            if previous and isinstance(previous.get("models"), list) and previous["models"]:
                profile["models"] = list(previous["models"])
            profiles[cid] = profile
            if request.get("default") is True:
                activate(data, cid)
        elif operation == "activate":
            require(cid is not None, "Choose a connection.")
            effective = deepcopy(profiles[cid]["config"])
            if request.get("model") is not None:
                # * Only the model comes from the picker so concurrent profile edits survive.
                require(isinstance(request["model"], str) and 0 < len(request["model"].strip()) <= 200,
                        "Choose a model (1–200 characters).")
                effective["model"] = request["model"].strip()
            check_route(effective)
            provider = effective.get("provider") or providers.RESPONSES
            require(effective.get("model") or session.DEFAULT_MODELS.get(provider),
                    "Choose a default model before using this connection for new conversations.")
            if request.get("model") is not None:
                profiles[cid]["config"] = effective
            activate(data, cid)
        elif operation == "models":
            # Saving none removes the key: with a list and without one are the only two states.
            if models:
                profiles[cid]["models"] = models
            else:
                profiles[cid].pop("models", None)
        else:
            require(cid is not None and cid != data["active_connection"],
                    "Choose another default connection before deleting this one.", 409)
            require(request.get("confirm") is True, "Confirm connection removal.")
            del profiles[cid]
    return {"id": cid, "ok": True, "check_required": check_required}


def _connection_config(cid: str | None, cwd: Path) -> tuple[dict, dict]:
    """Resolve a selected profile against a private settings copy without changing the active connection."""
    data = session.read_settings()
    require(isinstance(cid, str) and cid in data["connections"], "Connection not found.", 404)
    activate(data, cid)
    config = data["connections"][cid]["config"]
    cfg = session.new_config(cwd, interactive=True, settings=data)
    # * Discovery needs the saved route only, without the derived per-session defaults.
    cfg.pop("model_defaults", None)
    return config, cfg


def picker_config(cid: str | None, cwd: Path) -> dict:
    return _connection_config(cid, cwd)[1]


def _endpoint_url(value: object) -> str | None:
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        return None
    if not value.strip():
        return ""
    return session._normalized_api_base(value) or None


def _connection_endpoint(config: dict) -> dict:
    return {
        "provider": config.get("provider") or providers.RESPONSES,
        "api_base": _endpoint_url(config.get("api_base")),
    }


def models(request: dict, cwd: Path) -> dict:
    from freehand import model_catalog
    raw, cfg = _connection_config(request.get("id"), cwd)
    try:
        names = model_catalog.list_models(cfg)
        cache = session.models_cache()

        def metadata(name: str) -> dict:
            return session.model_metadata(name, cache=cache.get("models") or {}, sources=cache.get("sources"),
                                          provider=cfg.get("provider"), api_base=cfg.get("api_base"),
                                          include_sourced=False)

        return {"models": names, "current": cfg.get("model"),
                "endpoint": _connection_endpoint(raw),
                "metadata": {name: metadata(name) for name in names}}
    except Exception as exc:
        code, message = discovery_error(exc)
        raise WorkbenchError(message, 502, code="discovery_" + code) from None


class DiscoveryGuidance(LookupError):
    """Freehand's own model-discovery advice, rather than an untrusted service error."""


def discovery_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, DiscoveryGuidance):
        return "credentials", str(exc)
    # Only known categories and numeric status codes leave the server: third-party text can contain credentials.
    status = exc.code if isinstance(exc, urllib.error.HTTPError) else getattr(exc, "status_code", None)
    if type(status) is int:
        if status == 401:
            return "unauthorized", "Authentication failed (HTTP 401). Check the API key or sign in again."
        if status == 403:
            return "forbidden", "Access denied (HTTP 403). Check this credential's permissions."
        if status in (404, 405):
            return "unsupported", (f"Model list endpoint not found or unsupported (HTTP {status}). "
                                   "Check the address; a model ID can still be entered manually.")
        if status in (408, 504):
            return "timeout", "Connection check timed out. Try again later."
        return "http", f"The service could not list models (HTTP {status}). Try again later."
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, TimeoutError):
        return "timeout", "Connection check timed out. Try again later."
    if isinstance(exc, (auth.NeedLogin, LookupError)):
        return "credentials", "Credentials are unavailable. Check the key variable or sign in again."
    if isinstance(exc, auth.AuthError):
        return "signin", "Could not refresh the sign-in. Check the network or sign in again."
    if isinstance(exc, (urllib.error.URLError, ConnectionError, OSError)):
        return "network", "Could not reach the service. Check the address, network and TLS certificates."
    return "unknown", ("Could not load models. This service may not support model discovery; "
                       "a model ID can still be entered manually.")
