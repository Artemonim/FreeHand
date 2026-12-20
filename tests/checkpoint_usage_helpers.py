"""Shared test fixtures and independent oracles for checkpoint usage accounting.

All helpers talk only to offline fake model servers through the real Agent, Controller and HTTP surfaces.
"""
from __future__ import annotations

import json
from pathlib import Path

from fakes import call
from freehand import session
from freehand.runtime import providers


def configure(provider: str, url: str, model: str, **settings) -> None:
    """Select a scripted provider for new sessions, enable checkpoints and disable automatic compaction."""
    session.set_default_provider(provider, {"api_base": url, "auth": "none", "model": model})
    session.save_setting("checkpoint_tool", {"enabled": True})
    session.save_setting("compaction", {"enabled": False})
    for key, value in settings.items():
        session.save_setting(key, value)


def configure_responses(url: str, **settings) -> None:
    configure(providers.RESPONSES, url, "gpt-6.1-sol", **settings)


def configure_chat(url: str, **settings) -> None:
    configure(providers.CHAT, url, "metered-test", **settings)


def checkpoint_call(number: int = 1, summary: str = "short summary"):
    """A Responses tool call that requests a checkpoint of the saved history."""
    return call("checkpoint", number, summary=summary, keep_recent_turns=0)


def chat_checkpoint(summary: str = "short summary") -> dict:
    """A Chat Completions tool call that requests a checkpoint of the saved history."""
    return {"tool_calls": [("checkpoint", {"summary": summary, "keep_recent_turns": 0})]}


def read_items(folder: Path) -> list[dict]:
    return json.loads((folder / "transcript.json").read_text(encoding="utf-8"))["items"]


def write_items(folder: Path, items: list[dict], *, indent: int = 1) -> None:
    (folder / "transcript.json").write_text(
        json.dumps({"items": items}, ensure_ascii=False, indent=indent) + "\n", encoding="utf-8")


def journal(folder: Path, kind: str | None = None) -> list[dict]:
    path = folder / "log" / "journal.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if isinstance(row, dict) and (kind is None or row.get("kind") == kind):
            rows.append(row)
    return rows


def append_journal(folder: Path, rows: list[dict]) -> None:
    path = folder / "log" / "journal.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def text_token_bounds(chars: int, *, low: float = 0.85, high: float = 1.15) -> tuple[int, int]:
    """Hard bounds around the documented four-characters-per-token estimate for known ASCII volume."""
    return int(chars * low / 4), int(chars * high / 4)


def checkpoint_journal_row(folder: Path) -> dict:
    rows = [row for row in journal(folder, "tool_result")
            if row.get("tool") == "checkpoint" and row.get("status") == "ok"]
    assert rows, "no successful checkpoint receipt was journaled"
    return rows[-1]


def receipt_payload(row: dict) -> dict:
    summary = str(row.get("summary") or "")
    assert summary.startswith("[harness] checkpoint ")
    payload = json.loads(summary[len("[harness] checkpoint "):])
    assert isinstance(payload, dict)
    return payload


def state_of(client, at: str) -> dict:
    status, payload = client.request(at)
    assert status == 200 and isinstance(payload.get("state"), dict), payload
    return payload["state"]


def session_id(client) -> str:
    status, made = client.request("/api/sessions", {})
    assert status == 200 and isinstance(made.get("id"), str), made
    return made["id"]
