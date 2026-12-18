"""Local image input and bounded header inspection for the agent runtime."""
from __future__ import annotations

import stat
from pathlib import Path
from typing import Any

if __package__:
    from . import providers
else:
    import providers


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
    return data, {"path": str(path), "format": mime.split("/")[1].upper(), "bytes": len(data),
                  "width": size.get("w"), "height": size.get("h")}


def summary(path: str, metadata: dict[str, Any]) -> str:
    size = f"{metadata['width']}x{metadata['height']}" if metadata["width"] else "unknown"
    return (f"Image: {path}\nFormat: {metadata['format']}\nDimensions: {size}\nSize: {metadata['bytes']} bytes\n"
            "This image is included in the next request as an image input.")
