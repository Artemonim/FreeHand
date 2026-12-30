"""Route policy inheritance and provider identity classification. Standard library only, Python 3.12+.

Pure helpers shared by parent route selection (subagent.py) and child/guard checks. They never read settings or
credential files themselves: callers pass the environment mapping and saved connection data they already own.

Env wire format (values in the three guard variables below) is always a compact JSON list of strings:
- ``FREEHAND_SUBAGENT_ALLOWED_MODELS`` and ``FREEHAND_SUBAGENT_ALLOWED_TOOLS``: absent key = neutral (``None``);
  ``[]`` = zero allowed routes/tools. Present but empty/whitespace-only, invalid JSON, non-list JSON (including JSON
  ``null``) or containing non-string/blank/control-char items is corrupt and resolves fail-closed to ``[]``.
- ``FREEHAND_SUBAGENT_DENY_PROVIDERS``: absent key = neutral (``None``); ``[]`` = empty deny set (non-restrictive —
  callers do not require destination proof for an empty deny set). Corrupt values resolve to ``["*"]`` (the ``*``
  deny-all token), so malformed input never widens a policy.

Canonical ``deny_providers`` tokens (all matched case-insensitively after ``.strip().lower()``):
- ``openai``: OpenAI official host ``api.openai.com``, ``auth == "chatgpt"``, active ChatGPT plan sign-in
  (``plan_signs=True``), AgentRelay provider ``Codex``, or an explicit ``openai/...`` model override.
- ``chatgpt``: ChatGPT sign-in (``auth == "chatgpt"`` or ``plan_signs=True``) and AgentRelay provider ``Codex``.
- ``codex``: AgentRelay provider ``Codex`` (also the lowercase relay provider token).
- ``openrouter``: endpoint hostname ``openrouter.ai`` or a subdomain of it.
- ``kimi-coding``: Kimi Coding endpoint host ``api.kimi.ai`` with path under ``/coding``.
- Lowercase AgentRelay provider name: ``freehand``, ``codex``, ``claude``, ``cursor``, ``dsh``, ``kimi``, ``pi``.
  (``kimi`` is the external Kimi CLI relay provider; ``kimi-coding`` is the HTTP endpoint service.)
- Saved connection ID (lowercased, canonical ID after ID/unique-name resolution) and endpoint hostname.
- ``*``: deny-all marker produced by corrupt deny env (and usable explicitly in config).
"""
from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Callable
import urllib.parse

try:
    from . import shellenv as _shellenv
    from . import subagent_config as _config
except ImportError:  # * Harbor copies runtime/ as flat top-level modules
    import shellenv as _shellenv
    import subagent_config as _config

__all__ = [
    "CORRUPT", "DENY_ALL_TOKEN", "ENV_SUBAGENT_ALLOWED_MODELS", "ENV_SUBAGENT_DENY_PROVIDERS",
    "ENV_SUBAGENT_ALLOWED_TOOLS", "SHELL_ALIAS", "child_policy_env", "classify_config", "classify_route",
    "denied_by", "effective_route_allowed_models", "effective_route_allowed_tools",
    "effective_route_deny_providers", "env_allowed_tools", "env_list_policy",
    "intersect_allowlists", "intersect_tools",
    "leaf_route_aliases", "resolve_env_policies", "tool_allowed", "union_deny",
    "check_child_provider_policy", "compact_descriptor",
]

ENV_SUBAGENT_ALLOWED_MODELS = _shellenv.ENV_SUBAGENT_ALLOWED_MODELS
ENV_SUBAGENT_DENY_PROVIDERS = _shellenv.ENV_SUBAGENT_DENY_PROVIDERS
ENV_SUBAGENT_ALLOWED_TOOLS = _shellenv.ENV_SUBAGENT_ALLOWED_TOOLS

