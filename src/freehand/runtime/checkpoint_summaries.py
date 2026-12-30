"""Prepare explicit checkpoint cards and linked user titles without publishing partial results."""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if __package__:
    from . import attachments, checkpoint_eviction, checkpoint_store, checkpointtool, compaction, content
    from . import context_updates, history_reports, providers, session_history, shellenv, user_origins
else:
    import attachments
    import checkpoint_eviction
    import checkpoint_store
    import checkpointtool
    import compaction
    import content
    import context_updates
    import history_reports
    import providers
    import session_history
    import shellenv
    import user_origins


@dataclass
class Proposal:
    cards: list[dict[str, Any]]
    folded: set[int]
    dropped: int
    jobs: dict[str, str] = field(default_factory=dict)

    def receipt(self) -> dict[str, Any]:
        result = {}
        if self.cards:
            result["cards"] = [{k: c[k] for k in ("id", "msg_ids", "summary")} for c in self.cards]
        if self.dropped:
            result["dropped_cards"] = self.dropped
        if self.folded:
            result["folded_users"] = len(self.folded)
        return result


def _service(agent: Any) -> Any:
    if __package__ == "freehand.runtime" and agent.history_enabled:
        try:
            from freehand.context_summarizer import Summarizer

            return Summarizer(agent)
        except (ImportError, OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError):
            # * Configuration and provider errors can include private endpoint or credential details.
            agent._check_cancel()
    raise ValueError("context_summarizer is disabled or unavailable, or session_history is disabled")


def rolling_anchors(agent: Any, cut: int) -> set[int]:
    """Keep short requests, explicit references and the active preamble across an independent rolling cut."""
    registry = agent.meta["user_origins"]
    if shellenv.vanilla_enabled() or not registry["entries"] and registry["complete"]:
        return set()
    try:
        with agent._journal_lock:
            matched, protected, _ = user_origins.protected(
                registry, agent.items, agent.provider.name, agent.log_dir / "journal.jsonl")
            events = {e["msg_id"]: e for e in history_reports.messages(agent.h)
                      if isinstance(e, dict) and e["kind"] == "user"}
        minimum = checkpointtool.MIN_FOLD_USER_CHARS
        if __package__ == "freehand.runtime":
            from freehand import session

            minimum = checkpointtool.minimum(session.read_settings().get("context_summarizer", {}))
        # * retired_through describes one contiguous prefix. After the first protected delivery, carry every
        # * subsequent user anchor forward so a later retirement cannot silently invalidate an earlier link.
        notices = context_updates.notices(registry, agent.items[:cut], protected)
        for i in sorted(protected):
            if i >= cut:
                break
            entry = registry["entries"][matched[i]] if i in matched else {}
            event = events.get(entry.get("msg_id"))
            if (not event or entry["state"] == "folded_ref" or compaction.wrapper_text(agent.items[i])
                    or entry.get("preamble", {}).get("base") or entry.get("preamble", {}).get("skills")
                    or entry.get("context_updates")
                    or len(session_history.user_text(event)) < minimum
                    or event.get("_first_turn") and compaction.text(agent.items[i].get("content")).startswith(
                        "<context>")):
                return {j for j in protected if i <= j < cut}.union(notices)
    except (OSError, ValueError, RecursionError):
        # * A prior manual edit can break the one-to-one proof. Preserve possible copies without assigning IDs.
        return {i for i, item in enumerate(agent.items[:cut])
                if item.get("role") == "user" and not compaction.calls_and_results(item)[1]}
    return set()


def _report(root: Path, entries: list[session_history.Entry], selector: str) -> list[dict[str, Any]]:
    key = "batch_id" if selector.startswith("batch_") else "job_id" if selector.startswith("job_") else "msg_id"
    rows = session_history.originals(root, entries=entries, **{key: selector})
    if not rows or any(row["kind"] not in ("assistant", "subagent_job") or not row["text"].strip() for row in rows):
        raise ValueError("expected an assistant reply or a confirmed subagent report")
    return rows


def _proof(rows: list[dict[str, Any]]) -> str:
    return compaction.fingerprint([(r["msg_id"], r["kind"], r["text"]) for r in rows])


def _verify_cards(root: Path, entries: list[session_history.Entry], cards: list[dict[str, Any]]) -> None:
    if not cards:
        return
    originals = {e.end["msg_id"] if isinstance(e, history_reports.Report) else e["msg_id"]: e for e in entries}
    for card in cards:
        if any(ref not in originals for ref in card["msg_ids"]):
            raise ValueError("checkpoint card original is absent from this branch")
        rows = [r for ref in card["msg_ids"] for r in _report(root, [originals[ref]], ref)]
        if _proof(rows) != card["sha256"]:
            raise ValueError("cannot verify checkpoint card originals")


@dataclass
class MemoryCut:
    before: dict[str, Any]
    after: dict[str, Any]


