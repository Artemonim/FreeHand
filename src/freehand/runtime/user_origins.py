"""User-message origin digests and preservation status. Standard library only, Python 3.12+.

The module fingerprints visible user content independently of provider envelopes and tracks the original
messages a session must preserve. The agent facade keeps the historical names as aliases.
"""
from __future__ import annotations

import copy
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

try:
    from . import attachments
    from . import compaction
    from . import content as _content
    from . import message_ids
    from .providers import IMAGE_REMOVED
except ImportError:
    import attachments
    import compaction
    import content as _content
    import message_ids
    from providers import IMAGE_REMOVED


def _parts(item: dict[str, Any], provider: str | None) -> tuple[str, list[str]]:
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
    return "".join(texts), images


def _digest(text: str, images: list[str]) -> str:
    return _content.sha(json.dumps(["freehand:user:v1", text, images], separators=(",", ":")).encode())


def user_digest(item: dict[str, Any], provider: str | None = None) -> str:
    """Fingerprint visible content independently of provider envelopes and block boundaries."""
    return _digest(*_parts(item, provider))


def empty(*, complete: bool) -> dict[str, Any]:
    return {"version": 2, "complete": complete, "digests": [], "entries": []}


def _entry(msg_id: str | None, digest: str, images: list[str]) -> dict[str, Any]:
    return dict(msg_id=msg_id, original_digest=digest, active_digest=digest, state="verbatim", images=images)


def original(item: dict[str, Any], provider: str, msg_id: str | None) -> dict[str, Any]:
    """Only inline bytes prove an attachment. Never retain arbitrary image URLs or paths in metadata."""
    text, images = _parts(item, provider)
    hashes = [key.removeprefix("bytes:") for key in images if key.startswith("bytes:")]
    entry = _entry(msg_id, _digest(text, images), hashes)
    if len(hashes) != len(images):
        # * Bind the positions of unverified references without storing their URL or claiming to know their bytes.
        entry["image_order"] = [key if key.startswith("bytes:") else
                                "external:" + _content.sha(key.encode("utf-8", "surrogatepass")) for key in images]
    return entry


def image_proof(entry: dict[str, Any], text: str) -> str:
    """Bind the original body and ordered reference fingerprints independently of the active representation."""
    return _digest(text, [entry["original_digest"], *entry["image_order"]])


def visible_proof(fields: dict[str, Any]) -> str:
    """Bind the source of a service request independently of any command or context expansion."""
    return _content.sha(json.dumps([fields.get(k) for k in ("display", "source", "verbatim")]).encode())


def register(registry: dict[str, Any], entry: dict[str, Any]) -> None:
    registry["entries"].append(entry)
    # * The ordered projection also serves older readers of this session.
    registry["digests"].append(entry["active_digest"])


def _record_copy(registry: dict[str, Any], digest: str, entry: dict[str, Any] | None, previous: int | None) -> None:
    """Record a sparse occurrence proof only when human input collides with a note or untracked history."""
    group = [e for e in registry["entries"] if e["active_digest"] == digest]
    count = group[0].get("occurrence", [0, len(group)])[1] if group else 0
    if previous is None:
        previous = count
    if group and previous != count:
        # * A manual edit has already broken the binding. Appending a message cannot prove which copy it changed.
        return
    if previous == len(group) and entry is not None:
        return
    for number, other in enumerate(group):
        other["occurrence"] = [other.get("occurrence", [number])[0], previous + 1]
    if entry is not None:
        entry["occurrence"] = [previous, previous + 1]


def delivered(registry: dict[str, Any], entry: dict[str, Any], history: list[dict[str, Any]],
              provider: str, text: str, *, manual_images: bool = False) -> None:
    digest = entry["active_digest"]
    if (not registry["complete"] or text.startswith(("[harness]", "\n[image msg_id=", compaction.PREFIX,
                                                      "<context_update>"))
            or (manual_images and entry["images"])):
        previous = sum(user_digest(item, provider) == digest for item in history
                       if item.get("role") in ("user", "developer", "system"))
        _record_copy(registry, digest, entry, previous)
    register(registry, entry)


