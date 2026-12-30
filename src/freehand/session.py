"""Sessions on disk, user settings, and the context the first message carries (environment, AGENTS.md).

A session is a runtime directory under $FREEHAND_HOME/sessions/<id>/ with the runtime's usual layout (prompt.md,
config.json, transcript.json, log/, .state/) plus session.json (cwd, created, mode).
"""
from __future__ import annotations

import contextlib
import copy
import json
import platform
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from freehand import modelmetadata
from freehand.runtime import auth, checkpointtool, filetools, legacy, manual_images, prompt_cache, providers, routes
from freehand.runtime import checkpoint_store, checkpoint_summaries, context_files, message_ids, subagent
from freehand.runtime import user_origins as origins
from freehand.runtime.agent import (COMMAND_TOOLS, DEFAULT_CONFIG, NO_RESULT, VANILLA_TOOLS, Agent, apply_vanilla,
                                    user_origins)
from freehand.runtime.context_updates import shell_line
from freehand.sessions import context as _context
from freehand.sessions import history_cut, rewind
from freehand.sessions import model_catalog as _model_catalog
from freehand.sessions import settings as _settings
from freehand.sessions import store as _store
from freehand.textutil import edit_note, viewed_note

PROMPT = Path(__file__).resolve().parent / "prompt.md"
DEFAULT_MODEL = "gpt-6.1-sol"
DEFAULT_MODELS = {providers.RESPONSES: DEFAULT_MODEL, providers.CHAT: None}
DEFAULT_CATALOG_URL = _model_catalog.DEFAULT_CATALOG_URL
SUBAGENT_SETTINGS = ("enabled", "default_model", "relay_script", "shell", "max_depth", "default_timeout_s",
                     "max_output_chars", "max_parallel", "audit", "audit_timeout_s", "auto_background")
SUBAGENT_ROUTE_FIELDS = ("provider", "connection", "model", "reasoning", "description", "timeout_s", "idle_timeout_s",
                         "provider_args", "mode_args", "prompt_file", "prompt_files", "system_prompt",
                         "allow_delegation", "allowed_models", "deny_providers", "allowed_tools")
TRASHED_AT = _store.TRASHED_AT
# * The server settings view reads the todo tool validator through this facade.
todotool = _settings.todotool
# * Web and Desktop render Markdown images. Headless sessions keep the base prompt.
DISPLAY_NOTE = ("\n## Displaying images\n\n"
                "In the web and desktop interfaces, show a local image in your reply with "
                "`![description](path/to/image.png)`.\n"
                "Paths can be absolute or relative to the working directory. Images must be in the working directory, "
                "session directory,\n"
                "or system temporary directory. Using view_image or adding an image to your transcript lets you "
                "inspect it without displaying it in your reply.\n")
# Appended to the system prompt in interactive sessions only; headless runs use prompt.md unchanged.
INTERACTIVE_NOTE = ("\nThis is an interactive session with a person. A reply without a tool call ends your turn and is "
                    "shown to them; their next message continues the session.\n")
USER_SETTINGS = ("bash_timeout_s", "shell_environment_policy", "retry_budget_s",
                 "request_max_retries", "stream_max_retries", "overload_max_retries",
                 "unbounded_connection_retries", "stream_idle_timeout_ms", "compaction", "progress_updates",
                 "next_question", "command_shell", "send_reasoning",
                 "subagent", "file_tools", "bash_jobs", "checkpoint_tool", "todo_tool", "timer_tool",
                 "session_history")
RETRY_BUDGET_S = None
PROVIDER_SETTINGS = routes.PROVIDER_SETTINGS
CONNECTION_SETTINGS = routes.CONNECTION_SETTINGS
PROJECT_FILES = _context.PROJECT_FILES
# * The CLI and Settings share one set of built-in routes and credential names.
SERVICES: dict[str, dict[str, Any]] = {
    "openai": {"label": "OpenAI", "provider": providers.RESPONSES, "api_key_env": "OPENAI_API_KEY"},
    "openrouter": {"label": "OpenRouter", "provider": providers.CHAT, "api_key_env": "OPENROUTER_API_KEY",
                   "api_base": "https://openrouter.ai/api/v1", "model": "anthropic/claude-opus-5.5"},
    "kimi-coding": {"label": "Kimi Coding", "provider": providers.CHAT, "api_key_env": providers.KIMI_ENV,
                    "api_base": providers.KIMI_BASE, "model": "k3.1-pro"},
}
CONTEXT_WINDOWS = _model_catalog.CONTEXT_WINDOWS
MODELS_TTL_S = _model_catalog.MODELS_TTL_S
MODEL_DATE_SUFFIX = _model_catalog.MODEL_DATE_SUFFIX
INHERITED_MODEL_OPTIONS = ("context_window", "max_output_tokens", "reasoning_effort", "service_tier", "image_limits")


def sessions_dir() -> Path:
    return _store.sessions_dir()


# * Settings persistence lives in sessions.settings; names stay on this facade.
SettingsError = _settings.SettingsError
settings_path = _settings.settings_path
_settings_bytes = _settings._settings_bytes
_unique_keys = _settings._unique_keys
_parse_settings = _settings._parse_settings
_normalize_settings = _settings._normalize_settings
read_settings = _settings.read_settings
load_settings = _settings.load_settings
_settings_lock = _settings.settings_lock
_backup_settings = _settings._backup_settings


def _atomic_write_json(path: Path, data: Any) -> None:
    _store.atomic_write_json(path, data)


@contextlib.contextmanager
def edit_settings() -> Iterator[dict[str, Any]]:
    """Hold one cross-process lock from reading the source through publishing a single complete update."""
    with _settings.edit_settings(_atomic_write_json) as data:
        yield data


def migrate_settings() -> dict:
    """Upgrade an existing config at the CLI or Web entry point. A fresh install stays file-free."""
    try:
        try:
            settings_path().stat()
        except FileNotFoundError:
            return _normalize_settings({})
        with edit_settings() as data:
            return data
    except OSError as exc:
        raise SettingsError(f"Could not migrate {settings_path()}. Check disk space and permissions ({exc}).") from None