def project(root: Path, users: int, retained: list[dict[str, Any]]) -> MemoryCut:
    """Check the proposed journal before a rewind, including a late result of a retained launch."""
    memory = checkpoint_store.read(root)
    receipts = {i: value for i, item in enumerate(retained)
                if item.get("type") == "function_call_output" or item.get("role") == "tool"
                if isinstance(value := item.get("output", item.get("content")), str)
                and value.startswith("[harness] checkpoint ") and '"cards"' in value}
    if receipts:
        # * A shell can print text identical to a checkpoint. Only a paired checkpoint owns a card snapshot.
        pairs = checkpointtool._old_checkpoints(retained)
        receipts = {i: value for i, value in receipts.items() if i in pairs}
    if not memory.get("cards") and not receipts:
        return MemoryCut(memory, memory)
    _verify_cards(root, history_reports.messages(root), memory.get("cards", []))
    entries = history_reports.messages(root, rewind_users=users)
    visible = {e.end["msg_id"] if isinstance(e, history_reports.Report) else e["msg_id"] for e in entries}
    cards = [c for c in memory.get("cards", []) if visible.issuperset(c["msg_ids"])]
    # * A manual transcript edit can move a later compact receipt before the chosen turn. Never keep a
    # * card snapshot whose original will be unreadable in that branch, even if the card was dropped later.
    for text in receipts.values():
        receipt = json.loads(text.removeprefix("[harness] checkpoint "))
        if (not isinstance(receipt, dict) or not isinstance(receipt.get("cards", []), list)
                or any(not isinstance(c, dict) or not isinstance(c.get("msg_ids"), list)
                       or not all(isinstance(i, str) and i in visible for i in c["msg_ids"])
                       for c in receipt.get("cards", []))):
            raise ValueError("a retained checkpoint would lose a card original")
    return MemoryCut(memory, dict(memory, cards=cards) if "cards" in memory else memory)


def _images(agent: Any, entry: dict[str, Any], item: dict[str, Any]) -> list[dict[str, Any]]:
    """Require all local files and preserve existing external references in their original order."""
    refs = entry.get("attachments", [])
    if len(refs) != len(entry["images"]):
        raise ValueError("unbound user images")
    attachments.links(agent.h, refs)
    external = [p for p in content._image_parts(item, agent.provider.name)
                if content._classify_image(p, agent.provider.name)[2] == "unconfirmed"]
    order = entry.get("image_order", ["bytes:" + value for value in entry["images"]])
    missing = len(order) - len(refs) - len(external)
    blocks = item.get("content")
    if missing < 0 or missing and (not isinstance(blocks, list) or len(blocks) < len(order)):
        raise ValueError("cannot verify every user image")
    # * CheckpointImages can replace local bytes in place. Only the oldest external slots can be missing.
    slots = blocks[-len(order):] if missing else None
    local_files = iter(refs)
    remote = iter(external)
    result = []
    for index, key in enumerate(order):
        slot = slots[index] if slots else None
        text = providers._plain([slot])
        if key.startswith("bytes:"):
            label = attachments.reference(next(local_files))
            if slots and text not in (label, attachments.OMITTED):
                if not isinstance(slot, dict) or content._classify_image(slot, agent.provider.name)[0] != key:
                    raise ValueError("cannot verify local image slot")
            result.append({"type": "input_text", "text": label})
        elif missing:
            if text != attachments.OMITTED:
                raise ValueError("cannot verify omitted external image")
            missing -= 1
            result.append({"type": "input_text", "text": attachments.OMITTED})
        else:
            part = next(remote)
            identity = content._classify_image(part, agent.provider.name)[0]
            if (slots and slot != part) or "external:" + content.sha(identity.encode("utf-8", "surrogatepass")) != key:
                raise ValueError("cannot verify external image slot")
            result.append({"type": "input_image", "image_url": content.image_payload(part)})
    return result


def _user(event: dict[str, Any], entry: dict[str, Any], active: str) -> tuple[str, str]:
    """Use C3's visible input for the service. The current generated preamble stays on the main route."""
    if (event.get("context_only") or entry["state"] != "verbatim"
            or not user_origins.verified_original(entry, event)):
        raise ValueError("expected a verified, unfolded user request")
    visible = session_history.user_text(event)
    if "preamble" in entry:
        base, skills, _ = context_updates.parts(entry, active)
        return visible, base + skills
    if event.get("verbatim") is True:
        return visible, ""
    if "display" not in event and "source" not in event:
        # * A truncated legacy expansion or an ambiguous embedded closing tag cannot authorize a service send.
        if (visible.startswith(session_history.CONTEXT_STARTS)
                or visible.startswith("<invoked_skill ") and "\nPath: " in visible
                or visible != event["text"] and "\n</context>\n\n" in visible):
            raise ValueError("cannot verify the visible legacy request")
    if not visible.strip() or event["text"] == visible:
        return visible, ""
    from freehand.usercommands import skill_prefix_end

    # * A literal request can equal the beginning of a real preamble. Only an exact trailing request
    # * can be excluded from the boundary search. Headless task files add a final newline.
    raw = event["text"]
    if not active.startswith(raw):
        raise ValueError("cannot verify the active request preamble")
    body = raw
    for suffix in (visible, visible + "\n"):
        if raw.endswith(suffix):
            body = raw[:-len(suffix)]
            break
    end = 0
    if body.startswith(session_history.CONTEXT_STARTS) or event.get("_first_turn") and body.startswith("<context>"):
        marker = "</context>\n\n"
        if body.count(marker) != 1:
            raise ValueError("cannot separate the active project context")
        end = body.index(marker) + len(marker)
    end += skill_prefix_end(body[end:])
    return visible, active[:end]


