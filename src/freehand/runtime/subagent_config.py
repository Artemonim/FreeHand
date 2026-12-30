"""Subagent route configuration and validation. Standard library only, Python 3.12+.

The module owns defaults, route alias validation and Freehand route argument checks. The subagent facade
keeps the historical names as aliases and owns process execution and artifacts.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

PROVIDERS = ("Freehand", "Cursor", "Dsh", "Codex", "Claude", "Kimi", "Pi")
MODES = ("read_only", "no_tools", "read_write")
EXECUTIONS = ("sequential", "parallel")
AUDIT_MODES = ("auto", "git", "off")
LEGACY_SNAPSHOT = "subagent_legacy_snapshot"
_FREEHAND_SELECTORS = {"--connection", "--auth"}
_FREEHAND_NEW_ONLY = {"--command-shell", "--provider", "--api-base", "--api-key-env", *_FREEHAND_SELECTORS}
_FREEHAND_BLOCKED = ("--no-subagent", "--no-tools")
_FLAG_REJECTION = "Invoke-Agent: Unsupported or relay-managed Freehand argument: "
# * Exact stderr lines from AgentRelay Exit-Usage. A prefix or a blank line is not a rejection.
_LEGACY_REJECTION_LINES = frozenset(_FLAG_REJECTION + flag for flag in _FREEHAND_BLOCKED)
DEFAULT_SUBAGENT: dict[str, Any] = {
    "enabled": False,
    "backend": "agentrelay",
    "relay_script": None,
    "shell": None,
    "default_timeout_s": 600,
    "auto_background": True,
    "max_depth": 1,
    "max_parallel": 16,
    "audit": "auto",
    "audit_timeout_s": 30,
    "max_output_chars": 1_000_000,
    "default_model": None,
    "models": {},
}


def _plain(value: Any, label: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    if len(value) > limit or any(ch in value for ch in "\x00\r\n"):
        raise ValueError(f"{label} must be a single line of at most {limit} characters")
    return value


def _path_text(value: Any, label: str, limit: int) -> str:
    """A literal filesystem path. Spaces, quotes and newlines stay in the path text."""
    if not isinstance(value, str) or value == "":
        raise ValueError(f"{label} must be a non-empty path")
    if "\x00" in value:
        raise ValueError(f"{label} must not contain a NUL character")
    if len(value) > limit:
        raise ValueError(f"{label} must be at most {limit} characters")
    return value


def _int_between(value: Any, label: str, lo: int, hi: int) -> int:
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError(f"{label} must be an integer from {lo} to {hi}")
    return value


def _string_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) or "\x00" in item for item in value):
        raise ValueError(f"{label} must be a list of strings without NUL characters")
    return value


def _validate_role_utf8(text: str, label: str) -> None:
    # * JSON can contain lone surrogates that cannot be written to the prompt or the journal.
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{label} must be valid UTF-8 text") from None


def _role_path(value: Any, label: str) -> None:
    text = _path_text(value, label, 1024)
    _validate_role_utf8(text, label)
    if not text.strip():
        raise ValueError(f"{label} must not be blank")
    path = Path(text)
    if path.drive and not path.root:
        raise ValueError(f"{label} must not be drive-relative")


def validate_config(value: Any) -> None:
    """Reject illegal subagent settings. Unknown nested keys are kept by the caller."""
    if value is None:
        return
    if not isinstance(value, dict):
        raise ValueError("subagent must be a JSON object")
    for key in ("enabled", "auto_background"):
        if key in value and type(value[key]) is not bool:
            raise ValueError(f"subagent.{key} must be true or false")
    if "backend" in value and value["backend"] != "agentrelay":
        raise ValueError('subagent.backend must be "agentrelay"')
    for key in ("relay_script", "shell"):
        if key not in value or value[key] is None:
            continue
        # * Config stores path text. Existence is checked when a call resolves the path.
        _path_text(value[key], f"subagent.{key}", 1024)
    if "default_model" in value and value["default_model"] is not None:
        _plain(value["default_model"], "subagent.default_model", 1024)
    if "default_timeout_s" in value:
        _int_between(value["default_timeout_s"], "subagent.default_timeout_s", 1, 86400)
    if "max_depth" in value:
        _int_between(value["max_depth"], "subagent.max_depth", 1, 32)
    if "max_parallel" in value:
        _int_between(value["max_parallel"], "subagent.max_parallel", 1, 16)
    if "audit" in value and value["audit"] not in AUDIT_MODES:
        raise ValueError("subagent.audit must be auto, git, or off")
    if "audit_timeout_s" in value:
        _int_between(value["audit_timeout_s"], "subagent.audit_timeout_s", 1, 3600)
    if "max_output_chars" in value:
        _int_between(value["max_output_chars"], "subagent.max_output_chars", 1, 1_000_000)
    models = value.get("models", {})
    if models is None:
        models = {}
    if not isinstance(models, dict):
        raise ValueError("subagent.models must be an object of route aliases")
    for alias, entry in models.items():
        _plain(alias, "subagent.models key", 128)
        if not isinstance(entry, dict):
            raise ValueError(f"subagent.models.{alias} must be an object")
        if entry.get("provider") not in PROVIDERS:
            names = ", ".join(PROVIDERS)
            raise ValueError(f"subagent.models.{alias}.provider must be one of {names}")
        if entry.get("connection") is not None:
            label = f"subagent.models.{alias}.connection"
            if entry["provider"] != "Freehand":
                raise ValueError(f"{label} only applies to Freehand routes")
            if _plain(entry["connection"], label, 1024).startswith("-"):
                raise ValueError(f"{label} must be a connection ID or name without a leading dash")
        _plain(entry.get("model"), f"subagent.models.{alias}.model", 512)
        if "reasoning" in entry and entry["reasoning"] is not None:
            _plain(entry["reasoning"], f"subagent.models.{alias}.reasoning", 32)
        if "description" in entry and entry["description"] is not None:
            _plain(entry["description"], f"subagent.models.{alias}.description", 512)
        if entry.get("prompt_file") is not None:
            _role_path(entry["prompt_file"], f"subagent.models.{alias}.prompt_file")
        if entry.get("prompt_files") is not None:
            label = f"subagent.models.{alias}.prompt_files"
            for index, path in enumerate(_string_list(entry["prompt_files"], label)):
                _role_path(path, f"{label}[{index}]")
        inline = entry.get("system_prompt")
        if inline is not None:
            label = f"subagent.models.{alias}.system_prompt"
            if not isinstance(inline, str) or not inline.strip() or "\x00" in inline:
                raise ValueError(f"{label} must be non-blank text without NUL characters")
            _validate_role_utf8(inline, label)
        if type(entry.get("allow_delegation", False)) is not bool:
            raise ValueError(f"subagent.models.{alias}.allow_delegation must be true or false")
        if "provider_args" in entry and entry["provider_args"] is not None:
            _string_list(entry["provider_args"], f"subagent.models.{alias}.provider_args")
        for policy_key in ("allowed_models", "deny_providers", "allowed_tools"):
            items = entry.get(policy_key)
            if items is None:
                continue
            label = f"subagent.models.{alias}.{policy_key}"
            # * Null is neutral; an explicit empty list stays an explicit zero/empty policy, never a default.
            if not isinstance(items, list) or any(
                    not isinstance(item, str) or not item.strip() or any(ch in item for ch in "\x00\r\n")
                    for item in items):
                raise ValueError(f"{label} must be null or a list of non-empty strings")
        if "timeout_s" in entry and entry["timeout_s"] is not None:
            _int_between(entry["timeout_s"], f"subagent.models.{alias}.timeout_s", 1, 86400)
        if entry.get("idle_timeout_s") is not None:
            _int_between(entry["idle_timeout_s"], f"subagent.models.{alias}.idle_timeout_s", 1, 86400)
        modes = entry.get("mode_args", {})
        if modes is None:
            modes = {}
        if not isinstance(modes, dict):
            raise ValueError(f"subagent.models.{alias}.mode_args must be an object")
        for mode, args in modes.items():
            if mode not in MODES:
                raise ValueError(f"subagent.models.{alias}.mode_args keys must be {', '.join(MODES)}")
            _string_list(args, f"subagent.models.{alias}.mode_args.{mode}")
    default = value.get("default_model")
    if isinstance(default, str) and default not in models:
        raise ValueError("subagent.default_model must name a key in subagent.models")


def merge_config(raw: Any) -> dict[str, Any]:
    """Defaults plus the user's object, including keys this version does not interpret."""
    validate_config(raw)
    merged = {**DEFAULT_SUBAGENT, **(raw or {})}
    merged["models"] = dict(merged["models"] or {})
    return merged