def write_settings(data: dict[str, Any]) -> None:
    """Replace the whole document only after safely reading any existing source."""
    with edit_settings() as current:
        current.clear()
        current.update(data)


def repair_settings() -> Path:
    """Recheck invalid input under the writer lock and retain its exact bytes before resetting."""
    with _settings_lock():
        raw = _settings_bytes(locked=True)
        if raw is not None:
            try:
                _parse_settings(raw)
            except SettingsError:
                path = settings_path()
                backup = path.with_name(f"config.recovery-{uuid.uuid4().hex}.json")
                _backup_settings(backup, raw)
                _atomic_write_json(path, _normalize_settings({}))
                return backup
        raise SettingsError("Only an invalid config can be reset here.")


def save_prompt_cache_profiles(changes: dict[str, dict[str, Any]], *, existing_only: bool = False) -> dict:
    """Merge fields into the latest profiles, including any manually edited TTL."""
    with edit_settings() as settings:
        block = settings.setdefault("prompt_cache", {})
        profiles = block.setdefault("profiles", {})
        if existing_only and changes.keys() - profiles.keys():
            raise SettingsError("Prompt cache profile not found.")
        updated = {**profiles, **{key: {**profiles.get(key, {}), **fields} for key, fields in changes.items()}}
        prompt_cache.profiles({"profiles": updated})
        if updated != profiles:
            block["profiles"] = updated
        return updated


def save_keepalive_options(changes: Any) -> dict[str, Any]:
    prompt_cache.KeepAliveOptions.parse(changes)
    with edit_settings() as settings:
        block = settings.setdefault("prompt_cache", {})
        updated = {**block.get("keepalive", {}), **changes}
        options = prompt_cache.KeepAliveOptions.parse(updated)
        if updated != block.get("keepalive", {}):
            block["keepalive"] = updated
        return options.public()


def _save_tool_enabled(name: str, changes: Any) -> dict[str, bool]:
    """Update the shared flag without overwriting other settings or future keys."""
    if not isinstance(changes, dict) or changes.keys() != {"enabled"} or type(changes["enabled"]) is not bool:
        raise SettingsError(f"Supply a boolean {name}.enabled setting.")
    with edit_settings() as settings:
        block = settings.get(name, {})
        if block.get("enabled") != changes["enabled"]:
            settings[name] = {**block, **changes}
        return {"enabled": changes["enabled"]}


def save_file_tools_settings(changes: Any) -> dict[str, bool]:
    return _save_tool_enabled("file_tools", changes)


def save_todo_tool_settings(changes: Any) -> dict[str, bool]:
    return _save_tool_enabled("todo_tool", changes)


def subagent_settings(raw: Any) -> dict[str, Any]:
    """Expose only settings that the page can edit, including its normalized defaults."""
    config = subagent.merge_config(raw)
    return {**{key: config[key] for key in (*SUBAGENT_SETTINGS, "backend")},
            "models": {alias: {key: route[key] for key in SUBAGENT_ROUTE_FIELDS if key in route}
                       for alias, route in sorted(config["models"].items())}}


def save_subagent_settings(request: dict[str, Any]) -> dict[str, Any]:
    """Apply one settings or route edit to the latest file under the settings lock."""
    action = request.get("action")
    with edit_settings() as settings:
        raw = settings.get("subagent")
        config = dict(raw or {})
        previous = subagent.merge_config(raw)
        if action == "update":
            values = request.get("values")
            if not isinstance(values, dict) or not values or values.keys() - SUBAGENT_SETTINGS:
                raise SettingsError("Supply an object of editable subagent settings.")
            config.update(values)
        elif action in ("add", "edit", "delete"):
            _edit_subagent_routes(config, action, request)
        else:
            raise SettingsError("The subagent action must be update, add, edit, or delete.")
        merged = subagent.merge_config(config)
        if action in ("add", "edit"):
            subagent.check_route_arguments(merged["models"][request["alias"]])
        if merged != previous:
            # * Reserve the initial baseline even if there is no stored object for a legacy copy to match.
            if subagent.LEGACY_SNAPSHOT not in settings:
                settings[subagent.LEGACY_SNAPSHOT] = subagent.snapshot_digest(raw) if isinstance(raw, dict) else None
            settings["subagent"] = config
        return subagent_settings(merged)


def _edit_subagent_routes(config: dict[str, Any], action: str, request: dict[str, Any]) -> None:
    alias = request.get("alias")
    if not isinstance(alias, str) or not alias:
        raise SettingsError("A subagent route alias must be supplied.")
    models = dict(config.get("models") or {})
    original = request.get("previous_alias") if action == "edit" else alias
    if action != "add" and (not isinstance(original, str) or original not in models):
        raise SettingsError("The subagent route no longer exists.")
    if action == "delete":
        del models[alias]
        if config.get("default_model") == alias:
            config["default_model"] = None
    else:
        if alias in models and (action == "add" or alias != original):
            raise SettingsError("A subagent route with that alias already exists.")
        route = request.get("route")
        if not isinstance(route, dict) or route.keys() - SUBAGENT_ROUTE_FIELDS:
            raise SettingsError("Supply an object of editable subagent route fields.")
        models[alias] = {**models.pop(original, {}), **route}
        if action == "edit" and config.get("default_model") == original:
            config["default_model"] = alias
    config["models"] = models


def active_profile(settings: dict | None = None) -> dict:
    """The default connection in a settings snapshot. Edits affect only that snapshot."""
    if settings is None:
        settings = read_settings()
    return settings["connections"][settings["active_connection"]]["config"]


