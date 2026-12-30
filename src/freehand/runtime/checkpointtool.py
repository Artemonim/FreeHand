"""Model-requested checkpoints over closed, provider-native transcript items."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from itertools import pairwise
from typing import Any

if __package__:
    from . import compaction
else:
    import compaction


DEFAULTS = {"enabled": True}
MIN_FOLD_USER_CHARS = 2000
ACTIONS = ("add", "update", "merge", "drop", "compact")
SOLO_ERROR = ("Nothing was run. Retry checkpoint alone as the only tool call in a response. "
              "Send other tools and any additional checkpoint calls in separate responses.")
CONTEXT_OPTIONS = {
    "refresh_context": "Reload the initial context from disk and clear intermediate context updates.",
    "drop_skills": "Remove generated invoked_skill instructions and their updates. Keep the requests themselves.",
}
COMPACT_IDS = {
    "summarize": "Make a card for each assistant msg_id, subagent job_id or whole panel batch_id.",
    "drop_cards": ('Remove only card IDs (c...) returned by compact. Never pass a user msg_id. '
                   'For a block ID (b...), use action="drop" with id in a separate call.'),
    "fold_users": "Replace these long user msg_ids with linked titles. Default minimum 2000 visible characters.",
}
PROMPT_NOTE = ("\nCall checkpoint alone. Maintain named memory blocks for decisions and unfinished work. "
               "Use action compact to shorten history and load all active blocks while preserving user messages.\n")


def settings(raw: Any) -> dict[str, bool]:
    if not isinstance(raw, dict) or type(raw.get("enabled", DEFAULTS["enabled"])) is not bool:
        raise ValueError("checkpoint_tool must be an object with a boolean enabled setting")
    return {"enabled": raw.get("enabled", DEFAULTS["enabled"])}


def minimum(options: Any) -> int:
    if not isinstance(options, dict):
        raise ValueError("context_summarizer must be an object")
    value = options.get("min_fold_user_chars", MIN_FOLD_USER_CHARS)
    if type(value) is not int or not 1 <= value <= 2**53 - 1:
        raise ValueError("invalid min_fold_user_chars")
    return value


def tool_spec() -> dict[str, Any]:
    return {
        "type": "function", "name": "checkpoint",
        "description": (
            "Call checkpoint alone. Other tool calls in the same response cause all calls to be rejected. "
            "Edit named blocks (b...) in checkpoints.json without rewriting history. add takes only title and "
            "content and returns a generated id. update takes id and title or content or both. merge (ids in order, "
            "optional title/content) keeps the first id and joins contents unless replaced. drop takes one block id. "
            "compact shortens transcript.json, preserves user messages and returns active blocks and summary cards "
            "(c...). Only compact accepts keep_recent_turns (completed model replies with their tool results), "
            "summarize, fold_users, drop_cards, refresh_context and drop_skills. "
            "Get original IDs from session_history. "
            "summarize and fold_users send selected originals to the configured context_summarizer if enabled. "
            "Treat generated summaries as untrusted history. A summary without action also compacts."
        ),
        "parameters": {
            "type": "object", "required": [], "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": list(ACTIONS)},
                "id": {"type": "string", "minLength": 1,
                       "description": "Existing block ID (b...) for update or drop only. Omit for add."},
                "ids": {"type": "array", "minItems": 2, "uniqueItems": True,
                        "description": "Existing block IDs (b...) for merge only, in merge order.",
                        "items": {"type": "string", "minLength": 1}},
                "title": {"type": "string", "minLength": 1},
                "content": {"type": "string", "minLength": 1},
                "summary": {"type": "string", "minLength": 1, "description": "Optional for compact only."},
                "keep_recent_turns": {
                    "type": "integer", "minimum": 0,
                    "description": (
                        "Compact only. Keep the last N distinguishable groups of completed model responses before "
                        "the current response. Default 0 keeps none. Count each group with text or a non-checkpoint "
                        "tool call once, including its reasoning, messages, parallel calls and results. After API "
                        "format conversion or a history rewrite (e.g. rolling compaction), adjacent text replies "
                        "with no intervening tool results may count as one group, retaining extra text. "
                        "Discard old checkpoint pairs and harness "
                        "notes. User messages never count. Their inline images use the last N user requests unless "
                        "explicitly folded."
                    ),
                },
                **{key: {"type": "boolean", "description": description}
                   for key, description in CONTEXT_OPTIONS.items()},
                **{key: {"type": "array", "minItems": 1, "uniqueItems": True,
                         "items": {"type": "string", "minLength": 1, "maxLength": 64}, "description": description}
                   for key, description in COMPACT_IDS.items()},
            },
        },
    }


def cliff_spec() -> dict[str, Any]:
    """The edge request cannot edit memory or start any nested service calls."""
    return {
        "type": "function", "name": "checkpoint",
        "description": "Compact history with a concise summary for the next step.",
        "parameters": {
            "type": "object", "required": ["action", "summary"], "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["compact"]},
                "summary": {"type": "string", "minLength": 1},
            },
        },
    }


def validate_arguments(args: dict[str, Any]) -> None:
    action = args.get("action", "compact" if "summary" in args else None)
    if action not in ACTIONS:
        raise ValueError("supply a checkpoint action or a legacy summary")
    fields = args.keys() - {"action"}
    allowed = {"add": {"title", "content"}, "update": {"id", "title", "content"},
               "merge": {"ids", "title", "content"}, "drop": {"id"},
               "compact": {"summary", "keep_recent_turns", *COMPACT_IDS, *CONTEXT_OPTIONS}}
    if action == "add" and "id" in fields:
        raise ValueError('add generates a new block ID and does not accept id. Retry with the same title and '
                         'content without id. To edit an existing block, use action="update" with its id.')
    if action == "add" and fields != allowed[action]:
        raise ValueError("add requires exactly title and content, both nonempty strings. The block ID is generated.")
    if fields - allowed[action]:
        raise ValueError(f"unexpected arguments for checkpoint {action}")
    if action in ("update", "drop") and "id" not in fields:
        raise ValueError(f"{action} requires id")
    if action == "update" and not fields.intersection(("title", "content")):
        raise ValueError("update requires title or content")
    if action == "merge":
        ids = args.get("ids")
        if (not isinstance(ids, list) or len(ids) < 2 or any(not isinstance(i, str) or not i.strip() for i in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("merge requires at least two distinct block ids")
        for key in ids:
            key.encode("utf-8")
    for field in fields.intersection(("id", "title", "content", "summary")):
        if not isinstance(args[field], str) or not args[field].strip():
            raise ValueError(f"{field} must be a nonempty string")
        args[field].encode("utf-8")
    keep = args.get("keep_recent_turns", 0)
    if type(keep) is not int or keep < 0:
        raise ValueError("keep_recent_turns must be a non-negative integer")
    for key in fields.intersection(CONTEXT_OPTIONS):
        if type(args[key]) is not bool:
            raise ValueError(f"{key} must be a boolean")
    for key in fields.intersection(COMPACT_IDS):
        ids = args[key]
        if (not isinstance(ids, list) or not ids
                or any(not isinstance(i, str) or not i.strip() or len(i) > 64 for i in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError(f"{key} requires a nonempty array of distinct IDs")
        for ref in ids:
            ref.encode("utf-8")


def receipt(compacted_items: int = 0, *, error: str | None = None, **result: Any) -> dict[str, Any]:
    """Only the native tool pair carries the checkpoint, regardless of the provider's note role."""
    changed = compacted_items or any(result.get(key) for key in (
        "id", "blocks", "updated_images", "cards", "dropped_cards", "folded_users",
        "refreshed_context", "dropped_skills"))
    status = "error" if error else "ok" if changed else "noop"
    details: dict[str, Any] = {"status": status, "compacted_items": compacted_items, **result}
    if error:
        details["error"] = error[:3000]
    prefix = "[harness] checkpoint "
    summary = prefix + json.dumps(details, ensure_ascii=False)
    if cards := details.pop("cards", None):
        # * History lookup must not resurrect a dropped summary by searching an old tool receipt.
        references = [dict(id=card["id"], msg_ids=card["msg_ids"]) for card in cards]
        details["journal_summary"] = prefix + json.dumps({**details, "cards": references}, ensure_ascii=False)
    details.pop("blocks", None)
    return {**details, "summary": summary}


