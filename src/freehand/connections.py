"""Named, human-managed model connections. Flat settings remain the active connection for CLI compatibility."""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import re
from typing import Any
import uuid
import urllib.error

from freehand import session
from freehand.runtime import auth, legacy, providers
from freehand.workbench import WorkbenchError, endpoint, require, validate_advanced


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


def materialize(settings: dict) -> dict:
    """Migration happens only on an explicit write; merely opening Settings changes no files."""
    data = deepcopy(settings)
    profiles = data.setdefault("connections", {})
    require(isinstance(profiles, dict) and len(profiles) <= 100, "Invalid connection profiles.")
    require(all(isinstance(cid, str) and isinstance(p, dict) and isinstance(p.get("name"), str)
                and isinstance(p.get("config"), dict) for cid, p in profiles.items()),
            "Each saved connection needs an ID, a name and a configuration object.")
    cid = data.get("active_connection")
    if not cid or cid not in profiles:
        require(len(profiles) < 100, "Choose an active connection in config.json before adding another.")
        cid = "current" if "current" not in profiles else uuid.uuid4().hex[:12]
        profiles[cid] = {"name": label(config_of(data)), "config": config_of(data)}
        data["active_connection"] = cid
    elif legacy.unsupported(data):
        # * Flat edits can describe a different retired route. Keep both snapshots intact, including saved models.
        flat = config_of(data)
        if profiles[cid]["config"] != flat:
            match = next((key for key, p in profiles.items() if p["config"] == flat), None)
            if match is None and len(profiles) < 100:
                match = next(key for i in range(100) if (key := f"legacy-{i}") not in profiles)
                profiles[match] = {"name": label(flat), "config": flat}
            if match is not None:
                data["active_connection"] = match
    session.sync_connection(data)
    return data


def _require_saved_default(data: dict) -> None:
    # * A full catalog must still open for removal of an unused profile.
    if legacy.unsupported(data):
        require(data["connections"][data["active_connection"]]["config"] == config_of(data),
                "Free a connection slot to preserve the current legacy settings before switching defaults.")


def activate(data: dict, cid: str) -> None:
    require(cid in data["connections"], "Connection not found.", 404)
    require(not legacy.unsupported(data["connections"][cid]["config"]), legacy.WARNING)
    if cid != data.get("active_connection"):
        session.sync_connection(data)
    for key in (*session.CONNECTION_SETTINGS, *legacy.PROFILE_FIELDS):
        data.pop(key, None)
    data.update(deepcopy(data["connections"][cid]["config"]))
    data.setdefault("provider", providers.RESPONSES)
    data["active_connection"] = cid


def switch_provider(settings: dict, name: str, extra: dict) -> tuple[dict, list[str]]:
    data = materialize(settings)
    _require_saved_default(data)
    config = {"provider": name, **{k: v for k, v in extra.items() if v is not None}}
    changed = identity(config) != identity(config_of(data))
    dropped = [k for k in session.PROVIDER_SETTINGS if k in data and k not in extra] if changed else []
    found = next((cid for cid, p in data["connections"].items()
                  if identity(p["config"]) == identity(config)), None)
    if found:
        activate(data, found)
    else:
        if legacy.unsupported(legacy.active_profile(data)):
            require(len(data["connections"]) < 100, "At most 100 connections may be saved.")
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
    if providers.kimi_coding(config) and (mode not in ("api_key", "auto") or not env):
        return {"source": "", "variable": env, "ready": False, "saved": False}
    if mode == "none":
        source = "none"
    else:
        from freehand.runtime.agent import plan_signs
        if plan_signs(config):
            source = "sign-in" if auth.Store().has_login() else ""
        elif os.environ.get(env):
            source = "environment"
        elif auth.Store().api_keys().get(env):
            source = "saved"
    return {"source": source, "variable": env, "ready": bool(source),
            "saved": bool(auth.Store().api_keys().get(env))}


def service_preset(name: str, spec: dict) -> dict:
    config = {k: v for k, v in spec.items() if k != "label"}
    return {"id": name, "name": spec["label"], "config": {**config, "auth": "api_key"}}


def overview() -> dict:
    data = materialize(session.read_settings())
    presets = [service_preset(name, spec) for name, spec in session.SERVICES.items()]
    items = [{"id": cid, "name": p["name"], "config": p["config"], "credential": credential(p["config"]),
              "warning": legacy.WARNING if legacy.unsupported(p["config"]) else None,
              "default_model": session.DEFAULT_MODELS.get(p["config"].get("provider") or providers.RESPONSES),
              "models": p.get("models") if isinstance(p.get("models"), list) else None}
             for cid, p in data["connections"].items()]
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


