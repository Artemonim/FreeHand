"""Service labels, model discovery, and the shared per-service model cache."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any

from freehand import connections, session
from freehand.runtime import auth, providers
from freehand.runtime.agent import Agent, plan_signs

EFFORTS = ("low", "medium", "high", "xhigh", "max")      # * Offered for a model whose levels are not known


def urlparse_host(api_base: Any) -> str:
    from urllib.parse import urlparse
    return urlparse(str(api_base or "")).netloc or "the server"


def key_text(env: str) -> str:
    """Label the key a session signs with by variable name and source, without exposing the value."""
    return f"{env} in the environment" if env and os.environ.get(env) else f"{env} saved" if \
        env and providers.api_key(env) else ""


PLAN_SERVICES = ("ChatGPT plan", "Kimi Coding")


def service_text(cfg: dict[str, Any], kind: str = "") -> str:
    """The service a session's requests go to, in a few words for the sidebar: whose plan or key is being used.
    *kind* is the credential its last call was signed with, when it has made one."""
    provider = str(cfg.get("provider") or "openai-responses")
    base = str(cfg.get("api_base") or "").rstrip("/")
    try:
        own = str(getattr(providers.get(provider), "api_base", "") or "").rstrip("/")
    except Exception:  # noqa: BLE001  a provider this version does not know
        own = ""
    if session.legacy.unsupported(cfg):
        return "Legacy connection (read-only)"
    if providers.kimi_coding(cfg):
        return "Kimi Coding"
    if base and own and base != own:
        # * A server of the person's own is one service whichever API it is spoken to in: a gateway that serves GPT
        # * and Claude is not three
        return urlparse_host(base)
    if provider == "openai-chat":
        for spec in session.SERVICES.values():
            if spec["provider"] == provider and str(spec.get("api_base") or "").rstrip("/") == base:
                return f"{spec['label']} API"
        return urlparse_host(base) if base else "No service set"
    if kind == "chatgpt" or (not kind and plan_signs(cfg)):
        return "ChatGPT plan"
    return "OpenAI API"


NAME_A_KEY = "--api-key-env names one"     # * Ends what plan_text says of another address that is sent no key


def plan_text(agent: Agent) -> str:
    """Identify the credential and any gateway used to sign this session's requests."""
    if session.legacy.unsupported(agent.cfg):
        return session.legacy.CONTINUE
    provider = str(agent.cfg.get("provider") or "openai-responses")
    env = str(agent.cfg.get("api_key_env") or "")
    base = str(agent.cfg.get("api_base") or "").rstrip("/")
    own = str(getattr(providers.get(provider), "api_base", "") or "").rstrip("/")
    via = f" via {urlparse_host(base)}" if base and own and base != own else ""
    # * The provider's own key is not sent to another address, so "set OPENAI_API_KEY" would not help there.
    unnamed = f"no API key{via}: {NAME_A_KEY}" if via and not env else ""
    if provider == "openai-chat":
        return f"{agent.cfg.get('api_base') or 'set api_base'} · {key_text(env) or 'no API key'}"
    kind = agent.meta.get("auth") or ""
    if kind == "chatgpt" or (not kind and plan_signs(agent.cfg)):
        return f"Using ChatGPT plan · Manage usage: {auth.USAGE_URL}"
    if key_text(env):
        return f"Using {key_text(env)}{via}"
    if kind == "api_key":
        return f"Using an API key{via}"
    if unnamed:
        return unnamed[0].upper() + unnamed[1:]
    return "Not signed in: sign in under Settings, or set OPENAI_API_KEY"


# * A gateway's model list takes seconds to fetch, and a picker that waits for it feels broken: what was fetched is
# * kept for the process (per service, not per key value) and shown at once, and fetched again behind it when old.
MODELS_FRESH_S = 600
WARM = True                                          # * Off in tests: a fetch nobody asked for would reach fake servers
_models_seen: dict[tuple[str, ...], tuple[float, list[str]]] = {}
_models_warming: set[tuple[str, ...]] = set()
_models_lock = threading.Lock()


def models_key(cfg: dict[str, Any]) -> tuple[str, ...]:
    if session.legacy.unsupported(cfg):
        return ("legacy",)
    return (str(cfg.get("provider") or "openai-responses"), str(cfg.get("api_base") or ""),
            str(cfg.get("api_key_env") or ""), str(cfg.get("auth") or "auto"))


