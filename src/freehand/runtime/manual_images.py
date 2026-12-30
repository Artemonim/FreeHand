"""Sparse occurrence proofs for image inputs introduced by edits, independent of human deliveries."""
from __future__ import annotations

import re
from collections import Counter, defaultdict, deque
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Iterator

if __package__:
    from . import attachments, content, imagetool, message_ids, providers, user_origins
else:
    import attachments
    import content
    import imagetool
    import message_ids
    import providers
    import user_origins


def positions(entries: list[dict[str, Any]], items: list[dict[str, Any]], provider: str) -> dict[int, str]:
    """Match each immutable ID to its occurrence among identical bytes, including legacy and human copies."""
    if not isinstance(entries, list):
        raise ValueError("invalid manual image registry")
    if not entries:
        return {}
    wanted = {}
    seen = set()
    for entry in entries:
        if (not isinstance(entry, dict) or not message_ids.valid(entry.get("msg_id"))
                or entry["msg_id"] in seen or type(entry.get("rank")) is not int or entry["rank"] < 0
                or not isinstance(entry.get("sha256"), str) or not re.fullmatch("[0-9a-f]{64}", entry["sha256"])):
            raise ValueError("invalid manual image occurrence")
        seen.add(entry["msg_id"])
        wanted["bytes:" + entry["sha256"], entry["rank"]] = entry["msg_id"]
    result = {}
    counts = Counter()
    for part in content._image_parts(items, provider):
        key = content._classify_image(part, provider)[0]
        if ref := wanted.get((key, counts[key])):
            result[id(part)] = ref
        counts[key] += 1
    if len(result) != len(entries):
        raise ValueError("could not verify every manual image occurrence")
    return result


def owners(entries: list[dict[str, Any]], items: list[dict[str, Any]], provider: str) -> set[int]:
    """Lossy normalization can reproduce the original bytes even after a source substitution."""
    bound = positions(entries, items, provider)
    return {i for i, item in enumerate(items) if item.get("role") == "user"
            and any(id(part) in bound for part in content._image_parts(item, provider))} if bound else set()