DENY_ALL_TOKEN = "*"
SHELL_ALIAS = "shell"
_DEFAULT_COMMAND_TOOLS = ("bash", "powershell", "cmd")
_OFFICIAL_OPENAI_BASE = "https://api.openai.com/v1"
_RELAY_PROVIDERS = frozenset({"freehand", "cursor", "dsh", "codex", "claude", "kimi", "pi"})
_PROTOCOLS = frozenset({"openai-responses", "openai-chat"})
_AUTHS = frozenset({"auto", "chatgpt", "api_key", "none"})
# * Exact Freehand headless CLI options (cli.py _admitted_cli). Prefix abbreviations and -m are NOT valid options.
_TRACKED_VALUE_FLAGS = {
    "--connection": "connection", "--provider": "provider", "--api-base": "api_base", "--auth": "auth",
    "--model": "model", "--api-key-env": "api_key_env",
}
# * Non-routing options that cannot change provider, endpoint, model, connection or session target.
_SAFE_VALUE_FLAGS = frozenset({"--command-shell", "--effort", "-p", "--print"})
_SAFE_BOOL_FLAGS = frozenset({"--json", "--no-subagent", "--no-tools", "--vanilla"})
# * These switch to or fork a saved session whose stored provider/endpoint overrides the route destination.
_UNSAFE_SESSION_FLAGS = frozenset({"--resume", "--continue", "-c", "--fork", "--fork-session"})


class _CorruptPolicy:
    """Singleton marker for a present but malformed policy environment variable."""

    def __repr__(self) -> str:
        return "CORRUPT"


CORRUPT = _CorruptPolicy()