def models_scope(cfg: dict[str, Any]) -> str:
    """An opaque picker identity: connection edits invalidate lists without exposing connection details."""
    identity = (cfg.get("connection_id") or "current", models_key(cfg))
    return hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()


def list_models(cfg: dict[str, Any]) -> list[str]:
    """The models a session with this config can switch to, fetched now (and kept for models_now). Raises
    LookupError (with what to do) without a key."""
    got = _fetch_models(cfg)
    with _models_lock:
        _models_seen[models_key(cfg)] = (time.time(), list(got))
    return got


def effort_label(effort: Any, offered: list[str]) -> str:
    """How a level is called: "none" is thinking off, and a model that only turns thinking on or off has on/off."""
    if effort == "none":
        return "off"
    return "on" if offered == ["none", "high"] and effort == "high" else str(effort)


def efforts_text(offered: list[str]) -> str:
    names = [effort_label(e, offered) for e in offered]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} or {names[-1]}"


def models_reply(cfg: dict[str, Any]) -> dict[str, Any]:
    """A model list for the browser (the connection's saved list when it has one), with the reasoning efforts each
    listed model takes at this service."""
    models = offered_models(cfg)
    return {"models": models, "current": cfg.get("model"), "models_scope": models_scope(cfg),
            "efforts": {name: session.model_efforts(cfg, name) for name in models if isinstance(name, str)}}


def models_now(cfg: dict[str, Any]) -> list[str]:
    """The list at once when it was fetched before (fetched again in the background when old), else fetched now."""
    hit = _models_seen.get(models_key(cfg))
    if hit is None:
        return list_models(cfg)
    warm_models(cfg)
    return list(hit[1])


def offered_models(cfg: dict[str, Any]) -> list[str]:
    """The models a picker offers: the connection's saved list when it has one, else discovery now."""
    saved = connections.saved_models(cfg)
    return list(saved) if saved is not None else models_now(cfg)


def warm_models(cfg: dict[str, Any]) -> None:
    """Fetch the list in the background unless it is fresh or on its way, so a picker opens without waiting."""
    key = models_key(cfg)
    with _models_lock:
        hit = _models_seen.get(key)
        if not WARM or key in _models_warming or (hit and time.time() - hit[0] < MODELS_FRESH_S):
            return
        _models_warming.add(key)

    def fetch() -> None:
        try:
            list_models(cfg)
        except Exception:  # noqa: BLE001  (no key, no network: the picker says so when it is opened)
            pass
        finally:
            with _models_lock:
                _models_warming.discard(key)
    threading.Thread(target=fetch, name="freehand-models", daemon=True).start()


def _fetch_models(cfg: dict[str, Any]) -> list[str]:
    provider = str(cfg.get("provider") or "openai-responses")
    if session.legacy.unsupported(cfg):
        raise connections.DiscoveryGuidance(session.legacy.WARNING)
    if providers.kimi_coding(cfg) and (problem := session.credentials_problem(cfg)):
        raise connections.DiscoveryGuidance(problem)
    if cfg.get("auth") == "chatgpt" and not providers.official_responses(cfg):
        raise connections.DiscoveryGuidance(providers.CHATGPT_ENDPOINT_ERROR)
    if plan_signs(cfg):
        # * Not shortened: the server rotates the refresh token before it answers, so a refresh cut off at 5 s leaves a
        # * retired token behind and the next refresh signs the person out.
        token = auth.Store().access_token()
        models = session.refresh_models(token, cfg.get("api_base") or providers.Responses.api_base, timeout=5)
        return [m["slug"] for m in models if m.get("visibility", "list") == "list" and m.get("slug")]
    env = providers.key_env(cfg, providers.get(provider))
    key = None if cfg.get("auth") == "none" else providers.api_key(env)
    can_list = key or provider == "openai-chat" or cfg.get("auth") == "none"
    if not can_list:
        return []
    if provider == providers.CHAT:
        models = session.refresh_models(key, cfg["api_base"], provider, timeout=5)
        return [m["slug"] for m in models if m.get("visibility", "list") == "list" and m.get("slug")]
    return [m["slug"] for m in auth.list_models(key, cfg["api_base"])]
