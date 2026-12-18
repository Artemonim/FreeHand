"""Model-requested checkpoints over closed, provider-native transcript items."""
from __future__ import annotations

import json
from typing import Any, Callable

if __package__:
    from . import compaction
else:
    import compaction


DEFAULTS = {"enabled": False}
PROMPT_NOTE = ("\nCall checkpoint alone with a summary to shorten history while preserving all user messages. "
               "Include decisions, unfinished work and any earlier summary you still need.\n")


def settings(raw: Any) -> dict[str, bool]:
    if not isinstance(raw, dict) or type(raw.get("enabled", DEFAULTS["enabled"])) is not bool:
        raise ValueError("checkpoint_tool must be an object with a boolean enabled setting")
    return {"enabled": raw.get("enabled", DEFAULTS["enabled"])}


def tool_spec() -> dict[str, Any]:
    return {
        "type": "function", "name": "checkpoint",
        "description": "Compact transcript.json. Call alone. Keeps every original user message and this call "
                       "with its summary. Older assistant replies, tool pairs and notes are discarded.",
        "parameters": {
            "type": "object", "required": ["summary"], "additionalProperties": False,
            "properties": {
                "summary": {"type": "string", "minLength": 1, "description": "Context needed to resume the task."},
                "keep_recent_turns": {"type": "integer", "minimum": 0,
                                      "description": "Also keep this many recent user turns in full (default 0)."},
            },
        },
    }


def validate_arguments(args: dict[str, Any]) -> None:
    if args.keys() - {"summary", "keep_recent_turns"}:
        raise ValueError("unexpected checkpoint argument")
    if not isinstance(args.get("summary"), str) or not args["summary"].strip():
        raise ValueError("summary must be a nonempty string")
    args["summary"].encode("utf-8")
    keep = args.get("keep_recent_turns", 0)
    if type(keep) is not int or keep < 0:
        raise ValueError("keep_recent_turns must be a non-negative integer")


def receipt(compacted_items: int = 0, *, error: str | None = None) -> dict[str, Any]:
    """Only the native tool pair carries the checkpoint, regardless of the provider's note role."""
    status = "error" if error else "ok" if compacted_items else "noop"
    details: dict[str, Any] = {"status": status, "compacted_items": compacted_items}
    if error:
        details["error"] = error[:3000]
    return {**details, "summary": "[harness] checkpoint " + json.dumps(details, ensure_ascii=False)}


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


def build_prefix(items: list[dict[str, Any]], keep_recent_turns: int, *, complete: bool,
                 is_original: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
    """Keep original indices so identical human messages survive exactly once per occurrence."""
    protected: set[int] = set()
    starts = []
    for index in validate_pairs(items):
        item = items[index]
        if compaction.user_start(item) or is_original(item):
            starts.append(index)
            protected.add(index)
        elif not complete:
            # * A legacy user can also write a harness-like prefix or an entire summary wrapper.
            protected.add(index)
        elif index == 0:
            # * Summary text alone cannot identify an automatic summary when attachments are present.
            content = item.get("content")
            text = compaction.text(content)
            has_attachment = isinstance(content, list) and any(
                not isinstance(part, dict) or part.get("type") not in ("text", "input_text", "output_text")
                or "inlineData" in part or "inline_data" in part for part in content)
            if has_attachment or (text.startswith(compaction.PREFIX) and not text.endswith(compaction.SUFFIX)):
                protected.add(index)
    cut = len(items)
    if keep_recent_turns and starts:
        cut = starts[-min(keep_recent_turns, len(starts))]
    kept = [item for index, item in enumerate(items) if index in protected or index >= cut]
    validate_pairs(kept)
    return kept
