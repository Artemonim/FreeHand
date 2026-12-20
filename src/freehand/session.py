"""Sessions on disk, user settings, and the context the first message carries (environment, AGENTS.md).

A session is a runtime directory under $FREEHAND_HOME/sessions/<id>/ with the runtime's usual layout (prompt.md,
config.json, transcript.json, log/, .state/) plus session.json (cwd, created, mode).
"""
from __future__ import annotations

import contextlib
import copy
import json
import os
import platform
import re
import subprocess
import time
import urllib.parse
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator

from freehand import modelmetadata
from freehand.runtime import (atomicfile, auth, bash_jobs, checkpointtool, filelock, filetools, prompt_cache, providers,
                              shellenv, subagent, todotool)
from freehand.runtime.agent import (COMMAND_TOOLS, DEFAULT_CONFIG, VANILLA_TOOLS, Agent, apply_vanilla, base_model,
                                    user_origins)

PROMPT = Path(__file__).resolve().parent / "prompt.md"
DEFAULT_MODEL = "gpt-6.1-sol"
DEFAULT_MODELS = {providers.RESPONSES: DEFAULT_MODEL, providers.ANTHROPIC: "claude-opus-5-5", providers.CHAT: None,
                  providers.COPILOT: "auto"}
DEFAULT_CATALOG_URL = "https://models.dev/api.json"
SUBAGENT_SETTINGS = ("enabled", "default_model", "relay_script", "shell", "max_depth", "default_timeout_s",
                     "max_output_chars", "max_parallel", "audit", "auto_background")
SUBAGENT_ROUTE_FIELDS = ("provider", "model", "reasoning", "description", "timeout_s", "idle_timeout_s",
                         "provider_args", "mode_args", "prompt_file", "prompt_files", "system_prompt",
                         "allow_delegation")
TRASHED_AT = ".trashed-at"
# Appended to the system prompt in web and desktop sessions only, the interfaces that render Markdown images; the
# terminal interface and headless runs keep prompt.md as the paper gives it.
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
USER_SETTINGS = ("model", "reasoning_effort", "api_base", "auth", "api_key_env", "bash_timeout_s", "request_extra",
                 "shell_environment_policy", "retry_budget_s", "request_max_retries", "stream_max_retries",
                 "overload_max_retries", "unbounded_connection_retries", "stream_idle_timeout_ms", "compaction",
                 "progress_updates", "next_question", "command_shell", "send_reasoning",
                 "context_window", "max_output_tokens", "model_options", "service_tier", "subagent", "file_tools",
                 "bash_jobs", "checkpoint_tool", "todo_tool")
RETRY_BUDGET_S = None
PROVIDER_SETTINGS = ("model", "api_base", "auth", "api_key_env", "request_extra", "context_window",
                     "max_output_tokens", "model_options", "service_tier")