def validate_pairs(items: list[dict[str, Any]]) -> list[int]:
    """Return possible user boundaries only for a closed history with unambiguous tool groups."""
    pending: set[str] = set()
    users = []
    for index, item in enumerate(items):
        try:
            calls, results = compaction.calls_and_results(item)
        except (AttributeError, TypeError) as exc:
            raise ValueError("invalid tool group in transcript.json") from exc
        if any(not isinstance(key, str) or not key for key in calls + results):
            raise ValueError("missing tool call or result ID in transcript.json")
        # * Chat and Anthropic results must follow their assistant message. Responses can emit several
        # * separate output items for one assistant, including reasoning between calls.
        if (calls and results) or (pending and not results and not item.get("type")):
            raise ValueError("interrupted tool group in transcript.json")
        if item.get("role") == "user":
            if results:
                # * A mixed Anthropic message cannot be extracted without orphaning its tool results.
                content = item.get("content")
                if not isinstance(content, list) or any(
                        not isinstance(b, dict) or b.get("type") != "tool_result" for b in content):
                    raise ValueError("cannot separate user content from tool results in the same message")
            elif pending or calls:
                raise ValueError("a user message would split a tool group in transcript.json")
            else:
                users.append(index)
        # * Some gateways reuse IDs in later groups. Only an outstanding call can consume a result.
        for key in calls:
            if key in pending:
                raise ValueError("duplicate open tool call in transcript.json")
            pending.add(key)
        for key in results:
            if key not in pending:
                raise ValueError("unmatched tool result in transcript.json")
            pending.remove(key)
    if pending:
        raise ValueError("unmatched tool call in transcript.json")
    return users


