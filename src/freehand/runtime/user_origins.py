"""User-message origin digests and preservation status. Standard library only, Python 3.12+.

The module fingerprints visible user content independently of provider envelopes and tracks the original
messages a session must preserve. The agent facade keeps the historical names as aliases.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

try:
    from . import content as _content
except ImportError:
    import content as _content


def user_digest(item: dict[str, Any], provider: str | None = None) -> str:
    """Fingerprint visible content independently of provider envelopes and block boundaries."""
    content = item.get("content", item.get("parts") if provider is None else None)
    parts = content if isinstance(content, list) else [content]
    texts, images = [], []
    for part in parts:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict):
            if _content._image_block(part):
                images.append(_content._classify_image(part, provider)[0])
            elif part.get("type") in _content.TEXT_TYPES and isinstance(part.get("text"), str):
                texts.append(part["text"])
    return _content.sha(json.dumps(["freehand:user:v1", "".join(texts), images], separators=(",", ":")).encode())


def _user_counts(items: list[dict[str, Any]], provider: str | None) -> Counter:
    return Counter(user_digest(item, provider) for item in _content._sendable_items(items, provider)
                   if item.get("role") == "user" and (provider is None or item.get("content") is not None))


def user_origins(meta: dict[str, Any], retained: list[dict[str, Any]] | None = None, *,
                 provider: str | None = None,
                 before_compaction: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Unknown history stays unverified. Only intentional cuts retire tracked occurrences."""
    registry = meta.get("user_origins")
    if (not isinstance(registry, dict) or registry.get("version") != 1
            or not isinstance(registry.get("digests"), list)):
        return {"version": 1, "complete": False, "digests": []}
    digests = [d for d in registry["digests"] if isinstance(d, str) and re.fullmatch("[0-9a-f]{64}", d)]
    complete = registry.get("complete") is True and len(digests) == len(registry["digests"])
    if retained is not None:
        remaining = _user_counts(retained, provider)
        if before_compaction is not None:
            # * An earlier manual deletion cannot be attributed to the summary.
            remaining.update(Counter(digests) - _user_counts(before_compaction, provider))
        kept = []
        for digest in digests:
            if remaining[digest]:
                kept.append(digest)
                remaining[digest] -= 1
        digests = kept
    return {"version": 1, "complete": complete, "digests": digests}


def _origin_status(registry: dict[str, Any], items: list[dict[str, Any]],
                   provider: str | None = None) -> tuple[str, dict[str, Any]]:
    needed = Counter(registry["digests"])
    count = len(registry["digests"])
    missing = sum((needed - _user_counts(items, provider)).values())
    lines = []
    if not registry["complete"]:
        lines.append("WARNING: original user messages: unverified (legacy history). "
                     "Cannot confirm earlier messages remain.")
    if missing:
        lines.append(f"WARNING: {missing} of {count} tracked original user messages are missing or changed")
    elif count or registry["complete"]:
        lines.append(f"Original user messages: preserved ({count}/{count})")
    return "\n".join(lines), dict(original_users_tracked=count, original_users_present=count - missing,
                                 original_users_missing=missing, original_users_complete=registry["complete"])


def message_origin(display: str | None, source: str | None) -> dict[str, str]:
    """Keep the original message and its editable prompt separate from the provider's expanded text."""
    return {k: v for k, v in (("display", display), ("source", source)) if v is not None}
