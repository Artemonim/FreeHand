"""Local provenance of the rolling summary across compactions, provider changes and conversation cuts."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

if __package__:
    from . import compaction, content, message_ids, user_origins
else:
    import compaction
    import content
    import message_ids
    import user_origins


@dataclass(frozen=True)
class Summary:
    index: int
    turns: int | None


def _turns(users: list[dict[str, Any]]) -> list[str]:
    return [e["msg_id"] for e in users if not e.get("queued") and not e.get("context_only")]


def _coverage(binding: dict[str, Any], turns: list[str]) -> int | None:
    ref = binding.get("through")
    if ref in turns:
        count = turns.index(ref) + 1
        if binding.get("coverage") == compaction.fingerprint([binding["sha256"], turns[:count]]):
            return count
    return None


def locate(items: list[dict[str, Any]], registry: dict[str, Any], provider: str, journal: Path, *,
           cutting: bool = False) -> Summary | None:
    """Recognize the service copy, never a bound user literal, even if their text is identical."""
    binding = registry.get("rolling_summary")
    if not items or not binding and not compaction.wrapper_text(items[0]):
        return None
    matched = user_origins.positions(registry, items, provider)
    candidates = {}
    for i, item in enumerate(items):
        if i in matched or item.get("role") != "user":
            continue
        body = compaction.wrapper_text(item)
        if not body:
            if binding and compaction.text(item.get("content")).startswith(compaction.PREFIX):
                raise ValueError("cannot verify an edited rolling summary")
            continue
        if i == 0 or binding:
            candidates[i] = body
    if not candidates:
        return None
    events = message_ids.visible_records(journal, ("user", "compaction"), strict_rewinds=True)
    users = [e for e in events if e["kind"] == "user"]
    generated = any(e["kind"] == "compaction" for e in events)
    bound = {registry["entries"][n]["msg_id"] for n in matched.values()}
    if binding:
        found = [i for i, body in candidates.items() if content.sha(body.encode()) == binding["sha256"]]
        if len(found) == len(candidates) == 1:
            index = found[0]
            if not any(e["msg_id"] not in bound and e.get("text") == candidates[index] for e in users):
                return Summary(index, _coverage(binding, _turns(users)))
    # * Older wrappers have no verified coverage. A complete registry or the recorded compaction can
    # * identify a service item, but an unbound user copy takes precedence over that heuristic.
    if not binding and 0 in candidates:
        literal = any(e["msg_id"] not in bound and e.get("text") == candidates[0] for e in users)
        tracked = user_origins.user_digest(items[0], provider) in registry["digests"]
        if not literal and not tracked and (registry["complete"] or generated):
            return Summary(0, None)
        if literal and not tracked and not generated:
            return None
    # * Without any evidence of generation a checkpoint can preserve the unknown item as a literal.
    # * A partial cut cannot do that, since the unknown item might summarize a discarded turn.
    if cutting or binding or generated:
        raise ValueError("cannot distinguish a rolling summary from a user message before this cut")
    return None


def bind(journal: Path, registry: dict[str, Any], original: list[dict[str, Any]], provider: str,
         cut: int, previous: Summary | None, wrapper: str) -> dict[str, Any]:
    """Cover all turns before the first verified excluded turn, plus every turn in the previous summary."""
    digest = content.sha(wrapper.encode())
    result = dict(sha256=digest, through=None, coverage=None)
    if previous and previous.turns is None:
        return result
    users = message_ids.visible_records(journal, ("user",), strict_rewinds=True)
    turns = _turns(users)
    if not turns:
        return result
    by_id = {e["msg_id"]: e for e in users}
    limit = len(turns)
    for i, number in user_origins.positions(registry, original, provider).items():
        if i < cut:
            continue
        entry = registry["entries"][number]
        ref = entry["msg_id"]
        if ref in turns and user_origins.verified_original(entry, by_id[ref]):
            limit = turns.index(ref)
            break
    count = max(limit, previous.turns if previous else 0)
    if count:
        result.update(through=turns[count - 1], coverage=compaction.fingerprint([digest, turns[:count]]))
    return result