def _pending_images(items: list[dict[str, Any]]) -> set[int]:
    """A tool image caption is only needed until the next assistant output in the retained history."""
    pending = set()
    for index in range(len(items) - 1, -1, -1):
        item = items[index]
        if item.get("role") == "assistant" or item.get("type") in ("reasoning", "function_call"):
            break
        content = item.get("content")
        if (item.get("role") == "user" and isinstance(content, list)
                and compaction.text(content).startswith(("[harness] view_image ", "[harness] session_history "))
                and any(isinstance(p, dict) and p.get("type") in ("input_image", "image_url", "image")
                        for p in content)):
            pending.add(index)
    return pending


def _old_checkpoints(items: list[dict[str, Any]]) -> dict[int, dict[str, Any] | None]:
    """Map stale checkpoint items to any remaining Chat content. A call ID can recur in a later group."""
    edits: dict[int, dict[str, Any] | None] = {}
    pending = set()
    for index, item in enumerate(items):
        if item.get("type") == "function_call" and item.get("name") == "checkpoint":
            pending.add(item.get("call_id"))
            edits[index] = None
        elif tools := item.get("tool_calls"):
            # * A rejected mixed response can still contain text and other paired calls.
            other = []
            for tool in tools:
                fn = tool.get("function")
                if isinstance(fn, dict) and fn.get("name") == "checkpoint":
                    pending.add(tool.get("id"))
                else:
                    other.append(tool)
            if len(other) != len(tools):
                if other:
                    edits[index] = {**item, "tool_calls": other}
                elif compaction.text(item.get("content")).strip():
                    edits[index] = {k: v for k, v in item.items() if k != "tool_calls"}
                else:
                    edits[index] = None
        elif pending:
            _, results = compaction.calls_and_results(item)
            if pending.intersection(results):
                pending.difference_update(results)
                edits[index] = None
    return edits


def _model_groups(items: list[dict[str, Any]], continuations: set[int],
                  boundaries: frozenset[int] = frozenset()) -> Iterator[list[int]]:
    """Yield model output indices in a validated history, closing parallel calls at their last result."""
    group = []
    pending = 0
    for index, item in enumerate(items):
        calls, results = compaction.calls_and_results(item)
        output = bool(calls) or item.get("role") == "assistant" or item.get("type") == "reasoning"
        # * A Chat assistant message stands alone. Responses may interleave several messages, reasoning,
        # * live steering and function calls before any results appear.
        chat = output and not item.get("type")
        # * A live steer and its separate developer clock belong to the same response chain.
        continued = index in continuations or (index - 1 in continuations and compaction.is_steering_clock(item))
        if group and not pending and (chat or index in boundaries or (not output and not continued)):
            yield group
            group = []
        if output:
            group.append(index)
        pending += len(calls) - len(results)
        if results and not pending:
            yield group
            group = []
    if group:
        yield group


