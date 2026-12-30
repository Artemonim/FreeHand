"""Named session memory and checkpoint cards, with independent rollback of pending card edits."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any

if __package__:
    from . import atomicfile, checkpointtool, compaction, message_ids, todotool
else:
    import atomicfile
    import checkpointtool
    import compaction
    import message_ids
    import todotool


FILENAME = "checkpoints.json"
BLOCK_ID = re.compile(r"b[0-9a-f]{10}")
CARD_ID = re.compile(r"c[0-9a-f]{10}")
_BACKUP = ".state/checkpoints.last_good.json"


def _validate(data: Any) -> None:
    if (not isinstance(data, dict) or type(data.get("version")) is not int
            or data["version"] not in (1, 2) or not isinstance(data.get("blocks"), list)
            or data.keys() != ({"version", "blocks"} if data["version"] == 1 else {"version", "blocks", "cards"})
            or not isinstance(data.get("cards", []), list)):
        raise ValueError("invalid checkpoint format")
    seen = set()
    for block in data["blocks"]:
        if (not isinstance(block, dict) or block.keys() != {"id", "title", "content"}
                or any(not isinstance(v, str) or not v.strip() for v in block.values())
                or not BLOCK_ID.fullmatch(block["id"]) or block["id"] in seen):
            raise ValueError("invalid or duplicated checkpoint block")
        seen.add(block["id"])
        for value in block.values():
            value.encode("utf-8")
    sources = set()
    for card in data.get("cards", []):
        if (not isinstance(card, dict) or card.keys() != {"id", "msg_ids", "sha256", "summary"}
                or not isinstance(card["id"], str) or not CARD_ID.fullmatch(card["id"])
                or card["id"] in seen or not isinstance(card["msg_ids"], list) or not 1 <= len(card["msg_ids"]) <= 16
                or not all(message_ids.valid(ref) and len(ref) <= 64 for ref in card["msg_ids"])
                or len(set(card["msg_ids"])) != len(card["msg_ids"]) or sources.intersection(card["msg_ids"])
                or not isinstance(card["sha256"], str) or not re.fullmatch("[0-9a-f]{64}", card["sha256"])
                or not isinstance(card["summary"], str) or not card["summary"].strip() or len(card["summary"]) > 1500):
            raise ValueError("invalid or duplicated checkpoint card")
        card["summary"].encode("utf-8")
        seen.add(card["id"])
        sources.update(card["msg_ids"])


def _raw(root: Path) -> bytes | None:
    try:
        return (root / FILENAME).read_bytes()
    except FileNotFoundError:
        return None


def _parse(raw: bytes | None) -> dict[str, Any]:
    if raw is None:
        return {"version": 1, "blocks": []}
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=todotool.unique_fields)
        _validate(data)
        return data
    except (ValueError, RecursionError) as exc:
        raise ValueError("Cannot read checkpoints.json. Repair the saved memory before using checkpoint.") from exc


def read(root: Path) -> dict[str, Any]:
    """An absent file is empty. A malformed file must survive every operation, including drop."""
    return _parse(_raw(root))


def select_blocks(root: Path, ids: list[str]) -> list[dict[str, str]]:
    """Select each requested block once in request order from a single validated snapshot."""
    blocks = {block["id"]: block for block in read(root)["blocks"]}
    try:
        return [blocks[key] for key in dict.fromkeys(ids)]
    except KeyError as exc:
        raise ValueError(f"unknown checkpoint block id {exc.args[0]!r}") from exc


def encode(data: dict[str, Any]) -> bytes:
    _validate(data)
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write(root: Path, data: dict[str, Any]) -> None:
    atomicfile.write_bytes(root / FILENAME, encode(data))


def replace_cards(root: Path, memory: dict[str, Any], cards: list[dict[str, Any]]) -> None:
    """Only publish a proposal based on the still-current blocks and cards."""
    if read(root) != memory:
        raise ValueError("checkpoint memory changed during compaction")
    write(root, dict(memory, version=2, cards=cards))


def stage_cards(root: Path, meta: dict[str, Any], memory: dict[str, Any], cards: list[dict[str, Any]],
                jobs: dict[str, str]) -> None:
    """Preserve the exact previous revision without writing text into meta.json or changing transcript.last_good."""
    raw = _raw(root)
    if _parse(raw) != memory:
        raise ValueError("checkpoint memory changed during compaction")
    if raw is not None:
        atomicfile.write_bytes(root / _BACKUP, raw)
    binding = {"before": hashlib.sha256(raw).hexdigest() if raw is not None else None,
               "draft": compaction.fingerprint(cards), "jobs": jobs}
    try:
        replace_cards(root, memory, cards)
    except (OSError, ValueError, RecursionError):
        # * A failed close can follow a successful replace. Only our own exact proposal can be rolled back.
        if read(root) == dict(memory, version=2, cards=cards):
            meta["rollback_cards"] = binding
        raise
    meta["rollback_cards"] = binding


def restore_cards(root: Path, meta: dict[str, Any]) -> None:
    """Rollback only this draft's card set. Named block edits are independent of provider acceptance."""
    if "rollback_cards" not in meta:
        return
    record = meta["rollback_cards"]
    if not isinstance(record, dict) or record.keys() != {"before", "draft", "jobs"}:
        raise ValueError("missing checkpoint card rollback")
    current = _raw(root)
    if (hashlib.sha256(current).hexdigest() if current is not None else None) != record["before"]:
        memory = _parse(current)
        if compaction.fingerprint(memory.get("cards", [])) != record["draft"]:
            raise ValueError("checkpoint cards changed during rollback")
        previous = None
        if record["before"] is not None:
            previous = (root / _BACKUP).read_bytes()
            if hashlib.sha256(previous).hexdigest() != record["before"]:
                raise ValueError("damaged checkpoint card rollback")
        saved = _parse(previous)
        if saved["blocks"] != memory["blocks"]:
            replace_cards(root, memory, saved.get("cards", []))
        elif previous is None:
            (root / FILENAME).unlink(missing_ok=True)
        else:
            atomicfile.write_bytes(root / FILENAME, previous)
    meta.pop("rollback_cards")


def discard_backup(root: Path) -> None:
    (root / _BACKUP).unlink(missing_ok=True)


def edit(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    """Validate the complete read-modify-write under the foreground lease. Return the committed ID only."""
    checkpointtool.validate_arguments(args)
    action = args.get("action", "compact")
    if action == "compact":
        raise ValueError("compact is not a block edit")
    data = read(root)
    blocks = {block["id"]: block for block in data["blocks"]}
    if action == "add":
        key = "b" + uuid.uuid4().hex[:10]
        while key in blocks:
            key = "b" + uuid.uuid4().hex[:10]
        blocks[key] = {"id": key, "title": args["title"], "content": args["content"]}
    else:
        ids = args["ids"] if action == "merge" else [args["id"]]
        if any(CARD_ID.fullmatch(key) for key in ids):
            raise ValueError(f'{action} takes block IDs (b...). To remove a card (c...), '
                             'use action="compact" with drop_cards.')
        if any(key not in blocks for key in ids):
            raise ValueError("unknown checkpoint block id")
        key = ids[0]
        if action == "drop":
            del blocks[key]
        else:
            if action == "merge":
                if "content" not in args:
                    blocks[key]["content"] = "\n\n".join(blocks[ref]["content"] for ref in ids)
                for ref in ids[1:]:
                    del blocks[ref]
            blocks[key].update({field: args[field] for field in ("title", "content") if field in args})
    data["blocks"] = list(blocks.values())
    write(root, data)
    return {"action": action, "id": key, "count": len(blocks)}