def _prepare(agent: Any, args: dict[str, Any], cards: list[dict[str, Any]], history: list[dict[str, Any]],
             selected: dict[int, dict[str, Any]], matched: dict[int, int]) -> Proposal:
    drop = set(args.get("drop_cards", []))
    if any(checkpoint_store.BLOCK_ID.fullmatch(ref) for ref in drop):
        raise ValueError('drop_cards received a block ID (b...). It accepts only card IDs (c...). '
                         'Please use action="drop" for block IDs, one id per separate checkpoint call.')
    if drop.difference(c["id"] for c in cards):
        raise ValueError("Unknown checkpoint card ID. Use only existing card IDs (c...) returned by compact "
                         "in drop_cards. User messages and folded requests cannot be dropped.")
    proposal = Proposal([c for c in cards if c["id"] not in drop], set(), len(drop))
    with agent._journal_lock:
        entries = history_reports.messages(agent.h)
        _verify_cards(agent.h, entries, cards)
    if not (args.get("summarize") or args.get("fold_users")):
        return proposal

    service = _service(agent)
    registry = agent.meta["user_origins"]["entries"]
    users = {i: registry[n]["msg_id"] for i, n in matched.items() if i in selected and registry[n]["msg_id"]}
    positions = {ref: i for i, ref in users.items()}
    events = {e["msg_id"]: e for e in entries if isinstance(e, dict) and e["kind"] == "user"}
    folds = {}
    for ref in args.get("fold_users", []):
        if ref not in positions or ref not in events:
            raise ValueError("user msg_id is not bound to this active history")
        index = positions[ref]
        entry = registry[matched[index]]
        item = selected[index]
        visible, prefix = _user(events[ref], entry, compaction.text(item["content"]))
        if len(visible) < service.minimum or not visible.strip():
            raise ValueError(f"fold_users requires at least {service.minimum} visible characters")
        folds[ref] = (index, visible, prefix, _images(agent, entry, item))

    existing = {ref for card in cards for ref in card["msg_ids"]}
    reports = set()
    groups = []
    for ref in args.get("summarize", []):
        rows = _report(agent.h, entries, ref)
        sources = [r["msg_id"] for r in rows]
        if existing.intersection(sources) or reports.intersection(sources):
            raise ValueError("an original can belong to only one card")
        reports.update(sources)
        proposal.jobs.update({r["job_id"]: r["msg_id"] for r in rows if "job_id" in r})
        groups.append(rows)

    # * Resolve every requested original before the first external call. Only the local proposal changes
    # * until the whole operation, including the final source and transcript checks, succeeds.
    checkpoint_eviction.retire(history, selected, entries, users, reports, set(folds))
    for rows in groups:
        texts = [r["text"] for r in rows]
        text = texts[0] if len(texts) == 1 else json.dumps(texts, ensure_ascii=False)
        summary = service.summarize(text, user=False)
        proposal.cards.append(dict(id="c" + uuid.uuid4().hex[:10], msg_ids=[r["msg_id"] for r in rows],
                                   sha256=_proof(rows), summary=summary))
    for ref, (index, visible, prefix, images) in folds.items():
        title = service.summarize(visible, user=True)
        text = f"{prefix}[folded user request, session_history msg_id={ref}] {title}"
        selected[index] = agent.provider.user([{"type": "input_text", "text": text}, *images])
        proposal.folded.add(index)

    service.verify()
    with agent._journal_lock:
        latest = history_reports.messages(agent.h)
        _verify_cards(agent.h, latest, proposal.cards)
        for event in latest:
            if isinstance(event, dict) and event["kind"] == "user" and event["msg_id"] in folds:
                ref = event["msg_id"]
                if event != events[ref]:
                    raise ValueError("user original changed during compaction")
                attachments.links(agent.h, registry[matched[positions[ref]]].get("attachments", []))
                del folds[ref]
        if folds:
            raise ValueError("user original unavailable after compaction")
    return proposal


def prepare(agent: Any, args: dict[str, Any], memory: dict[str, Any], history: list[dict[str, Any]],
            selected: dict[int, dict[str, Any]], matched: dict[int, int]) -> Proposal:
    cards = memory.get("cards", [])
    if not cards and not any(k in args for k in ("summarize", "drop_cards", "fold_users")):
        return Proposal([], set(), 0)
    try:
        return _prepare(agent, args, cards, history, selected, matched)
    except (OSError, KeyError, TypeError, AttributeError, IndexError, RecursionError, UnicodeError):
        raise ValueError("checkpoint original or context_summarizer unavailable") from None