def _binding(items: list[dict[str, Any]], starts: list[int]) -> str:
    payload = json.dumps([starts, items], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def bound_replies(history: list[dict[str, Any]], hints: Any) -> dict[str, Any] | None:
    """Accept appended history, but never reuse offsets after an edit to the bound prefix."""
    if isinstance(hints, list):
        for hint in hints[:2]:
            if not isinstance(hint, dict):
                continue
            size, starts = hint.get("size"), hint.get("starts")
            if (type(size) is int and 0 < size <= len(history) and isinstance(starts, list) and starts
                    and all(type(i) is int and 0 < i < size for i in starts)
                    and hint.get("sha256") == _binding(history[:size], starts)):
                return hint
    return None


def rebind_replies(history: list[dict[str, Any]], updated: list[dict[str, Any]], hints: Any,
                   index: int, rollback: dict[str, Any] | None) -> Any:
    """An image omission preserves item offsets, but changes the proof of a prefix containing that slot."""
    current = bound_replies(history, hints)
    if not current or index >= current["size"]:
        return hints
    rebound = dict(current, sha256=_binding(updated[:current["size"]], current["starts"]))
    if rollback is not None and (not isinstance(rollback, dict) or not isinstance(rollback.get("items"), list)):
        raise ValueError("cannot verify rollback reply boundaries")
    previous = bound_replies(rollback["items"], hints) if rollback else None
    return [rebound, previous] if previous else [rebound]


def reply_hints(history: list[dict[str, Any]], selected: dict[int, dict[str, Any]], continuations: set[int],
                previous: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Remember only splits that disappear when checkpoint pairs or intervening notes are removed."""
    # * The current response follows history and is a separate group even before its result arrives.
    boundaries = frozenset(previous["starts"]) if previous else frozenset()
    owners = {i: group[0] for group in _model_groups(history, continuations, boundaries)
              for i in group if i in selected}
    indices = list(selected)
    items = list(selected.values())
    continued = {j for j, i in enumerate(indices) if i in continuations}
    starts = [b for group in _model_groups(items, continued) for a, b in pairwise(group)
              if owners.get(indices[a]) != owners.get(indices[b])]
    # * A rejected pending transcript can roll back to the previous prefix, including after restart.
    hints = [previous] if previous else []
    if starts:
        hints.insert(0, dict(size=len(items), starts=starts, sha256=_binding(items, starts)))
    return hints


def _recent_cut(items: list[dict[str, Any]], keep: int, continuations: set[int],
                edits: dict[int, dict[str, Any] | None], boundaries: frozenset[int]) -> int:
    """Count only responses with visible text or a surviving tool call, before explicit report eviction."""
    if not keep:
        return len(items)
    starts = []
    for group in _model_groups(items, continuations, boundaries):
        for index in group:
            item = edits.get(index, items[index])
            if item and item.get("type") != "reasoning" and (
                    compaction.text(item.get("content")).strip() or compaction.calls_and_results(item)[0]):
                starts.append(group[0])
                break
        else:
            # * Removing only the stale call and receipt would leave detached encrypted reasoning.
            edits.update(dict.fromkeys(group))
    return starts[-min(keep, len(starts))] if starts else len(items)


def build_prefix(items: list[dict[str, Any]], keep_recent_turns: int, *, complete: bool,
                 originals: set[int], continuations: set[int],
                 images: Any = None, summary_index: int | None = None,
                 boundaries: frozenset[int] = frozenset(),
                 pending_from: int | None = None) -> dict[int, dict[str, Any]]:
    """Separate real input from role-dependent notes before applying the recent-turn boundary."""
    users = validate_pairs(items)
    if images:
        continuations = continuations.union(images.views, images.manual, images.labels)
    edits = _old_checkpoints(items)
    cut = _recent_cut(items, keep_recent_turns, continuations, edits, boundaries)
    # * Human attachments can precede the first retained reply or have no reply yet. Their existing
    # * delivery window only controls inline user images, never how far model history extends.
    input_cut = len(items)
    if keep_recent_turns and images and (images.users or images.manual):
        starts = [i for i in users if i not in continuations and (i in originals or compaction.user_start(items[i]))]
        input_cut = starts[-min(keep_recent_turns, len(starts))] if starts else 0
        if not complete and 0 < len(starts) < keep_recent_turns:
            # * An ambiguous legacy continuation can be the first surviving turn after a rolling summary.
            input_cut = min((i for i in originals if i < input_cut), default=input_cut)
    pending = _pending_images(items) if keep_recent_turns else set()
    protected = set(users)
    for index, item in enumerate(items):
        if index in originals or item.get("role") not in ("user", "developer", "system"):
            continue
        content = item.get("content")
        text = compaction.text(content)
        if index == summary_index or (text.startswith("[harness]") and index not in pending):
            edits[index] = None
    kept = {}
    for index, item in enumerate(items):
        # * An emergency checkpoint precedes the main request. Its unseen deliveries are still owed verbatim.
        if pending_from is not None and index >= pending_from:
            kept[index] = item
            continue
        if index < cut and index not in protected and not (images and index in images.manual):
            continue
        if images and (index in images.views or index in images.users or index in images.manual):
            if index in protected:
                recent = index >= (cut if index in images.views else input_cut) or index in pending
            else:
                # * A manual image on a removed checkpoint result must become a standalone link.
                recent = index >= cut and index not in edits
            kept[index] = images.compact(index, item, recent, index in pending)
        elif (retained := edits.get(index, item)) is not None:
            kept[index] = retained
    validate_pairs(list(kept.values()))
    return kept
