"""Provider accounting and the journal-backed delegation ledger."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterator

TOKENS = ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens")
COUNTERS = (*TOKENS, "cost_usd")


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> float | None:
    if type(value) in (int, float) and 0 <= value <= 1e100 and math.isfinite(value):
        return value
    return None


def _tokens(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def normalize(data: Any = None, source: str | None = None) -> dict[str, Any]:
    raw = _object(data)
    usage = {key: _tokens(raw.get(key)) for key in TOKENS}
    cost = _number(raw.get("cost_usd")) if raw.get("cost_known", True) is True else None
    known = usage["input_tokens"] is not None and usage["output_tokens"] is not None
    return dict(usage, cost_usd=cost, cost_known=cost is not None,
                usage_known=known and raw.get("usage_known", True) is True, source=source)


def delta(current: dict[str, Any], previous: Any) -> dict[str, Any]:
    baseline = normalize(previous)
    values = {}
    for key in COUNTERS:
        before, after = baseline[key], current[key]
        if before is not None and after is not None and after >= before:
            values[key] = round(after - before, 9) if key == "cost_usd" else after - before
    return normalize(values, current["source"])


def _records(path: Path, *, allow_array: bool = False) -> Iterator[dict[str, Any]]:
    with path.open("rb") as stream:
        for line in stream:
            if allow_array:
                line = line.removeprefix(b"\xef\xbb\xbf").lstrip()
                if not line:
                    continue
                allow_array = False
                # * Claude can emit one JSON array spanning multiple lines. Keep JSONL providers streaming.
                if line.startswith(b"["):
                    stream.seek(0)
                    try:
                        records = json.load(stream)
                    except (ValueError, RecursionError):
                        stream.seek(0)
                        continue
                    yield from (_object(record) for record in records)
                    return
            try:
                yield _object(json.loads(line))
            except (ValueError, RecursionError):
                continue


def _split(raw: dict[str, Any], keys: tuple[str, str, str, str]) -> dict[str, Any]:
    # * Cursor CLI, Claude modelUsage and Pi report uncached input separately from reads and writes.
    plain, read, write, output = (_tokens(raw.get(key)) for key in keys)
    total = None if plain is None else plain + (read or 0) + (write or 0)
    return dict(input_tokens=total, cached_tokens=read, cache_write_tokens=write, output_tokens=output)


def _sum(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {key: sum(row[key] for row in rows) for key in COUNTERS
            if rows and all(row.get(key) is not None for row in rows)}


def read(provider: str, path: Path | None, session_id: str, child: Path | None) -> dict[str, Any]:
    """Read the final attempt only. The caller binds both paths to the relay report."""
    result = {}
    messages = []
    for event in _records(path, allow_array=provider == "Claude") if path else ():
        kind = event.get("type")
        if provider == "Freehand" and kind == "session":
            if event.get("id") != session_id:
                return normalize()
        if provider == "Codex" and kind == "turn.completed":
            raw = _object(event.get("usage"))
            result = dict(input_tokens=raw.get("input_tokens"), cached_tokens=raw.get("cached_input_tokens"),
                          cache_write_tokens=raw.get("cache_write_input_tokens"),
                          output_tokens=raw.get("output_tokens"),
                          reasoning_tokens=raw.get("reasoning_output_tokens"))
        elif provider == "Pi" and kind == "message_end":
            message = _object(event.get("message"))
            if message.get("role") == "assistant":
                raw = _object(message.get("usage"))
                row = _split(raw, ("input", "cacheRead", "cacheWrite", "output"))
                row["cost_usd"] = _number(_object(raw.get("cost")).get("total"))
                messages.append(row)
        elif kind == "result":
            raw = _object(event.get("usage"))
            if provider == "Cursor":
                result = _split(raw, ("inputTokens", "cacheReadTokens", "cacheWriteTokens", "outputTokens"))
            elif provider == "Claude":
                keys = ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens", "outputTokens")
                result = _sum([_split(_object(model), keys) for model in _object(event.get("modelUsage")).values()])
                result["cost_usd"] = event.get("total_cost_usd")
            elif provider == "Freehand":
                result = raw
    if provider == "Pi":
        return normalize(_sum(messages), "pi.message_end")
    if provider == "Freehand":
        if child is not None:
            try:
                meta = _object(json.loads(child.read_bytes()))
            except (OSError, ValueError, RecursionError):
                meta = {}
            if meta:
                return normalize({**result, **meta}, "freehand.meta")
        # * Older JSONL results omit cost_known and use zero even for an unpriced session.
        if "cost_known" not in result and result.get("cost_usd") == 0:
            result = dict(result, cost_known=False)
    source = "codex.turn.completed" if provider == "Codex" else provider.lower() + ".result"
    return normalize(result, source if result else None)


class Ledger:
    """Fold complete terminal rows once per job, independently of transcript edits and rewinds."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0
        self.seen: set[str] = set()
        self.totals: dict[str, Any] = dict.fromkeys((*COUNTERS, "tokens"))
        self.duration = 0.0
        self.tokens_known = self.cost_known = True

    def _record(self, event: dict[str, Any]) -> None:
        key = event.get("job_id")
        if (event.get("kind") != "subagent_job" or event.get("state") != "terminal"
                or not isinstance(key, str) or not key or key in self.seen):
            return
        self.seen.add(key)
        result = _object(event.get("result"))
        usage = normalize(event.get("usage", result.get("usage")))
        self.duration += _number(event.get("duration_s", result.get("duration_s"))) or 0
        self.tokens_known &= usage["usage_known"]
        self.cost_known &= usage["cost_known"]
        for field in COUNTERS:
            if usage[field] is not None:
                self.totals[field] = (self.totals[field] or 0) + usage[field]
        parts = [self.totals[k] for k in ("input_tokens", "output_tokens") if self.totals[k] is not None]
        self.totals["tokens"] = sum(parts) if parts else None

    def snapshot(self) -> dict[str, Any]:
        try:
            with self.path.open("rb") as stream:
                stream.seek(self.offset)
                for line in stream:
                    if not line.endswith(b"\n"):
                        break
                    self.offset += len(line)
                    if b"subagent_job" in line:
                        try:
                            self._record(_object(json.loads(line)))
                        except (ValueError, RecursionError):
                            continue
        except FileNotFoundError:
            pass
        values = dict(self.totals, count=len(self.seen), duration_s=round(self.duration, 3),
                      tokens_known=self.tokens_known, cost_known=self.cost_known)
        if values["cost_usd"] is not None:
            values["cost_usd"] = round(values["cost_usd"], 9)
        return {"subagents_" + key: value for key, value in values.items()}