PROJECT_FILES = ("AGENTS.md", "CLAUDE.md")     # per directory, the first that exists
# Context windows reported by GET /v1/models on the ChatGPT plan, 2026-10-11; the cache in models.json is preferred.
# Built-in service presets for `freehand login <service>` (label, provider, api_key_env, api_base, default_model).
SERVICES: dict[str, dict[str, Any]] = {
    "openai": {"label": "OpenAI", "provider": providers.RESPONSES, "api_key_env": "OPENAI_API_KEY"},
    "anthropic": {"label": "Anthropic", "provider": providers.ANTHROPIC, "api_key_env": "ANTHROPIC_API_KEY"},
    "openrouter": {"label": "OpenRouter", "provider": providers.CHAT, "api_key_env": "OPENROUTER_API_KEY",
                   "api_base": "https://openrouter.ai/api/v1", "model": "anthropic/claude-opus-5.5"},
    "gemini": {"label": "Google Gemini", "provider": providers.CHAT, "api_key_env": "GEMINI_API_KEY",
               "api_base": "https://generativelanguage.googleapis.com/v1beta/openai",
               "model": "gemini-4-neon"},
    "deepseek": {"label": "DeepSeek", "provider": providers.CHAT, "api_key_env": "DEEPSEEK_API_KEY",
                 "api_base": "https://api.deepseek.com/v1", "model": "deepseek-v4-pro"},
    "kimi": {"label": "Moonshot Kimi", "provider": providers.CHAT, "api_key_env": "MOONSHOT_API_KEY",
             "api_base": "https://api.moonshot.ai/v1", "model": "kimi-k3.1-pro"},
    "kimi-cn": {"label": "Moonshot Kimi (CN)", "provider": providers.CHAT, "api_key_env": "MOONSHOT_API_KEY",
                "api_base": "https://api.moonshot.cn/v1", "model": "kimi-k3.1-pro"},
    "qwen": {"label": "Alibaba Qwen", "provider": providers.CHAT, "api_key_env": "DASHSCOPE_API_KEY",
             "api_base": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "model": "qwen3.8-max"},
    "qwen-cn": {"label": "Alibaba Qwen (CN)", "provider": providers.CHAT, "api_key_env": "DASHSCOPE_API_KEY",
                "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen3.8-max"},
    "zai": {"label": "Z.ai GLM", "provider": providers.CHAT, "api_key_env": "ZAI_API_KEY",
            "api_base": "https://api.z.ai/api/paas/v4", "model": "glm-5.3"},
    "zhipu": {"label": "Zhipu GLM (CN)", "provider": providers.CHAT, "api_key_env": "ZHIPU_API_KEY",
              "api_base": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-5.3"},
    "minimax": {"label": "MiniMax", "provider": providers.CHAT, "api_key_env": "MINIMAX_API_KEY",
                "api_base": "https://api.minimax.io/v1", "model": "MiniMax-M3"},
    "minimax-cn": {"label": "MiniMax (CN)", "provider": providers.CHAT, "api_key_env": "MINIMAX_API_KEY",
                   "api_base": "https://api.minimax.cn/v1", "model": "MiniMax-M3"},
    "xai": {"label": "xAI", "provider": providers.CHAT, "api_key_env": "XAI_API_KEY",
            "api_base": "https://api.x.ai/v1", "model": "grok-4.7"},
    "groq": {"label": "Groq", "provider": providers.CHAT, "api_key_env": "GROQ_API_KEY",
             "api_base": "https://api.groq.com/openai/v1", "model": "openai/gpt-oss-120b"},
    "mistral": {"label": "Mistral", "provider": providers.CHAT, "api_key_env": "MISTRAL_API_KEY",
                "api_base": "https://api.mistral.ai/v1", "model": "mistral-large-4"},
    # A Bedrock API key is sent as the Anthropic SDK's key or a bearer token; both routes have no GET /models, and
    # which models an account may call depends on the account and its region, so the model is only a starting point.
    "bedrock": {"label": "Amazon Bedrock", "provider": providers.ANTHROPIC, "api_key_env": "AWS_BEARER_TOKEN_BEDROCK",
                "api_base": "https://bedrock-runtime.{region}.amazonaws.com/anthropic", "region": "us-east-1",
                "model": "global.anthropic.claude-opus-5-5"},
    "bedrock-openai": {"label": "Bedrock (OpenAI API)", "provider": providers.CHAT,
                       "api_key_env": "AWS_BEARER_TOKEN_BEDROCK",
                       "api_base": "https://bedrock-runtime.{region}.amazonaws.com/openai/v1", "region": "us-east-1",
                       "model": "openai.gpt-oss-120b-1:0"},
    # Azure names a model by the deployment the person made of it, so the model is asked for ("deployment") and the
    # preset's is only the name offered first. Each key variable is the one its vendor's own SDK reads.
    "azure": {"label": "Azure OpenAI", "provider": providers.RESPONSES, "api_key_env": "AZURE_OPENAI_API_KEY",
              "api_base": "https://{resource}.openai.azure.com/openai/v1", "model": DEFAULT_MODEL, "deployment": True},
    "azure-claude": {"label": "Azure Foundry Claude", "provider": providers.ANTHROPIC,
                     "api_key_env": "ANTHROPIC_FOUNDRY_API_KEY",
                     "api_base": "https://{resource}.services.ai.azure.com/anthropic", "model": "claude-opus-5-5",
                     "deployment": True},
    # Vertex AI signs requests with the person's Google Cloud sign-in instead of a key (auth "google"), in their
    # project; the global location, which Google recommends for its newest models, so the project is all that is asked
    "vertex": {"label": "Google Vertex AI", "provider": providers.CHAT, "auth": "google",
               "api_base": "https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/endpoints/openapi",
               "model": "google/gemini-4-neon"},
    "vertex-claude": {"label": "Vertex AI Claude", "provider": providers.ANTHROPIC, "auth": "google",
                      "api_base": "https://aiplatform.googleapis.com/v1/projects/{project}/locations/global",
                      "model": "claude-opus-5-5"},
}
# What a preset's address leaves open ("{region}"), filled in at sign-in: the pattern a value must match, so that no
# value can move the address to another host, and how one is described.
PLACES = {"region": (re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d{1,2}"), "a region name like us-east-1"),
          "resource": (re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?"), "a resource name like my-resource"),
          "project": (re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]"), "a Google Cloud project ID like my-project")}
# Context windows reported by GET /v1/models on the ChatGPT plan, 2026-10-11; the cache in models.json is preferred.
CONTEXT_WINDOWS = {"gpt-6.2-astra": 1050000, "gpt-6.2-sol": 1050000, "gpt-6.1-terra": 1050000,
                   "gpt-6.1-sol": 500000, "gpt-6-astra": 272000, "gpt-6-sol": 272000, "gpt-6-luna": 272000,
                   "gpt-5.6-sol": 272000, "gpt-5.6-terra": 272000, "gpt-5.6-luna": 272000,
                   # Anthropic documented model context windows, 2026-11
                   "claude-fable-5-2": 1000000, "claude-fable-5-1": 1000000, "claude-fable-5": 1000000,
                   "claude-opus-5-5": 1000000,
                   "claude-opus-5": 1000000, "claude-opus-4-8": 1000000, "claude-opus-4-7": 1000000,
                   "claude-opus-4-6": 1000000, "claude-sonnet-4-6": 1000000, "claude-sonnet-5-5": 1000000,
                   "claude-sonnet-5": 1000000, "claude-haiku-5-5": 1000000, "claude-haiku-4-5": 200000,
                   "claude-sonnet-4-5": 200000, "claude-opus-4-5": 200000,
                   # Mainstream third-party models when GET /models omits a context window.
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
MODELS_TTL_S = 24 * 3600
MODEL_DATE_SUFFIX = re.compile(r"-(?:[0-9]{4}|[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})\Z")
INHERITED_MODEL_OPTIONS = ("context_window", "max_output_tokens", "reasoning_effort", "service_tier")


def sessions_dir() -> Path:
    return auth.home() / "sessions"


class SettingsError(ValueError):
    """config.json is there but cannot be used; the message says where and why."""


def settings_path() -> Path:
    return auth.home() / "config.json"


def read_settings() -> dict[str, Any]:
    """The person's settings; {} when there is no file. A file that is not a JSON object raises SettingsError, so
    that nothing goes on as if the settings were the defaults (and nothing writes over what is in the file)."""
    path = settings_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise SettingsError(f"{path} cannot be read ({exc}).") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SettingsError(f"{path} is not valid JSON (line {exc.lineno}, column {exc.colno}: {exc.msg}). Fix it, or "
                            "move the file away to start from the defaults.") from None
    if not isinstance(data, dict):
        raise SettingsError(f"{path} must hold a JSON object ({{...}}), not {type(data).__name__}. Fix it, or move "
                            "the file away to start from the defaults.")
    from freehand.runtime.compaction import validate
    try:
        validate(data.get("compaction"))
        # * Check types only. Unknown nested keys stay in the file for later writers.
        if "subagent" in data:
            subagent.validate_config(data["subagent"])
        if "file_tools" in data:
            filetools.settings(data["file_tools"])
        if "checkpoint_tool" in data:
            checkpointtool.settings(data["checkpoint_tool"])
        if "todo_tool" in data:
            todotool.settings(data["todo_tool"])
        if "bash_jobs" in data:
            bash_jobs.settings(data["bash_jobs"])
        if "prompt_cache" in data:
            prompt_cache.profiles(data["prompt_cache"])
    except ValueError as exc:
        raise SettingsError(f"{path}: {exc}") from None
    return data


def load_settings() -> dict[str, Any]:
    """The settings, or {} when the file cannot be used: the command line refuses to start with such a file
    (cli.main), so this only happens when it breaks while a session is open."""
    try:
        return read_settings()
    except SettingsError:
        return {}


def gateway() -> dict[str, Any] | None:
    """The "gateway" setting: one service that serves GPT through the Responses API and Claude through the Messages
    API with one key (such as LiteLLM), e.g. {"api_base": "http://127.0.0.1:4000/v1", "api_key_env": "..."}.
    With it, the model's name picks the API, for new sessions and for /model."""
    gw = load_settings().get("gateway")
    return gw if isinstance(gw, dict) and gw.get("api_base") else None


def gateway_route(model: str, gw: dict[str, Any]) -> dict[str, Any]:
    """Provider settings for *model* through the gateway: Claude models (a name containing "claude-") take the
    Messages API at the base without /v1 (the SDK adds it), or at gw["anthropic_api_base"]; Gemini models (a name
    containing "gemini-") Chat Completions at the base, since some gateways serve them only there; the rest the
    Responses API. gw["accounts"] (prefix -> account) goes along: the runtime pins those models to that account."""
    base = str(gw["api_base"]).rstrip("/")
    route = {"api_key_env": gw.get("api_key_env"), "auth": "api_key", "accounts": gw.get("accounts")}
    if "claude-" in model:
        return {"provider": providers.ANTHROPIC, **route,
                "api_base": gw.get("anthropic_api_base") or (base[:-3] if base.endswith("/v1") else base)}
    if "gemini-" in model:
        return {"provider": providers.CHAT, "api_base": base, **route}
    return {"provider": providers.RESPONSES, "api_base": base, **route}


@contextlib.contextmanager
def _settings_lock() -> Iterator[None]:
    """Serialize config.json / models.json read-modify-write across concurrent CLI and Web processes."""
    home = auth.home()
    home.mkdir(parents=True, exist_ok=True)
    with filelock.hold(home / "config.lock"):
        yield


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        staged.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        atomicfile.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def write_settings(data: dict[str, Any]) -> None:
    """Through a temporary file, so that an interrupted write leaves the old settings."""
    _atomic_write_json(settings_path(), data)


def save_prompt_cache_profiles(changes: dict[str, dict[str, Any]], *, existing_only: bool = False) -> dict:
    """Merge fields into the latest profiles, including any manually edited TTL."""
    with _settings_lock():
        settings = read_settings()
        block = settings.setdefault("prompt_cache", {})
        profiles = block.setdefault("profiles", {})
        if existing_only and changes.keys() - profiles.keys():
            raise SettingsError("Prompt cache profile not found.")
        updated = {**profiles, **{key: {**profiles.get(key, {}), **fields} for key, fields in changes.items()}}
        prompt_cache.profiles({"profiles": updated})
        if updated != profiles:
            block["profiles"] = updated
            write_settings(settings)
        return updated


def save_keepalive_options(changes: Any) -> dict[str, Any]:
    prompt_cache.KeepAliveOptions.parse(changes)
    with _settings_lock():
        settings = read_settings()
        block = settings.setdefault("prompt_cache", {})
        updated = {**block.get("keepalive", {}), **changes}
        options = prompt_cache.KeepAliveOptions.parse(updated)
        if updated != block.get("keepalive", {}):
            block["keepalive"] = updated
            write_settings(settings)
        return options.public()


def _save_tool_enabled(name: str, changes: Any) -> dict[str, bool]:
    """Update the shared flag without overwriting other settings or future keys."""
    if not isinstance(changes, dict) or changes.keys() != {"enabled"} or type(changes["enabled"]) is not bool:
        raise SettingsError(f"Supply a boolean {name}.enabled setting.")
    with _settings_lock():
        settings = read_settings()
        block = settings.get(name, {})
        if block.get("enabled") != changes["enabled"]:
            settings[name] = {**block, **changes}
            write_settings(settings)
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
    with _settings_lock():
        settings = read_settings()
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
        if merged != previous:
            # * Reserve the initial baseline even if there is no stored object for a legacy copy to match.
            if subagent.LEGACY_SNAPSHOT not in settings:
                settings[subagent.LEGACY_SNAPSHOT] = subagent.snapshot_digest(raw) if isinstance(raw, dict) else None
            settings["subagent"] = config
            write_settings(settings)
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


CONNECTION_SETTINGS = ("provider", "gateway", "reasoning_effort", *PROVIDER_SETTINGS)


def sync_connection(data: dict[str, Any]) -> None:
    """Keep the active profile in step with older CLI and Advanced settings writers."""
    cid = data.get("active_connection")
    profiles = data.get("connections", {})
    if cid and isinstance(profiles, dict) and isinstance(profiles.get(cid), dict):
        profiles[cid]["config"] = {k: data[k] for k in CONNECTION_SETTINGS if k in data}


def model_efforts(config: dict[str, Any], model: str | None = None, *,
                  tables: list[dict[str, dict[str, str]]] | None = None) -> list[str]:
    """The reasoning efforts to offer for *model* (default: the config's) at the config's service: those the service
    publishes, [] when it cannot be set, and every level but "none" when nothing is known (a gateway, say)."""
    name = str(model if model is not None else config.get("model") or "")
    if tables is None:
        tables = [modelmetadata.clean_efforts(models_cache().get("efforts")), modelmetadata.bundled_efforts()]
    found = modelmetadata.efforts(tables, _normalized_api_base(config.get("api_base")), name)
    return list(modelmetadata.DEFAULT_EFFORTS) if found is None else found


def fit_effort(effort: Any, efforts: list[str]) -> Any:
    """The offered level nearest to *effort*, a higher one on a tie; thinking is never turned off in its place."""
    if not efforts or effort in efforts:
        return effort
    levels = modelmetadata.LEVELS
    at = levels.index(effort) if effort in levels else levels.index(DEFAULT_CONFIG["reasoning_effort"])
    choices = [e for e in efforts if e != "none"] or efforts
    return min(choices, key=lambda e: (abs(levels.index(e) - at), -levels.index(e)))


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
        changed.update({k: v for k, v in (options.get(model) or {}).items() if v is not None})
    if not changed.get("context_window"):
        changed["context_window"] = context_window(model, cache=models, provider=config.get("provider"),
                                                   api_base=config.get("api_base"))
    effort = changed.get("reasoning_effort", config.get("reasoning_effort"))
    fitted = fit_effort(effort, model_efforts({**config, **changed}, model, tables=effort_tables))
    if fitted != effort:
        changed["reasoning_effort"] = fitted
    return changed


def save_setting(key: str, value: Any) -> None:
    """Set one key. Raises SettingsError rather than replace a file it could not read."""
    with _settings_lock():
        data = read_settings()
        data[key] = value
        sync_connection(data)
        write_settings(data)


def save_session_setting(config: dict[str, Any], key: str, value: Any) -> None:
    """A model selected in an older connection must not overwrite a different new-session default."""
    with _settings_lock():
        data = read_settings()
        if data.get("active_connection") and config.get("connection_id") != data["active_connection"]:
            return
        if config.get("gateway") != data.get("gateway"):
            return
        if not config.get("gateway"):
            from freehand.connections import identity
            if identity(config) != identity(data):
                return
        data[key] = value
        sync_connection(data)
        write_settings(data)


def service_places(service: str) -> dict[str, str]:
    """What *service*'s address leaves open, each with the value offered first: a region or a project from the
    setting the vendor's own tools read, else the preset's; nothing for a resource, whose name only the person
    knows."""
    preset = SERVICES.get(service) or {}
    places = {}
    for place in re.findall(r"\{(\w+)\}", str(preset.get("api_base") or "")):
        names = {"region": ("AWS_REGION", "AWS_DEFAULT_REGION"),
                 "project": ("GOOGLE_CLOUD_PROJECT", "CLOUDSDK_CORE_PROJECT", "GCLOUD_PROJECT")}.get(place, ())
        value = next((os.environ[name].strip() for name in names
                      if PLACES[place][0].fullmatch(os.environ.get(name, "").strip())), "")
        places[place] = value or str(preset.get(place) or "")
    return places


def place_problem(place: str, value: str) -> str | None:
    """What is wrong with *value* for an address's *place*, in words for the person; None when nothing is."""
    pattern, what = PLACES[place]
    if not value:
        return f"Enter {what}."
    return None if pattern.fullmatch(value) else f"{value!r} is not {what}."


def service_settings(service: str, places: dict[str, str] | None = None, model: str | None = None) -> dict[str, Any]:
    """What a key service sets besides its provider: its address (with *places* filled in), the variable its key is
    saved under and its model (*model*, an Azure deployment's name, else the preset's). Nothing for the two whose
    provider is the service. ValueError when a place is missing or malformed."""
    preset = SERVICES.get(service) or {}
    if not preset.get("api_base"):
        return {}
    base = str(preset["api_base"])
    for place, offered in service_places(service).items():
        value = str((places or {}).get(place) or offered).strip()
        problem = place_problem(place, value)
        if problem:
            raise ValueError(problem)
        base = base.replace("{" + place + "}", value)
    return {"api_base": base, **{k: preset[k] for k in ("api_key_env", "model", "auth") if k in preset},
            **({"model": model} if model else {})}


def service_of(provider: str, api_base: str) -> str | None:
    """The preset an address belongs to, in whichever region it names; None for an address of the person's own."""
    base = str(api_base or "").rstrip("/")
    for name, spec in SERVICES.items():
        own = str(spec.get("api_base") or providers.get(spec["provider"]).api_base).rstrip("/")
        pattern = re.escape(own)
        for place, (allowed, _) in PLACES.items():
            pattern = pattern.replace(re.escape("{" + place + "}"), allowed.pattern)
        if spec["provider"] == provider and re.fullmatch(pattern, base):
            return name
    return None


def set_default_provider(name: str, extra: dict[str, Any] | None = None) -> list[str]:
    """Make *name* the provider of new sessions (with optional preset keys like api_base / api_key_env / model).
    Prior connections are retained as profiles; removed active keys are returned for the CLI notice."""
    from freehand import connections
    with _settings_lock():
        data = read_settings()
        updated, dropped = connections.switch_provider(data, name, extra or {})
        write_settings(updated)
        return dropped


def credentials_problem(cfg: dict[str, Any]) -> str | None:
    """Why a session with this config has nothing to sign its requests with, in words for the person. None when it
    has, and for any service but the two public ones: a gateway or a local server may need no key at all."""
    name = str(cfg.get("provider") or providers.RESPONSES)
    prov = providers.get(name)
    if name == providers.COPILOT:
        from freehand.runtime import copilot
        if not copilot.available():
            return copilot.INSTALL
        return None if copilot.ready() else "Not signed in with GitHub Copilot. Run `freehand login copilot`."
    mode = str(cfg.get("auth") or "auto")
    env = str(providers.key_env(cfg, prov) or "")
    if mode == "google":
        return auth.google_problem()
    if mode == "none" or name == providers.CHAT:
        return None
    if str(cfg.get("api_base") or prov.api_base).rstrip("/") != prov.api_base.rstrip("/"):
        return None
    if name == providers.RESPONSES and mode in ("auto", "chatgpt") and auth.Store().has_login():
        return None                         # (only OpenAI's own address gets the sign-in: agent.plan_signs)
    if mode in ("auto", "api_key") and providers.api_key(env):
        return None
    if name == providers.ANTHROPIC:
        return (f"No Anthropic API key. Save one with `freehand login anthropic`, or set {env}.\n"
                "(Claude subscriptions cannot be used; Claude models need an API key.)")
    if mode == "chatgpt":
        return "Not signed in with ChatGPT. Run `freehand login`."
    return ("Not signed in. One of these sets Freehand up:\n"
            "  freehand login             sign in with ChatGPT (uses your Plus or Pro plan)\n"
            f"  freehand login openai      save an OpenAI API key (or set {env})\n"
            "  freehand login anthropic   save an Anthropic API key and use Claude models")


def models_cache() -> dict[str, Any]:
    try:
        data = json.loads((auth.home() / "models.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _normalized_api_base(api_base: str | None) -> str:
    """Endpoint identity for model lists and connection matching, without URL credentials or parameters."""
    if not isinstance(api_base, str) or not api_base:
        return ""
    try:
        parts = urllib.parse.urlsplit(api_base)
        host, port = parts.hostname, parts.port
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not host or "\\" in parts.netloc or any(c.isspace() for c in host):
        return ""
    host = host.lower()
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != (443 if scheme == "https" else 80):
        authority += f":{port}"
    return f"{scheme}://{authority}{parts.path.rstrip('/')}"


def _model_source_key(provider: str, api_base: str | None) -> str:
    if not api_base and provider in providers.PROVIDERS:
        api_base = providers.get(provider).api_base
    base = _normalized_api_base(api_base)
    return f"{provider}|{base}" if provider and base else ""


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _valid_context_window(value: Any) -> int | None:
    return value if type(value) is int and 0 < value <= 100_000_000 else None


def refresh_models(token: str | None, api_base: str, provider: str = providers.RESPONSES,
                   timeout: float = 60) -> list[dict[str, Any]]:
    """Fetch the model list with its metadata (context windows) and cache it in $FREEHAND_HOME/models.json."""
    if provider == providers.ANTHROPIC:
        # * None lets the SDK pick up credentials from the environment even for a custom address.
        with providers.anthropic_client(token or "", api_base, max_retries=0, timeout=timeout) as client:
            # One page is enough for discovery; iterating the SDK pager can issue unbounded requests.
            models = [{"slug": m.id, "display_name": m.display_name,
                       "context_window": _valid_context_window(m.max_input_tokens),
                       "visibility": "list"} for m in client.models.list(limit=1000).data]
    else:
        data = _mapping(auth.get_json(f"{api_base.rstrip('/')}/models", token, timeout=timeout))
        if isinstance(data.get("models"), list):
            models = [m for m in data["models"] if isinstance(m, dict)]
            for m in models:
                if "context_window" in m:
                    m["context_window"] = _valid_context_window(m["context_window"])
        elif isinstance(data.get("data"), list):
            models = [
                {"slug": m.get("id"), "display_name": m.get("name") or m.get("display_name"),
                 "context_window": (_valid_context_window(m.get("context_window"))
                                    or _valid_context_window(m.get("context_length"))
                                    or _valid_context_window(m.get("max_model_len"))
                                    or _valid_context_window(m.get("input_token_limit"))
                                    or _valid_context_window(_mapping(m.get("top_provider")).get("context_length")))}
                for m in data["data"] if isinstance(m, dict)
            ]
        else:
            raise ValueError("Expected a model list.")
    models = [m for m in models if isinstance(m.get("slug"), str) and m["slug"]]
    key = _model_source_key(provider, api_base)
    with _settings_lock():
        cache = models_cache()
        known = _mapping(cache.get("models"))
        sources = _mapping(cache.get("sources"))
        source = _mapping(sources.get(key))
        scoped = _mapping(source.get("models"))
        # * Merge independently so a partial reply never imports another service's limits into this source.
        for m in models:
            slug = m.get("slug")
            if not isinstance(slug, str) or not slug:
                continue
            fields = {k: m[k] for k in ("display_name", "context_window", "visibility", "input_modalities")
                      if m.get(k) is not None}
            scoped[slug] = {**_mapping(scoped.get(slug)), **fields}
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
        _atomic_write_json(auth.home() / "models.json", cache)
    return models


def sync_catalog(url: str | None = None, timeout: float = 15.0) -> int:
    """Sync model context windows and per-token pricing from an external JSON catalog (default: models.dev/api.json)
    into models.json, including output limits and capabilities. Returns the number of updated model entries;
    returns 0 if catalog sync is disabled."""
    settings = load_settings()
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
    with _settings_lock():
        cache = models_cache()
        known = _mapping(cache.get("models"))
        for slug, entry in updates.items():
            known[slug] = {**_mapping(known.get(slug)), **entry}
            if "context_window" in entry:
                known[slug].pop("context_window_source", None)
        now = time.time()
        cache.update(fetched=now, catalog_synced=now, models=known, efforts=efforts or cache.get("efforts") or {},
                     prompt_cache_pricing=scoped_prices or cache.get("prompt_cache_pricing") or {})
        _atomic_write_json(auth.home() / "models.json", cache)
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
    if provider:
        key = _model_source_key(provider, api_base)
    else:
        base = _normalized_api_base(api_base)
        matches = [k for k in sources if base and k.partition("|")[2] == base]
        key = matches[0] if len(matches) == 1 else ""
    source = _mapping(sources.get(key)) if key else {}
    return _mapping(source.get("models")), cache, key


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


def _connection_model_options(settings: dict[str, Any], provider: str, target: str) -> dict[str, Any]:
    """Only unambiguous model preferences can follow a provider selection without a connection ID."""
    if not target:
        return {}
    default_base = providers.get(provider).api_base
    matches = []
    for profile in _mapping(settings.get("connections")).values():
        cfg = _mapping(_mapping(profile).get("config"))
        if _mapping(cfg.get("gateway")).get("api_base") or (cfg.get("provider") or providers.RESPONSES) != provider:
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


def new_config(cwd: Path, *, interactive: bool, overrides: dict[str, Any] | None = None,
               settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """The config.json a session started in *cwd* now would get: the settings, the gateway's route, the overrides."""
    if settings is None:
        settings = load_settings()
    overrides = overrides or {}
    gw = settings.get("gateway")
    gw = gw if isinstance(gw, dict) and gw.get("api_base") else None
    left_gateway = bool(gw and overrides.get("provider"))
    if left_gateway:
        gw = None
    redirected = False
    if gw and "api_base" in overrides:
        target = _normalized_api_base(overrides["api_base"])
        redirected = not target or target != _normalized_api_base(gw.get("api_base"))
        if redirected:
            gw = None
    route = None
    if gw:
        model = str(overrides.get("model") or settings.get("model") or DEFAULT_MODEL)
        route = {"model": model, **gateway_route(model, gw)}
    active = settings.get("provider") or providers.RESPONSES
    name = (route or {}).get("provider") or overrides.get("provider") or active
    prov = providers.get(name)
    config: dict[str, Any] = {"provider": name, "model": DEFAULT_MODELS.get(name),
                              "reasoning_effort": DEFAULT_CONFIG["reasoning_effort"], "workdir": str(cwd),
                              "auth": "auto",
                              "api_key_env": None, "retry_budget_s": RETRY_BUDGET_S}
    if prov.api_base:
        config["api_base"] = prov.api_base
    same = bool(route) or (active == name and not left_gateway)
    config.update({k: v for k, v in settings.items() if k in USER_SETTINGS and (same or k not in PROVIDER_SETTINGS)})
    config.update(route or {})
    # * Model limits and effort recommendations depend on the destination, even within one provider.
    if "api_base" in overrides:
        config["api_base"] = overrides["api_base"]
    target = _normalized_api_base(overrides.get("api_base", config.get("api_base") or prov.api_base))
    changed_base = "api_base" in overrides and (
        not target or target != _normalized_api_base(settings.get("api_base") or providers.get(active).api_base))
    switched = redirected or (route is None and (not same or changed_base))
    if switched:
        for key in ("accounts", "request_extra", "context_window", "max_output_tokens", "service_tier"):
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
    config["gateway"] = gw
    config["connection_id"] = settings.get("active_connection") or "current"
    config["model_defaults"] = {k: overrides.get(k, config.get(k)) for k in
                                ("reasoning_effort", "context_window", "max_output_tokens",
                                 "request_extra", "service_tier")}
    model = str(overrides.get("model") or config.get("model") or "")
    config.update(model_changes(config, model))
    config.update(overrides)
    if "context_window" not in config and config.get("model"):
        config["context_window"] = context_window(str(config["model"]), provider=config.get("provider"),
                                                  api_base=config.get("api_base"))
    config["reasoning_effort"] = fit_effort(config.get("reasoning_effort"), model_efforts(config))
    # * A named key or sign-in mode would otherwise be reused unconditionally at the new address.
    if switched and "api_key_env" not in overrides:
        config["api_key_env"] = None
    if switched and "auth" not in overrides:
        config["auth"] = "auto"
    config["api_key_env"] = providers.key_env(config, providers.get(config.get("provider")))
    apply_vanilla(config)
    return config


def create(cwd: Path | None, *, interactive: bool, overrides: dict[str, Any] | None = None,
           project: bool = True, worktree: dict[str, Any] | None = None, web: bool = False) -> Path:
    # * A delegated headless child uses one UUID for both the relay session and the runtime's provider identity.
    sid = uuid.uuid4().hex
    if interactive or not os.environ.get(shellenv.ENV_SUBAGENT_DEPTH):
        sid = time.strftime("%Y%m%d-%H%M%S") + "-" + sid[:6]
    d = sessions_dir() / sid
    d.mkdir(parents=True)
    if cwd is None:
        project = False
        # Outside the session: trashing its conversation must not remove files a branch still works on.
        cwd = (auth.home() / "workspaces" / sid).resolve()
        cwd.mkdir(parents=True)
    prompt = PROMPT.read_text(encoding="utf-8")
    prompt += DISPLAY_NOTE if web else ""
    (d / "prompt.md").write_text(prompt + (INTERACTIVE_NOTE if interactive else ""), encoding="utf-8")
    config = new_config(cwd, interactive=interactive, overrides=overrides)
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
    config.setdefault("project_instructions", project and trust(cwd) is True)
    if not project:
        config.update(workdir=str(cwd), project_instructions=False)
    (d / "config.json").write_text(json.dumps(config, indent=1) + "\n", encoding="utf-8")
    info = {"id": sid, "cwd": str(cwd), "project": str(cwd) if project else None,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "interactive": interactive}
    if worktree and project:
        info.update(project=str(worktree["project"]), worktree={k: str(worktree.get(k) or "")
                                                                 for k in ("branch", "base")})
    (d / "session.json").write_text(json.dumps(info, indent=1) + "\n", encoding="utf-8")
    return d


def project_path(info: dict[str, Any]) -> str | None:
    """The selected folder, not the working directory; older sessions were always started in a project."""
    return info.get("project", info.get("cwd"))


def copy_path_fields(d: Path) -> dict[str, str]:
    """Shell-only sessions can exist before the first model turn writes a transcript."""
    directory = d.absolute()
    transcript = directory / "transcript.json"
    if transcript.is_file():
        return {"transcript_path": str(transcript)}
    return {"session_folder_path": str(directory)}


def header(d: Path) -> dict[str, Any]:
    """Read the session description and fallback title without opening the active turn's state files."""
    try:
        data = json.loads((d / "session.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    data["title"] = data.get("title") or first_user_text(d)
    return data


def info(d: Path) -> dict[str, Any]:
    data = header(d)
    if not data:
        return {}
    try:
        meta = json.loads((d / ".state" / "meta.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    data["turns"] = meta.get("turn", 0)
    data["updated"] = (d / ".state" / "meta.json").stat().st_mtime if meta else (d / "session.json").stat().st_mtime
    # when the person last sent a message: what lists are ordered by, so a session does not move while it works
    try:
        records = json.loads((d / "messages.json").read_text(encoding="utf-8"))
        data["asked"] = float(records[-1]["time"]) if records else 0.0
        data["has_messages"] = bool(records)
    except (FileNotFoundError, ValueError, KeyError, TypeError, IndexError):
        data["asked"], data["has_messages"] = 0.0, False
    data["asked"] = data["asked"] or data["updated"]
    data["path"] = d
    data["meta"] = meta
    return data


def _transcript_items(d: Path) -> list[dict[str, Any]]:
    """Read transcript.json whether wrapped in {"items": [...]} or edited as a bare list."""
    try:
        data = json.loads((d / "transcript.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return []
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    return [it for it in items if isinstance(it, dict)]


def first_user_text(d: Path) -> str:
    """The person's first words in the session, without the context block that precedes them."""
    for it in _transcript_items(d):
        if it.get("role") == "user":
            content = it.get("content") or []
            # Chat Completions keeps a message without images as a bare string, the other APIs as a list of parts
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "".join(c["text"] for c in content if isinstance(c, dict) and isinstance(c.get("text"), str))
            else:
                text = ""
            from freehand import export
            shown = export.user_text(text)
            # * A command template can fence the skill call, leaving its generated header in the fallback title.
            if shown.startswith("<invoked_skill "):
                with contextlib.suppress(OSError):
                    for ev in export.journal(d):
                        if ev.get("kind") == "user" and not ev.get("context_only") and ev.get("text") == text:
                            if isinstance(display := ev.get("display"), str):
                                shown = display.strip()
                            break
            return clip_title(shown.splitlines()[0]) if shown else ""
    return ""


def clip_title(line: str, limit: int = 80) -> str:
    """A first line too long to be a title, ended at a word with an ellipsis: cut mid-word, it reads as a fault."""
    if len(line) <= limit:
        return line
    cut = line[:limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:                            # text without spaces (Chinese, a path) is cut where it is
        cut = cut[:space]
    return cut.rstrip(" ,;:-") + "…"


def all_sessions() -> list[dict[str, Any]]:
    """Every session the person has sent a message in, or that has run a model call; the one they wrote to last
    first."""
    root = sessions_dir()
    if not root.is_dir():
        return []
    found = [info(d) for d in root.iterdir() if d.is_dir() and (d / "session.json").exists()]
    return sorted((s for s in found if s.get("turns") or s.get("has_messages")), key=lambda s: s["asked"],
                  reverse=True)


def find(prefix: str) -> Path | None:
    root = sessions_dir()
    matches = [d for d in root.iterdir() if d.is_dir() and d.name.startswith(prefix)] if root.is_dir() else []
    return matches[0] if len(matches) == 1 else None


def check_rewind(agent: Agent) -> None:
    """Validate the chosen history under the foreground lease, before restoring any files."""
    if agent.has_background_jobs() or agent.sync():
        raise ValueError("This conversation changed. Review it before rewinding.")


def history_boundary(meta: dict[str, Any], items: list[dict[str, Any]], provider: str) -> None:
    """Make the explicitly selected history the rollback baseline for subsequent edits."""
    meta["user_origins"] = user_origins(meta, items, provider=provider)
    meta["transcript_edit_pending"] = False
    meta.pop("rollback_user_origins", None)
    meta.pop("pending_edit_report", None)
    meta.pop("model_retry", None)


def save_rewind_meta(agent: Agent, *, conversation: bool) -> dict[str, Any] | None:
    """Keep the notice through a restart without appending a plan or a reminder to the transcript."""
    state = agent.todo_state()
    retry = agent.meta.pop("model_retry", None)
    if state["todos"]:
        agent.meta["todos_preserved"] = True
    elif not conversation:
        if retry is not None:
            agent.save_meta()
        return None
    agent.save_meta()
    if not conversation:
        # * Wake other lease holders without marking any conversation history as discarded.
        agent.journal("todos_preserved")
        return {**state, "todos_preserved": True}
    return None


def rewind_conversation(agent: Agent, cut: int, users: int, *, acquire_lock: bool = True) -> None:
    """Remove pending notifications by their launch position, not the time they completed."""
    from freehand import export

    # * Callers holding the lease already validated the history before restoring files.
    with agent._session_lock() if acquire_lock else contextlib.nullcontext():
        if acquire_lock:
            check_rewind(agent)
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
        agent.subagent_jobs.forget(discarded)
        agent.bash_jobs.forget(commands)
        agent.items = agent.items[:cut]
        history_boundary(agent.meta, agent.items, agent.provider.name)
        agent.edited_pending = False
        agent.context_est = None
        agent.save_transcript()
        agent.journal("rewind", users=users)
        save_rewind_meta(agent, conversation=True)


def copy_journal(d: Path, new: Path) -> None:
    """Mark a branch boundary so unfinished children remain owned only by the source."""
    import shutil

    (new / "log").mkdir(exist_ok=True)
    source, target = d / "log" / "journal.jsonl", new / "log" / "journal.jsonl"
    if source.exists():
        shutil.copy2(source, target)
        with target.open("ab+") as stream:
            if stream.tell():
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b"\n":
                    stream.write(b"\n")
            stream.write(b'{"kind":"fork"}\n')


def fork(d: Path, items: list[dict[str, Any]] | None = None, messages: list[dict[str, Any]] | None = None,
         rewind_users: int | None = None, *, acquire_lock: bool = True) -> Path:
    """A new session in *d*'s folder holding its conversation: the transcript (or *items*, the part of it kept),
    the journal it is shown from (with a rewind of every message from number *rewind_users* on), the message
    records (or *messages*), the images and the file snapshots; titled "… (branch)". *d* is left as it is, and so
    are the files in the folder: both sessions work on them. (/fork in the terminal, `--resume ID --fork`.)"""
    # * The terminal holds its Agent's lease before reading items, including when it owns a live job.
    with exclusive_lock(d) if acquire_lock else contextlib.nullcontext():
        return _fork_locked(d, items, messages, rewind_users)


def _fork_locked(d: Path, items: list[dict[str, Any]] | None, messages: list[dict[str, Any]] | None,
                 rewind_users: int | None) -> Path:
    import shutil

    if items is None:
        items = _transcript_items(d)
    src = info(d)
    new = create(Path(src.get("cwd") or Path.cwd()), interactive=bool(src.get("interactive", True)),
                 project=project_path(src) is not None)
    for name in ("config.json", "prompt.md", "snapshots.json", "todos.json"):
        if (d / name).exists():
            shutil.copy2(d / name, new / name)
    for name in ("images", "snapshots.git"):
        if (d / name).is_dir():
            shutil.copytree(d / name, new / name)
    copy_journal(d, new)
    meta = {}
    try:
        meta = json.loads((d / ".state" / "meta.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        pass
    if rewind_users is not None:                    # what came after, taken back as a rewind takes it back
        with open(new / "log" / "journal.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": round(time.time(), 3), "turn": meta.get("turn", 0), "kind": "rewind",
                                "users": rewind_users}) + "\n")
    if messages is None:
        try:
            messages = json.loads((d / "messages.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            messages = []
    _atomic_write_json(new / "messages.json", messages)
    (new / ".state").mkdir(exist_ok=True)
    meta = {**meta, "status": "idle", "finish_summary": None}
    copy = Agent(new)                               # writes the transcript with its hash and last good copy
    history_boundary(meta, items, meta.get("transcript_provider") or copy._transcript_provider())
    _atomic_write_json(new / ".state" / "meta.json", meta)
    copy.log_to_stderr = False
    copy.start()
    copy.items = list(items)
    copy.save_transcript()
    copy.save_meta()
    title = src.get("title") or "Untitled"
    set_title(new, title if title.endswith("(branch)") else f"{title} (branch)")
    return new


@contextlib.contextmanager
def exclusive_lock(d: Path) -> Iterator[None]:
    """Keep the source stable during a copy or removal by a caller without a local Agent."""
    lock = filelock.session_lock_path(d)
    lock.parent.mkdir(exist_ok=True)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(filelock.hold(lock, blocking=False))
        except BlockingIOError:
            raise RuntimeError("the model is working in that session in another Freehand; stop it there "
                               "first") from None
        yield


removal_lock = exclusive_lock


def trash(d: Path) -> Path:
    """Take a session out of every list by moving it to trash/ under Freehand's home (as the web's delete does):
    not deleted, so a mistake can be undone by moving it back. Refused while a turn runs in it elsewhere."""
    # Taken even when no turn has made the lock file yet (a branch that never ran), and held until the folder has
    # moved: a turn starting meanwhile in another Freehand is refused instead of writing into it.
    with removal_lock(d):
        return _move_to_trash(d)


def _move_to_trash(d: Path) -> Path:
    import shutil
    target = auth.home() / "trash" / d.name
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target = target.with_name(f"{d.name}-{int(time.time())}")
    # Write the timestamp before the session becomes visible to gc.
    (d / TRASHED_AT).touch()
    shutil.move(str(d), str(target))
    return target


def set_title(d: Path, title: str) -> None:
    path = d / "session.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["title"] = title
    _atomic_write_json(path, data)


TITLE_PROMPT = ("You name conversations. Given the start of one, reply with a title for it and nothing else: at most "
                "six words, in the language the person writes in, without quotes, Markdown or a full stop. Do not "
                "call a tool.")


def auto_titles() -> bool:
    return load_settings().get("session_titles", "auto") != "off"


def auto_title(d: Path) -> str | None:
    """Name a session after its first exchange, with one small call to its own model, and keep the name. Nothing is
    done when the person named it already, or when the call fails: the first line of their message stays the name.
    The model of the session never sees this call, and its tokens are not in the session's cost."""
    import tempfile

    from freehand import export
    from freehand.runtime.agent import Agent
    if json.loads((d / "session.json").read_text(encoding="utf-8")).get("title"):
        return None
    entries = list(export.timeline(d))
    asked = next((e["text"] for e in entries if e["kind"] == "user" and not e.get("queued")), "").strip()
    said = next((e["text"] for e in entries if e["kind"] == "assistant"), "").strip()
    if not asked:
        return None
    cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="freehand-title-") as td:
        h = Path(td) / "title"
        h.mkdir()
        cfg.update({"workdir": td, "reasoning_effort": "low", "max_turns": 1, "status_line": False,
                    "progress_updates": False, "overload_max_retries": 0})
        (h / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        (h / "prompt.md").write_text(TITLE_PROMPT, encoding="utf-8")
        agent = Agent(h)
        agent.log_to_stderr = False
        try:
            agent.start()
            text = f"The person wrote:\n{asked[:2000]}" + (f"\n\nThe reply began:\n{said[:1000]}" if said else "")
            agent.items = [agent.provider.user([{"type": "input_text", "text": text}])]
            _, calls, reply = agent.provider.digest(agent.call_model(), False)
        except Exception:  # noqa: BLE001  -- a name is a nicety: any failure leaves the session as it was
            return None
    title = clean_title(reply)
    if not title or calls or json.loads((d / "session.json").read_text(encoding="utf-8")).get("title"):
        return None                                   # named by the person meanwhile: theirs stays
    set_title(d, title)
    return title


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
            elif ev.get("tool") == "checkpoint":
                out += ["### checkpoint", "", *export._fenced(str((result or {}).get("summary") or "incomplete")), ""]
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
            from freehand.ui import viewed_note
            out += [f"> ◉ The model viewed {viewed_note(ev['viewed'])}", ""]
        elif kind == "transcript_edit":
            who = "You edited" if ev.get("when") == "between turns" else "The model edited"
            from freehand.ui import edit_note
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


def for_cwd(cwd: Path, interactive_only: bool = True) -> list[dict[str, Any]]:
    """Sessions started in *cwd* (the interactive ones, unless told otherwise), most recently used first."""
    root = sessions_dir()
    if not root.is_dir():
        return []
    found = [info(d) for d in root.iterdir() if d.is_dir()]
    return sorted((s for s in found if s.get("cwd") == str(cwd) and (s.get("turns") or s.get("has_messages"))
                   and (s.get("interactive") or not interactive_only)), key=lambda s: s["asked"], reverse=True)


# ---- context for the first message ------------------------------------------------------------------------------- #
# Git run by Freehand itself in a folder nobody has looked at yet: a repository's own .git/config can name a command
# (core.fsmonitor) that `git ls-files` or `git status` would run, so opening a folder would run code from it.
GIT = ("git", "-c", "core.fsmonitor=false")


def _project_git(cwd: Path, *args: str) -> bytes:
    # * An inherited GIT_DIR or GIT_WORK_TREE must not redirect a trust lookup to another repository.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    return subprocess.run(shellenv.git_command(*GIT[1:], *args), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=5, check=True).stdout


def _decode_git_path(raw: bytes) -> str:
    return raw.decode("utf-8") if os.name == "nt" else os.fsdecode(raw)


def _rev_parse_path(cwd: Path, option: str) -> Path:
    # * A POSIX path can contain line breaks and end in a carriage return or spaces.
    raw = _project_git(cwd, "rev-parse", option)
    if not raw.endswith(b"\n") or b"\x00" in raw:
        raise ValueError("invalid rev-parse output")
    raw = raw[:-1]
    if os.name == "nt":
        raw = raw.removesuffix(b"\r")
    path = _decode_git_path(raw)
    if not path:
        raise ValueError("empty rev-parse path")
    return Path(path)


def git_root(cwd: Path) -> Path | None:
    try:
        return _rev_parse_path(cwd, "--show-toplevel")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _validated_git_root(cwd: Path) -> Path | None:
    try:
        resolved_cwd = cwd.resolve(strict=True)
        root = _rev_parse_path(resolved_cwd, "--show-toplevel")
        if not root.is_absolute():
            return None
        resolved_root = root.resolve(strict=True)
        if not resolved_cwd.is_relative_to(resolved_root):
            return None
        if resolved_root != resolved_cwd:
            # * A nested repository can point core.worktree at an ancestor with a different Git directory.
            cwd_git_dir = (resolved_cwd / _rev_parse_path(resolved_cwd, "--git-dir")).resolve(strict=True)
            root_git_dir = (resolved_root / _rev_parse_path(resolved_root, "--git-dir")).resolve(strict=True)
            if cwd_git_dir != root_git_dir:
                return None
        return root
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None


def project_key(cwd: Path) -> str:
    """What a trust decision is recorded for: the repository a folder is in, or the folder itself."""
    resolved = cwd.resolve()
    return str(_validated_git_root(resolved) or resolved)


def _worktree_identity(root: Path) -> tuple[Path, Path, Path]:
    top = _rev_parse_path(root, "--show-toplevel")
    private = _rev_parse_path(root, "--git-dir")
    common = _rev_parse_path(root, "--git-common-dir")
    if not top.is_absolute() or top.resolve(strict=True) != root:
        raise ValueError("inconsistent worktree root")
    return top, (root / private).resolve(strict=True), (root / common).resolve(strict=True)


def _main_project_key(root: Path) -> str | None:
    """Only a live linked worktree registered alongside its main worktree can inherit trust."""
    try:
        root = root.resolve(strict=True)
        _, private, common = _worktree_identity(root)
        if private == common:
            return None
        raw = _project_git(root, "worktree", "list", "--porcelain", "-z")
        if not raw.endswith(b"\0\0"):
            return None
        # * The first record identifies the main worktree. Never promote a later record if it is stale.
        records: dict[Path, bool] = {}
        for block in raw[:-2].split(b"\0\0"):
            fields = block.split(b"\0")
            if not fields[0].startswith(b"worktree "):
                return None
            keys = [field.partition(b" ")[0] for field in fields]
            path = Path(_decode_git_path(fields[0][len(b"worktree "):]))
            if (not path.is_absolute() or len(set(keys)) != len(keys)
                    or not (b"HEAD" in keys or b"bare" in keys)):
                return None
            registered = path.resolve()
            if registered in records:
                return None
            records[registered] = b"bare" not in keys and b"prunable" not in keys
        main = next(iter(records))
        if main == root or not records[main] or not records.get(root) or not main.is_dir():
            return None
        top, main_private, main_common = _worktree_identity(main)
        if main_private != common or main_common != common:
            return None
        # * Use the verified --show-toplevel spelling, as project_key does, without a second Git lookup.
        return str(top)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None


def trust(cwd: Path) -> bool | None:
    """True or False once the person has said whether they trust this folder (`projects` in config.json), else None."""
    projects = load_settings().get("projects")
    if not isinstance(projects, dict) or not projects:
        return None
    cwd = cwd.resolve()
    root = _validated_git_root(cwd)
    key = str(root or cwd)
    if key not in projects:
        if root is None:
            return None
        key = _main_project_key(root)
        if key is None:
            return None
    # * A malformed local decision also blocks inheritance.
    level = projects.get(key)
    return {"trusted": True, "untrusted": False}.get(level) if isinstance(level, str) else None


def set_trust(cwd: Path, trusted: bool) -> None:
    with _settings_lock():
        data = read_settings()
        projects = dict(data["projects"]) if isinstance(data.get("projects"), dict) else {}
        projects[project_key(cwd)] = "trusted" if trusted else "untrusted"
        data["projects"] = projects
        write_settings(data)


def project_files(cwd: Path) -> list[Path]:
    """AGENTS.md (or CLAUDE.md) from the repository root down to cwd, outermost first."""
    cwd = cwd.resolve()
    root = git_root(cwd) or cwd
    dirs = [cwd] + [p for p in cwd.parents if root == p or root in p.parents]
    found = []
    for d in reversed(dirs):
        for name in PROJECT_FILES:
            if (d / name).is_file():
                found.append(d / name)
                break
    return found


def environment(cwd: Path, model: str | None = None) -> str:
    now = datetime.now().astimezone()
    offset = now.strftime("%z")
    system = platform.system()
    os_name = f"macOS {platform.mac_ver()[0]}" if system == "Darwin" else f"{system} {platform.release()}"
    shell = Path(os.environ.get("SHELL") or "sh").name
    lines = [f"cwd: {cwd}", f"os: {os_name} ({platform.machine()})", f"shell: {shell} (commands run in bash -lc)",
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


def user_file() -> Path | None:
    """The person's own instructions for every session: AGENTS.md in $FREEHAND_HOME."""
    f = auth.home() / "AGENTS.md"
    return f if f.is_file() else None


def front_matter(text: str | Iterator[str]) -> dict[str, str]:
    """The `key: value` lines between the two `---` lines that open a SKILL.md; a value may be quoted, or run over
    indented lines after `>` or `|`. Nothing else of YAML is read: a skill needs its name and description only."""
    lines = iter(text.splitlines()) if isinstance(text, str) else text
    if next(lines, "").strip() != "---":
        return {}
    out: dict[str, str] = {}
    key = None
    for line in lines:
        if line.rstrip() == "---":
            break
        if key and line[:1] in (" ", "\t"):
            out[key] = (out[key] + " " + line.strip()).strip()
            continue
        name, sep, value = line.partition(":")
        if not sep or not name.strip() or name.lstrip().startswith("#"):
            continue
        key, value = name.strip(), value.strip()
        if value in (">", "|", ">-", "|-"):
            value = ""
        elif len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            value = value[1:-1]
        out[key] = value
    return out


def skill_dirs(cwd: Path, project: bool = True) -> list[Path]:
    """Where skills are looked for: the person's own, then (in a folder they trust) the repository's and cwd's."""
    dirs = [Path.home() / ".agents" / "skills", auth.home().absolute() / "skills"]
    if project:
        cwd = cwd.resolve()
        for base in dict.fromkeys([git_root(cwd) or cwd, cwd]):
            dirs += [base / ".agents" / "skills", base / ".freehand" / "skills"]
    return dirs


def skills(cwd: Path, project: bool = True) -> list[dict[str, str]]:
    """Skills as the Agent Skills format has them: a directory with a SKILL.md that opens with a name and a
    description. One entry per name; a later directory (the project's) replaces an earlier one (the person's)."""
    found: dict[str, dict[str, str]] = {}
    for root in skill_dirs(cwd, project):
        for f in sorted(root.glob("*/SKILL.md")) if root.is_dir() else []:
            try:
                with f.open(encoding="utf-8-sig", errors="replace") as source:
                    meta = front_matter(source)
            except OSError:
                continue
            name = meta.get("name") or f.parent.name
            found[name] = {"name": name, "description": " ".join((meta.get("description") or "").split())[:500],
                           "path": str(f), "model_invocation": _model_invocation(meta.get("disable-model-invocation"))}
    return list(found.values())


def _model_invocation(value: str | None) -> bool:
    """Whether a skill may be offered to the model. `disable-model-invocation: true` (or yes) in a SKILL.md's
    frontmatter keeps it out of the model's context while leaving it available to the person as a slash command."""
    return (value or "").strip().lower() not in ("true", "yes", "1")


def context_block(cwd: Path, max_chars: int = 40000, project: bool = True, command_shell: str = "bash",
                  mcp_names: list[str] | None = None, model: str | None = None) -> str:
    """Environment and instructions, sent once at the start of a session as part of the first message: the person's
    own AGENTS.md, the project's, where the skills are, and which MCP servers there are. *project* is False in a
    folder the person does not trust, whose AGENTS.md and skills are then left out.
    Nothing is added for what is not there, so a session without these files starts as it always did."""
    parts = [f"<environment>\n{environment(cwd, model=model)}\n</environment>"]
    mine = user_file()
    for f, tag in ([(mine, "user_instructions")] if mine else []) + [
            (f, "project_instructions") for f in (project_files(cwd) if project else [])]:
        text = f.read_text(encoding="utf-8", errors="replace")
        if len(text) > max_chars:
            text = text[:max_chars] + f"\n…[truncated; full file: {f}]"
        parts.append(f'<{tag} path="{f}">\n{text.strip()}\n</{tag}>')
    listed = [s for s in skills(cwd, project) if s["model_invocation"]]
    if listed:
        rows = "\n".join(f"- {s['name']}: {s['description']} ({s['path']})" for s in listed)
        parts.append("<skills>\nAvailable skills. Explicit invocations include the full instructions "
                     f"in the request.\n{rows}\n</skills>")
    from freehand import mcp
    names = list(mcp.servers(load_settings())) if mcp_names is None else mcp_names
    if names:
        parts.append(mcp.note(names, own_command(command_shell) + " mcp", command_shell))
    return "<context>\n" + "\n".join(parts) + "\n</context>\n\n"


def own_command(command_shell: str = "bash") -> str:
    """How a command the model runs reaches this Freehand: `freehand` when that name on PATH is this installation,
    else this interpreter (a source checkout, or a PATH without the installation's directory). The desktop app's
    bundled CLI is the program itself, not a Python that takes `-m`."""
    import shlex
    import shutil
    import sys
    found = shutil.which("freehand")
    if found and Path(found).resolve().parent == Path(sys.executable).parent:
        return "freehand"
    module = "" if getattr(sys, "frozen", False) else " -m freehand"
    if command_shell in {"pwsh", "powershell"}:
        from freehand.runtime.winshell import quote_powershell

        return f"& {quote_powershell(sys.executable)}{module}"
    if command_shell == "cmd":
        return f'"{sys.executable}"{module}'
    return f"{shlex.quote(sys.executable)}{module}"