def model_efforts(config: dict[str, Any], model: str | None = None, *,
                  tables: list[dict[str, dict[str, str]]] | None = None) -> list[str]:
    """The reasoning efforts to offer for *model* (default: the config's) at the config's service: those the service
    publishes, [] when it cannot be set, and every level but "none" when nothing is known (a gateway, say)."""
    name = str(model if model is not None else config.get("model") or "")
    api_base = config.get("api_base")
    capabilities = {}
    if tables is None:
        cache = models_cache()
        provider = config.get("provider")
        capabilities = modelmetadata.scoped_capabilities(cache, provider or providers.RESPONSES, api_base, name)
        if not capabilities and not provider:
            capabilities = modelmetadata.scoped_capabilities(cache, None, api_base, name)
        scoped = modelmetadata.scoped_efforts(capabilities)
        if scoped is not None:
            return scoped
        tables = [modelmetadata.clean_efforts(cache.get("efforts")), modelmetadata.bundled_efforts()]
    found = modelmetadata.efforts(tables, _normalized_api_base(api_base), name)
    if found is None:
        return list(modelmetadata.DEFAULT_EFFORTS)
    if capabilities.get("thinking_type") == "only":
        return [level for level in found if level != "none"]
    return found


def fit_effort(effort: Any, efforts: list[str]) -> Any:
    """The offered level nearest to *effort*, a higher one on a tie; thinking is never turned off in its place."""
    if not efforts or effort in efforts:
        return effort
    levels = modelmetadata.LEVELS
    at = levels.index(effort) if effort in levels else levels.index(DEFAULT_CONFIG["reasoning_effort"])
    choices = [e for e in efforts if e != "none"] or efforts
    return min(choices, key=lambda e: (abs(levels.index(e) - at), -levels.index(e)))


def _model_window(config: dict[str, Any], model: str, models: dict[str, Any] | None = None) -> int | None:
    extra = config.get("request_extra")
    if config.get("provider") == providers.CHAT and isinstance(extra, dict):
        model = extra.get("model") or model
    return context_window(model, cache=models, provider=config.get("provider"), api_base=config.get("api_base"))


def model_changes(config: dict[str, Any], model: str, *, models: dict[str, Any] | None = None,
                  effort_tables: list[dict[str, dict[str, str]]] | None = None) -> dict[str, Any]:
    """Only explicitly configured per-model options override connection defaults. An effort the model does not take
    becomes the nearest one it does."""
    options = config.get("model_options") or {}
    defaults = config.get("model_defaults") or {}
    if not options:
        changed: dict[str, Any] = {"context_window": defaults.get("context_window")}
    else:
        changed = {k: defaults.get(k) for k in ("context_window", "max_output_tokens", "request_extra", "service_tier")}
        changed["reasoning_effort"] = defaults.get("reasoning_effort", DEFAULT_CONFIG["reasoning_effort"])
        # * Per-model options cannot replace a connection's service, credential or session identity.
        changed.update({k: v for k, v in (options.get(model) or {}).items() if k in changed and v is not None})
    if not changed.get("context_window"):
        changed["context_window"] = _model_window({**config, **changed}, model, models)
    effort = changed.get("reasoning_effort", config.get("reasoning_effort"))
    fitted = fit_effort(effort, model_efforts({**config, **changed}, model, tables=effort_tables))
    if fitted != effort:
        changed["reasoning_effort"] = fitted
    return changed


def update_settings(data: dict, values: dict, *, clear_nulls: bool = False) -> None:
    """Apply a partial edit to its owners. An address change never implicitly reassigns a named key."""
    profile = active_profile(data)
    previous = profile.copy()
    for key, value in values.items():
        target = profile if key in CONNECTION_SETTINGS or key in legacy.PROFILE_FIELDS else data
        if clear_nulls and value is None:
            target.pop(key, None)
        else:
            target[key] = value
    if ("api_key_env" not in values and ("api_base" in values or "provider" in values)
            and not same_endpoint(previous, profile)):
        profile.pop("api_key_env", None)


def save_setting(key: str, value: Any) -> None:
    """Set one key. Raises SettingsError rather than replace a file it could not read."""
    with edit_settings() as data:
        update_settings(data, {key: value})


def service_settings(service: str) -> dict[str, Any]:
    """Only non-default endpoints need additional settings alongside the provider name."""
    preset = SERVICES.get(service) or {}
    return {k: preset[k] for k in ("api_base", "api_key_env", "model")} if preset.get("api_base") else {}


def service_of(provider: str, api_base: str) -> str | None:
    base = str(api_base or "").rstrip("/")
    for name, spec in SERVICES.items():
        own = str(spec.get("api_base") or providers.get(spec["provider"]).api_base).rstrip("/")
        if spec["provider"] == provider and base == own:
            return name
    return None


def set_default_provider(name: str, extra: dict[str, Any] | None = None, *,
                         credential: tuple[str, str] | None = None) -> list[str]:
    """Make *name* the provider of new sessions (with optional preset keys like api_base / api_key_env / model).
    Prior connections are retained as profiles; removed active keys are returned for the CLI notice."""
    from freehand import connections
    try:
        with edit_settings() as data:
            updated, dropped = connections.switch_provider(data, name, extra or {}, normalized=True)
            data.update(updated)
            if credential is not None:
                auth.Store().set_api_key(*credential)
            return dropped
    except connections.WorkbenchError as exc:
        raise SettingsError(str(exc)) from None
    except OSError:
        notice = " A submitted credential change may already be saved." if credential else ""
        raise SettingsError(f"Could not save the default connection.{notice}") from None


def credentials_problem(cfg: dict[str, Any]) -> str | None:
    """A local compatible server can run without a key. Hosted subscriptions require their own credentials."""
    if legacy.unsupported(cfg):
        return legacy.WARNING
    name = str(cfg.get("provider") or providers.RESPONSES)
    prov = providers.get(name)
    mode = str(cfg.get("auth") or "auto")
    if mode == "chatgpt" and not providers.official_responses(cfg):
        return providers.CHATGPT_ENDPOINT_ERROR
    env = str(providers.key_env(cfg, prov) or "")
    if providers.kimi_coding(cfg):
        return providers.kimi_problem(cfg, providers.api_key(env) if mode in ("auto", "api_key") else None)
    if mode == "none" or name == providers.CHAT:
        return None
    if not providers.official_responses(cfg):
        return None
    if mode in ("auto", "chatgpt") and auth.Store().has_login():
        return None
    if mode in ("auto", "api_key") and providers.api_key(env):
        return None
    if mode == "chatgpt":
        return "Not signed in with ChatGPT. Run `freehand login`."
    return ("Not signed in. One of these sets Freehand up:\n"
            "  freehand login             sign in with ChatGPT (uses your Plus or Pro plan)\n"
            f"  freehand login openai      save an OpenAI API key (or set {env})\n"
            "  freehand login openrouter  save an OpenRouter API key\n"
            "  freehand login kimi-coding save a Kimi Coding key")