def note(registry: dict[str, Any], text: str) -> None:
    """Chat and a converted developer note share the same role as a literal human message."""
    digest = _digest(text, [])
    if digest in registry["digests"]:
        _record_copy(registry, digest, None, None)


def tool_image(registry: dict[str, Any], item: dict[str, Any], provider: str) -> None:
    """A user can submit an attachment with the exact caption and bytes of a tool image."""
    digest = user_digest(item, provider)
    if digest in registry["digests"]:
        _record_copy(registry, digest, None, None)


def transition(registry: dict[str, Any], number: int, item: dict[str, Any], provider: str, *,
               state: str | None = None) -> None:
    """Authorize one exact replacement after matching its previous occurrence in the unmodified history."""
    entry = registry["entries"][number]
    if state is not None:
        if state not in ("verbatim", "folded_ref") or not entry["msg_id"]:
            raise ValueError("invalid user representation or missing original ID")
        entry["state"] = state
    digest = user_digest(item, provider)
    if digest != entry["active_digest"]:
        entry.pop("occurrence", None)
    entry["active_digest"] = registry["digests"][number] = digest


def rebind_copies(registry: dict[str, Any], items: list[dict[str, Any]], provider: str,
                  matched: dict[int, int]) -> None:
    """After an index-preserving rewrite, rank proven deliveries against all rewritten copies, including notes."""
    groups = _copies(items, provider)
    tracked = Counter(registry["digests"])
    proven = Counter(registry["digests"][n] for n in matched.values())
    for digest, copies in groups.items():
        if not tracked[digest] or proven[digest] != tracked[digest]:
            continue
        for slot, index in enumerate(copies):
            if index in matched:
                entry = registry["entries"][matched[index]]
                if len(copies) == tracked[digest]:
                    entry.pop("occurrence", None)
                else:
                    entry["occurrence"] = [slot, len(copies)]