def snapshot_digest(raw: dict[str, Any]) -> str:
    """Identify a stored legacy section without filling defaults or retaining its route arguments."""
    return hashlib.sha256(json.dumps(raw, sort_keys=True).encode("ascii")).hexdigest()


def configuration(agent: Any) -> dict[str, Any] | None:
    raw = agent.cfg.get("subagent")
    try:
        return merge_config(raw)
    except ValueError:
        return None


def _aliases(cfg: dict[str, Any]) -> str:
    names = sorted(str(key) for key in cfg.get("models") or {})
    if not names:
        return "(none)"
    shown = names[:40]
    extra = len(names) - len(shown)
    text = ", ".join(shown)
    return text if extra <= 0 else f"{text}, and {extra} more"


def _route_args(entry: dict[str, Any], mode: str) -> list[str]:
    args = (entry.get("provider_args") or []) + ((entry.get("mode_args") or {}).get(mode) or [])
    if entry.get("connection") is not None:
        args.extend(("--connection", entry["connection"]))
    return args


def _freehand_args(args: list[str], *, resume: bool, drop_blocked: bool) -> list[str]:
    out: list[str] = []
    seen = set()
    index = 0
    while index < len(args):
        flag = args[index]
        if drop_blocked and flag in _FREEHAND_BLOCKED:
            index += 1
            continue
        if "=" in flag and flag.partition("=")[0] in _FREEHAND_SELECTORS:
            raise ValueError("Freehand --connection and --auth require separate values.")
        if flag in _FREEHAND_SELECTORS or (resume and flag in _FREEHAND_NEW_ONLY):
            # * A missing value must never consume the next flag when stripping pairs on resume.
            if index + 1 >= len(args) or args[index + 1].strip() == "" or args[index + 1].startswith("-"):
                raise ValueError(f"Freehand option {flag} requires a separate value.")
            if not resume:
                if flag in seen:
                    raise ValueError(f"Specify Freehand {flag} only once across the route and its arguments.")
                seen.add(flag)
                value = args[index + 1]
                if flag == "--auth" and value not in ("auto", "chatgpt", "api_key"):
                    raise ValueError("Freehand --auth must be auto, chatgpt or api_key.")
                out.extend((flag, value))
            index += 2
            continue
        out.append(flag)
        index += 1
    return out


def check_route_arguments(entry: dict[str, Any]) -> None:
    """Reject conflicts in an edited route without invalidating resumable calls in older settings."""
    if entry["provider"] == "Freehand":
        for mode in MODES:
            _freehand_args(_route_args(entry, mode), resume=False, drop_blocked=False)