def _dedup(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _command_tools(command_tools: Sequence[str] | None) -> tuple[str, ...]:
    if command_tools is not None:
        return tuple(command_tools)
    try:
        from . import tools_registry as _registry
    except ImportError:
        try:
            import tools_registry as _registry
        except ImportError:
            return _DEFAULT_COMMAND_TOOLS
    return tuple(_registry.COMMAND_TOOLS)


def env_list_policy(env: Mapping[str, str], name: str) -> list[str] | None | _CorruptPolicy:
    """Parse one raw env policy list without fail-closed conversion.

    Returns ``None`` when *name* is absent, a deduplicated ``list[str]`` for a valid JSON list of non-blank strings,
    or ``CORRUPT`` when present with an empty string, invalid/non-list JSON (including ``null``), or blank, non-string
    or NUL/CR/LF-containing items (matching subagent_config.validate_config). Never treat ``CORRUPT`` as ``None``.
    """
    if name not in env:
        return None
    raw = env[name]
    if not isinstance(raw, str) or not raw.strip():
        return CORRUPT
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return CORRUPT
    if not isinstance(parsed, list) or any(
            not isinstance(item, str) or not item.strip() or any(ch in item for ch in "\x00\r\n")
            for item in parsed):
        return CORRUPT
    return _dedup(parsed)


def resolve_env_policies(env: Mapping[str, str]) -> dict[str, list[str] | None]:
    """Resolve parent env policies into fail-closed lists: corrupt allowlists -> ``[]``, corrupt deny -> ``["*"]``."""
    models = env_list_policy(env, ENV_SUBAGENT_ALLOWED_MODELS)
    tools = env_list_policy(env, ENV_SUBAGENT_ALLOWED_TOOLS)
    deny = env_list_policy(env, ENV_SUBAGENT_DENY_PROVIDERS)
    return {
        "allowed_models": [] if models is CORRUPT else models,
        "allowed_tools": [] if tools is CORRUPT else tools,
        "deny_providers": [DENY_ALL_TOKEN] if deny is CORRUPT else deny,
    }


def env_allowed_tools(env: Mapping[str, str] | None = None) -> list[str] | None:
    """Resolve only ``FREEHAND_SUBAGENT_ALLOWED_TOOLS`` from *env* (default ``os.environ``), uncached.

    Reads one variable so hot tool checks never parse unrelated policy variables and reflect env changes at once.
    """
    value = env_list_policy(os.environ if env is None else env, ENV_SUBAGENT_ALLOWED_TOOLS)
    return [] if value is CORRUPT else value


def _seq(value: Sequence[str] | None) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        return []
    return _dedup(item for item in value if isinstance(item, str))


def intersect_allowlists(first: Sequence[str] | None, second: Sequence[str] | None) -> list[str] | None:
    """Intersect two optional allowlists: ``None`` is neutral and ``[]`` yields ``[]`` (never widens)."""
    a, b = _seq(first), _seq(second)
    if a is None:
        return b
    if b is None:
        return a
    bset = set(b)
    return [item for item in a if item in bset]


def _expand_tools(items: Sequence[str], command_tools: tuple[str, ...]) -> list[str]:
    expanded: list[str] = []
    for item in items:
        expanded.extend(command_tools if item == SHELL_ALIAS else (item,))
    return _dedup(expanded)


def intersect_tools(first: Sequence[str] | None, second: Sequence[str] | None,
                    command_tools: Sequence[str] | None = None) -> list[str] | None:
    """Intersect two tool allowlists, expanding logical ``shell`` to all command tools when both are present."""
    a, b = _seq(first), _seq(second)
    if a is None:
        return b
    if b is None:
        return a
    cmds = _command_tools(command_tools)
    bset = set(_expand_tools(b, cmds))
    return [item for item in _expand_tools(a, cmds) if item in bset]


def union_deny(first: Sequence[str] | None, second: Sequence[str] | None) -> list[str] | None:
    """Monotonically union deny lists (``None`` neutral, ``[]`` empty deny set, ``*`` preserved when present)."""
    a, b = _seq(first), _seq(second)
    if a is None:
        return b
    if b is None:
        return a
    return _dedup([*a, *b])


def tool_allowed(allowed_tools: Sequence[str] | None, tool_name: str,
                 command_tools: Sequence[str] | None = None) -> bool:
    """Whether *tool_name* passes an ``allowed_tools`` list honoring the logical ``shell`` alias."""
    if allowed_tools is None:
        return True
    if allowed_tools is CORRUPT or not isinstance(allowed_tools, (list, tuple)):
        return False
    if tool_name in allowed_tools:
        return True
    return tool_name in _command_tools(command_tools) and SHELL_ALIAS in allowed_tools


def effective_route_allowed_models(route_entry: Mapping[str, Any] | None,
                                   env: Mapping[str, str]) -> list[str] | None:
    """Effective child ``allowed_models`` for a route entry given inherited env (corrupt parent -> ``[]``)."""
    inherited = resolve_env_policies(env)["allowed_models"]
    route_value = (route_entry or {}).get("allowed_models")
    if route_value is not None and not isinstance(route_value, list):
        route_value = []
    return intersect_allowlists(inherited, route_value)


def effective_route_allowed_tools(route_entry: Mapping[str, Any] | None,
                                  env: Mapping[str, str],
                                  command_tools: Sequence[str] | None = None) -> list[str] | None:
    """Effective child ``allowed_tools`` (with ``shell`` expansion on intersection; corrupt parent -> ``[]``)."""
    inherited = resolve_env_policies(env)["allowed_tools"]
    route_value = (route_entry or {}).get("allowed_tools")
    if route_value is not None and not isinstance(route_value, list):
        route_value = []
    return intersect_tools(inherited, route_value, command_tools)


def effective_route_deny_providers(route_entry: Mapping[str, Any] | None,
                                   env: Mapping[str, str]) -> list[str] | None:
    """Effective child ``deny_providers`` union (corrupt parent stays fail-closed as ``["*"]``)."""
    inherited = resolve_env_policies(env)["deny_providers"]
    route_value = (route_entry or {}).get("deny_providers")
    if route_value is not None and not isinstance(route_value, list):
        route_value = [DENY_ALL_TOKEN]
    return union_deny(inherited, route_value)


def child_policy_env(env: Mapping[str, str], route: Mapping[str, Any] | None = None) -> dict[str, str]:
    """Copy *env* with child route-policy variables set to compact JSON or removed when neutral.

    Used by ``subagent._launch_env`` for both normal and legacy-retry attempts. Removing a key happens only when
    the resolved value is ``None``; explicit ``[]`` always serializes as ``"[]"`` so children never lose ``[]``.
    """
    child = dict(env)
    pairs = (
        (ENV_SUBAGENT_ALLOWED_MODELS, effective_route_allowed_models(route, env)),
        (ENV_SUBAGENT_ALLOWED_TOOLS, effective_route_allowed_tools(route, env)),
        (ENV_SUBAGENT_DENY_PROVIDERS, effective_route_deny_providers(route, env)),
    )
    for key, value in pairs:
        if value is None:
            child.pop(key, None)
        else:
            child[key] = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
    return child


def leaf_route_aliases(models: Mapping[str, Any]) -> list[str]:
    """Sorted route aliases that are not delegating cards (``allow_delegation`` is not true).

    Delegating cards may target only these leaf aliases so ``Leader*`` cannot call ``Leader*`` under any alias name.
    """
    return sorted(alias for alias, entry in models.items()
                  if isinstance(entry, Mapping) and not entry.get("allow_delegation", False))


def _url_host_path(api_base: Any) -> tuple[str, str]:
    if not isinstance(api_base, str) or not api_base.strip():
        return "", ""
    try:
        parts = urllib.parse.urlsplit(api_base.strip())
        # * Trailing DNS root dots are equivalent to the canonical hostname (api.openai.com. == api.openai.com).
        host = (parts.hostname or "").lower().rstrip(".")
        return host, parts.path or ""
    except ValueError:
        return "", ""


def _service_tags(*, host: str, path: str, models: Iterable[Any], auth: str, plan_signs: bool) -> set[str]:
    tags: set[str] = set()
    if host:
        tags.add(host)
    if host == "api.openai.com":
        tags.add("openai")
    if auth == "chatgpt" or plan_signs:
        tags.update(("openai", "chatgpt"))
    if host == "openrouter.ai" or host.endswith(".openrouter.ai"):
        tags.add("openrouter")
    if host == "api.kimi.ai" and path.rstrip("/").startswith("/coding"):
        tags.add("kimi-coding")
    # * Explicit gateway model slugs like openai/<model> (model or request_extra.model) select OpenAI models.
    for model in models:
        if isinstance(model, str) and model.strip().lower().startswith("openai/"):
            tags.add("openai")
    return tags


def classify_config(cfg: Mapping[str, Any], *, plan_signs: bool = False) -> dict[str, Any]:
    """Describe a Freehand runtime config's destination for ``deny_providers`` checks (child guard / ``_post``).

    ``cfg`` uses the runtime keys ``provider`` (protocol), ``api_base``, ``model``, ``auth``, ``request_extra`` and
    optional ``connection_id``. Pass ``plan_signs`` from the module-level ``plan_signs(cfg)`` check in
    ``runtime/agent.py`` (i.e. ``agent.plan_signs(cfg)`` returning ``True``/``False``) so ``auth: "auto"`` ChatGPT
    plan sign-in calls also carry the ``chatgpt`` tag. No key, query or userinfo is returned.
    """
    protocol = str(cfg.get("provider") or "openai-responses")
    raw_base = cfg.get("api_base")
    api_base = str(raw_base) if raw_base else (_OFFICIAL_OPENAI_BASE if protocol == "openai-responses" else "")
    host, path = _url_host_path(api_base)
    extra = cfg.get("request_extra") if isinstance(cfg.get("request_extra"), Mapping) else {}
    model = str(cfg.get("model") or "")
    extra_model = extra.get("model") if isinstance(extra.get("model"), str) else ""
    auth = str(cfg.get("auth") or "auto")
    raw_cid = cfg.get("connection_id")
    cid = raw_cid.strip() if isinstance(raw_cid, str) and raw_cid.strip() else None
    tags = _service_tags(host=host, path=path, models=(model, extra_model), auth=auth, plan_signs=plan_signs)
    tags.add("freehand")
    if cid:
        tags.add(cid.lower())
    known = protocol in _PROTOCOLS and bool(host)
    return {"known": known, "provider": "Freehand", "protocol": protocol, "host": host, "connection": cid,
            "auth": auth, "model": extra_model or model, "tags": sorted(tags)}


def _profile_config(profile: Any) -> dict[str, Any] | None:
    if not isinstance(profile, Mapping):
        return None
    inner = profile.get("config")
    if isinstance(inner, Mapping):
        return dict(inner)
    # * Also accept a bare config mapping for callers that already unwrapped profiles.
    if any(key in profile for key in ("provider", "api_base", "model", "auth")) and "name" not in profile:
        return dict(profile)
    return None


def _resolve_connection(connections: Mapping[str, Any], selector: str) -> tuple[str, dict[str, Any]] | None:
    if selector in connections:
        config = _profile_config(connections[selector])
        return (selector, config) if config is not None else None
    matches = [cid for cid, profile in connections.items()
               if isinstance(profile, Mapping) and profile.get("name") == selector]
    if len(matches) == 1:
        cid = matches[0]
        config = _profile_config(connections[cid])
        return (cid, config) if config is not None else None
    return None


def _valid_flag_value(flag: str, value: Any) -> bool:
    if not isinstance(value, str) or not value.strip() or value.startswith("-") or "\x00" in value:
        return False
    if flag == "--auth" and value not in ("auto", "chatgpt", "api_key"):
        return False
    if flag == "--provider" and value not in _PROTOCOLS:
        return False
    return True


def _parse_route_flags(args: list[Any]) -> tuple[dict[str, str], bool]:
    """Extract tracked exact Freehand CLI overrides, failing closed on unknown/abbreviated/unsafe flags.

    ``cli.py`` argparse accepts unambiguous long-option prefixes and rejects unknown flags; rather than
    reimplementing argparse prefix resolution, any ``-``-prefixed token outside the explicit exact sets above
    (including ``--provi`` abbreviations, ``-m`` which Freehand lacks, and session flags like ``--resume``/``-c``)
    marks the whole descriptor ``known=False``. Bare positional tokens could select a subcommand, also unknown.
    """
    values: dict[str, str] = {}
    ok = True
    index = 0
    while index < len(args):
        item = args[index]
        if not isinstance(item, str) or "\x00" in item or not item.startswith("-") or item == "-":
            ok = False
            index += 1
            continue
        flag, eq, attached = item.partition("=")
        has_eq = bool(eq)
        if flag in _SAFE_BOOL_FLAGS and not has_eq:
            index += 1
            continue
        if flag in _UNSAFE_SESSION_FLAGS or (flag not in _TRACKED_VALUE_FLAGS and flag not in _SAFE_VALUE_FLAGS):
            ok = False
            index += 1
            continue
        if has_eq:
            value = attached
            index += 1
            # * _freehand_args rejects = for --connection/--auth before launch.
            if flag in ("--connection", "--auth"):
                ok = False
        elif index + 1 < len(args) and isinstance(args[index + 1], str) and not args[index + 1].startswith("-"):
            value = args[index + 1]
            index += 2
        else:
            value = ""
            index += 1
        valid = _valid_flag_value(flag, value)
        if not valid:
            ok = False
        if flag in _TRACKED_VALUE_FLAGS and valid:
            key = _TRACKED_VALUE_FLAGS[flag]
            if key in values:
                ok = False  # * Duplicate selector flags are ambiguous; never silently pick one.
            else:
                values[key] = value
    return values, ok


def _norm_api_base(api_base: Any) -> str:
    """Normalized HTTP(S) origin+path without credentials/query/fragment, mirroring routes.normalized_api_base."""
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
    host = host.lower().rstrip(".")
    if not host:
        return ""
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != (443 if scheme == "https" else 80):
        authority += f":{port}"
    return f"{scheme}://{authority}{parts.path.rstrip('/')}"


def classify_route(route: Mapping[str, Any], *, connections: Mapping[str, Any] | None = None,
                   default_config: Mapping[str, Any] | None = None,
                   default_connection_id: str | None = None, mode: str | None = "read_only",
                   plan_signs: bool = False,
                   plan_signs_check: Callable[[dict[str, Any]], bool] | None = None) -> dict[str, Any]:
    """Classify a configured subagent route's real provider/service destination into a JSON-safe descriptor.

    Pure function: *connections* is the caller-supplied ``cid -> {"name", "config"}`` mapping and *default_config*
    is the active connection config used when no ``connection`` selector applies. Argument order mirrors launch
    via ``subagent_config._route_args``: ``provider_args`` then ``mode_args[mode]`` then ``route["connection"]``;
    *mode* defaults to ``"read_only"`` (the omitted-mode default in ``subagent._parse_request``).

    ``known`` is False for unresolved ``connection`` selectors, missing/``-``-prefixed values, duplicate tracked
    flags, unparseable hosts, session-switching flags (``--resume``/``--continue``/``-c``/``--fork``) or any option
    outside the exact Freehand CLI sets (no abbreviations, no ``-m``). Under an active non-empty policy callers
    must reject ``known=False``; an empty ``deny_providers`` alone needs no proof. Resume binding checks belong to
    the caller because resume drops route selectors.
    """
    relay_provider = str(route.get("provider") or "")
    relay_lower = relay_provider.strip().lower()
    raw_model = route.get("model")
    route_model = raw_model if isinstance(raw_model, str) else ""
    if relay_provider != "Freehand":
        tags = {relay_lower} if relay_lower else set()
        if relay_lower == "codex":
            tags.update(("codex", "openai", "chatgpt"))
        if route_model.strip().lower().startswith("openai/"):
            tags.add("openai")
        return {"known": relay_provider in ("Cursor", "Dsh", "Codex", "Claude", "Kimi", "Pi"),
                "provider": relay_provider, "protocol": "",
                "host": "", "connection": None, "auth": "", "model": route_model, "tags": sorted(tags)}

    raw_args = route.get("provider_args")
    raw_modes = route.get("mode_args")
    mode_ok = mode in _config.MODES
    effective_mode = mode if mode_ok else "read_only"
    selected_mode_args = raw_modes.get(effective_mode) if isinstance(raw_modes, Mapping) else None
    parse_args_ok = (
        (raw_args is None or isinstance(raw_args, list))
        and (raw_modes is None or isinstance(raw_modes, Mapping))
        and (selected_mode_args is None or isinstance(selected_mode_args, list))
        and (raw_modes is None or not isinstance(raw_modes, Mapping)
             or all(v is None or isinstance(v, list) for v in raw_modes.values()))
    )
    args: list[Any] = _config._route_args(route, effective_mode) if parse_args_ok else []
    parsed, flags_ok = _parse_route_flags(args)

    base_cfg: dict[str, Any] | None = None
    cid: str | None = None
    resolved_ok = parse_args_ok and mode_ok and flags_ok
    if "connection" in parsed:
        if connections is not None:
            found = _resolve_connection(connections, parsed["connection"])
            if found is None:
                resolved_ok = False
            else:
                cid, base_cfg = found
        else:
            resolved_ok = False
    else:
        if isinstance(default_config, Mapping):
            base_cfg = dict(default_config)
        elif connections is not None and default_connection_id in connections:
            base_cfg = _profile_config(connections[default_connection_id])
        cid = default_connection_id
        if cid is None and isinstance(base_cfg, dict) and isinstance(base_cfg.get("connection_id"), str):
            cid = base_cfg["connection_id"]

    base_protocol = str(base_cfg.get("provider") or "openai-responses") if base_cfg else "openai-responses"
    protocol = parsed.get("provider") or base_protocol
    if base_protocol not in _PROTOCOLS or protocol not in _PROTOCOLS:
        resolved_ok = False
    protocol_default_base = _OFFICIAL_OPENAI_BASE if protocol == "openai-responses" else ""
    profile_base = ((str(base_cfg.get("api_base") or "") if base_cfg else "")
                    or (_OFFICIAL_OPENAI_BASE if base_protocol == "openai-responses" else ""))
    if "api_base" in parsed:
        api_base = parsed["api_base"]
    elif protocol != base_protocol:
        # * Mirror session.new_config: switching provider without --api-base resets to the new protocol default.
        api_base = protocol_default_base
    else:
        api_base = profile_base or protocol_default_base
    host, path = _url_host_path(api_base)
    changed_base = "api_base" in parsed and (
        not _norm_api_base(api_base) or _norm_api_base(api_base) != _norm_api_base(profile_base))
    switched = protocol != base_protocol or changed_base

    # * Mirror session.new_config and cli._prepare_new_print for auth / request_extra / model_options.
    if "auth" in parsed:
        auth = parsed["auth"]
    elif switched:
        auth = "auto"
    else:
        auth = str(base_cfg.get("auth") or "auto") if base_cfg else "auto"
    if "api_key_env" in parsed and "auth" not in parsed:
        auth = "api_key"
    # * Mirror session.new_config: switched routes reset an inherited custom key env unless explicitly set.
    if "api_key_env" in parsed:
        api_key_env: str | None = parsed["api_key_env"]
    elif switched:
        api_key_env = None
    else:
        raw_key_env = base_cfg.get("api_key_env") if base_cfg else None
        api_key_env = str(raw_key_env) if isinstance(raw_key_env, str) and raw_key_env else None
    if not api_key_env and protocol == "openai-responses":
        api_key_env = "OPENAI_API_KEY"

    if protocol == "openai-chat" and not host:
        resolved_ok = False
    if auth not in _AUTHS or (api_base and not host):
        resolved_ok = False

    arg_model = parsed.get("model", "")
    model = arg_model or route_model or (str(base_cfg.get("model") or "") if base_cfg else "")
    extra: Mapping[str, Any] = {}
    if not switched and base_cfg:
        base_extra = base_cfg.get("request_extra")
        extra = base_extra if isinstance(base_extra, Mapping) else {}
        model_options = base_cfg.get("model_options")
        if isinstance(model_options, Mapping):
            per_model = model_options.get(model)
            if isinstance(per_model, Mapping) and isinstance(per_model.get("request_extra"), Mapping):
                extra = per_model["request_extra"]
    extra_model = extra.get("model") if isinstance(extra.get("model"), str) else ""
    if plan_signs_check is not None:
        # * Local-only plan sign-in evaluation on the exact effective destination/key-env configuration.
        plan_signs = bool(plan_signs_check({
            "provider": protocol, "api_base": api_base or protocol_default_base, "auth": auth,
            "model": extra_model or model, "api_key_env": api_key_env,
        }))
    # * Only the effective model and request_extra.model tag slugs; an overridden base slug is never sent.
    tags = _service_tags(host=host, path=path, models=(model, extra_model),
                         auth=auth, plan_signs=plan_signs)
    tags.add("freehand")
    if cid:
        tags.add(cid.strip().lower())
    known = bool(resolved_ok and base_cfg is not None and host and model.strip())
    return {"known": known, "provider": relay_provider, "protocol": protocol, "host": host, "connection": cid,
            "auth": auth, "model": model, "tags": sorted(tags)}


def compact_descriptor(descriptor: Mapping[str, Any], *, mode: str | None = None) -> dict[str, Any]:
    """Return a minimal JSON-safe destination descriptor for stored resume bindings (never keys or URLs).

    Only host, provider/protocol labels, connection ID, auth mode, model ID and policy tags are kept. ``known`` is
    strict ``True`` only when the source flag is the boolean ``True``.
    """
    def text(key: str, limit: int = 1024) -> str:
        value = descriptor.get(key)
        if not isinstance(value, str):
            return ""
        return value[:limit] if all(ch not in value for ch in "\x00\r\n") else ""

    raw_tags = descriptor.get("tags")
    tags = sorted({tag.strip().lower() for tag in raw_tags
                   if isinstance(tag, str) and tag.strip() and all(ch not in tag for ch in "\x00\r\n")}) if (
                       isinstance(raw_tags, list)) else []
    connection = descriptor.get("connection")
    out: dict[str, Any] = {
        "known": descriptor.get("known") is True,
        "provider": text("provider"),
        "protocol": text("protocol"),
        "host": text("host", 256),
        "connection": (connection if isinstance(connection, str)
                       and all(ch not in connection for ch in "\x00\r\n") else None),
        "auth": text("auth", 64),
        "model": text("model"),
        "tags": [tag for tag in tags if len(tag) <= 256][:128],
    }
    if isinstance(mode, str) and mode in _config.MODES:
        out["mode"] = mode
    return out


def check_child_provider_policy(cfg: Mapping[str, Any], url: str | None = None,
                                body: Mapping[str, Any] | None = None, *, plan_signs: bool = False,
                                deny_set: Iterable[str] | None = None) -> str | None:
    """Return a non-secret denial message when *cfg*/*url*/*body* violates active ``deny_providers``, else None.

    ``None`` or empty *deny_set* is a complete no-op. The concrete request *url* origin and path (not just
    ``cfg['api_base']``) and *body* ``model`` override the config values so direct ``_post`` callers (service
    summaries, keep-alive pings) are classified by their real endpoint. Unknown/unverifiable destinations fail
    closed whenever the normalized deny set is non-empty.
    """
    deny_norm = ({item.strip().lower() for item in deny_set if isinstance(item, str) and item.strip()}
                 if deny_set is not None and not isinstance(deny_set, str) else
                 ({deny_set.strip().lower()} if isinstance(deny_set, str) and deny_set.strip() else set()))
    if not deny_norm:
        return None
    effective = dict(cfg) if isinstance(cfg, Mapping) else {}
    url_ok = True
    if url is not None:
        try:
            parts = urllib.parse.urlsplit(str(url))
            host = (parts.hostname or "").lower().rstrip(".")
            scheme = parts.scheme.lower()
            url_ok = scheme in ("http", "https") and bool(host)
            clean_path = (parts.path or "").rstrip("/")
            for suffix, proto in (("/chat/completions", "openai-chat"), ("/responses", "openai-responses")):
                if clean_path.endswith(suffix):
                    effective["provider"] = proto
                    clean_path = clean_path[:-len(suffix)]
                    break
            authority = f"[{host}]" if ":" in host else host
            effective["api_base"] = f"{scheme}://{authority}{clean_path}" if host else ""
        except ValueError:
            url_ok = False
            effective["api_base"] = ""
    if isinstance(body, Mapping):
        body_model = body.get("model")
        if isinstance(body_model, str) and body_model.strip():
            effective["model"] = body_model
    desc = classify_config(effective, plan_signs=plan_signs)
    if not url_ok or not desc["known"]:
        return "Freehand child route policy could not verify the provider destination (deny_providers)"
    if denied_by(desc, deny_norm):
        return "Freehand child route policy denied this provider destination (deny_providers)"
    return None


def denied_by(descriptor: Mapping[str, Any] | Iterable[str], deny_set: Iterable[str] | None) -> bool:
    """Whether a descriptor's tags (or tag iterable) intersect *deny_set* or ``"*"`` is present (case-insensitive).

    An empty ``deny_set`` (or ``None`` or ``[]``) is non-restrictive and returns ``False``; callers must not
    require a ``known=True`` proof gate for an empty ``deny_providers`` set on this basis alone.
    """
    if deny_set is None:
        return False
    if isinstance(deny_set, str):
        deny_items: Iterable[Any] = (deny_set,)
    else:
        deny_items = deny_set
    deny = {item.strip().lower() for item in deny_items if isinstance(item, str) and item.strip()}
    if not deny:
        return False
    if DENY_ALL_TOKEN in deny:
        return True
    if isinstance(descriptor, Mapping):
        tags = {str(tag).strip().lower() for tag in (descriptor.get("tags") or ()) if isinstance(tag, str)}
        connection = descriptor.get("connection")
        if isinstance(connection, str) and connection.strip():
            tags.add(connection.strip().lower())
    else:
        tags = {tag.strip().lower() for tag in descriptor if isinstance(tag, str) and tag.strip()}
    return bool(tags & deny)
