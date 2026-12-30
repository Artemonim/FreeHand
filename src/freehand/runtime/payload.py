"""Selective image omission after a provider rejects the size of a media request."""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

if __package__:
    from . import attachments, content, manual_images, message_ids, providers, user_origins
else:
    import attachments
    import content
    import manual_images
    import message_ids
    import providers
    import user_origins


OMITTED = attachments.OMITTED


@dataclass(frozen=True)
class Omission:
    """A replacement and its proofs, prepared without modifying the submitted revision."""

    items: list[dict[str, Any]]
    origins: dict[str, Any]
    manual: list[dict[str, Any]]
    index: int
    slot: int


def _deliveries(agent: Any, through: str) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Stop at the last origin known before sending, never at an arrival during the request."""
    def relevant(event: dict[str, Any]) -> bool:
        if event["kind"] == "model_call":
            return bool(event.get("accepted_images"))
        return event["kind"] != "tool_result" or event.get("tool") in ("view_image", "session_history")

    kinds = ("user", "manual_image", "tool_result", "model_call")
    events = message_ids.visible_records(agent.log_dir / "journal.jsonl", kinds, strict_rewinds=True, select=relevant)
    start = None
    for index, event in enumerate(events):
        if event["kind"] != "user":
            continue
        if not (event.get("queued") or event.get("steered") or event.get("context_only")):
            start = index
        if event["msg_id"] == through and start is not None:
            # * A draft can precede the initiating prompt but be accepted for the first time during this turn.
            prior = events[:start]
            accepted = {ref for e in prior if e["kind"] == "model_call" for ref in e["accepted_images"]}
            older = {e["msg_id"]: e for e in prior if e["kind"] != "model_call"
                     and (e["kind"] != "manual_image" or e["msg_id"] in accepted)}
            return older, events[start]["msg_id"]
    return {}, None


def _oldest(agent: Any, through: str, matched: dict[int, int], protected: set[int],
            manual: dict[int, str]) -> tuple[int, int] | None:
    items, provider = agent.items, agent.provider.name
    entries = agent.meta["user_origins"]["entries"]
    events, start = _deliveries(agent, through)
    users = {i: entries[n]["msg_id"] for i, n in matched.items()}
    boundary = next((i for i, ref in users.items() if ref == start), None) if start else None
    if not boundary:
        return None
    # * Both positions matter: a transcript edit can move a new image before the starting prompt or an old one
    # * into the current turn. Only deliveries older in both the journal and the submitted history are eligible.
    order = {ref: i for i, ref in enumerate(events)}
    views = attachments._views(agent.h, items[:boundary], protected)
    replays = attachments.replay_captions(events)
    oldest = None
    for index, item in enumerate(items[:boundary]):
        parts = list(content._image_parts(item, provider))
        if not parts:
            continue
        owner = users.get(index)
        if index in protected:
            if not owner or any(id(p) in manual for p in parts):
                continue
        elif index in views:
            owner = views[index]["msg_id"]
        else:
            owner = attachments.replay_receipt(item, provider, replays)
        field = "content" if item.get("role") == "user" else "output"
        blocks = item[field]
        images = {id(p) for p in parts}
        for slot, part in enumerate(blocks):
            if id(part) not in images:
                continue
            ref = manual.get(id(part), owner)
            if ref not in order:
                continue
            key, _, state = content._classify_image(part, provider)
            if state == "excluded":
                continue
            if id(part) in manual:
                record = events[ref]
                if (record["kind"] != "manual_image" or ref in agent.meta.get("pending_manual_images", ())
                        or key != "bytes:" + attachments.metadata(record)[0]["sha256"]):
                    continue
            candidate = order[ref], index, slot
            if oldest is None or candidate < oldest:
                oldest = candidate
    return oldest[1:] if oldest else None


def prepare(agent: Any, through: str | None) -> Omission | None:
    """Omit one oldest proven part. Provider prose is not a machine-readable byte budget."""
    provider = agent.provider.name
    if not through or provider == providers.CHAT and "messages" in (agent.cfg.get("request_extra") or {}):
        return None
    items = agent.items
    registry = agent.meta["user_origins"]
    matched, protected, _ = user_origins.protected(registry, items, provider, agent.log_dir / "journal.jsonl")
    manual = manual_images.positions(agent.meta.get("manual_images", []), items, provider)
    target = _oldest(agent, through, matched, protected, manual)
    if target is None:
        return None
    index, slot = target
    item = items[index]
    field = "content" if item.get("role") == "user" else "output"
    blocks = item[field].copy()
    blocks[slot] = {"type": "text" if provider == providers.CHAT else "input_text", "text": OMITTED}
    updated = items.copy()
    updated[index] = {**item, field: blocks}
    draft = copy.deepcopy(registry)
    if index in matched:
        user_origins.transition(draft, matched[index], updated[index], provider)
    user_origins.rebind_copies(draft, updated, provider, matched)
    if user_origins.positions(draft, updated, provider) != matched:
        raise ValueError("cannot preserve every user origin after image omission")
    return Omission(updated, draft, manual_images.project(updated, provider, manual), index, slot)
