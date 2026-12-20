"""Offline access to sessions whose original model connection is no longer supported."""
from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Iterator

try:
    from . import providers
except ImportError:
    import providers


ANTHROPIC = "anthropic"
COPILOT = "copilot"
PROFILE_FIELDS = ("gateway", "accounts")
WARNING = ("This connection is no longer supported. Its settings are preserved. "
           "Choose a supported connection in Settings.")
CONTINUE = ("This conversation is read-only. Choose a supported connection to continue in a new session. "
            "The original and journal events are preserved. The new model context excludes provider-specific "
            "reasoning and replaces unavailable images with explanatory notes.")


def unsupported(config: dict[str, Any]) -> bool:
    return (config.get("provider") in (ANTHROPIC, COPILOT) or config.get("auth") == "google"
            or any(config.get(k) for k in PROFILE_FIELDS))


def active_profile(settings: dict[str, Any]) -> dict[str, Any]:
    """A retired active profile can predate the flat settings copy. Never silently fall back to OpenAI."""
    profiles = settings.get("connections")
    cid = settings.get("active_connection")
    profile = profiles.get(cid) if isinstance(cid, str) and isinstance(profiles, dict) else None
    saved = profile.get("config") if isinstance(profile, dict) else None
    if not unsupported(settings) and isinstance(saved, dict) and unsupported(saved):
        return saved
    return settings


class Transcript:
    """Display metadata only. No credentials, network or tool execution methods."""

    image_part = "an image attachment"

    def __init__(self, name: str):
        self.name = name


def source(directory: Path) -> str | None:
    """Identify the persisted format without constructing a live agent or loading credentials."""
    try:
        config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        config = {}
    try:
        meta = json.loads((directory / ".state" / "meta.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        meta = {}
    if not isinstance(config, dict) or not isinstance(meta, dict):
        raise ValueError("Invalid session metadata.")
    name = meta.get("transcript_provider") or config.get("provider") or providers.RESPONSES
    return name if unsupported(config) or name in (ANTHROPIC, COPILOT) else None


def _decode(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError("Invalid legacy transcript.")
    return items


def read_items(directory: Path) -> list[dict[str, Any]]:
    """Continuation uses only the current, explicitly edited transcript."""
    try:
        return _decode(directory / "transcript.json")
    except FileNotFoundError:
        return []
    except ValueError as exc:
        raise ValueError("Invalid transcript.json. Fix the transcript edit before continuing.") from exc


def view_items(directory: Path) -> tuple[list[dict[str, Any]], bool]:
    """Return read-only history and whether it came from the last accepted copy."""
    try:
        return read_items(directory), False
    except ValueError as edit:
        try:
            return _decode(directory / ".state" / "transcript.last_good.json"), True
        except (FileNotFoundError, ValueError):
            raise edit from None


def journal(items: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Recover visible messages when an older session has a transcript but no event journal."""
    for item in items:
        role = item.get("role")
        if role not in ("user", "assistant"):
            continue
        content = item.get("content")
        if not isinstance(content, (list, str)):
            continue
        text = providers._plain(content)
        images = sum(isinstance(part, dict) and part.get("type") in ("image", "input_image", "image_url")
                     for part in content) if isinstance(content, list) else 0
        if (text or images) and not text.startswith("[harness]"):
            yield {"kind": role, "text": text, "images": images}


def _image(block: dict[str, Any], cwd: Path) -> dict[str, Any]:
    """Resolve local Messages attachments only when building the selected connection's context."""
    if providers.valid_image_source(block.get("source")):
        return block

    def unavailable(reason: str) -> dict[str, Any]:
        return {"type": "text", "text": "[harness] image not sent: " + reason}

    raw = block.get("path")
    if not isinstance(raw, str) or not raw:
        return unavailable("missing or invalid source and no local image path.")
    if "\x00" in raw:
        return unavailable("local image path contains a NUL byte.")
    try:
        path = cwd / Path(raw).expanduser()
        # * A drive-relative Windows path can discard the saved directory. Pipes and devices can block reads.
        if not path.is_absolute() or not path.is_file():
            return unavailable(f"{raw!r} does not exist or is not a regular file.")
        with path.open("rb") as f:
            head = f.read(12)
            mime = providers.image_mime(head)
            if not mime:
                return unavailable(f"{raw!r} is not a supported PNG, JPEG, GIF or WEBP image.")
            data = head + f.read()
    except (OSError, ValueError, RuntimeError) as exc:
        return unavailable(f"could not read {raw!r}: {exc}")
    return {"type": "image", "source": {"type": "base64", "media_type": mime,
                                       "data": base64.b64encode(data).decode("ascii")}}


def _messages(items: list[dict[str, Any]], cwd: Path) -> list[dict[str, Any]]:
    """Decode Messages blocks into Responses. Keep all tool outputs together before their attached images."""
    out: list[dict[str, Any]] = []
    images: list[dict[str, Any]] = []
    responses = providers.Responses()
    for item in items:
        role, content = item.get("role"), item.get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        if not isinstance(blocks, list):
            raise ValueError("Cannot convert this Messages transcript.")
        parts = []
        calls = []
        for block in blocks:
            kind = block.get("type")
            if kind == "tool_use":
                calls.append({"type": "function_call", "call_id": block["id"], "name": block["name"],
                              "arguments": json.dumps(block["input"])})
            elif kind == "tool_result":
                result = block.get("content") or ""
                if isinstance(result, list):
                    result = [_image(p, cwd) if isinstance(p, dict) and p.get("type") == "image" else p for p in result]
                out.append(responses.tool_result(block["tool_use_id"], providers._plain(result)))
                if isinstance(result, list):
                    images.extend(p for p in providers._responses_parts(result) if p["type"] == "input_image")
            elif kind not in ("thinking", "redacted_thinking"):
                if role == "user" and kind == "image":
                    block = _image(block, cwd)
                parts.extend(providers._responses_parts([block]))
        # * Parallel calls can have separate result messages. Delay images until the last result in the group.
        if images and (parts or role != "user"):
            out.append(responses.user(images))
            images = []
        if role == "assistant":
            if parts:
                out.append({"type": "message", "role": role,
                            "content": [{"type": "output_text", "text": p["text"]} for p in parts]})
            out.extend(calls)
        elif role in ("system", "developer"):
            out.append(responses.note(providers._plain(parts)))
        elif role == "user":
            if parts:
                out.append(responses.user(parts))
        else:
            raise ValueError("Unknown message role in the saved transcript.")
    if images:
        out.append(responses.user(images))
    return out


def convert(items: list[dict[str, Any]], src: str, dst: str, cwd: Path) -> list[dict[str, Any]]:
    """Rebuild the target history without carrying provider-specific reasoning to another service."""
    if src == ANTHROPIC:
        decoded = _messages(items, cwd)
    elif src in (COPILOT, providers.CHAT):
        decoded = providers.chat_to_responses(providers.Chat.normalize_parts(items))
    elif src == providers.RESPONSES:
        decoded = [it for it in items if it.get("type") != "reasoning"]
    else:
        raise ValueError("Unknown transcript format.")
    converted = providers.convert(decoded, providers.RESPONSES, dst)
    if converted is None:
        raise ValueError("Choose a supported connection.")
    if items and not converted:
        raise ValueError("No transferable messages were found. The original session is unchanged.")
    return converted