def _hash(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


def _validate_context(entry: dict[str, Any]) -> None:
    if "ambiguous_context" in entry and type(entry["ambiguous_context"]) is not bool:
        raise ValueError("invalid legacy context boundary")
    if "preamble" in entry:
        prefix = entry["preamble"]
        if (not isinstance(prefix, dict) or not _hash(prefix.get("sha256"))
                or any(type(prefix.get(k)) is not int or prefix[k] < 0 for k in ("base", "skills"))):
            raise ValueError("invalid generated preamble")
        invoked = prefix.get("invoked", {})
        if (not isinstance(invoked, dict) or any(not isinstance(p, str) or not p or "\x00" in p
                                                 or not _hash(h) for p, h in invoked.items())):
            raise ValueError("invalid invoked skill binding")
    if "context_updates" in entry:
        updates = entry["context_updates"]
        if not isinstance(updates, dict) or not all(map(_hash, updates)):
            raise ValueError("invalid context update binding")
        for update in updates.values():
            if update in ("base", "skills"):
                continue
            if (not isinstance(update, dict) or not isinstance(update.get("skill"), str)
                    or not update["skill"] or "\x00" in update["skill"] or "digest" not in update
                    or update["digest"] is not None and not _hash(update["digest"])
                    or "catalog" in update and (update["catalog"] is not True or update["digest"] is not None)):
                raise ValueError("invalid skill correction binding")
    if "sources" not in entry:
        return
    state = entry["sources"]
    if (not isinstance(state, dict) or "models" in state and not _hash(state["models"])
            or "unreadable" in state and type(state["unreadable"]) is not bool):
        raise ValueError("invalid context source metadata")
    files = state.get("files", {"instructions": {}, "catalog": {}})
    if not isinstance(files, dict):
        raise ValueError("invalid context file metadata")
    for key, values in (("instructions", files.get("instructions")), ("catalog", files.get("catalog")),
                        ("names", files.get("names", {})), ("invoked", state.get("invoked", {})),
                        ("writes", state.get("writes", {}))):
        if (not isinstance(values, dict) or any(not isinstance(path, str) or "\x00" in path
                or not _hash(value) and not (key == "invoked" and value is None) for path, value in values.items())):
            raise ValueError("invalid context file digest")


def _read(registry: Any) -> dict[str, Any]:
    if registry is None:
        return empty(complete=False)
    if not isinstance(registry, dict) or type(registry.get("version")) is not int:
        raise ValueError("invalid user_origins")
    digests = registry.get("digests")
    result = empty(complete=registry.get("complete") is True)
    if registry["version"] == 2 and "retired_through" in registry:
        if not message_ids.valid(registry["retired_through"]):
            raise ValueError("invalid rolling compaction boundary")
        result["retired_through"] = registry["retired_through"]
        if "retired_sources" in registry:
            _validate_context({"sources": registry["retired_sources"]})
            result["retired_sources"] = copy.deepcopy(registry["retired_sources"])
    if registry["version"] == 2 and "rolling_summary" in registry:
        summary = registry["rolling_summary"]
        if (not isinstance(summary, dict) or not _hash(summary.get("sha256"))
                or summary.get("through") is not None and not message_ids.valid(summary["through"])
                or summary.get("coverage") is not None and not _hash(summary["coverage"])):
            raise ValueError("invalid rolling summary binding")
        result["rolling_summary"] = dict(summary)
    if registry["version"] == 1:
        if not isinstance(digests, list):
            return empty(complete=False)
        for digest in digests:
            if _hash(digest):
                register(result, _entry(None, digest, []))
            else:
                result["complete"] = False
        return result
    if not isinstance(digests, list) or not all(map(_hash, digests)):
        raise ValueError("invalid user_origins digests")
    entries = registry.get("entries")
    if (registry["version"] != 2 or not isinstance(entries, list) or len(entries) != len(digests)
            or type(registry.get("complete")) is not bool):
        raise ValueError("invalid user_origins version or count")
    seen = set()
    for entry, digest in zip(entries, digests):
        if (not isinstance(entry, dict) or not _hash(entry.get("original_digest"))
                or entry.get("active_digest") != digest or entry.get("state") not in ("verbatim", "folded_ref")
                or not isinstance(entry.get("images"), list) or not all(map(_hash, entry["images"]))):
            raise ValueError("invalid user_origins entry")
        ref = entry.get("msg_id")
        if ref is not None:
            if not message_ids.valid(ref) or ref in seen:
                raise ValueError("invalid or repeated user_origins message ID")
            seen.add(ref)
        elif entry["state"] != "verbatim" or "msg_id" not in entry:
            raise ValueError("missing user_origins message ID")
        if "attachments" in entry:
            refs = attachments.metadata(dict(kind="user", msg_id=ref, images=len(entry["images"]),
                                             attachments=entry["attachments"]))
            if [r["sha256"] for r in refs] != entry["images"]:
                raise ValueError("invalid user_origins attachment hashes")
        if "visible_proof" in entry and not _hash(entry["visible_proof"]):
            raise ValueError("invalid user_origins visibility proof")
        _validate_context(entry)
        if "image_order" in entry:
            order = entry["image_order"]
            if (not isinstance(order, list) or len(order) <= len(entry["images"])
                    or any(not isinstance(key, str) or not re.fullmatch("(bytes|external):[0-9a-f]{64}", key)
                           for key in order)
                    or [key[6:] for key in order if key.startswith("bytes:")] != entry["images"]):
                raise ValueError("invalid user_origins image order")
        if "occurrence" in entry:
            pair = entry["occurrence"]
            if (not isinstance(pair, list) or len(pair) != 2 or not all(type(n) is int for n in pair)
                    or not 0 <= pair[0] < pair[1]):
                raise ValueError("invalid user_origins occurrence")
        register(result, copy.deepcopy(entry))
    return result


def verified_original(entry: dict[str, Any], event: dict[str, Any]) -> bool:
    """Check the journal body independently of an approved active representation."""
    text = event.get("text")
    images = ["bytes:" + value for value in entry["images"]]
    if (event.get("kind") != "user" or not isinstance(text, str) or event.get("msg_id") != entry["msg_id"]
            or event.get("attachments") != entry.get("attachments")
            or "visible_proof" in entry and entry["visible_proof"] != visible_proof(event)):
        return False
    if "image_order" in entry:
        return (event.get("images") == len(entry["image_order"])
                and event.get("external_images") == len(entry["image_order"]) - len(images)
                and event.get("image_proof") == image_proof(entry, text))
    return event.get("images", 0) == len(images) and _digest(text, images) == entry["original_digest"]


def bind_legacy(registry: dict[str, Any], journal: Path) -> None:
    """An exact journal sequence can identify old text messages. Never infer IDs from a partial sequence."""
    entries = registry["entries"]
    if not entries or not registry["complete"] or all(entry["msg_id"] for entry in entries):
        return
    users = message_ids.visible_users(journal)
    if len(users) != len(entries):
        return
    if all(verified_original(dict(entry, msg_id=entry["msg_id"] or event["msg_id"]), event)
           for entry, event in zip(entries, users)):
        for entry, event in zip(entries, users):
            entry["msg_id"] = event["msg_id"]


def _copies(items: list[dict[str, Any]], provider: str | None) -> dict[str, list[int]]:
    actual: dict[str, list[int]] = defaultdict(list)
    for index, item in enumerate(items):
        if (item.get("role") in ("user", "developer", "system") and item.get("content") is not None
                and _content._sendable_items([item], provider)):
            actual[user_digest(item, provider)].append(index)
    return actual


def positions(registry: dict[str, Any], items: list[dict[str, Any]], provider: str | None) -> dict[int, int]:
    """Map current item positions to registry entries only when multiplicity and delivery order agree."""
    expected: dict[str, list[int]] = defaultdict(list)
    for number, digest in enumerate(registry["digests"]):
        expected[digest].append(number)
    actual = _copies(items, provider)
    pairs = []
    for digest, numbers in expected.items():
        found = actual[digest]
        for rank, number in enumerate(numbers):
            slot, count = registry["entries"][number].get("occurrence", (rank, len(numbers)))
            if len(found) == count and items[found[slot]].get("role") == "user":
                pairs.append((found[slot], number))
    pairs.sort()
    if any(a[0] == b[0] or a[1] >= b[1] for a, b in zip(pairs, pairs[1:])):
        return {}
    return dict(pairs)


def _legacy_match(text: Any, images: Any, raw: str, kept: int) -> bool:
    """Only the provider's exact replacement for each missing image can extend a journal caption."""
    if not isinstance(text, str) or type(images) is not int or not 0 <= kept <= images:
        return False
    removed = images - kept
    return len(raw) == len(text) + removed * len(IMAGE_REMOVED) and raw == text + IMAGE_REMOVED * removed


def _legacy_boundaries(events: list[dict[str, Any]], captions: dict[int, tuple[str, int]],
                       indices: set[int], continuations: set[int]) -> None:
    """Preserve possible human copies, counting only one ordered turn start per journal delivery."""
    # * Stripping an image trades one attachment for exactly one marker. Bucket by the invariant length
    # * before comparing captions so a malformed journal count never drives a string allocation.
    buckets: dict[int, list[int]] = defaultdict(list)
    for index, (raw, kept) in captions.items():
        buckets[len(raw) + kept * len(IMAGE_REMOVED)].append(index)
    deliveries = Counter()
    pending = set()
    for event in events:
        text, images = event.get("text"), event.get("images", 0)
        if not isinstance(text, str) or type(images) is not int or images < 0:
            continue
        key = text, images
        deliveries[key] += 1
        if event.get("queued") or event.get("context_only"):
            pending.add(key)
    # * Rolling compaction can retire an earlier identical delivery. Only rank copies within each group
    # * so a retired event cannot advance past another turn. Any plausible continuation wins a collision.
    starts = set()
    possible = set()
    for (text, images), count in deliveries.items():
        bucket = buckets.get(len(text) + images * len(IMAGE_REMOVED), ())
        copies = [i for i in bucket if _legacy_match(text, images, *captions[i])]
        possible.update(copies)
        if (text, images) in pending:
            continuations.update(copies)
        else:
            starts.update(copies[:count])
    indices.update(possible)
    continuations.update(possible - starts)


def protected(registry: dict[str, Any], items: list[dict[str, Any]], provider: str,
              journal: Path) -> tuple[dict[int, int], set[int], set[int]]:
    """Require a one-to-one match. A legacy journal can also prove a literal harness-like user message."""
    matched = positions(registry, items, provider)
    if len(matched) != len(registry["entries"]):
        raise ValueError("original user messages are missing, ambiguous or changed")
    indices = set(matched)
    continuations = set()
    users = message_ids.visible_users(journal)
    if "retired_through" in registry:
        boundary = next((i for i, e in enumerate(users) if e["msg_id"] == registry["retired_through"]), None)
        if boundary is None:
            raise ValueError("cannot verify rolling compaction boundary")
        users = users[boundary + 1:]
    by_id = {event["msg_id"]: event for event in users}
    order = {ref: n for n, ref in enumerate(by_id)}
    previous = -1
    for index, number in matched.items():
        entry = registry["entries"][number]
        ref = entry["msg_id"]
        if ref is None:
            continue
        event = by_id.pop(ref, None)
        if event is None or order[ref] <= previous or not verified_original(entry, event):
            raise ValueError("cannot verify the original user message in the journal")
        previous = order[ref]
        if event.get("queued") or event.get("context_only"):
            continuations.add(index)
    # * A v1 digest proves the active item, even when the journal cannot prove its attachment bytes.
    # * Treat possible continuations conservatively without assigning any attachment or message identity.
    if by_id:
        bound = {i for i, n in matched.items() if registry["entries"][n]["msg_id"] is not None}
        captions = {}
        for i, item in enumerate(items):
            if item.get("role") == "user" and i not in bound:
                text, images = _parts(item, provider)
                captions[i] = text, len(images)
        legacy = [i for i in matched if i not in bound]
        candidates = list(by_id.values())
        if (registry["complete"] and len(legacy) == len(candidates)
                and all(_legacy_match(e.get("text"), e.get("images", 0), *captions[i])
                        for i, e in zip(legacy, candidates))):
            continuations.update(i for i, e in zip(legacy, candidates) if e.get("queued") or e.get("context_only"))
            by_id.clear()
        else:
            _legacy_boundaries(candidates, captions, indices, continuations)
    # * A delivery can reach the journal and transcript before meta.json is published. A later successful
    # * save cannot prove a missing binding, even if the current caption still matches the journal.
    if registry["complete"] and any(not ref.startswith("legacy-") for ref in by_id):
        raise ValueError("cannot verify a delivered user message against user_origins")
    return matched, indices, continuations


def _user_counts(items: list[dict[str, Any]], provider: str | None) -> Counter:
    return Counter(user_digest(item, provider) for item in _content._sendable_items(items, provider)
                   if item.get("role") == "user" and (provider is None or item.get("content") is not None))


def subset(registry: dict[str, Any], items: list[dict[str, Any]], provider: str | None,
           keep: set[int], *, keep_missing: bool, matched: dict[int, int] | None = None) -> dict[str, Any]:
    """Carry the selected identities across a cut, recalculating only proven collisions in the retained items."""
    if matched is None:
        matched = positions(registry, items, provider)
    kept = {number for i, number in matched.items() if i in keep}
    result = empty(complete=registry["complete"])
    if "retired_through" in registry:
        result["retired_through"] = registry["retired_through"]
        if "retired_sources" in registry:
            result["retired_sources"] = copy.deepcopy(registry["retired_sources"])
    entries = registry["entries"]
    groups: dict[str, list[int]] = defaultdict(list)
    if len(matched) != len(entries) or any("occurrence" in e for e in entries):
        for i in sorted(keep):
            if items[i].get("role") in ("user", "developer", "system"):
                groups[user_digest(items[i], provider)].append(i)
    indices = {number: i for i, number in matched.items()}
    tracked = Counter(registry["digests"][n] for n in kept)
    for number, entry in enumerate(entries):
        if number not in kept:
            if number in indices:
                continue
            if not keep_missing and entry["active_digest"] not in groups:
                continue
        entry = copy.deepcopy(entry)
        if "occurrence" in entry and number in indices:
            digest = entry["active_digest"]
            copies = groups[digest]
            if len(copies) == tracked[digest]:
                del entry["occurrence"]
            else:
                entry["occurrence"] = [copies.index(indices[number]), len(copies)]
        register(result, entry)
    return result


def user_origins(meta: dict[str, Any], retained: list[dict[str, Any]] | None = None, *,
                 provider: str | None = None,
                 before_rewind: list[dict[str, Any]] | None = None,
                 before_compaction: list[dict[str, Any]] | None = None,
                 retained_anchors: set[int] | None = None) -> dict[str, Any]:
    """Unknown history stays unverified. Only intentional cuts retire tracked occurrences."""
    registry = _read(meta.get("user_origins"))
    if retained is None:
        return registry
    if before_compaction is not None:
        # * Rolling compaction keeps a suffix and protected deliveries. Missing inputs stay tracked.
        cut = len(before_compaction) - len(retained)
        matched = positions(registry, before_compaction, provider)
        keep = set(range(cut, len(before_compaction))).union(retained_anchors or ())
        result = subset(registry, before_compaction, provider, keep, keep_missing=True, matched=matched)
        for index, number in matched.items():
            ref = registry["entries"][number]["msg_id"]
            if index not in keep and ref:
                result["retired_through"] = ref
                if "sources" in registry["entries"][number]:
                    result["retired_sources"] = registry["entries"][number]["sources"]
        return result
    original = before_rewind if before_rewind is not None else retained
    if original[:len(retained)] != retained:
        raise ValueError("the selected history is not a prefix of the original transcript")
    return subset(registry, original, provider, set(range(len(retained))), keep_missing=False)


def _origin_status(registry: dict[str, Any], items: list[dict[str, Any]],
                   provider: str | None = None, *, edited_images: frozenset[int] | set[int] = frozenset()
                   ) -> tuple[str, dict[str, Any]]:
    count = len(registry["digests"])
    known = len(positions(registry, items, provider).keys() - edited_images) if registry.get("version") == 2 else 0
    missing = 0
    if count != known:
        # * Losing one of several identical messages invalidates all their bindings, but only one is missing.
        missing = sum((Counter(registry["digests"]) - _user_counts(items, provider)).values())
        if not missing and registry.get("version") == 2:
            missing = count - known
    lines = []
    if not registry["complete"]:
        lines.append("WARNING: original user messages: unverified (legacy history). "
                     "Cannot confirm earlier messages remain.")
    if missing:
        lines.append(f"WARNING: {missing} of {count} tracked original user messages are missing or changed")
    elif count or registry["complete"]:
        lines.append(f"Original user messages: preserved ({count}/{count})")
        folded = sum(e["state"] == "folded_ref" for e in registry.get("entries", []))
        if folded:
            lines.append(f"Linked user requests: {folded}.")
    return "\n".join(lines), dict(original_users_tracked=count, original_users_present=count - missing,
                                 original_users_missing=missing, original_users_complete=registry["complete"])


def message_origin(display: str | None, source: str | None) -> dict[str, str]:
    """Keep the original message and its editable prompt separate from the provider's expanded text."""
    return {k: v for k, v in (("display", display), ("source", source)) if v is not None}
