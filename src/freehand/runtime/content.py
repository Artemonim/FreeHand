"""Transcript content helpers: image parts, text sizing, edit diffing and message shapes. Standard library only."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from collections import Counter
from typing import Any, Iterator, Sequence

try:
    from . import imagetool as _imagetool
    from . import legacy as _legacy
    from . import providers as _providers
except ImportError:
    import imagetool as _imagetool
    import legacy as _legacy
    import providers as _providers


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def image_part(data: bytes) -> dict[str, Any] | None:
    """An input_image part for *data*, or None when it is not a png/jpeg/gif/webp image."""
    mime = _providers.image_mime(data)
    if not mime:
        return None
    return {"type": "input_image", "image_url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}",
            "detail": "auto"}


IMAGE_TOKENS_EST = 1500                # * a rough per-image figure for the display's estimate (not billed, not sent)


def text_size(value: Any, provider: str | None = None) -> tuple[int, int]:
    """(JSON characters without image data, number of images) of transcript items. An image is hundreds of KB of
    base64 but only a thousand or two tokens, so a context estimate scaled by bytes must leave images out."""
    if isinstance(value, list) and provider in (_providers.RESPONSES, _providers.CHAT):
        value = _sendable_items(value, provider)
    images = {id(block) for block in _image_parts(value, provider)}
    count = 0

    def strip(v: Any) -> Any:
        nonlocal count
        if isinstance(v, dict):
            if id(v) in images:
                count += 1
                return {"type": v.get("type")}
            return {k: strip(x) for k, x in v.items()}
        if isinstance(v, list):
            return [strip(x) for x in v]
        return v

    return len(json.dumps(strip(value), ensure_ascii=False)), count


def estimate_tokens(t0: int, before: list[Any], after: list[Any]) -> tuple[int | None, int, int]:
    """The context after an edit, from the context before it (*t0* tokens): text scaled by its size, images counted.
    Returns (estimate, images before, images after)."""
    return estimate_from_sizes(t0, text_size(before), text_size(after))


def estimate_from_sizes(t0: int, before: tuple[int, int], after: tuple[int, int]) -> tuple[int | None, int, int]:
    (b, bi), (a, ai) = before, after
    if not t0 or not b:
        return None, bi, ai
    text = max(t0 - bi * IMAGE_TOKENS_EST, 0)
    return round(text * a / b + ai * IMAGE_TOKENS_EST), bi, ai


IMAGE_TYPES = ("input_image", "image", "image_url")     # * Responses, Messages, Chat Completions
TEXT_TYPES = (None, "text", "input_text", "output_text")
VIEW_LABEL_CHARS = 400                 # * text a model may add beside the images it views ("[screenshot of ...]")


def _image_block(part: dict[str, Any]) -> bool:
    return part.get("type") in IMAGE_TYPES or isinstance(part.get("inlineData") or part.get("inline_data"), dict)


def image_payload(part: dict[str, Any]) -> str:
    """An image part's data (a data: URL, base64, or a URL), whichever of the three formats it is in."""
    src = part.get("source") or part.get("inlineData") or part.get("inline_data")
    if isinstance(src, dict):
        return str(src.get("data") or src.get("url") or "")
    url = part.get("image_url")
    while isinstance(url, dict):
        if isinstance(url.get("url"), str) and url["url"]:
            return url["url"]
        url = url.get("image_url")
    return str(url or part.get("path") or "")


def _image_identity(part: dict[str, Any]) -> tuple[str, bytes]:
    """Use the bytes across provider conversions. Never resolve a URL or path from an edit."""
    payload = image_payload(part)
    src = part.get("source") or part.get("inlineData") or part.get("inline_data")
    header, _, encoded = payload.partition(",")
    if not (header.startswith("data:image/") and header.endswith(";base64")):
        encoded = ""
    if isinstance(src, dict) and src.get("data") and src.get("type", "base64") == "base64":
        encoded = payload
    if encoded:
        try:
            data = base64.b64decode(encoded, validate=True)
            return "bytes:" + sha(data), data
        except ValueError:
            pass
    return "url:" + payload, b""