def validate(config: Any) -> dict:
    require(isinstance(config, dict) and set(config) <= set(session.CONNECTION_SETTINGS),
            "Unknown connection setting.")
    require(len(json.dumps(config)) <= 100_000, "Connection is too large.")
    validate_advanced(config)
    config = {k: deepcopy(v) for k, v in config.items() if v is not None}
    config.setdefault("provider", providers.RESPONSES)
    if providers.kimi_coding(config):
        require(config["provider"] == providers.CHAT, "Kimi Coding uses Chat Completions.")
        require(config.get("auth") in (None, "auto", "api_key")
                and str(config.get("api_key_env")).upper() != "MOONSHOT_API_KEY",
                "Kimi Coding requires its own API key.")
        require(config.get("model") != "kimi-k3.1-pro", "Use k3.1-pro for Kimi Coding.")
    if config.get("auth") == "chatgpt":
        require(config["provider"] == providers.RESPONSES
                and (config.get("api_base") or "https://api.openai.com/v1").rstrip("/")
                == "https://api.openai.com/v1", "ChatGPT sign-in requires the official OpenAI Responses endpoint.")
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
    with session._settings_lock():
        data = materialize(session.read_settings())
        profiles = data["connections"]
        if cid:
            require(cid in profiles, "Connection not found.", 404)
            if operation != "delete":
                require(not legacy.unsupported(profiles[cid]["config"]), legacy.WARNING)
        if operation == "save":
            if cid == data["active_connection"] or request.get("default") is True:
                _require_saved_default(data)
                require(config.get("model") or session.DEFAULT_MODELS.get(config["provider"]),
                        "Choose a default model before using this connection for new conversations.")
            require(cid or len(profiles) < 100, "At most 100 connections may be saved.")
            cid = cid or uuid.uuid4().hex[:12]
            # * Each custom connection gets an isolated key unless the person names a variable.
            if not config.get("api_key_env") and cid != "current":
                config["api_key_env"] = f"FREEHAND_CONNECTION_{cid.upper()}_API_KEY"
            previous = profiles.get(cid)
            check_required = (previous is None or identity(previous["config"]) != identity(config)
                              or bool(key) or request.get("remove_key", False))
            if key or request.get("remove_key"):
                env = providers.key_env(config, providers.get(config["provider"]))
                # never under the provider's own name for another address: that would replace the provider's key
                require(env, "Name the environment variable that holds the key for this address.")
                auth.Store().set_api_key(env, key.strip() if key else None)
            if cid == data["active_connection"]:
                for setting in session.CONNECTION_SETTINGS:
                    data.pop(setting, None)
                data.update(deepcopy(config))
            profile = {"name": name.strip(), "config": config}
            # a rename or model save keeps a saved list; any other hand-edited value is dropped here
            if previous and isinstance(previous.get("models"), list) and previous["models"]:
                profile["models"] = list(previous["models"])
            profiles[cid] = profile
            if request.get("default") is True:
                activate(data, cid)
        elif operation == "activate":
            require(cid is not None, "Choose a connection.")
            _require_saved_default(data)
            config = profiles[cid]["config"]
            if request.get("model") is not None:
                # A pick from the grouped picker for a connection without a default model: only the model is
                # set on the stored profile, never a config snapshot from the client (edits made elsewhere survive).
                require(isinstance(request["model"], str) and 0 < len(request["model"].strip()) <= 200,
                        "Choose a model (1–200 characters).")
                config = deepcopy(config)
                config["model"] = request["model"].strip()
                profiles[cid]["config"] = config
            require(config.get("model") or session.DEFAULT_MODELS.get(config.get("provider") or providers.RESPONSES),
                    "Choose a default model before using this connection for new conversations.")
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
        # Removing a connection never removes a shared key or changes existing sessions.
        try:
            session.write_settings(data)
        except OSError:
            require(False, "Could not save the connection. A submitted credential change may already be saved; "
                    "check disk permissions and try again.", 500)
    return {"id": cid, "ok": True, "check_required": check_required}


def _connection_config(cid: str | None, cwd: Path) -> tuple[dict, dict]:
    """Resolve a selected profile against a private settings copy without changing the active connection."""
    data = materialize(session.read_settings())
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