# * Model catalog, models.json cache and context-window lookup live in sessions.model_catalog.
models_cache = _model_catalog.models_cache
_normalized_api_base = _model_catalog._normalized_api_base
_model_source_key = _model_catalog._model_source_key
same_endpoint = _model_catalog.same_endpoint
_mapping = _model_catalog._mapping
_valid_context_window = _model_catalog._valid_context_window
refresh_models = _model_catalog.refresh_models
sync_catalog = _model_catalog.sync_catalog
models_stale = _model_catalog.models_stale


_model_tables = _model_catalog._model_tables
_undated_model = _model_catalog._undated_model
_context_window = _model_catalog._context_window
context_window = _model_catalog.context_window
model_metadata = _model_catalog.model_metadata


def _connection_model_options(settings: dict[str, Any], provider: str, target: str) -> dict[str, Any]:
    """Only unambiguous model preferences can follow a provider selection without a connection ID."""
    if not target:
        return {}
    default_base = providers.get(provider).api_base
    matches = []
    for profile in _mapping(settings.get("connections")).values():
        cfg = _mapping(_mapping(profile).get("config"))
        if legacy.unsupported(cfg) or (cfg.get("provider") or providers.RESPONSES) != provider:
            continue
        if _normalized_api_base(cfg.get("api_base") or default_base) == target:
            matches.append(cfg)
    if len(matches) != 1:
        return {}

    def chat_defaults(source: dict[str, Any]) -> dict[str, Any]:
        extra = source.get("request_extra")
        if provider == providers.CHAT and isinstance(extra, dict):
            return {"request_extra": copy.deepcopy(extra)}
        return {}

    options = {}
    for model, entry in _mapping(matches[0].get("model_options")).items():
        if isinstance(entry, dict):
            fields = {k: copy.deepcopy(entry[k]) for k in INHERITED_MODEL_OPTIONS if k in entry}
            fields.update(chat_defaults(entry))
            if fields:
                options[model] = fields
    return {"model_options": options, **chat_defaults(matches[0])}


def apply_chat_overrides(config: dict[str, Any], overrides: dict[str, Any]) -> None:
    """Resolve automatic windows after explicit model choices remove inherited Chat overrides."""
    routes.apply_chat_overrides(config, overrides)
    if (config.get("provider") != providers.CHAT or not {"model", "request_extra"}.intersection(overrides)
            or "context_window" in overrides):
        return
    model = config["model"]
    defaults = config.get("model_defaults") or {}
    options = (config.get("model_options") or {}).get(model) or {}
    # * Legacy snapshots without defaults cannot distinguish a user limit from an inferred one.
    if "context_window" not in defaults and config.get("context_window"):
        return
    config["context_window"] = (options.get("context_window") or defaults.get("context_window")
                                or _model_window(config, model))