def _classify_image(part: dict[str, Any], provider: str | None) -> tuple[str, bytes, str]:
    """Use the adapter's input shape for both preservation checks and delivery reports."""
    if provider == _providers.CHAT:
        part = _providers.Chat.normalize_parts([{"content": [part]}])[0]["content"][0]
    if provider in (_providers.CHAT, _legacy.COPILOT):
        wrapper = part.get("image_url")
        url = wrapper.get("url") if isinstance(wrapper, dict) else None
        if part.get("type") != "image_url" or not isinstance(url, str):
            return "excluded", b"", "excluded"
        if provider == _legacy.COPILOT and not re.match(r"data:image/[\w.+-]+;base64,", url):
            return "url:" + url, b"", "unconfirmed"
        part = {"image_url": url}
    elif provider == _legacy.ANTHROPIC:
        if part.get("type") != "image":
            return "excluded", b"", "excluded"
        source = part.get("source")
        if not _providers.valid_image_source(source):
            path = part.get("path")
            if isinstance(path, str) and path:
                return "path:" + path, b"", "unconfirmed"
            return "excluded", b"", "excluded"
        part = {"source": source}
    elif provider == _providers.RESPONSES:
        if part.get("type") != "input_image" or not isinstance(part.get("image_url"), str):
            return "excluded", b"", "excluded"
        part = {"image_url": part["image_url"]}
    key, data = _image_identity(part)
    return key, data, "inline" if data else "unconfirmed"


def _sendable_items(items: Sequence[Any], provider: str | None) -> list[dict[str, Any]]:
    """Apply the adapter's exclusions while preserving the block identities used by text_size."""
    messages = [item for item in items if isinstance(item, dict)]
    if provider == _providers.RESPONSES:
        return _providers.Responses.sendable(messages)
    if provider == _providers.CHAT:
        return _providers.Chat.sendable(messages)
    return messages


def _image_parts(items: Any, provider: str | None) -> Iterator[dict[str, Any]]:
    """Only content blocks can carry visual input. Tool arguments are opaque JSON."""
    def blocks(content: Any) -> Iterator[dict[str, Any]]:
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if _image_block(block):
                    yield block
                elif block.get("type") == "tool_result" and provider in (None, _legacy.ANTHROPIC):
                    yield from blocks(block.get("content"))

    for item in _sendable_items(items if isinstance(items, list) else [items], provider):
        if item.get("role") == "user":
            yield from blocks(item.get("content", item.get("parts") if provider is None else None))
        elif item.get("type") == "function_call_output" and provider in (None, _providers.RESPONSES):
            yield from blocks(item.get("output"))


def _images(items: list[Any], provider: str) -> Iterator[tuple[str, bytes, str]]:
    for part in _image_parts(items, provider):
        yield _classify_image(part, provider)


def _added_images(before: list[Any], after: list[Any], provider: str) -> tuple[list[dict[str, Any]], list[str]]:
    remaining = Counter(key for key, _, _ in _images(before, provider))
    added = []
    keys = []
    for key, data, status in _images(after, provider):
        if remaining[key]:
            remaining[key] -= 1
            continue
        mime = _providers.image_mime(data)
        keys.append(sha(key.encode("utf-8", "surrogatepass")))
        added.append({"format": mime.split("/")[-1].upper() if mime else "unknown",
                      "bytes": len(data) if data else None, "status": status, **_imagetool.dimensions(data)})
    return added, keys


def _image_report(added: list[dict[str, Any]], total: int) -> list[str]:
    lines = []
    for info in added[:4]:
        size = f"{info['w']}x{info['h']}" if info.get("w") and info.get("h") else "unknown dimensions"
        amount = f"{info['bytes']} bytes" if info["bytes"] is not None else "unknown size"
        delivery = {"inline": "included in this request as an image input",
                    "excluded": "not included", "unconfirmed": "unresolved, inclusion unconfirmed"}[info["status"]]
        lines.append(f"Added image: {info['format']} {size}, {amount}, {delivery}.")
    if total > 4:
        lines.append(f"+{total - 4} more; total {total} added images.")
    return lines


