"""Isolated routing and a single plain-text request for automatic conversation titles."""
from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
from typing import Any, Callable

from freehand import connections, export, model_catalog, session
from freehand.runtime import auth, legacy, providers
from freehand.runtime.agent import Agent
from freehand.workbench import require


EXTRAS = {"provider", "service_tier", "reasoning", "reasoning_effort", "thinking", "enable_thinking",
          "temperature", "top_p", "top_k", "min_p", "seed", "frequency_penalty", "presence_penalty",
          "repetition_penalty", "max_tokens", "max_completion_tokens", "stream", "stream_options"}


def _valid_id(cid: Any) -> bool:
    return isinstance(cid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", cid) is not None


def _valid_model(model: Any) -> bool:
    return (isinstance(model, str) and 0 < len(model) <= 1000 and model == model.strip()
            and model.isprintable())


def _selection(value: Any) -> tuple[str, str]:
    require(isinstance(value, dict) and value.keys() == {"connection_id", "model"}
            and _valid_id(value["connection_id"]) and _valid_model(value["model"]),
            "Choose a saved connection and a single-line model ID (1–1000 characters).")
    return value["connection_id"], value["model"]


def _record(settings: dict, cid: str) -> dict:
    # * Materializing a missing profile can invent a new "current" from the global default.
    profiles = settings.get("connections")
    profile = profiles.get(cid) if _valid_id(cid) and isinstance(profiles, dict) else None
    require(isinstance(profile, dict) and isinstance(profile.get("name"), str) and profile["name"].strip()
            and isinstance(profile.get("config"), dict) and profile["config"], "Title connection unavailable.")
    return profile["config"]


def _profile(settings: dict, cid: str) -> dict:
    cfg = connections.validate(_record(settings, cid))
    provider = providers.get(cfg["provider"])
    cfg.setdefault("api_base", provider.api_base)
    cfg["api_key_env"] = providers.key_env(cfg, provider)
    cfg["connection_id"] = cid
    needs_key = cfg.get("auth") == "api_key" or cfg.get("auth") != "none" and cfg["api_key_env"]
    require(session._normalized_api_base(cfg["api_base"]) and not session.credentials_problem(cfg)
            and (not needs_key or connections.credential(cfg)["ready"]),
            "Check the title connection and its credentials in Models.")
    return cfg


def _fixed(settings: dict, selection: Any, cwd: Path) -> dict:
    cid, model = _selection(selection)
    cfg = _profile(settings, cid)
    # * Only this profile supplies defaults and model_options. No settings from the active route enter the copy.
    private = {"active_connection": cid, "connections": {
        cid: {"name": settings["connections"][cid]["name"], "config": connections.config_of(cfg)}}}
    resolved = session.new_config(cwd, interactive=False, overrides={"model": model}, settings=private)
    require(not session.credentials_problem(resolved), "Check the title model and its connection.")
    return resolved


def _snapshot(settings: dict) -> dict:
    """Keep an unavailable selection comparable so the user can replace it."""
    enabled = settings.get("session_titles") != "off"
    if "title_model" not in settings:
        return {"enabled": enabled, "mode": "current"}
    result = {"enabled": enabled, "mode": "fixed", "models_scope": None}
    try:
        cid, model = _selection(settings["title_model"])
        result.update(connection_id=cid, model=model)
        result["models_scope"] = model_catalog.models_scope(_profile(settings, cid))
    except (OSError, ValueError, TypeError, RecursionError):
        # * A deleted profile has no picker identity. Never expose malformed profile data.
        pass
    return result


def settings_view(settings: dict) -> dict:
    """Expose display names and opaque picker identities, never profile options or credentials."""
    choices = []
    profiles = settings.get("connections")
    for cid in profiles if isinstance(profiles, dict) else ():
        try:
            cfg = _profile(settings, cid)
            choices.append({"id": cid, "name": profiles[cid]["name"], "service": model_catalog.service_text(cfg),
                            "models_scope": model_catalog.models_scope(cfg)})
        except (OSError, ValueError, TypeError, RecursionError):
            continue
    result = _snapshot(settings)
    result.update(connections=choices, available=result["mode"] == "current")
    if not result.get("models_scope"):
        return result
    try:
        _fixed(settings, settings["title_model"], session.settings_path().parent)
        result["available"] = True
    except (OSError, ValueError, TypeError, RecursionError):
        # * Keep a broken selection visibly distinct from opting into the session's service.
        pass
    return result


def check_destination(settings: dict, expected: Any, *, enabling: bool = False) -> None:
    """Compare both settings under the same lock as the write."""
    actual = _snapshot(settings)
    require(isinstance(expected, dict) and expected.get("enabled") is actual["enabled"] and expected == actual,
            "Title settings changed. Review the current selection and try again.", 409)
    if enabling and actual["mode"] == "fixed":
        require(actual["models_scope"], "Title connection unavailable.", 409)
        try:
            _fixed(settings, settings["title_model"], session.settings_path().parent)
        except (OSError, ValueError, TypeError, RecursionError):
            raise session.SettingsError("Title connection unavailable.") from None


def save_settings(request: dict) -> dict:
    """Save only a reference. A picker opened before a connection edit must be refreshed."""
    with session.edit_settings() as settings:
        request = request.copy()
        check_destination(settings, request.pop("expected", None))
        if request == {"mode": "current"}:
            settings.pop("title_model", None)
        else:
            require(request.get("mode") == "fixed", "Choose the current model or a fixed title model.")
            value = {k: v for k, v in request.items() if k not in ("mode", "models_scope")}
            _selection(value)
            try:
                cfg = _fixed(settings, value, session.settings_path().parent)
            except (OSError, ValueError, TypeError, RecursionError):
                raise session.SettingsError("Title connection unavailable.") from None
            require(request.get("models_scope") == model_catalog.models_scope(cfg),
                    "The connection changed. Reopen Settings to choose it again.", 409)
            settings["title_model"] = value
    return settings_view(settings)


def _destination(settings: dict) -> tuple | None:
    if "title_model" not in settings:
        return None
    cid, model = _selection(settings["title_model"])
    return cid, model, _record(settings, cid)


def service_config(settings: dict, selection: dict | None, current: dict | None, cwd: Path) -> dict:
    """Resolve a single text service without inheriting another route's credentials or message overrides."""
    if selection is not None:
        cfg = _fixed(settings, selection, cwd)
    else:
        require(isinstance(current, dict) and not legacy.unsupported(current), "Unavailable session route.")
        cfg = connections.validate(connections.config_of(current))
        cfg.setdefault("api_base", providers.get(cfg["provider"]).api_base)
        cfg.update({k: current[k] for k in ("stream", "stream_idle_timeout_ms", "send_reasoning") if k in current})
    extra = cfg.get("request_extra") or {}
    if selection is None and cfg["provider"] == providers.CHAT and "model" in extra:
        cfg["model"] = extra["model"]
    require(cfg.get("api_base") and _valid_model(cfg.get("model")) and not session.credentials_problem(cfg),
            "Unavailable service route.")
    cfg["request_extra"] = {k: v for k, v in extra.items() if k in EXTRAS}
    return cfg


class TextRequest(Agent):
    """One tool-free provider request without a transcript, traces, retries or interactive steering."""

    title_only = True

    def __init__(self, root: Path, cfg: dict, prompt: str, guard: Callable[[], None], *,
                 fixed: bool, parent: Agent | None = None) -> None:
        super().__init__(root)
        self.sent = False
        self.guard = guard
        self.fixed = fixed
        self.parent = parent
        if parent is not None:
            self._cancel = parent._cancel
        self.log_to_stderr = False
        self.cfg.update({**cfg, "workdir": str(root), "api_key_env": cfg.get("api_key_env"), "reasoning_effort": "low"})
        self.provider = providers.get(cfg["provider"])
        self.prompt = prompt

    def _set_abort(self, fn: Callable[[], None] | None) -> None:
        if self.parent is not None:
            self.parent._set_abort(fn)
        else:
            super()._set_abort(fn)

    @property
    def tools(self) -> list[dict[str, Any]]:
        return []

    def sending(self, body: dict, key: str) -> None:
        # * Chat can otherwise retry a rejected stream_options field inside provider.send itself.
        if self.sent:
            raise ValueError("The service request has already been sent.")
        self.sent = True

    def before_dispatch(self, sending: bool) -> None:
        # * Guarded requests also refuse redirects to a different credential or prompt destination.
        if sending:
            self._check_cancel()
            self.guard()
            # * Connect can outlive a local logout or key rotation. Never refresh from the dispatch hook.
            token, kind = self.binding
            if kind == "api_key" and providers.api_key(providers.key_env(self.cfg, self.provider)) != token:
                raise ValueError("The service credential changed.")
            if kind == "chatgpt":
                account = auth.Store().active()
                if not account or not account.get("refresh_token") or account.get("access_token") != token:
                    raise ValueError("The service credential changed.")

    def _on_stream(self, kind: str, data: dict[str, Any]) -> None:
        # * Streamed reasoning stays out of the call trace.
        self._check_cancel()

    def request(self, text: str) -> str | None:
        self.items = [self.provider.user([{"type": "input_text", "text": text}])]
        try:
            self.binding = self.credentials()
            token, kind = self.binding
            # * A keyless local session can already have replied. A fixed route must retain its own credentials.
            if (kind == "none" and self.cfg["auth"] != "none"
                    and (self.fixed and self.cfg["api_key_env"] or self.parent and self.cfg["auth"] == "api_key")):
                return None
            response = self.provider.send(self, token, kind)
            output = response.get("output")
            if (response.get("refusal") or response.get("status") != "completed"
                    or response.get("stop_reason") == "refusal"
                    or isinstance(output, dict) and (output.get("refusal") or output.get("function_call"))
                    or isinstance(output, list) and any(
                        p.get("type") == "refusal" for item in output for p in item.get("content") or []
                        if isinstance(p, dict))):
                return None
            _, calls, reply = self.provider.digest(response, False)
        except Exception:
            # * Transport failures and provider diagnostics can include private input.
            return None
        return None if calls else reply


def generate(d: Path, config: dict | None) -> str | None:
    """Use the visible first request, excluding shared context, expanded skills and queued messages."""
    settings = session.read_settings()
    header = json.loads((d / "session.json").read_text("utf-8"))
    if settings.get("session_titles") == "off" or not isinstance(header, dict) or header.get("title"):
        return None
    asked, said = None, ""
    for entry in export.timeline(d):
        if entry["kind"] == "user" and not entry.get("queued"):
            if asked is not None:
                break
            asked = entry["text"]
        elif entry["kind"] == "assistant" and asked is not None and not said:
            said = entry["text"].strip()[:1000]
    if not asked or not asked.strip():
        return None
    text = f"The person wrote:\n{asked}" + (f"\n\nThe reply began:\n{said}" if said else "")
    destination = _destination(settings)

    def guard() -> None:
        latest = session.read_settings()
        if latest.get("session_titles") == "off" or _destination(latest) != destination:
            raise ValueError("The title destination changed.")

    with tempfile.TemporaryDirectory(prefix="freehand-title-") as td:
        if destination is None and config is None:
            config = json.loads((d / "config.json").read_text("utf-8"))
        cfg = service_config(settings, settings.get("title_model"), config, Path(td))
        request = TextRequest(Path(td) / "title", cfg, session.TITLE_PROMPT, guard, fixed=destination is not None)
        reply = request.request(text)
        return session.clean_title(reply) if reply else None
