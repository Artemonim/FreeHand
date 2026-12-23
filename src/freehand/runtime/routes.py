"""Session route ownership and restartable conversion between transcript formats."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterator
import urllib.parse
import warnings

if __package__:
    from . import atomicfile, providers
else:
    import atomicfile
    import providers


PROVIDER_SETTINGS = ("model", "api_base", "auth", "api_key_env", "request_extra", "context_window",
                     "max_output_tokens", "model_options", "service_tier", "image_limits")
CONNECTION_SETTINGS = ("provider", "reasoning_effort", *PROVIDER_SETTINGS)
SESSION_FIELDS = (*CONNECTION_SETTINGS, "connection_id", "model_defaults")


def normalized_api_base(api_base: str | None) -> str:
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


def same_destination(current: dict[str, Any], changes: dict[str, Any]) -> bool:
    """Only inherit credentials and service options within one connection and authentication binding."""
    # * A named key can rotate without changing the service that receives it.
    for key in ("provider", "connection_id", "auth"):
        if key in changes and changes[key] != current.get(key):
            return False
    previous = current.get("api_base")
    requested = changes.get("api_base", previous)
    if requested == previous:
        return True
    # * Model-list normalization omits URL credentials and parameters. Never discard those for a key decision.
    base = normalized_api_base(previous)
    if not base or base != normalized_api_base(requested):
        return False
    return all(not any(c in url for c in "@?#") for url in (previous, requested))


def _apply_chat_effort(config: dict, extra: dict) -> None:
    effort = config["reasoning_effort"]
    base = normalized_api_base(config.get("api_base"))
    model = str(extra.get("model") or config["model"])
    host, _, slug = providers._chat_target(base, model)
    fields = providers.chat_effort_mapping(effort, host, slug, api_base=base,
                                           provider=config.get("provider") or providers.CHAT, model=model)
    reasoning = extra["reasoning"] if isinstance(extra.get("reasoning"), dict) else {}
    if fields is None and effort not in ("none", "off"):
        # * An unknown server may reject either spelling unless the profile explicitly uses it.
        if "reasoning_effort" in extra:
            extra["reasoning_effort"] = effort
        if "effort" in reasoning:
            extra["reasoning"] = {**reasoning, "effort": effort}
        return

    # * The provider supplies its own fields. A toggle or an omitted level must not inherit a stale effort.
    fields = fields or {}
    extra.pop("reasoning_effort", None)
    if "reasoning" not in fields and "effort" in reasoning:
        siblings = {key: value for key, value in reasoning.items() if key != "effort"}
        if siblings:
            extra["reasoning"] = siblings
        else:
            del extra["reasoning"]
    for key, value in fields.items():
        if isinstance(value, dict) and isinstance(extra.get(key), dict):
            extra[key] = {**extra[key], **value}
        else:
            extra.pop(key, None)


def apply_chat_overrides(config: dict, overrides: dict) -> None:
    """Keep explicit model and effort choices effective over inherited Chat request fields."""
    if (config.get("provider") != providers.CHAT or "request_extra" in overrides
            or not isinstance(config.get("request_extra"), dict)
            or not {"model", "reasoning_effort"}.intersection(overrides)):
        return
    extra = config["request_extra"].copy()
    if "model" in overrides:
        extra.pop("model", None)
    if "reasoning_effort" in overrides:
        _apply_chat_effort(config, extra)
    config["request_extra"] = extra


def snapshot(config: dict[str, Any]) -> dict[str, Any]:
    """Only the selected route follows a switch. Tool, project and process settings stay with the session."""
    return {key: config[key] for key in SESSION_FIELDS if key in config}


def replace(config: dict[str, Any], route: dict[str, Any]) -> dict[str, Any]:
    return {**{key: value for key, value in config.items() if key not in SESSION_FIELDS}, **route}


def signature(config: dict[str, Any]) -> str:
    # * JSON request overrides distinguish false from 0 and true from 1.
    return hashlib.sha256(json.dumps(snapshot(config), sort_keys=True).encode()).hexdigest()


# * These are the only files published by a dialect conversion. Nothing in the record supplies a path.
_FILES = ("config.json", ".state/meta.json", "transcript.json", ".state/transcript.last_good.json")
_RECORD = ".state/route-change.json"


def pending(root: Path) -> bool:
    return (root / _RECORD).is_file()


def _backup(root: Path, index: int) -> Path:
    return root / ".state" / f"route-before-{index}.bak"


def _discard(root: Path) -> None:
    # * The absence of the record commits the change. Unused copies cannot roll it back.
    for index in range(len(_FILES)):
        try:
            _backup(root, index).unlink(missing_ok=True)
        except OSError:
            warnings.warn("Could not remove an unused session route backup.", RuntimeWarning)


def recover(root: Path) -> None:
    """Restore an interrupted conversion under the session lease. A second interruption is safe to retry."""
    record = root / _RECORD
    try:
        raw = record.read_bytes()
    except FileNotFoundError:
        return
    digests = json.loads(raw)
    if (not isinstance(digests, list) or len(digests) != len(_FILES) or digests[0] is None
            or any(value is not None and not (isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value))
                   for value in digests)):
        raise ValueError("Invalid session route recovery record.")
    for name, digest in zip(_FILES, digests):
        path = root / name
        if digest is None:
            path.unlink(missing_ok=True)
            continue
        if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
            continue
        original = _backup(root, digests.index(digest)).read_bytes()
        if hashlib.sha256(original).hexdigest() != digest:
            raise ValueError("Invalid session route backup.")
        atomicfile.write_bytes(path, original)
    record.unlink()
    _discard(root)


@contextmanager
def conversion(root: Path) -> Iterator[None]:
    """Keep one copy of each distinct original until all replacements succeed, including the configuration."""
    record = root / _RECORD
    if pending(root):
        raise ValueError("The previous session route change needs recovery.")
    digests: list[str | None] = []
    try:
        for index, name in enumerate(_FILES):
            try:
                raw = (root / name).read_bytes()
            except FileNotFoundError:
                digests.append(None)
                continue
            digest = hashlib.sha256(raw).hexdigest()
            # * Most sessions have identical live and last-good transcripts, including all inline images.
            if digest not in digests:
                atomicfile.write_bytes(_backup(root, index), raw)
            digests.append(digest)
            del raw
        atomicfile.write_bytes(record, json.dumps(digests).encode())
        yield
        record.unlink()
    except BaseException:
        if pending(root):
            recover(root)
        else:
            _discard(root)
        raise
    _discard(root)