def image_size(payload: str) -> dict[str, int]:
    """{"kb": size, "w": width, "h": height} of a base64 image (width and height when the header gives them)."""
    b64 = payload.partition("base64,")[2] if payload.startswith("data:") else payload
    out = {"kb": len(b64) * 3 // 4 // 1024}
    try:
        head = base64.b64decode(b64[:87_384] + "=" * (-len(b64[:87_384]) % 4))
    except ValueError:
        return out
    out.update(_imagetool.dimensions(head))
    return out


def _edit_tokens(value: Any, out: list[tuple[str, str]]) -> None:
    """A transcript flattened for comparing two versions of it: ("t", text), ("i", image data), ("u", a user
    message's own fields) and ("o", anything else's own fields). A string content and a list of one text block are
    the same text, so turning one into the other is not a change."""
    if isinstance(value, str):
        out.append(("t", value))
    elif isinstance(value, list):
        for v in value:
            _edit_tokens(v, out)
    elif isinstance(value, dict):
        if value.get("type") in IMAGE_TYPES:
            out.append(("i", image_payload(value)))
        elif value.get("type") in TEXT_TYPES and isinstance(value.get("text"), str) and "content" not in value:
            out.append(("t", value["text"]))
        else:
            own = {k: v for k, v in value.items() if k != "content"}
            out.append(("u" if own.get("role") == "user" and own.get("type") in (None, "message") else "o",
                        json.dumps(own, sort_keys=True, ensure_ascii=False)))
            _edit_tokens(value.get("content"), out)
    elif value is not None:
        out.append(("o", json.dumps(value)))


def viewed_images(before: list[Any], after: list[Any]) -> list[dict[str, int]] | None:
    """When an edit only puts images into the transcript, the way the prompt tells the model to view one, the new
    images' sizes; None when it changed anything else. Short labels beside the images, a user message holding them,
    and images taken out at the same time (swapping a screenshot for a newer one) still count as viewing."""
    a: list[tuple[str, str]] = []
    b: list[tuple[str, str]] = []
    _edit_tokens(before, a)
    _edit_tokens(after, b)
    had = {d for k, d in a if k == "i"}
    added = [d for k, d in b if k == "i" and d not in had]
    if not added:
        return None
    a, b = [t for t in a if t[0] != "i"], [t for t in b if t[0] != "i"]
    i, label = 0, 0
    for t in b:
        if i < len(a) and t == a[i]:
            i += 1
        elif t[0] == "t":
            label += len(t[1])
        elif t[0] != "u":
            return None
    if i < len(a) or label > VIEW_LABEL_CHARS:
        return None
    return [image_size(d) for d in added]


def strip_image_parts(items: list[dict[str, Any]]) -> int:
    """Replace every input_image part in *items* with a short text stand-in. Returns how many were removed."""
    removed = 0
    for it in items:
        content = it.get("content")
        if not isinstance(content, list):
            continue
        kept: list[dict[str, Any]] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "input_image":
                removed += 1
                kept.append({"type": "input_text", "text": "[harness] an attached image was removed because the API "
                                                           "rejected it as invalid image data]"})
            else:
                kept.append(part)
        it["content"] = kept
    return removed


def strip_reasoning_items(items: list[dict[str, Any]]) -> int:
    """Remove every reasoning item from *items* in place. Returns how many were removed."""
    kept = [it for it in items if it.get("type") != "reasoning"]
    removed = len(items) - len(kept)
    items[:] = kept
    return removed


def dev_message(text: str) -> dict[str, Any]:
    return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}


def user_message(parts: list[dict[str, Any]]) -> dict[str, Any]:
    return {"type": "message", "role": "user", "content": parts}


def truncate_middle(text: str, limit: int, full_path: str | None) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    removed = len(text) - head - tail
    where = f"; full output: {full_path}" if full_path else ""
    return text[:head] + f"\n…[{removed} chars truncated{where}]…\n" + text[-tail:]
