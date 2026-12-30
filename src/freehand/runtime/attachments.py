"""Session-owned image files and journal bindings. Provider items contain only native text and image parts."""
from __future__ import annotations

import json
import re
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

if __package__:
    from . import content, imagetool, message_ids, providers
else:
    import content
    import imagetool
    import message_ids
    import providers


_PATH = re.compile(r"images/([0-9]{4,})\.webp")


class DeliveryError(ValueError):
    """A delivery failed before its journal record could be confirmed."""


class UncertainDelivery(DeliveryError):
    """An append may have succeeded. Keep its files and return input for explicit recovery."""


class Delivery(ExitStack):
    """Own only files created for one message, until its binding is durable or publication is uncertain."""

    def __init__(self, agent: Any) -> None:
        super().__init__()
        self.agent = agent
        self.msg_id = message_ids.new_id()
        self._files = self.enter_context(ExitStack())

    def prepare(self, images: Iterable[bytes | dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return _prepare(self.agent, self.msg_id, images, self._files)

    def publish(self, kind: str, **fields: Any) -> None:
        agent = self.agent
        path = agent.log_dir / "journal.jsonl"
        with agent._journal_lock:
            before = message_ids.prepare_append(path)
            expected = {"kind": kind, "turn": agent.meta["turn"], "msg_id": self.msg_id, **fields}
            try:
                agent.journal(kind, msg_id=self.msg_id, **fields)
            except OSError as exc:
                outcome = message_ids.publication(path, before, expected)
                if outcome is False:
                    raise DeliveryError(f"Could not record the attachment: {exc}") from exc
                if outcome is None:
                    self._files.pop_all()
                    raise UncertainDelivery(
                        "Could not confirm attachment delivery. Check session history before resending.") from exc
            self._files.pop_all()


def last_number(folder: Path) -> int:
    return max((int(p.stem) for p in folder.iterdir() if p.stem.isdecimal()), default=0) if folder.is_dir() else 0


def store_file(root: Path, data: bytes, *, after: int = 0) -> Path:
    """Reserve a fresh number across all formats, including files kept after rewind."""
    folder = root / "images"
    folder.mkdir(parents=True, exist_ok=True)
    number = max(after, last_number(folder)) + 1
    while True:
        path = folder / f"{number:04d}.webp"
        try:
            stream = path.open("xb")
        except FileExistsError:
            number += 1
            continue
        try:
            with stream:
                stream.write(data)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return path


def metadata(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate the whole ordered binding before using any path, including in HTML export."""
    if "attachments" not in event:
        if event.get("kind") == "manual_image":
            raise ValueError("missing manual image metadata")
        return []
    msg_id = event.get("msg_id")
    refs = event["attachments"]
    count = event.get("images") if event.get("kind") == "user" else 1
    external = event.get("external_images", 0) if event.get("kind") == "user" else 0
    tool = event.get("kind") == "tool_result" and event.get("tool") == "view_image" and event.get("ok") is True
    if (not message_ids.valid(msg_id) or msg_id.startswith("legacy-") or not isinstance(refs, list)
            or type(count) is not int or type(external) is not int or external < 0 or len(refs) + external != count
            or not refs or not (event.get("kind") in ("user", "manual_image") or tool)):
        raise ValueError("invalid image anchor")
    previous = 0
    for ref in refs:
        if (not isinstance(ref, dict) or ref.keys() != {"msg_id", "path", "sha256", "width", "height"}
                or ref.get("msg_id") != msg_id
                or not isinstance(ref.get("path"), str) or not (match := _PATH.fullmatch(ref["path"]))
                or int(match[1]) <= previous or not isinstance(ref.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", ref["sha256"])
                or any(type(ref.get(k)) is not int or not 1 <= ref[k] <= 16383 for k in ("width", "height"))
                or ref["width"] * ref["height"] > imagetool.MAX_PIXELS):
            raise ValueError("invalid image metadata")
        previous = int(match[1])
    if tool and (not isinstance(event.get("text"), str) or not event["text"].endswith(reference(refs[0]))):
        raise ValueError("view_image result does not match its attachment")
    return refs


def _stored(root: Path) -> tuple[int | None, set[str]]:
    """Include cut events so rewind or a missing last file can never reassign its path."""
    last = None
    hashes = set()
    for event in message_ids.records(root / "log" / "journal.jsonl"):
        if event.get("kind") == "image_storage":
            if last is not None or type(event.get("last")) is not int or event["last"] < 0:
                raise ValueError("invalid image storage boundary")
            last = event["last"]
        for ref in metadata(event):
            number = int(Path(ref["path"]).stem)
            if last is None or number <= last:
                raise ValueError("invalid or reused image number")
            last = number
            hashes.add(ref["sha256"])
    return last, hashes


def _prepare(agent: Any, msg_id: str, images: Iterable[bytes | dict[str, Any]],
             rollback: ExitStack) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    parts, refs = [], []
    last, hashes = _stored(agent.h)
    bounds = imagetool.limits(agent.cfg)
    for source in images:
        if isinstance(source, dict):
            url = content.image_payload(source)
            if not url.startswith("data:"):
                # * A provider-native reference is not a local attachment. Never dereference URLs or paths.
                parts.append(source)
                continue
            data = imagetool.inline_bytes(url)
        else:
            data = source
        # * Retry and edit can resubmit a verified WebP. Avoid another lossy generation of that exact image.
        if (providers.image_mime(data) == "image/webp" and content.sha(data) in hashes
                and imagetool.fits(imagetool.dimensions(data), len(data), bounds)):
            encoded = data
        else:
            encoded = imagetool.encode(data, **bounds)
        part = content.image_part(encoded or data)
        if part is None:
            raise ValueError("unsupported image format")
        parts.append(part)
        if encoded is None:
            continue
        size = imagetool.dimensions(encoded)
        if providers.image_mime(encoded) != "image/webp" or not size:
            raise ValueError("invalid WebP output")
        if last is None:
            # * Mark the legacy range before writing files. A failed delivery cannot shift a legacy slot.
            last = last_number(agent.h / "images")
            agent.journal("image_storage", last=last)
        path = store_file(agent.h, encoded, after=last)
        rollback.callback(path.unlink, missing_ok=True)
        last = int(path.stem)
        refs.append(dict(msg_id=msg_id, path="images/" + path.name, sha256=content.sha(encoded),
                         width=size["w"], height=size["h"]))
    return parts, refs


def reference(ref: dict[str, Any]) -> str:
    return f"\n[image msg_id={ref['msg_id']} {ref['path']} {ref['width']}x{ref['height']}]"


def _read(root: Path, ref: dict[str, Any]) -> bytes:
    if not _PATH.fullmatch(ref["path"]):
        raise ValueError("invalid session image path")
    try:
        data, info = imagetool.read(root / ref["path"], imagetool.MAX_FILE_BYTES)
    except OSError as exc:
        raise ValueError(f"unavailable attachment {ref['path']}") from exc
    if (info["format"] != "WEBP" or info["width"] != ref["width"] or info["height"] != ref["height"]
            or content.sha(data) != ref["sha256"]):
        raise ValueError("stored image does not match its journal binding")
    return data


def picture_names(root: Path, event: dict[str, Any]) -> list[str]:
    """Resolve an event from the local journal for display without shifting slots on a missing file."""
    try:
        refs = metadata(event)
    except ValueError:
        return []
    names = []
    for ref in refs:
        try:
            _read(root, ref)
        except (OSError, ValueError):
            continue
        names.append(Path(ref["path"]).name)
    return names


def stored_picture(root: Path, name: str) -> bytes:
    """Web history can resend even a rewound attachment. Check its original binding before serving it."""
    if not re.fullmatch(r"[0-9]{4,}\.(png|jpg|gif|webp)", name):
        raise ValueError("invalid picture name")
    if name.endswith(".webp"):
        bound = False
        for event in message_ids.records(root / "log" / "journal.jsonl"):
            if event.get("kind") == "image_storage":
                if type(event.get("last")) is not int:
                    raise ValueError("invalid image storage boundary")
                bound = int(Path(name).stem) > event["last"]
            if bound:
                for ref in metadata(event):
                    if ref["path"] == "images/" + name:
                        return _read(root, ref)
        if bound:
            raise ValueError("unbound picture")
    with (root / "images" / name).open("rb") as stream:
        data = stream.read(imagetool.MAX_FILE_BYTES + 1)
    if len(data) > imagetool.MAX_FILE_BYTES:
        raise ValueError("stored picture exceeds the safety limit")
    return data


def read(root: Path, msg_id: str) -> list[dict[str, Any]]:
    """Load verified Responses-style image parts by current-session ID only. Never guess legacy slots."""
    if not message_ids.valid(msg_id):
        raise ValueError("invalid message ID")
    events = message_ids.visible_records(root / "log" / "journal.jsonl", select=lambda e: e["msg_id"] == msg_id)
    if not events:
        raise ValueError("image anchor not found in the current history")
    event = events[0]
    refs = metadata(event)
    if event["kind"] == "user" and refs:
        # * A rolling summary may retire the active entry. While present, its independent proof must agree.
        if __package__:
            from . import user_origins
        else:
            import user_origins
        state = json.loads((root / ".state" / "meta.json").read_bytes())
        if not isinstance(state, dict):
            raise ValueError("invalid session metadata")
        origins = user_origins.user_origins(state)
        entry = next((e for e in origins["entries"] if e["msg_id"] == msg_id), None)
        if entry and not user_origins.verified_original(entry, event):
            raise ValueError("image anchor does not match user_origins")
    return [content.image_part(_read(root, ref)) for ref in refs]


def links(root: Path, refs: list[dict[str, Any]]) -> str:
    """Require recoverable files before retiring any inline bytes, including during an explicit fold."""
    for ref in refs:
        _read(root, ref)
    return "".join(reference(ref) for ref in refs)


OMITTED = "[image omitted: provider payload size limit]"


def _active_slots(item: dict[str, Any], provider: str, order: list[str]) -> list[int]:
    """Oldest-first omission leaves a suffix, even when consecutive slots have identical bytes."""
    parts = list(content._image_parts(item, provider))
    start = len(order) - len(parts)
    blocks = item.get("content")
    if start < 0 or not isinstance(blocks, list):
        raise ValueError("cannot match image slots")
    if start:
        slots = blocks[-len(order):]
        if (len(slots) != len(order) or any(providers._plain([p]) != OMITTED for p in slots[:start])
                or slots[start:] != parts):
            raise ValueError("cannot verify omitted image slots")
    local = []
    for index, part in enumerate(parts, start):
        key, _, state = content._classify_image(part, provider)
        if state == "inline":
            local.append(index)
        else:
            key = "external:" + content.sha(key.encode("utf-8", "surrogatepass"))
        if key != order[index]:
            raise ValueError("changed image slot")
    return local


def replay_caption(anchor: str, receipt: str) -> str:
    return f"[harness] session_history {anchor} {receipt}"


def replay_captions(events: dict[str, dict[str, Any]]) -> dict[str, tuple[str, list[str]]]:
    """A history lookup is as old as its own delivery, not the original image it recalls."""
    result = {}
    for ref, event in events.items():
        anchor = event.get("anchor")
        if (event["kind"] == "tool_result" and event.get("tool") == "session_history" and event.get("ok") is True
                and message_ids.valid(anchor) and anchor in events):
            keys = [r["sha256"] for r in metadata(events[anchor])]
            if keys:
                result[replay_caption(anchor, ref)] = ref, keys
    return result


def replay_receipt(item: dict[str, Any], provider: str, captions: dict[str, tuple[str, list[str]]]) -> str | None:
    """Match the exact journal caption separately from the text replacing any omitted slots."""
    blocks = item.get("content")
    if item.get("role") != "user" or not captions:
        return None
    text = providers._plain(blocks)
    if replay := captions.get(text):
        receipt, hashes = replay
        if [key for key, _, _ in content._images([item], provider)] != ["bytes:" + sha for sha in hashes]:
            raise ValueError("cannot verify the recalled images of a message")
        return receipt
    if not isinstance(blocks, list) or not (replay := captions.get(providers._plain(blocks[:1]))):
        return None
    receipt, hashes = replay
    if len(blocks) != len(hashes) + 1:
        raise ValueError("cannot verify the recalled images of a message")
    _active_slots(item, provider, ["bytes:" + sha for sha in hashes])
    return receipt


def folded_replays(agent: Any, items: list[dict[str, Any]], originals: set[int], folds: list[str]) -> set[int]:
    """Identify history image deliveries by both journal IDs, independently of identical user or tool images."""
    if not folds:
        return set()
    anchors = {e["msg_id"]: e["images"] for e in agent.meta["user_origins"]["entries"]
               if e["msg_id"] in folds and e["images"]}
    if not anchors:
        return set()
    events = message_ids.visible_records(
        agent.log_dir / "journal.jsonl", ("tool_result",),
        select=lambda e: e.get("tool") == "session_history" and e.get("ok") is True and e.get("anchor") in anchors)
    captions = {replay_caption(e["anchor"], e["msg_id"]): (e["msg_id"], anchors[e["anchor"]]) for e in events}
    retired = set()
    for index, item in enumerate(items):
        if index not in originals and replay_receipt(item, agent.provider.name, captions):
            retired.add(index)
    return retired


def _view_path(arguments: Any) -> str | None:
    try:
        args = json.loads(arguments)
        if isinstance(args, dict):
            imagetool.validate_arguments(args)
            return args["path"]
    except (ValueError, TypeError, RecursionError):
        return None
    return None


def _legacy_views(root: Path, users: int) -> dict[tuple[str, str], dict[str, Any]]:
    """Only a surviving historical call and result can explain an otherwise detached caption."""
    calls = {}
    results = {}
    for event in message_ids.visible_records(root / "log" / "journal.jsonl", ("tool_call", "tool_result"),
                                             select=lambda e: e.get("tool") == "view_image", rewind_users=users):
        key = event.get("call_id")
        if not isinstance(key, str) or not key:
            continue
        if event["kind"] == "tool_call":
            calls[key] = _view_path(event.get("args"))
            continue
        path = calls.pop(key, None)
        if (not path or "attachments" in event or event.get("ok") is not True
                or not isinstance(event.get("path"), str) or not isinstance(event.get("format"), str)
                or any(type(event.get(k)) is not int or event[k] <= 0 for k in ("bytes", "width", "height"))):
            continue
        # * Rejoin the argument to the recorded prefix so Windows inherits the drive or directory as at dispatch.
        argument = Path(path)
        recorded = Path(event["path"])
        depth = len(argument.parts) - bool(argument.anchor)
        if not depth or Path(*recorded.parts[:-depth]) / argument != recorded:
            continue
        output = imagetool.summary(path, event)
        if event.get("text", output) == output:
            results[key, output] = event
    return results


def _legacy_image(event: dict[str, Any], part: dict[str, Any]) -> bool:
    data = content._image_identity(part)[1]
    mime = providers.image_mime(data)
    return bool(mime and content.image_payload(part).startswith(f"data:{mime};base64,")
                and mime.split("/")[1].upper() == event["format"] and len(data) == event["bytes"]
                and imagetool.dimensions(data) == {"w": event["width"], "h": event["height"]})


def _views(root: Path, items: list[dict[str, Any]], protected: set[int], *,
           cut_sources: set[str] | None = None, manual: dict[int, str] | None = None,
           rewind_users: int | None = None) -> dict[int, dict[str, Any]]:
    """Bind captions in tool-result order, never by filename, call ID alone or an untrusted literal tag."""
    results = {}
    references = {}
    for event in message_ids.visible_records(root / "log" / "journal.jsonl", ("tool_result",),
                                             select=lambda e: e.get("tool") == "view_image" and "attachments" in e):
        ref, = metadata(event)
        label = reference(ref)
        if not isinstance(event.get("caption"), str) or not isinstance(event.get("call_id"), str):
            raise ValueError("invalid view_image anchor")
        results[event["call_id"], event["text"]] = event
        references[label] = ref
    if not results:
        return {}
    found = {}
    unpaired = set()
    legacy = _legacy_views(root, rewind_users) if cut_sources is not None and rewind_users is not None else {}
    calls = {}
    pending: deque[tuple[dict[str, Any], str | None]] = deque()
    for index, item in enumerate(items):
        if item.get("type") == "function_call_output" or item.get("role") == "tool":
            output = item.get("output", item.get("content"))
            key = item.get("call_id", item.get("tool_call_id"))
            if not isinstance(output, str) or not isinstance(key, str):
                continue
            path = calls.pop(key, None)
            if event := results.get((key, output)):
                pending.append((event, None))
                if cut_sources is not None:
                    cut_sources.add(event["msg_id"])
            elif path and (event := legacy.get((key, output))) and output == imagetool.summary(path, event):
                pending.append((legacy.pop((key, output)), path))
        elif index in protected or item.get("role") != "user":
            pending.clear()
            # * Responses can interleave other calls before the batch's contiguous results.
            if legacy and item.get("type") == "function_call":
                if item.get("name") == "view_image" and isinstance(item.get("call_id"), str):
                    calls[item["call_id"]] = _view_path(item.get("arguments"))
            elif legacy and item.get("role") == "assistant" and isinstance(item.get("tool_calls"), list):
                calls.clear()
                for call in item["tool_calls"]:
                    if isinstance(call, dict) and isinstance(call.get("id"), str):
                        function = call.get("function")
                        if isinstance(function, dict) and function.get("name") == "view_image":
                            calls[call["id"]] = _view_path(function.get("arguments"))
            else:
                calls.clear()
        else:
            calls.clear()
            text = providers._plain(item.get("content"))
            if text.startswith("[harness] session_history "):
                # * A replay in the same call group cannot consume a queued view_image caption.
                continue
            parts = list(content._image_parts(item, None))
            ref = references.get(text)
            if pending:
                event, path = pending.popleft()
                if path is not None:
                    if text == f"[harness] view_image {path}" and len(parts) == 1 and _legacy_image(event, parts[0]):
                        continue
                elif text == event["caption"] and parts:
                    ref = event["attachments"][0]
            if ref is not None:
                if parts and (len(parts) != 1 or content._image_identity(parts[0])[0] != "bytes:" + ref["sha256"]):
                    raise ValueError("changed view_image attachment")
                found[index] = ref
            elif (cut_sources is not None and text.startswith("[harness] view_image ") and len(parts) == 1
                  and not (manual and id(parts[0]) in manual)):
                unpaired.add((text, content._image_identity(parts[0])[0]))
    if cut_sources is not None:
        cut_sources.update(ref["msg_id"] for ref in found.values())
        # * Only detached captions lack an exact result ID. Every possible source must survive the cut.
        if unpaired:
            for event in results.values():
                if (event["caption"], "bytes:" + event["attachments"][0]["sha256"]) in unpaired:
                    cut_sources.add(event["msg_id"])
    return found


@dataclass
class CheckpointImages:
    """Attach the checkpoint's retention decision to verified human and tool anchors."""

    root: Path
    provider: Any
    users: dict[int, list[dict[str, Any]]]
    views: dict[int, dict[str, Any]]
    manual: dict[int, dict[int, dict[str, Any]]]
    labels: set[int]

    @classmethod
    def collect(cls, agent: Any, items: list[dict[str, Any]], matched: dict[int, int],
                protected: set[int]) -> CheckpointImages:
        if __package__:
            from . import manual_images
        else:
            import manual_images
        entries = agent.meta["user_origins"]["entries"]
        # * A refreshed preamble changes the active digest even when recent attachments remain inline.
        users = {}
        for i, n in matched.items():
            entry = entries[n]
            if i >= len(items) or "attachments" not in entry or not any(
                    state == "inline" for _, _, state in content._images([items[i]], agent.provider.name)):
                continue
            order = entry.get("image_order", ["bytes:" + sha for sha in entry["images"]])
            slots = _active_slots(items[i], agent.provider.name, order)
            local = [j for j, key in enumerate(order) if key.startswith("bytes:")]
            refs = dict(zip(local, entry["attachments"], strict=True))
            users[i] = [refs[j] for j in slots]
        bound = manual_images.positions(agent.meta.get("manual_images", []), items, agent.provider.name)
        manual = {}
        labels = set()
        if bound or any("[image msg_id=" in providers._plain(it.get("content")) for it in items
                        if it.get("role") == "user"):
            records = message_ids.visible_records(agent.log_dir / "journal.jsonl", ("manual_image",))
            refs = {e["msg_id"]: metadata(e)[0] for e in records}
            markers = {reference(ref) for ref in refs.values()}
            for index, item in enumerate(items):
                parts = {}
                for part in content._image_parts(item, agent.provider.name):
                    if msg_id := bound.get(id(part)):
                        ref = refs.get(msg_id)
                        key = content._classify_image(part, agent.provider.name)[0]
                        if not ref or key != "bytes:" + ref["sha256"] or index in matched:
                            raise ValueError("cannot verify manual image anchor")
                        parts[id(part)] = ref
                if parts:
                    manual[index] = parts
                elif index not in protected and item.get("role") == "user":
                    blocks = item.get("content")
                    texts = [providers._plain([p]) for p in blocks] if isinstance(blocks, list) else [blocks]
                    if any(isinstance(text, str) and text in markers for text in texts):
                        labels.add(index)
        return cls(agent.h, agent.provider, users, _views(agent.h, items, protected), manual, labels)

    def _manual(self, index: int, item: dict[str, Any], recent: bool, pending: bool) -> dict[str, Any]:
        refs = self.manual[index]
        if item.get("type") == "function_call_output":
            if recent:
                return item
            # * The old tool group is removed as a whole. Its image references remain independently readable.
            return self.provider.user([{"type": "input_text", "text": links(self.root, list(refs.values()))}])
        blocks = item["content"]
        strip = providers._plain(blocks).startswith("[harness]") and not (recent and pending)
        if recent and not strip:
            return item
        label = "text" if self.provider.name == providers.CHAT else "input_text"
        kept = []
        for block in blocks:
            if strip and isinstance(block, dict) and block.get("type") in content.TEXT_TYPES:
                continue
            if not recent and id(block) in refs:
                kept.append({"type": label, "text": links(self.root, [refs[id(block)]])})
            else:
                kept.append(block)
        return {**item, "content": kept}

    def compact(self, index: int, item: dict[str, Any], recent: bool, pending: bool) -> dict[str, Any]:
        if index in self.manual:
            return self._manual(index, item, recent, pending)
        label = "text" if self.provider.name == providers.CHAT else "input_text"
        if index in self.users and not recent:
            refs = self.users[index]
            parts = [p for p in content._image_parts(item, self.provider.name)
                     if content._classify_image(p, self.provider.name)[2] == "inline"]
            if len(parts) != len(refs):
                raise ValueError("cannot match every user attachment")
            replacements = {id(p): {"type": label, "text": links(self.root, [ref])}
                            for p, ref in zip(parts, refs)}
            return {**item, "content": [replacements.get(id(part), part) for part in item["content"]]}
        if index not in self.views:
            return item
        ref = self.views[index]
        parts = list(content._image_parts(item, self.provider.name))
        if not parts or (recent and pending):
            return item
        # * The result's ID replaces a processed harness caption. Keep the actual bytes inside the recent window.
        if recent:
            if providers._plain(item["content"]) == reference(ref):
                return item
            return {**item, "content": [{"type": label, "text": reference(ref)}, *parts]}
        return self.provider.user([{"type": "input_text", "text": links(self.root, [ref])}])
