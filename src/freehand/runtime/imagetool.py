"""Local image input and bounded header inspection for the agent runtime."""
from __future__ import annotations

import base64
import stat
import urllib.parse
from pathlib import Path
from typing import Any

if __package__:
    from . import providers
else:
    import providers


MAX_FILE_BYTES = 32_000_000
MAX_PIXELS = 40_000_000


class ImageLimitError(ValueError):
    """A stored attachment cannot fit the selected route's request."""


class ImageCodecError(ValueError):
    """The installed application cannot load its image codec."""


class UndecodableImage(ValueError):
    """An inline block has no decodable frame. Native manual-edit handling can still report its header."""


def validate_limits(limits: Any) -> None:
    if limits is not None and (not isinstance(limits, dict) or limits.keys() - {"max_side", "max_bytes"}
                               or any(type(n) is not int or n < 1 for n in limits.values())):
        raise ValueError("image_limits accepts positive integer max_side and max_bytes settings")


def limits(cfg: dict[str, Any], count: int = 1) -> dict[str, int]:
    """Only apply documented destination caps or explicit connection settings."""
    explicit = cfg.get("image_limits")
    validate_limits(explicit)
    result = dict(explicit or {})
    extra = cfg.get("request_extra") if cfg.get("provider") == providers.CHAT else None
    model = extra.get("model", cfg.get("model")) if isinstance(extra, dict) else cfg.get("model")
    options = cfg.get("model_options")
    selected = options.get(model) if isinstance(options, dict) and isinstance(model, str) else None
    if isinstance(selected, dict) and "image_limits" in selected:
        validate_limits(selected["image_limits"])
        for key, cap in (selected["image_limits"] or {}).items():
            result[key] = min(result.get(key, cap), cap)
    if (cfg.get("provider") == providers.CHAT and isinstance(model, str)
            and model.lower().startswith("anthropic/claude-")
            and urllib.parse.urlsplit(str(cfg.get("api_base") or "")).hostname == "openrouter.ai"):
        # * Claude counts all images in the request. The 10 MB limit includes base64 expansion.
        for key, cap in (("max_side", 3000 if count > 20 else 8000), ("max_bytes", 7_500_000)):
            result[key] = min(result.get(key, cap), cap)
    return result


def encode(data: bytes, **bounds: int) -> bytes | None:
    """Only Harbor lacks the application package. A broken installed codec must fail closed."""
    try:
        from freehand.images import UndecodableImage as DecodeError, webp
        try:
            return webp(data, **bounds)
        except DecodeError as exc:
            # * Script-mode hosts may import runtime siblings outside the installed package namespace.
            raise UndecodableImage(str(exc)) from exc
    except ImportError as exc:
        if not __package__ and isinstance(exc, ModuleNotFoundError) and exc.name == "freehand":
            return None
        # * Pillow can also load a plugin lazily while decoding or saving the image.
        raise ImageCodecError("Image codec unavailable. Check the Freehand installation and Pillow (PIL).") from exc


