"""Bounded image decoding and WebP encoding for the installed application."""
from __future__ import annotations

import io
import math
from contextlib import contextmanager
from typing import Iterator

from PIL import Image, ImageOps

from freehand.runtime.imagetool import MAX_FILE_BYTES, MAX_PIXELS, UndecodableImage, dimensions


@contextmanager
def _decoded(data: bytes) -> Iterator[Image.Image]:
    """Check advertised and actual dimensions before decoding even the first frame."""
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"image exceeds the safety limit of {MAX_FILE_BYTES} bytes")
    size = dimensions(data)
    if size and size["w"] * size["h"] > MAX_PIXELS:
        raise ValueError(f"image exceeds the safety limit of {MAX_PIXELS} pixels")
    image = None
    try:
        try:
            image = Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "GIF", "WEBP"))
            if image.width * image.height > MAX_PIXELS:
                raise ValueError(f"image exceeds the safety limit of {MAX_PIXELS} pixels")
            image.load()
        except (Image.DecompressionBombError, Image.DecompressionBombWarning, OverflowError) as exc:
            raise ValueError("cannot safely decode this image") from exc
        except (OSError, SyntaxError, EOFError, IndexError) as exc:
            raise UndecodableImage("cannot decode this image") from exc
        yield image
    finally:
        if image is not None:
            image.close()


def validate(data: bytes) -> None:
    """Reject bad uploads before accepting a message or previewing an untrusted image in the browser."""
    with _decoded(data):
        pass


def webp(data: bytes, *, max_side: int | None = None, max_bytes: int | None = None) -> bytes:
    """Preserve resolution unless the destination requires a smaller image. Encode each trial from the source."""
    with _decoded(data) as image:
        ImageOps.exif_transpose(image, in_place=True)
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA" if image.has_transparency_data else "RGB")
        width, height = image.size
        side = min(max(width, height), max_side or max(width, height))
        if side > 16383:
            raise ValueError("image exceeds the WebP format's 16383-pixel side limit")
        while True:
            scale = side / max(width, height)
            size = max(1, round(width * scale)), max(1, round(height * scale))
            frame = image if size == image.size else image.resize(size, Image.Resampling.LANCZOS)
            output = io.BytesIO()
            frame.save(output, format="WEBP", quality=85, exif=b"", icc_profile=b"", xmp=b"")
            encoded = output.getvalue()
            if max_bytes is None or len(encoded) <= max_bytes:
                if len(encoded) > MAX_FILE_BYTES:
                    raise ValueError("encoded WebP exceeds the image storage safety limit")
                return encoded
            if side == 1:
                raise ValueError("image cannot fit the configured byte limit even at 1x1")
            # * Encoded size roughly follows area. Require progress even for flat-color images.
            side = max(1, int(side * min(0.9, math.sqrt(max_bytes / len(encoded)))))
