"""Independent fixtures and oracles for transcript-edit, origin-tracking and status-contract tests."""
from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
from typing import Any

from PIL import Image

from freehand.runtime import providers

IMAGE_TOKEN_EST = 1500
IMAGE_TYPES = ("input_image", "image", "image_url")


def make_png(width: int = 2, height: int = 3, tag: bytes = b"") -> bytes:
    """Produce distinct decodable fixtures, retaining padding for large manual-edit payloads."""
    data = io.BytesIO()
    Image.new("RGB", (width, height), tuple(hashlib.sha256(tag).digest()[:3])).save(data, "PNG")
    return data.getvalue() + tag


def expected_webp(png: bytes) -> bytes:
    """Reference encoding of a single-frame PNG fixture without provider limits."""
    data = io.BytesIO()
    with Image.open(io.BytesIO(png)) as image:
        image.save(data, "WEBP", quality=85)
    return data.getvalue()


def image_data_url(data: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(data).decode()


def image_for(provider: str, data: bytes) -> dict[str, Any]:
    if provider == providers.CHAT:
        return {"type": "image_url", "image_url": {"url": image_data_url(data)}}
    return {"type": "input_image", "image_url": image_data_url(data)}


def user_item(provider: str, text: str | None, images: list[bytes] | None = None) -> dict[str, Any]:
    if provider == providers.CHAT:
        if not images:
            return {"role": "user", "content": text or ""}
        content = [{"type": "text", "text": text}] if text is not None else []
        content += [image_for(provider, data) for data in images]
        return {"role": "user", "content": content}
    content = [{"type": "input_text", "text": text}] if text is not None else []
    content += [image_for(provider, data) for data in images or []]
    return {"type": "message", "role": "user", "content": content}


def read_transcript(h: Path) -> list[dict[str, Any]]:
    return json.loads((h / "transcript.json").read_text(encoding="utf-8"))["items"]


def write_transcript(h: Path, items: list[dict[str, Any]]) -> None:
    (h / "transcript.json").write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")


def edit_transcript(h: Path, change) -> list[dict[str, Any]]:
    items = read_transcript(h)
    changed = change(items)
    if changed is not None:
        items = changed
    write_transcript(h, items)
    return items


def journal_records(h: Path, kind: str | None = None) -> list[dict[str, Any]]:
    path = h / "log" / "journal.jsonl"
    if not path.exists():
        return []
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [record for record in records if kind is None or record.get("kind") == kind]


def _is_image_block(block: dict[str, Any]) -> bool:
    return block.get("type") in IMAGE_TYPES or isinstance(block.get("inlineData") or block.get("inline_data"), dict)


def _blocks(content: Any):
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            if _is_image_block(block):
                yield block
            elif block.get("type") == "tool_result":
                yield from _blocks(block.get("content"))


def sendable_size(items: list[dict[str, Any]], provider: str) -> tuple[int, int]:
    """Independent projection of the documented text-size estimate: JSON chars without image payloads, image count."""
    if provider == providers.RESPONSES:
        items = [item for item in items if isinstance(item, dict)
                 and not (item.get("type") == "reasoning" and not item.get("encrypted_content"))]
    elif provider == providers.CHAT:
        # * A parts-only user edit has no Chat content. Its hidden attachment cannot count as prompt text.
        items = [item for item in items if item.get("role") != "user" or item.get("content") is not None]
    image_ids = set()
    for item in items:
        if item.get("role") == "user":
            content = item.get("content", item.get("parts") if provider is None else None)
            image_ids.update(id(block) for block in _blocks(content))
        elif item.get("type") == "function_call_output" and provider in (None, providers.RESPONSES):
            image_ids.update(id(block) for block in _blocks(item.get("output")))
    count = 0

    def strip(value: Any) -> Any:
        nonlocal count
        if isinstance(value, dict):
            if id(value) in image_ids:
                count += 1
                return {"type": value.get("type")}
            return {key: strip(item) for key, item in value.items()}
        if isinstance(value, list):
            return [strip(item) for item in value]
        return value

    return len(json.dumps(strip(items), ensure_ascii=False)), count


def expected_edit_estimate(t0: int, before: list[dict[str, Any]], after: list[dict[str, Any]],
                           provider: str) -> tuple[int, int, int, int, int]:
    chars_before, images_before = sendable_size(before, provider)
    chars_after, images_after = sendable_size(after, provider)
    if not t0 or not chars_before:
        estimate = (chars_after + 3) // 4 + images_after * IMAGE_TOKEN_EST
    else:
        text = max(t0 - images_before * IMAGE_TOKEN_EST, 0)
        estimate = round(text * chars_after / chars_before + images_after * IMAGE_TOKEN_EST)
    return estimate, chars_before, images_before, chars_after, images_after


def request_notes(request: dict[str, Any], provider: str) -> list[str]:
    """Harness notes actually present in a sent provider request."""
    notes: list[str] = []
    if provider == providers.RESPONSES:
        for item in request.get("input", []):
            if item.get("role") == "developer":
                for part in item.get("content", []):
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        notes.append(part["text"])
    else:
        for item in request.get("messages", []):
            content = item.get("content")
            if item.get("role") == "user" and isinstance(content, str) and content.lstrip().startswith("[harness]"):
                notes.append(content)
            elif item.get("role") == "user" and isinstance(content, list):
                for block in content:
                    if (isinstance(block, dict) and block.get("type") in ("text", "input_text", "output_text")
                            and str(block.get("text", "")).lstrip().startswith("[harness]")):
                        notes.append(block["text"])
    return notes


def _collect_blocks(content: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            if _is_image_block(block):
                found.append(block)
            elif block.get("type") == "tool_result":
                found.extend(_collect_blocks(block.get("content")))
    return found


def image_blocks(request: dict[str, Any], provider: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if provider == providers.RESPONSES:
        for item in request.get("input", []):
            if item.get("role") == "user":
                found.extend(_collect_blocks(item.get("content")))
            elif item.get("type") == "function_call_output":
                found.extend(_collect_blocks(item.get("output")))
    else:
        for item in request.get("messages", []):
            found.extend(_collect_blocks(item.get("content")))
    return found


def decoded_image_bytes(blocks: list[dict[str, Any]]) -> list[bytes]:
    out: list[bytes] = []
    for block in blocks:
        if block.get("type") == "image":
            source = block.get("source") or {}
            if source.get("type") == "base64" and isinstance(source.get("data"), str):
                out.append(base64.b64decode(source["data"]))
        elif block.get("type") == "input_image":
            url = block.get("image_url")
            if isinstance(url, str) and url.startswith("data:") and ";base64," in url:
                out.append(base64.b64decode(url.split(";base64,", 1)[1]))
        elif block.get("type") == "image_url":
            url = block.get("image_url")
            while isinstance(url, dict):
                url = url.get("url")
            if isinstance(url, str) and url.startswith("data:") and ";base64," in url:
                out.append(base64.b64decode(url.split(";base64,", 1)[1]))
    return out
