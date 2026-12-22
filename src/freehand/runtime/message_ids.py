"""Stable references to original messages in one session's append-only journal."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator


KINDS = ("user", "assistant", "tool_call", "tool_result", "tool_error", "manual_image")


def is_message(kind: str, fields: dict[str, Any]) -> bool:
    return kind in KINDS or (kind in ("subagent_job", "bash_job") and fields.get("state") == "terminal")


def new_id() -> str:
    return uuid.uuid4().hex


def valid(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{32}|legacy-\d+-[0-9a-f]{16}", value))


def prepare_append(path: Path) -> int | None:
    """Under the journal lock, terminate a valid final record before capturing the publication offset."""
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return None
    with stream:
        size = stream.seek(0, 2)
        if not size:
            return 0
        stream.seek(-1, 2)
        if stream.read(1) == b"\n":
            return size
        # * Search backwards only on the exceptional path. Older records may include very large tool outputs.
        end = size
        while end:
            start = max(0, end - 8192)
            stream.seek(start)
            split = stream.read(end - start).rfind(b"\n")
            if split >= 0:
                end = start + split + 1
                break
            end = start
        stream.seek(end)
        if not isinstance(json.loads(stream.read()), dict):
            raise ValueError("invalid final journal record")
    with path.open("ab") as stream:
        stream.write(b"\n")
    return size + 1


def publication(path: Path, before: int | None, expected: dict[str, Any], *, key: str = "msg_id") -> bool | None:
    """Reconcile a failed close under the journal lock. Only a complete, exact appended event proves success."""
    try:
        with path.open("rb") as stream:
            if stream.seek(0, 2) < (before or 0):
                return None
            stream.seek(before or 0)
            matched = False
            for raw in stream:
                event = json.loads(raw)
                if not isinstance(event, dict):
                    return None
                if event.get(key) == expected[key]:
                    event.pop("ts", None)
                    if matched or json.dumps(event, sort_keys=True) != json.dumps(expected, sort_keys=True):
                        return None
                    matched = True
                elif not raw.endswith(b"\n"):
                    # * Readers accept an exact final event without LF. An unrelated tail proves nothing.
                    return None
            return matched
    except FileNotFoundError:
        return False if before is None else None
    except (OSError, ValueError, RecursionError):
        return None


def records(path: Path) -> Iterator[dict[str, Any]]:
    """Read original IDs or derive a checked byte position without rewriting old journals or their copies."""
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return
    with stream:
        offset = 0
        seen = set()
        for raw in stream:
            start = offset
            offset += len(raw)
            event = json.loads(raw)
            if not isinstance(event, dict):
                raise ValueError("invalid journal record")
            if is_message(event.get("kind"), event):
                if "msg_id" not in event:
                    # * A fork may terminate an incomplete final line. Its delimiter is outside the record.
                    check = hashlib.sha256(raw.rstrip(b"\r\n")).hexdigest()[:16]
                    event["msg_id"] = f"legacy-{start}-{check}"
                elif not valid(event["msg_id"]) or event["msg_id"].startswith("legacy-"):
                    raise ValueError("invalid journal message ID")
                if event["msg_id"] in seen:
                    raise ValueError("duplicate journal message ID")
                seen.add(event["msg_id"])
            yield event


def visible_records(path: Path, kinds: tuple[str, ...] = KINDS, *,
                    select: Callable[[dict[str, Any]], bool] | None = None,
                    include_pending: bool = False, rewind_users: int | None = None,
                    strict_rewinds: bool = False) -> list[dict[str, Any]]:
    """Resolve original messages against all rewind boundaries, including those inherited by a branch."""
    visible = []
    turns = []
    accepted = set()
    for event in records(path):
        kind = event.get("kind")
        if kind == "model_call" and "accepted_images" in event:
            refs = event["accepted_images"]
            if not isinstance(refs, list) or not all(map(valid, refs)):
                raise ValueError("invalid manual image acceptance")
            accepted.update(refs)
        if kind == "user" and not event.get("queued") and not event.get("context_only"):
            turns.append(len(visible))
        if kind == "rewind":
            keep = event.get("users")
            if type(keep) is not int or keep < 0 or (strict_rewinds and keep > len(turns)):
                raise ValueError("invalid journal rewind boundary")
            if keep < len(turns):
                del visible[turns[keep]:]
                del turns[keep:]
        if kind in kinds and (select is None or select(event)):
            visible.append(event)
    # * Preview the same boundary before a caller restores files or publishes a branch.
    if rewind_users is not None:
        if type(rewind_users) is not int or not 0 <= rewind_users <= len(turns):
            raise ValueError("invalid proposed journal rewind boundary")
        if rewind_users < len(turns):
            del visible[turns[rewind_users]:]
    # * Unaccepted edits may be rejected by the provider or superseded before its next call.
    if include_pending:
        return visible
    return [e for e in visible if e["kind"] != "manual_image" or e["msg_id"] in accepted]


def visible_users(path: Path) -> list[dict[str, Any]]:
    return visible_records(path, ("user",))