def inline_bytes(url: str) -> bytes:
    header = url[:64].partition(",")[0]
    if not header.startswith("data:image/") or not header.endswith(";base64") or len(header) >= 64:
        raise ValueError("expected an inline base64 image")
    if len(url) - len(header) - 1 > 4 * ((MAX_FILE_BYTES + 2) // 3):
        raise ValueError("image exceeds the file size safety limit")
    data = base64.b64decode(url[len(header) + 1:], validate=True)
    if len(data) > MAX_FILE_BYTES or not providers.image_mime(data):
        raise ValueError("expected a supported image within the file size safety limit")
    return data


def fits(size: dict[str, int], length: int, bounds: dict[str, int]) -> bool:
    return (max(size.values(), default=0) <= bounds.get("max_side", MAX_PIXELS)
            and length <= bounds.get("max_bytes", MAX_FILE_BYTES))


def fit_request(items: list[dict[str, Any]], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Refit on a route switch or many-image request without altering accepted bytes or their digests."""
    if not limits(cfg):
        return items
    parts = []
    for i, item in enumerate(items):
        if item.get("role") == "user":
            field = "content"
        elif cfg.get("provider") != providers.CHAT and item.get("type") == "function_call_output":
            field = "output"
        else:
            continue
        if isinstance(item.get(field), list):
            parts.extend((i, field, j, p) for j, p in enumerate(item[field])
                         if isinstance(p, dict) and p.get("type") in ("input_image", "image_url"))
    bounds = limits(cfg, len(parts))
    result = items.copy()
    prefix = "data:image/webp;base64,"
    for i, field, j, part in parts:
        raw = part.get("image_url")
        url = raw.get("url") if isinstance(raw, dict) else raw
        if not isinstance(url, str) or not url.startswith(prefix):
            continue
        # * The complete WebP dimensions fit in the first 30 bytes. Avoid decoding every screenshot on every turn.
        length = (len(url) - len(prefix)) // 4 * 3 - url.endswith("=") - url.endswith("==")
        try:
            head = base64.b64decode(url[len(prefix):len(prefix) + 40], validate=True)
        except ValueError:
            # * An unrecognized manual edit follows the provider's existing rejection and rollback path.
            continue
        if fits(dimensions(head), length, bounds):
            continue
        try:
            data = encode(inline_bytes(url), **bounds)
        except ValueError as exc:
            raise ImageLimitError(f"Cannot fit a stored image to the selected route: {exc}") from exc
        if data is None:
            continue
        fitted = "data:image/webp;base64," + base64.b64encode(data).decode("ascii")
        if result[i] is items[i]:
            result[i] = {**items[i], field: items[i][field].copy()}
        value = {**raw, "url": fitted} if isinstance(raw, dict) else fitted
        result[i][field][j] = {**part, "image_url": value}
    return result


def tool_spec() -> dict[str, Any]:
    return {
        "type": "function", "name": "view_image",
        "description": "Include a local PNG, JPEG, GIF or WebP as image input in the next request and return metadata.",
        "parameters": {
            "type": "object", "required": ["path"], "additionalProperties": False,
            "properties": {"path": {"type": "string", "description": "Absolute path or relative to the workdir."}},
        },
    }


def validate_arguments(args: dict[str, Any]) -> None:
    path = args.get("path")
    if set(args) != {"path"} or not isinstance(path, str) or not path.strip() or "\0" in path:
        raise ValueError("expected only a non-empty string path without NUL")
    try:
        path.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("path must be valid UTF-8") from exc


def _jpeg(head: bytes) -> tuple[int, int]:
    i = 2
    while i + 4 <= len(head) and head[i] == 0xFF:
        marker = head[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        length = int.from_bytes(head[i + 2:i + 4], "big")
        if length < 2 or i + 2 + length > len(head) or marker in (0xD9, 0xDA):
            break
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            # * A SOF segment has eight fixed bytes and three bytes per component.
            if length < 11:
                break
            nf = head[i + 9]
            if nf == 0 or length != 8 + 3 * nf:
                break
            return int.from_bytes(head[i + 7:i + 9], "big"), int.from_bytes(head[i + 5:i + 7], "big")
        i += 2 + length
    return 0, 0


def _webp(head: bytes) -> tuple[int, int]:
    # * The first RIFF chunk describes either the frame or the extended canvas.
    if len(head) < 20 or head[:4] != b"RIFF" or head[8:12] != b"WEBP":
        return 0, 0
    kind = head[12:16]
    chunk_size = int.from_bytes(head[16:20], "little")
    required = 5 if kind == b"VP8L" else 10
    if (int.from_bytes(head[4:8], "little") < 12 + chunk_size
            or chunk_size < required or len(head) < 20 + required):
        return 0, 0
    if kind == b"VP8 " and head[23:26] == b"\x9d\x01\x2a":
        return int.from_bytes(head[26:28], "little") & 0x3FFF, int.from_bytes(head[28:30], "little") & 0x3FFF
    if kind == b"VP8L" and head[20] == 0x2F:
        bits = int.from_bytes(head[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if kind == b"VP8X":
        return int.from_bytes(head[24:27], "little") + 1, int.from_bytes(head[27:30], "little") + 1
    return 0, 0


def dimensions(head: bytes) -> dict[str, int]:
    mime = providers.image_mime(head)
    if mime == "image/png":
        if len(head) < 33 or head[8:12] != b"\x00\x00\x00\r" or head[12:16] != b"IHDR":
            return {}
        w, h = int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
        if not (0 < w < 2**31 and 0 < h < 2**31):
            return {}
    elif mime == "image/gif" and len(head) >= 13:
        w, h = int.from_bytes(head[6:8], "little"), int.from_bytes(head[8:10], "little")
    elif mime == "image/jpeg":
        w, h = _jpeg(head)
    elif mime == "image/webp":
        w, h = _webp(head)
    else:
        return {}
    return {"w": w, "h": h} if w and h else {}


def read(path: Path, limit: int) -> tuple[bytes, dict[str, Any]]:
    limit = min(limit, MAX_FILE_BYTES)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("expected a regular file")
    if info.st_size > limit:
        raise ValueError(f"image exceeds the limit of {limit} bytes")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"image exceeds the limit of {limit} bytes")
    mime = providers.image_mime(data)
    if not mime:
        raise ValueError("expected a PNG, JPEG, GIF or WebP image")
    size = dimensions(data)
    if size and size["w"] * size["h"] > MAX_PIXELS:
        raise ValueError(f"image exceeds the safety limit of {MAX_PIXELS} pixels")
    return data, {"path": str(path), "format": mime.split("/")[1].upper(), "bytes": len(data),
                  "width": size.get("w"), "height": size.get("h")}


def summary(path: str, metadata: dict[str, Any]) -> str:
    size = f"{metadata['width']}x{metadata['height']}" if metadata["width"] else "unknown"
    return (f"Image: {path}\nFormat: {metadata['format']}\nDimensions: {size}\nSize: {metadata['bytes']} bytes\n"
            "This image is included in the next request as an image input.")