def new_config(cwd: Path, *, interactive: bool, overrides: dict[str, Any] | None = None,
               settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve a new session without reusing credentials or model settings from another route."""
    if settings is None:
        settings = read_settings()
    elif "connections_version" not in settings:
        settings = _normalize_settings(settings)
    overrides = overrides or {}
    profile = copy.deepcopy(active_profile(settings))
    active = profile.get("provider") or providers.RESPONSES
    name = overrides.get("provider") or active
    retired = legacy.unsupported(profile)
    explicit_base = overrides.get("api_base") and name in providers.PROVIDERS
    if retired and not (overrides.get("provider") or explicit_base):
        # * Settings and discovery can describe an unavailable default without selecting any replacement.
        return {**{k: profile[k] for k in (*CONNECTION_SETTINGS, *legacy.PROFILE_FIELDS) if k in profile},
                "provider": name, "workdir": str(cwd), "connection_id": settings["active_connection"]}
    prov = providers.get(name)
    config: dict[str, Any] = {"provider": name, "model": DEFAULT_MODELS.get(name),
                              "reasoning_effort": DEFAULT_CONFIG["reasoning_effort"], "workdir": str(cwd),
                              "auth": "auto",
                              "api_key_env": None, "retry_budget_s": RETRY_BUDGET_S}
    # * The runtime's own default is Responses. An unset Chat endpoint must remain empty on resume.
    config["api_base"] = prov.api_base
    same = active == name and not retired
    config.update({k: settings[k] for k in USER_SETTINGS if k in settings})
    config.update({k: profile[k] for k in CONNECTION_SETTINGS if k in profile and k != "provider"
                   and (same or k not in PROVIDER_SETTINGS)})
    # * Model limits and effort recommendations depend on the destination, even within one provider.
    if "api_base" in overrides:
        config["api_base"] = overrides["api_base"]
    target = _normalized_api_base(overrides.get("api_base", config.get("api_base") or prov.api_base))
    changed_base = "api_base" in overrides and (
        not target or target != _normalized_api_base(profile.get("api_base") or prov.api_base))
    switched = not same or changed_base
    if switched:
        for key in ("request_extra", "context_window", "max_output_tokens", "service_tier", "image_limits"):
            config.pop(key, None)
        config["model_options"] = {}
        if overrides.get("provider") and not overrides.get("connection_id") and "model_options" not in overrides:
            config.update(_connection_model_options(settings, name, target))
    if "model_options" in overrides:
        config["model_options"] = overrides["model_options"]
    if interactive:
        config.update(max_turns=None, reasoning_summary="auto")   # no turn cap: the person can interrupt any time
        # Someone is watching: tell them what is happening unless they said no. Headless runs keep the runtime's off.
        config.setdefault("progress_updates", True)
    config["connection_id"] = settings["active_connection"]
    config["model_defaults"] = {k: overrides.get(k, config.get(k)) for k in
                                ("reasoning_effort", "context_window", "max_output_tokens",
                                 "request_extra", "service_tier")}
    model = str(overrides.get("model") or config.get("model") or "")
    config.update(model_changes(config, model))
    config.update(overrides)
    config["reasoning_effort"] = fit_effort(config.get("reasoning_effort"), model_efforts(config))
    apply_chat_overrides(config, overrides)
    # * A named key or sign-in mode would otherwise be reused unconditionally at the new address.
    if switched and "api_key_env" not in overrides:
        config["api_key_env"] = None
    if switched and "auth" not in overrides:
        config["auth"] = "auto"
    if not config.get("api_key_env"):
        config["api_key_env"] = providers.key_env(config, prov)
    apply_vanilla(config)
    return config


def create(cwd: Path | None, *, interactive: bool, overrides: dict[str, Any] | None = None,
           project: bool = True, worktree: dict[str, Any] | None = None, web: bool = False,
           settings: dict[str, Any] | None = None) -> Path:
    return _create(sessions_dir(), cwd, interactive, overrides, project, worktree, web, settings)


def _create(root: Path, cwd: Path | None, interactive: bool, overrides: dict[str, Any] | None, project: bool,
            worktree: dict[str, Any] | None, web: bool, settings: dict[str, Any] | None = None) -> Path:
    def config_for(target: Path, selected_project: bool) -> dict[str, Any]:
        config = new_config(target, interactive=interactive, overrides=overrides, settings=settings)
        # * Process-only controls never replace explicit session settings on disk.
        for name in VANILLA_TOOLS:
            if overrides and name in overrides:
                config[name] = overrides[name]
            else:
                config.pop(name, None)
        if overrides and "subagent" in overrides:
            config["subagent"] = overrides["subagent"]
            config["subagent_source"] = "session"
        else:
            config["subagent_source"] = "settings"
            config.pop("subagent", None)
        # * The selected project can differ from the worktree whose instructions the session loads.
        config.setdefault("project_instructions", selected_project and trust(target) is True)
        if not selected_project:
            config.update(workdir=str(target), project_instructions=False)
        return config

    prompt = PROMPT.read_text(encoding="utf-8") + (DISPLAY_NOTE if web else "") + (
        INTERACTIVE_NOTE if interactive else "")
    return _store.create(cwd, interactive=interactive, project=project, worktree=worktree,
                         config_for=config_for, prompt=prompt, root=root)


project_path = _store.project_path
copy_path_fields = _store.copy_path_fields
header = _store.header
info = _store.info
_transcript_items = _store.transcript_items
first_user_text = _store.first_user_text
clip_title = _store.clip_title
all_sessions = _store.all_sessions
find = _store.find


def check_rewind(agent: Agent) -> None:
    """Validate the chosen history under the foreground lease, before restoring any files."""
    if agent.has_background_jobs() or agent.sync():
        raise ValueError("This conversation changed. Review it before rewinding.")


def save_file_rewind_meta(agent: Agent) -> dict[str, Any] | None:
    """Keep the notice through a restart without appending a plan or a reminder to the transcript."""
    state = agent.todo_state()
    retry = agent.meta.pop("model_retry", None)
    if not state["todos"]:
        if retry is not None:
            agent.save_meta()
        return None
    agent.meta["todos_preserved"] = True
    agent.save_meta()
    # * Wake other lease holders without marking any conversation history as discarded.
    agent.journal("todos_preserved")
    return {**state, "todos_preserved": True}


def rewind_conversation(agent: Agent, cut: int, users: int, *, acquire_lock: bool = True,
                        selection: history_cut.Cut | None = None,
                        records: list[dict[str, Any]] | None = None) -> None:
    """Remove pending notifications by their launch position, not the time they completed."""
    from freehand import export

    # * Callers holding the lease already validated the history before restoring files.
    with agent._session_lock() if acquire_lock else contextlib.nullcontext():
        if acquire_lock:
            check_rewind(agent)
        if selection is None or acquire_lock:
            selection = history_cut.plan(agent.h, agent.meta, agent.items, agent.provider.name, cut, users)
        agent.subagent_jobs.reconcile(emit=False)
        discarded = set()
        commands = set()
        seen = 0
        for entry in export.timeline(agent.h, for_rewind=True):
            if entry["kind"] == "user" and not entry.get("queued"):
                seen += 1
            elif seen > users and entry["kind"] == "subagent":
                discarded.update(job["job_id"] for job in entry["jobs"] if job.get("background"))
            elif seen > users and entry["kind"] in COMMAND_TOOLS and entry.get("bash_job"):
                commands.add(entry["bash_job"]["job_id"])
        rewind.commit(agent, selection, users, discarded, commands, records)


copy_journal = _store.copy_journal


def copy_memory(d: Path, new: Path, memory: checkpoint_summaries.MemoryCut | None) -> None:
    """Full copies preserve the file exactly. A partial copy never publishes the discarded card bodies."""
    import shutil

    source = d / checkpoint_store.FILENAME
    if memory is not None and checkpoint_store.read(d) != memory.before:
        raise ValueError("Checkpoint memory changed before copying the conversation.")
    if memory is not None and memory.before != memory.after:
        checkpoint_store.write(new, memory.after)
    elif source.exists():
        shutil.copy2(source, new / checkpoint_store.FILENAME)


def continue_legacy(d: Path, cid: str, *, web: bool = False) -> Path:
    """Publish a fully written copy using a saved connection, leaving both source and global defaults intact."""
    import shutil
    import tempfile

    from freehand import connections
    with exclusive_lock(d):
        src = info(d)
        dialect = legacy.source(d)
        if not src or not dialect:
            raise ValueError("Choose a read-only conversation.")
        selected = read_settings()
        connections.activate(selected, cid)
        config = connections.validate(selected["connections"][cid]["config"])
        provider = providers.get(config["provider"])
        if not (config.get("model") or DEFAULT_MODELS.get(provider.name)):
            raise ValueError("Set a default model for the selected connection in Settings.")
        if not (config.get("api_base") or provider.api_base):
            raise ValueError("Set an endpoint for the selected connection in Settings.")
        if problem := credentials_problem(config):
            raise ValueError(problem)
        if config.get("auth") == "api_key" and not connections.credential(config)["ready"]:
            raise ValueError("Add a key for the selected connection in Settings.")
        items = legacy.read_items(d)
        if not items and (src.get("turns") or src.get("has_messages")):
            raise ValueError("Cannot continue a conversation with a missing or empty transcript.")
        if not isinstance(src.get("cwd"), str) or "\x00" in src["cwd"] or not Path(src["cwd"]).is_absolute():
            raise ValueError("The original conversation has no valid absolute working directory.")
        cwd = Path(src["cwd"])
        try:
            converted = legacy.convert(items, dialect, provider.name, cwd)
            provider.pair_calls(converted, NO_RESULT)
            checkpointtool.validate_pairs(converted)
        except (KeyError, TypeError, AttributeError, IndexError) as exc:
            raise ValueError("Could not convert the saved transcript. The original is unchanged.") from exc
        project = project_path(src)
        worktree = {**src["worktree"], "project": project} if src.get("worktree") else None
        # * Staging outside sessions keeps partial copies invisible to all clients, including prefix lookup.
        with tempfile.TemporaryDirectory(dir=auth.home(), prefix="continue-") as staging:
            new = _create(Path(staging), cwd, True, None, project is not None, worktree, web, selected)
            for name in ("messages.json", "snapshots.json", "todos.json", "checkpoints.json"):
                if (d / name).is_file():
                    shutil.copy2(d / name, new / name)
            for name in ("images", "snapshots.git"):
                if (d / name).is_dir():
                    shutil.copytree(d / name, new / name)
            copy_journal(d, new, legacy_items=items)
            agent = Agent(new)
            agent.log_to_stderr = False
            agent.start()
            agent.items = converted
            old = src["meta"]
            agent.meta.update(turn=old.get("turn", 0), status="idle", transcript_provider=provider.name,
                              user_origins=user_origins(old), todos_preserved=old.get("todos_preserved") is True)
            agent.save_transcript()
            agent.save_meta()
            header = json.loads((new / "session.json").read_text(encoding="utf-8"))
            header.update(continued_from=d.name, title=(src.get("title") or "Untitled") + " (continued)")
            _atomic_write_json(new / "session.json", header)
            return new.rename(sessions_dir() / new.name)


def fork(d: Path, items: list[dict[str, Any]] | None = None, messages: list[dict[str, Any]] | None = None,
         rewind_users: int | None = None, *, acquire_lock: bool = True) -> Path:
    """A new session in *d*'s folder holding its conversation: the transcript (or *items*, the part of it kept),
    the journal it is shown from (with a rewind of every message from number *rewind_users* on), the message
    records (or *messages*), the images and the file snapshots; titled "… (branch)". *d* is left as it is, and so
    are the files in the folder: both sessions work on them."""
    # * A caller holding its Agent's lease can read items without acquiring the same lock twice.
    with exclusive_lock(d) if acquire_lock else contextlib.nullcontext():
        return _fork_locked(d, items, messages, rewind_users)


def _fork_boundary(d: Path, meta: dict[str, Any], original: list[dict[str, Any]], cut: int,
                   provider: str) -> tuple[int, int]:
    """Bind the first excluded item to a journal turn, including turns retired by rolling compaction."""
    path = d / "log" / "journal.jsonl"
    registry = user_origins(meta)
    origins.bind_legacy(registry, path)
    matched, _, _ = origins.protected(registry, original, provider, path)
    if cut not in matched:
        raise ValueError("A partial fork must end immediately before a verified user turn.")
    checkpointtool.validate_pairs(original[:cut])
    ref = registry["entries"][matched[cut]]["msg_id"]
    users = message_ids.visible_records(path, ("user",), strict_rewinds=True)
    turns = [e["msg_id"] for e in users if not e.get("queued") and not e.get("context_only")]
    if ref not in turns:
        raise ValueError("Cannot verify the selected turn in the journal.")
    return turns.index(ref), len(turns)


def _fork_locked(d: Path, items: list[dict[str, Any]] | None, messages: list[dict[str, Any]] | None,
                 rewind_users: int | None) -> Path:
    import shutil

    routes.recover(d)
    original = _transcript_items(d)
    if items is None:
        items = original
    elif items != original[:len(items)]:
        raise ValueError("The selected history is no longer a prefix of the saved conversation.")
    meta = {}
    try:
        meta = json.loads((d / ".state" / "meta.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        pass
    except ValueError:
        if rewind_users is not None:
            raise
    partial = len(items) < len(original)
    selection = None
    if partial or rewind_users is not None:
        provider = meta.get("transcript_provider")
        if not provider and (partial or meta.get("manual_images")):
            provider = json.loads((d / "config.json").read_text(encoding="utf-8")).get("provider")
        if partial:
            keep, total = _fork_boundary(d, meta, original, len(items), provider or providers.RESPONSES)
            if rewind_users is not None and (type(rewind_users) is not int or rewind_users != keep):
                raise ValueError("The selected transcript and journal boundaries disagree.")
            rewind_users = keep
            selection = history_cut.plan(d, meta, original, provider or providers.RESPONSES, len(items), keep)
            items, meta = selection.items, selection.meta
        else:
            users = message_ids.visible_records(d / "log" / "journal.jsonl", ("user",), strict_rewinds=True)
            total = sum(1 for e in users if not e.get("queued") and not e.get("context_only"))
            if type(rewind_users) is not int or rewind_users != total:
                raise ValueError("A full transcript requires the entire visible journal.")
            manual_images.check_cut(d, meta, original, provider or providers.RESPONSES, len(items), rewind_users)
    src = info(d)
    new = create(Path(src.get("cwd") or Path.cwd()), interactive=bool(src.get("interactive", True)),
                 project=project_path(src) is not None)
    copy_memory(d, new, selection.memory if selection else None)
    for name in ("config.json", "prompt.md", "snapshots.json", "todos.json"):
        if (d / name).exists():
            shutil.copy2(d / name, new / name)
    for name in ("images", "snapshots.git"):
        if (d / name).is_dir():
            shutil.copytree(d / name, new / name)
    copy_journal(d, new, rewind_users=rewind_users)
    if rewind_users is not None:                    # what came after, taken back as a rewind takes it back
        with open(new / "log" / "journal.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": round(time.time(), 3), "turn": meta.get("turn", 0), "kind": "rewind",
                                "users": rewind_users}) + "\n")
    if messages is None:
        try:
            messages = json.loads((d / "messages.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            messages = []
        if partial:
            from freehand import export

            shown = [e for e in export.timeline(d, for_rewind=True) if e["kind"] == "user" and not e.get("queued")]
            messages = history_cut.align_records(shown, messages)[:keep]
    _atomic_write_json(new / "messages.json", selection.records(messages) if selection else messages)
    (new / ".state").mkdir(exist_ok=True)
    meta = {**meta, "status": "idle", "finish_summary": None}
    copy = Agent(new)                               # writes the transcript with its hash and last good copy
    if not selection:
        meta = history_cut.baseline(meta, original, meta.get("transcript_provider") or copy._transcript_provider())
    _atomic_write_json(new / ".state" / "meta.json", meta)
    copy.log_to_stderr = False
    copy.start()
    copy.items = list(items)
    copy.save_transcript()
    copy.save_meta()
    title = src.get("title") or "Untitled"
    set_title(new, title if title.endswith("(branch)") else f"{title} (branch)")
    return new


exclusive_lock = _store.exclusive_lock
removal_lock = _store.removal_lock
trash = _store.trash
_move_to_trash = _store._move_to_trash


set_title = _store.set_title
header_lock = _store.header_lock
_write_title = _store.write_title


TITLE_PROMPT = ("You name conversations. Given the start of one, reply with a title for it and nothing else: at most "
                "six words, in the language the person writes in, without quotes, Markdown or a full stop. Do not "
                "call a tool.")


def auto_titles() -> bool:
    return load_settings().get("session_titles", "auto") != "off"


def first_title_turn(d: Path, *, retry: bool = False) -> bool:
    """A retry continues the question already in the journal under the submission lease."""
    from freehand import export

    try:
        header = json.loads((d / "session.json").read_text("utf-8"))
        if not isinstance(header, dict) or header.get("title"):
            return False
        # * Paired history applies rewinds and retains the queue flag for shell output delivered mid-turn.
        seen = False
        for entry, _ in export.paired_journal(d):
            if entry.get("kind") != "user" or entry.get("queued"):
                continue
            if seen:
                return False
            if not entry.get("context_only"):
                seen = True
        return seen == retry
    except (OSError, ValueError, TypeError, RecursionError):
        # * An unreadable history must not block the conversation or resend an old exchange.
        return False


def auto_title(d: Path, config: dict[str, Any] | None = None) -> str | None:
    """Name the first exchange separately from the session's transcript and cost."""
    from freehand import titles

    try:
        title = titles.generate(d, config)
        return title if title and _write_title(d, title, automatic=True) else None
    except (OSError, ValueError, TypeError, RecursionError):
        # * The session can close or its settings become invalid while the background request is in flight.
        return None


def clean_title(reply: str) -> str:
    line = next((x for x in (reply or "").strip().splitlines() if x.strip()), "")
    for _ in range(2):                                # **Title: "x"**: the wrapping, the label, the wrapping again
        line = line.strip().lstrip("#").strip().strip("*_`\"'“”‘’「」『』").strip()
        line = re.sub(r"^(title|标题)\s*[:：]\s*", "", line, flags=re.I)
    return line.rstrip(".。!！").strip()[:80]


def export_markdown(d: Path, max_output_lines: int = 60) -> str:
    """The whole session as Markdown, from its journal: every message, command, output, patch and context edit,
    including what the model later removed from its own context."""
    s = info(d)
    meta = s.get("meta") or {}
    cfg: dict[str, Any] = {}
    try:
        cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        pass
    out = [f"# {s.get('title') or d.name}", "",
           f"Freehand session `{d.name}` · {s.get('cwd')} · {cfg.get('provider', 'openai-responses')} "
           f"{cfg.get('model')} · started {s.get('created')}", ""]
    fence = "````"
    from freehand import export
    known = export._known_calls(d)
    for ev, result in export.paired_journal(d):
        kind = ev.get("kind")
        if kind == "user" and not ev.get("context_only"):
            display = ev.get("display")
            text = display if isinstance(display, str) else export.user_text(str(ev.get("text", "")))
            out += ["## You" + (" (queued while the model worked)" if ev.get("queued") else ""), "", text, ""]
        elif kind == "user":
            out += ["## You (shared)", "", f"{fence}text", str(ev.get("text", "")), fence, ""]
        elif kind == "assistant" and ev.get("text"):
            out += ["## Model", "", str(ev["text"]), ""]
        elif kind == "tool_call":
            args = export._args(str(ev.get("args") or ""), known)
            if ev.get("tool") in COMMAND_TOOLS and ev.get("bash_job"):
                body, _, status = export.background_parts(ev["bash_job"])
                text = f"$ {args.get('command', '')}\n{body.rstrip()}\n[{status}]"
                out += [*export._fenced(text, "console"), ""]
                continue
            if ev.get("tool") in COMMAND_TOOLS:
                out += [f"{fence}console", f"$ {args.get('command', '')}"]
                if result is None:
                    out += [fence, ""]
            elif ev.get("tool") == "apply_patch":
                out += [f"{fence}diff", str(args.get("patch", "")).strip(), fence, ""]
            elif ev.get("tool") == "finish":
                out += [f"**Finished:** {args.get('summary', '')}", ""]
            elif ev.get("tool") in filetools.NAMES:
                out += export.file_markdown(ev["tool"], args, result, bool(ev.get("stopped")))
            elif ev.get("tool") in ("checkpoint", "session_history"):
                receipt = str((result or {}).get("summary") or "incomplete")
                out += [f"### {ev['tool']}", "", *export._fenced(receipt), ""]
            elif ev.get("tool") == "subagent":
                out += export.subagent_markdown_call(args)
                if result is None:
                    out += export.subagent_markdown_pending(stopped=bool(ev.get("stopped")))
            elif ev.get("tool") in ("subagent_jobs", "bash_jobs"):
                view = export.jobs_view(args, result, stopped=bool(ev.get("stopped")))
                receipt = f"{view['action']} · {view['status']}\n{view['output']}"
                out += [f"### {ev['tool']}", "", *export._fenced(receipt), ""]
            else:
                out += [f"`{ev.get('tool')}` {json.dumps(args)}", ""]
        elif kind == "transcript_edit" and ev.get("viewed"):
            out += [f"> ◉ The model viewed {viewed_note(ev['viewed'])}", ""]
        elif kind == "transcript_edit":
            who = "You edited" if ev.get("when") == "between turns" else "The model edited"
            note = edit_note({**ev, "before": ev.get("items_before"), "after": ev.get("items_after")})
            out += [f"> ↺ {who} the context: {note}", ""]
        elif kind == "interrupt":
            out += ["> ⏹ interrupted", ""]
        if kind == "tool_result":
            result = ev
        if result and result.get("tool") in COMMAND_TOOLS:
            if kind == "tool_result":
                out += [f"{fence}console"]
            body = export.bash_output({"args": {}, "result": result}).rstrip("\n").splitlines()
            if len(body) > max_output_lines:
                half = max_output_lines // 2
                body = [*body[:half], f"… {len(body) - max_output_lines} lines …", *body[-half:]]
            status = "killed (timeout)" if result.get("killed") else f"exit {result.get('exit_code')}"
            tail = "[stopped]" if result.get("cancelled") else f"[{status}, {result.get('duration_s')}s]"
            out += [*body, tail, fence, ""]
        elif result and result.get("tool") == "subagent":
            payload = result.get("result")
            out += (export.subagent_markdown_pending(stopped=False) if payload is None
                    else export.subagent_markdown_result(payload))
        for job in ev.get("jobs", []):
            out += export.job_markdown(job)
    m = meta
    if m:
        cached = 100 * m.get("cached_tokens", 0) / m["input_tokens"] if m.get("input_tokens") else 0
        out += ["---", "", f"{m.get('model_calls', 0)} model calls · {m.get('tool_calls', 0)} tool calls · input "
                f"{m.get('input_tokens', 0):,} tokens ({cached:.0f}% cached) · output {m.get('output_tokens', 0):,} · "
                + (f"${m.get('cost_usd', 0):.2f} at API prices" if m.get("cost_known", True) else "cost unknown"), ""]
    return "\n".join(out)


for_cwd = _store.for_cwd


# ---- context for the first message ------------------------------------------------------------------------------- #
# * Project identity, trust and context-file discovery live in sessions.context; names stay on this facade.
GIT = _context.GIT
_project_git = _context._project_git
_decode_git_path = _context._decode_git_path
_rev_parse_path = _context._rev_parse_path
git_root = _context.git_root
_validated_git_root = _context._validated_git_root
project_key = _context.project_key
_worktree_identity = _context._worktree_identity
_main_project_key = _context._main_project_key
trust = _context.trust


def set_trust(cwd: Path, trusted: bool) -> None:
    with edit_settings() as data:
        projects = dict(data["projects"]) if isinstance(data.get("projects"), dict) else {}
        projects[project_key(cwd)] = "trusted" if trusted else "untrusted"
        data["projects"] = projects


project_files = _context.project_files


def environment(cwd: Path, model: str | None = None, command_shell: str | None = None) -> str:
    now = datetime.now().astimezone()
    offset = now.strftime("%z")
    system = platform.system()
    os_name = f"macOS {platform.mac_ver()[0]}" if system == "Darwin" else f"{system} {platform.release()}"
    lines = [f"cwd: {cwd}", f"os: {os_name} ({platform.machine()})", shell_line(command_shell),
             f"date: {now:%Y-%m-%d}", f"time: {now:%H:%M} {offset[:3]}:{offset[3:5]}"]
    modalities = model_metadata(model).get("input_modalities") if model else None
    normalized = (str(value).strip().lower() for value in modalities or [])
    valid = {value for value in normalized if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", value)}
    if valid:
        inputs = sorted(valid, key=lambda value: (value != "text", value))[:8]
        lines.append(f"Input modalities (model catalog, session start): {', '.join(inputs)}")
    root = git_root(cwd)
    if root:
        lines.append(f"git repository: {root}")
    return "\n".join(lines)


user_file = _context.user_file
front_matter = _context.front_matter
skill_dirs = _context.skill_dirs
skills = _context.skills
_model_invocation = _context._model_invocation


def context_block(cwd: Path, max_chars: int = 40000, project: bool = True, model: str | None = None, *,
                  command_shell: str | None = None, preamble: dict[str, Any] | None = None) -> str:
    """Environment and instructions, sent once at the start of a session as part of the first message: the person's
    own AGENTS.md, the project's and where the skills are. *project* is False in a folder the person does not trust,
    whose AGENTS.md and skills are then left out.
    Nothing is added for what is not there, so a session without these files starts as it always did."""
    snapshot = context_files.read(cwd, project, strict=False)
    block = snapshot.render(environment(cwd, model=model, command_shell=command_shell), max_chars)
    if preamble is not None:
        preamble.update(base=block, files=snapshot.baseline())
    return block
