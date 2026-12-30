"""A conversation boundary shared by Web rewind, branch and partial session copies."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from freehand.runtime import checkpoint_summaries, compaction, context_updates, manual_images, message_ids
from freehand.runtime import rolling, user_origins


def align_records(shown: list[dict[str, Any]], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep one slot per visible turn. Empty slots never authorize a file restore."""
    aligned: list[dict[str, Any]] = [{} for _ in shown]
    slots: dict[tuple[str, str], list[int]] = defaultdict(list)
    saved: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    def key(entry: dict[str, Any]) -> tuple[str, str] | None:
        if "checkpoint_id" in entry:
            ref = entry["checkpoint_id"]
            return ("id", ref) if message_ids.valid(ref) else None
        text = entry.get("text")
        return ("legacy", text[:4000]) if isinstance(text, str) else None

    for n, event in enumerate(shown):
        if not event.get("headless") and (identity := key(event)):
            slots[identity].append(n)
    for record in records:
        if identity := key(record):
            saved[identity].append(record)
    # * Legacy checkpoints store only a display prefix. Missing copies make every matching ordinal ambiguous.
    for identity, positions in slots.items():
        matches = saved[identity]
        if len(positions) != len(matches) or (identity[0] == "id" and len(matches) != 1):
            continue
        for n, record in zip(positions, matches):
            aligned[n] = record
    return aligned


@dataclass
class Cut:
    items: list[dict[str, Any]]
    meta: dict[str, Any]
    memory: checkpoint_summaries.MemoryCut
    offsets: list[int | None]

    def records(self, kept: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Rebase aligned slots before omitting turns without checkpoints from messages.json."""
        start = len(self.offsets) - len(kept)
        return [dict(record, items=self.offsets[n]) if n >= 0 and self.offsets[n] is not None else record
                for n, record in enumerate(kept, start) if record]


def baseline(meta: dict[str, Any], original: list[dict[str, Any]], provider: str, *,
             keep: set[int] | None = None, preserve_summary: bool = True) -> dict[str, Any]:
    """Close pending edits on the selected history without modifying the source or its rollback state."""
    registry = user_origins.user_origins(meta)
    result = dict(meta, transcript_edit_pending=False, user_origins=registry)
    if keep is not None:
        selected = user_origins.subset(registry, original, provider, keep, keep_missing=False)
        if preserve_summary and "rolling_summary" in registry:
            selected["rolling_summary"] = registry["rolling_summary"]
        result["user_origins"] = selected
        result.pop("compaction_usage", None)
        result.pop("context_notice", None)
    retained = original if keep is None else [original[i] for i in sorted(keep)]
    manual_images.retain(result, original, retained, provider)
    for key in ("rollback_manual_images", "rollback_user_origins", "rollback_cards", "pending_edit_report",
                "model_retry"):
        result.pop(key, None)
    return result


def _offsets(events: list[dict[str, Any]], items: list[dict[str, Any]], registry: dict[str, Any],
             provider: str, summary: int | None) -> list[int | None]:
    """Rebase proven snapshot positions. A legacy text can supply an offset only for a unique exact copy."""
    matched = user_origins.positions(registry, items, provider)
    by_id = {registry["entries"][n]["msg_id"]: i for i, n in matched.items()}
    counts = Counter(e["text"] for e in events if isinstance(e.get("text"), str))
    legacy: dict[str, int | None] = {}
    for i, item in enumerate(items):
        if i != summary and item.get("role") == "user":
            text = compaction.text(item.get("content"))
            if text and counts[text] == 1:
                legacy[text] = None if text in legacy or i in matched else i
    return [by_id.get(e["msg_id"], legacy.get(e.get("text"))) for e in events
            if not e.get("queued") and not e.get("context_only")]


def plan(root: Path, meta: dict[str, Any], original: list[dict[str, Any]], provider: str,
         cut: int, users: int) -> Cut:
    """Project a verified prefix before any file restore, branch creation or rewind publication."""
    if type(cut) is not int or not 0 <= cut <= len(original) or type(users) is not int or users < 0:
        raise ValueError("invalid conversation boundary")
    path = root / "log" / "journal.jsonl"
    registry = user_origins.user_origins(meta)
    summary = rolling.locate(original, registry, provider, path, cutting=True) if cut else None
    keep = set(range(cut))
    if summary and (summary.turns is None or summary.turns > users):
        keep.discard(summary.index)
    # * Validate the original offsets first. Only the verified service wrapper may disappear inside the prefix.
    manual_images.check_cut(root, meta, original, provider, cut, users, summary=summary.index if summary else None)
    context_updates.check_cut(registry, original, provider, keep)
    retained = [original[i] for i in sorted(keep)]
    draft = baseline(meta, original, provider, keep=keep, preserve_summary=bool(summary and summary.index in keep))
    offsets = []
    if summary:
        events = message_ids.visible_records(path, ("user",), rewind_users=users, strict_rewinds=True)
        offsets = _offsets(events, retained, draft["user_origins"], provider,
                           summary.index if summary.index in keep else None)
    return Cut(retained, draft, checkpoint_summaries.project(root, users, retained), offsets)