def check_sizes(old: list[dict[str, Any]], items: list[dict[str, Any]], provider: str) -> None:
    """Bound new base64 allocations before computing edit statistics. Keep old payloads readable."""
    limit = 4 * ((imagetool.MAX_FILE_BYTES + 2) // 3)

    def oversized(history: list[dict[str, Any]]) -> Iterator[str]:
        for part in content._image_parts(history, provider):
            if provider == providers.CHAT:
                part = providers.Chat.normalize_parts([{"content": [part]}])[0]["content"][0]
                wrapper = part.get("image_url")
                url = wrapper.get("url") if isinstance(wrapper, dict) else None
            else:
                url = part.get("image_url") if part.get("type") == "input_image" else None
            if isinstance(url, str) and len(url) > limit and url.startswith("data:image/"):
                comma = url.find(",")
                if comma > 0 and len(url) - comma - 1 > limit:
                    yield url

    added = Counter(oversized(items))
    if added and added - Counter(oversized(old)):
        raise ValueError("edited image exceeds the file size safety limit")


def project(items: list[dict[str, Any]], provider: str, bound: dict[int, str]) -> list[dict[str, Any]]:
    """Recompute ranks after a cut or rewrite. Object identities are used only within this operation."""
    entries = []
    if bound:
        counts = Counter()
        for part in content._image_parts(items, provider):
            key = content._classify_image(part, provider)[0]
            if ref := bound.get(id(part)):
                if not key.startswith("bytes:"):
                    raise ValueError("manual image lost its inline bytes")
                entries.append(dict(msg_id=ref, sha256=key[6:], rank=counts[key]))
            counts[key] += 1
    return entries


def retain(meta: dict[str, Any], original: list[dict[str, Any]], kept: list[dict[str, Any]], provider: str) -> None:
    """The retained prefix or suffix shares its image blocks with the source, even after relabeling."""
    if entries := meta.get("manual_images"):
        install(meta, project(kept, provider, positions(entries, original, provider)))


def check_cut(root: Path, meta: dict[str, Any], original: list[dict[str, Any]], provider: str,
              cut: int, users: int, *, summary: int | None = None) -> None:
    """An edit can place an image before the turn that actually introduced it."""
    kept = original[:cut]
    if summary is not None and summary < cut:
        # * A summary can quote an old image caption but never owns a delivery or an inline image.
        kept[summary] = {}
    bound = positions(meta.get("manual_images", []), original, provider)
    hashes = {e["msg_id"]: e["sha256"] for e in project(kept, provider, bound)}
    # * Compaction retires the inline binding. Only journal-backed manual labels belong to this check.
    label = re.compile(r"\[image msg_id=([0-9a-f]{32}) images/[0-9]{4,}\.webp [0-9]+x[0-9]+\]")
    path = root / "log" / "journal.jsonl"
    labels = set()
    views = set()
    recalled = {i: providers._plain(item.get("content")) for i, item in enumerate(kept)
                if item.get("role") == "user" and isinstance(item.get("content"), list)
                and providers._plain(item["content"]).startswith("[harness] session_history ")
                and any(content._image_parts(item, provider))}
    # * An edit can separate an active caption from the only item containing its reference.
    active = any(item.get("role") == "user" and isinstance(item.get("content"), list)
                 and providers._plain(item["content"]).startswith("[harness] view_image ")
                 and any(content._image_parts(item, provider)) for item in kept)
    if recalled or active or any("[image msg_id=" in providers._plain(item[key])
                                 for item in kept for key in ("content", "output")
                                 if isinstance(item.get(key), (str, list))):
        # * Resolve human copies against the full history before matching captions on the retained prefix.
        _, protected, _ = user_origins.protected(user_origins.user_origins(meta), original, provider, path)
        if recalled:
            # * A moved tool image must keep both the delivery receipt and its source on the selected branch.
            records = message_ids.visible_records(
                path, ("user", "manual_image", "tool_result"),
                select=lambda e: "attachments" in e or e.get("tool") == "session_history")
            events = {e["msg_id"]: e for e in records}
            captions = attachments.replay_captions(events)
            replayed = set()
            for i in recalled.keys() - protected:
                if receipt := attachments.replay_receipt(kept[i], provider, captions):
                    replayed.update((events[receipt]["anchor"], receipt))
            # * Full captions still constrain the cut even for legacy receipts without attachment metadata.
            full = {text for i, text in recalled.items() if i not in protected}
            for event in records:
                anchor = event.get("anchor")
                if (event.get("tool") == "session_history" and message_ids.valid(anchor)
                        and attachments.replay_caption(anchor, event["msg_id"]) in full):
                    replayed.update((anchor, event["msg_id"]))
            retained = message_ids.visible_records(path, select=lambda e: e["msg_id"] in replayed, rewind_users=users)
            if len(retained) != len(replayed):
                raise ValueError("Cannot cut this conversation because a retained history image would lose its source.")
        attachments._views(root, kept, protected, cut_sources=views, manual=bound, rewind_users=users)
        labels = {match[1] for index, item in enumerate(kept) if index not in protected
                  for key in ("content", "output") if isinstance(item.get(key), (str, list))
                  for match in label.finditer(providers._plain(item[key]))}
    if not hashes and not labels and not views:
        return
    wanted = labels.union(hashes)
    manual = set()

    def relevant(event: dict[str, Any]) -> bool:
        if event["kind"] == "tool_result":
            return event["msg_id"] in views
        if event["msg_id"] not in wanted:
            return False
        manual.add(event["msg_id"])
        return True

    events = message_ids.visible_records(path, ("manual_image", "tool_result"), select=relevant, rewind_users=users)
    refs = {e["msg_id"]: attachments.metadata(e)[0] for e in events}
    if views.difference(refs):
        raise ValueError("Cannot cut this conversation because a retained image would lose its view_image result.")
    pending = set(meta.get("pending_manual_images", ())).intersection(hashes)
    if pending:
        drafts = message_ids.visible_records(path, ("manual_image",), select=lambda e: e["msg_id"] in pending,
                                              include_pending=True, rewind_users=users)
        refs.update((e["msg_id"], attachments.metadata(e)[0]) for e in drafts)
    if manual.difference(refs) or any(refs.get(key, {}).get("sha256") != digest for key, digest in hashes.items()):
        raise ValueError("Cannot cut this conversation because a retained image would lose its manual edit history.")


def check_pending(agent: Any) -> None:
    """A saved draft cannot acknowledge a foreign, superseded or unbound ID on the next successful call."""
    pending = agent.meta.get("pending_manual_images", [])
    if not isinstance(pending, list) or not all(map(message_ids.valid, pending)) or len(pending) != len(set(pending)):
        raise ValueError("invalid pending manual images")
    if pending:
        wanted = set(pending)
        entries = agent.meta.get("manual_images")
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise ValueError("missing manual image registry")
        hashes = {e.get("msg_id"): e.get("sha256") for e in entries if message_ids.valid(e.get("msg_id"))}
        events = message_ids.visible_records(agent.log_dir / "journal.jsonl", ("manual_image",),
                                              select=lambda e: e["msg_id"] in wanted, include_pending=True)
        if len(events) != len(pending) or any(
                attachments.metadata(e)[0]["sha256"] != hashes.get(e["msg_id"]) for e in events):
            raise ValueError("cannot verify pending manual images")


def install(meta: dict[str, Any], entries: list[dict[str, Any]], added: tuple[str, ...] = ()) -> None:
    if entries:
        meta["manual_images"] = entries
    else:
        meta.pop("manual_images", None)
    pending = set(meta.pop("pending_manual_images", ())).union(added)
    retained = [e["msg_id"] for e in entries if e["msg_id"] in pending]
    if retained:
        meta["pending_manual_images"] = retained


def rollback(meta: dict[str, Any]) -> None:
    if "rollback_manual_images" in meta:
        meta.pop("pending_manual_images", None)
        install(meta, meta.pop("rollback_manual_images"))


def _replace(part: dict[str, Any], url: str) -> None:
    """Keep native wrappers, detail and cache directives intact when substituting only the payload."""
    if part.get("type") == "image":
        source = part["source"]
        if source.get("type") == "base64":
            source.update(media_type="image/webp", data=url.partition(",")[2])
        else:
            source["url"] = url
        return
    target = part
    while isinstance(target.get("image_url"), dict):
        target = target["image_url"]
        if isinstance(target.get("url"), str) and target["url"]:
            target["url"] = url
            return
    target["image_url"] = url


def _occurrences(items: list[dict[str, Any]], provider: str) -> list[tuple[str, str, dict[str, Any]]]:
    occurrences = []
    for item in items:
        parts = list(content._image_parts(item, provider))
        if not parts:
            continue
        owner = user_origins.user_digest(item, provider) if item.get("role") == "user" else item.get("call_id")
        for part in parts:
            key, _, state = content._classify_image(part, provider)
            if state == "inline":
                occurrences.append((str(owner), key, part))
    return occurrences


def _match(old: list[dict[str, Any]], items: list[dict[str, Any]], provider: str,
           bound: dict[int, str]) -> tuple[dict[int, str], list[tuple[str, dict[str, Any]]]]:
    """Reserve identical messages first. A new earlier copy must not take an old attachment's slot."""
    originals = _occurrences(old, provider)
    by_owner = defaultdict(deque)
    for owner, key, part in originals:
        by_owner[owner, key].append(id(part))
    remaining, used, carried = [], set(), {}
    for owner, key, part in _occurrences(items, provider):
        copies = by_owner[owner, key]
        if not copies:
            remaining.append((key, part))
            continue
        previous = copies.popleft()
        used.add(previous)
        if previous in bound:
            carried[id(part)] = bound[previous]
    moved = defaultdict(deque)
    for _, key, part in originals:
        if id(part) not in used:
            moved[key].append(id(part))
    new = []
    for key, part in remaining:
        if not moved[key]:
            new.append((key, part))
        elif (previous := moved[key].popleft()) in bound:
            carried[id(part)] = bound[previous]
    return carried, new


def adopt(agent: Any, old: list[dict[str, Any]], items: list[dict[str, Any]], provider: str,
          keys: list[str], revision: str, *, from_rollback: bool) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    """Prepare a complete edit before publishing its image records. An API rejection never activates them."""
    current = agent.meta.get("manual_images", [])
    previous = positions(agent.meta.get("rollback_manual_images", current) if from_rollback else current, old, provider)
    bound, new = _match(old, items, provider, previous)
    if from_rollback and agent.meta.get("pending_manual_images"):
        # * An external editor replaced the draft before a restart. The baseline contains only accepted IDs.
        # * Reuse unaccepted IDs only for the same bytes remaining after matching the accepted occurrences.
        pending = set(agent.meta["pending_manual_images"])
        drafts = defaultdict(deque)
        for entry in current:
            if entry["msg_id"] in pending:
                drafts["bytes:" + entry["sha256"]].append(entry["msg_id"])
        remaining = []
        for key, part in new:
            if drafts[key]:
                bound[id(part)] = drafts[key].popleft()
            else:
                remaining.append((key, part))
        new = remaining
    if not new:
        return project(items, provider, bound), ()
    # * A previous writer can stop after publishing a file and before saving the normalized transcript.
    staged = {}
    for event in message_ids.visible_records(agent.log_dir / "journal.jsonl", ("manual_image",),
                                             select=lambda e: e.get("revision") == revision, include_pending=True):
        slot = event.get("slot")
        if type(slot) is not int or not 0 <= slot < len(new) or slot in staged:
            raise ValueError("invalid staged image occurrence")
        staged[slot] = event
    remap = {}
    additions = []
    publications = []
    with ExitStack() as stack:
        for slot, (key, part) in enumerate(new):
            data = content._classify_image(part, provider)[1]
            if len(data) > imagetool.MAX_FILE_BYTES:
                raise ValueError("edited image exceeds the file size safety limit")
            if not providers.image_mime(data):
                continue
            event = staged.get(slot)
            if event is not None:
                ref, = attachments.metadata(event)
                encoded = content.image_part(attachments._read(agent.h, ref))
            else:
                delivery = stack.enter_context(attachments.Delivery(agent))
                try:
                    parts, refs = delivery.prepare([data])
                except imagetool.UndecodableImage:
                    # * A damaged header without any frame stays a native part, including its edit telemetry.
                    continue
                if not refs:
                    continue
                ref, = refs
                encoded, = parts
                publications.append((delivery, refs, slot))
            _replace(part, encoded["image_url"])
            bound[id(part)] = ref["msg_id"]
            additions.append(ref["msg_id"])
            remap[content.sha(key.encode())] = content.sha(("bytes:" + ref["sha256"]).encode())
        entries = project(items, provider, bound)
        for delivery, refs, slot in publications:
            delivery.publish("manual_image", attachments=refs, revision=revision, slot=slot)
    keys[:] = [remap.get(key, key) for key in keys]
    return entries, tuple(additions)
