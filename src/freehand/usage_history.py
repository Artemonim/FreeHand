"""Read-only, per-workbench index of the root charges in listed conversations."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, BinaryIO

from freehand.runtime import providers, subagent_usage

_MAX_INTEGER = 2**53 - 1  # * The browser sums integer microdollars, not floating-point prices.
_MAX_SECONDS = 8_640_000_000_000  # * JavaScript Date range, in seconds.


def _count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= _MAX_INTEGER else None


def _amounts(record: dict[str, Any]) -> dict[str, int | None]:
    cost = providers.usd_amount(record.get("cost_usd"))
    return {
        "cost_micros": round(cost * 1_000_000) if cost is not None and cost <= _MAX_INTEGER / 1_000_000 else None,
        "input": _count(record.get("input_tokens")),
        "output": _count(record.get("output_tokens")),
    }


def _model(event: dict[str, Any]) -> str | None:
    for name in (event.get("request_model"), event.get("model")):
        if isinstance(name, str) and 0 < len(name) <= 1000 and name.isprintable() and name.strip():
            return name
    return None


def _anchor(stream: BinaryIO, size: int) -> int:
    """Distinguish an append from an in-place rewrite that also grows the file, without retaining log bytes."""
    length = min(size, 1024)
    stream.seek(0)
    first = stream.read(length)
    stream.seek(size - length)
    return hash((first, stream.read(length)))


def _revision(stat: os.stat_result) -> tuple[int, ...]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class _Journal:
    """Index charge facts, not transcript content, up to a byte boundary in one journal."""

    def __init__(self) -> None:
        self.revision: tuple[int, ...] = ()
        self.offset = self.anchor = self.records = 0
        self.ledger: subagent_usage.Ledger | None = None
        self.saved: dict[str, Any] | None = None
        self.prefix_records: int | None = None
        self.damaged = self.pending = False
        self.calls: list[dict[str, Any]] = []
        self.dated = {"cost_micros": 0, "input": 0, "output": 0}
        self.undated: dict[str, int] = {}
        self.missing: set[str] = set()
        self.price_gap = False

    def _record(self, event: dict[str, Any]) -> None:
        if event.get("kind") == "fork":
            # * Each fork copies the entire prefix, even on a partial branch. Rewind never refunds a call.
            self.prefix_records = self.records
            self.damaged = False
            self.calls.clear()
            self.dated = dict.fromkeys(self.dated, 0)
            self.undated.clear()
            self.missing.clear()
            self.price_gap = False
        elif event.get("kind") == "model_call":
            self.records += 1
            ts = event.get("ts")
            amounts = _amounts(event)
            if event.get("cost_known") is False:
                amounts["cost_micros"] = None
            if amounts["cost_micros"] is None and ("cost_usd" not in event or event["cost_usd"] is not None):
                self.price_gap = True
            dated = type(ts) in (int, float) and 0 < ts <= _MAX_SECONDS
            totals = self.dated if dated else self.undated
            for key, value in amounts.items():
                if value is None:
                    self.missing.add(key)
                else:
                    totals[key] = totals.get(key, 0) + value
            if not dated:
                self.damaged = True
                return
            kind = event.get("auth_kind")
            self.calls.append({"ts": ts, "model": _model(event), **amounts,
                               "auth_kind": kind if kind in ("api_key", "chatgpt", "none") else None})

    def extend(self, stream: BinaryIO, size: int) -> None:
        """Read up to the observed size. Only an invalid, unterminated tail needs another attempt on growth."""
        self.saved = None
        self.pending = False
        stream.seek(self.offset)
        while self.offset < size:
            line = stream.readline(size - self.offset)
            if not line:
                raise EOFError("journal shortened during usage read")
            # * Large tool and message bodies need no JSON decoding. A final object is valid even without LF.
            if (line.startswith(b"{") and line.endswith((b"}\n", b"}\r\n"))
                    and b'"model_call"' not in line and b'"fork"' not in line):
                self.offset += len(line)
                continue
            try:
                event = json.loads(line) if line.strip() else {}
                if not isinstance(event, dict):
                    raise ValueError("invalid journal row")
            except (ValueError, RecursionError):
                if not line.endswith(b"\n"):
                    self.pending = True
                    break
                self.damaged = True
            else:
                self._record(event)
            self.offset += len(line)
        self.anchor = _anchor(stream, self.offset)

    def history(self, meta: dict[str, Any], *, continued: bool) -> dict[str, Any]:
        """Reconcile undated amounts against current metadata without mutating the indexed facts."""
        undated = self.undated.copy()
        expected = _count(meta.get("model_calls"))
        # * Legacy continuations start fresh counters. Ordinary forks inherit meta, so their residual is ambiguous.
        records = self.records - (self.prefix_records or 0) if continued else self.records
        incomplete = self.damaged or self.pending or (expected or 0) > records
        if (self.prefix_records is None or continued) and (expected is None or expected >= records):
            if not records and (expected is None or meta.get("cost_known") is False):
                incomplete = True
            for key, total in _amounts(meta).items():
                # * A smaller snapshot can lag a live journal. Complete counts can still differ due to rounding.
                if records and expected == records:
                    if key not in self.missing:
                        continue
                    # * Explicit null prices explain an unknown lifetime cost without implying lost charges.
                    if key == "cost_micros" and not self.price_gap and meta.get("cost_known") is False:
                        continue
                if total is not None and total > self.dated[key]:
                    # * Explicit undated calls are already part of the lifetime subtotal, not extra charges.
                    undated[key] = max(undated.get(key, 0), total - self.dated[key])
        # * The HTTP thread serializes outside the cache lock. Subsequent reads may extend or clear the list.
        return {"calls": self.calls.copy(), "incomplete": incomplete or bool(undated),
                "undated": {key: undated.get(key) for key in self.dated} if undated else None}

    def team_usage(self, path: Path, meta: dict[str, Any]) -> dict[str, Any]:
        """Keep the lifetime team breakdown independent of the dated root series."""
        totals = meta
        count = meta.get("subagents_count", 0)
        if count and "subagents_priced_count" not in meta:
            # * Only the existing ledger can reconstruct legacy counts, and only from a complete journal.
            if self.saved is None:
                self.ledger = self.ledger or subagent_usage.Ledger(path)
                try:
                    self.saved = self.ledger.snapshot()
                except OSError:
                    self.ledger = None
            if self.saved and self.saved.get("subagents_count") == count:
                totals = self.saved
        return {
            **subagent_usage.breakdown(meta, totals),
            "subagents_count": count,
            "subagents_priced_count": totals.get("subagents_priced_count") if count else 0,
            "subagents_unpriced_count": totals.get("subagents_unpriced_count") if count else 0,
            "subagents_cost_usd": totals.get("subagents_cost_usd"),
            "subagents_cost_known": totals.get("subagents_cost_known", not count),
            "subagents_tokens": totals.get("subagents_tokens"),
            "subagents_tokens_known": totals.get("subagents_tokens_known", not count),
        }


def _read(path: Path, previous: _Journal | None) -> _Journal:
    try:
        stat = path.stat()
        revision = _revision(stat)
        if previous and previous.revision == revision:
            return previous
        with path.open("rb") as stream:
            if (previous and previous.revision[:2] == revision[:2] and stat.st_size > previous.revision[2]
                    and _anchor(stream, previous.offset) == previous.anchor):
                journal = previous
            else:
                journal = _Journal()
            journal.extend(stream, stat.st_size)
            journal.revision = revision
            return journal
    except FileNotFoundError:
        return _Journal()
    except (OSError, EOFError):
        journal = _Journal()
        journal.damaged = True
        return journal


class UsageHistory:
    """Share incremental reads only between Usage requests, never holding a hub or controller lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._journals: dict[Path, _Journal] = {}

    def snapshot(self, sessions: list[dict[str, Any]]) -> dict[Path, dict[str, Any]]:
        """Return Usage-only fields and drop entries that are no longer listed."""
        with self._lock:
            active = {}
            rows = {}
            for session in sessions:
                directory, meta = session["path"], session.get("meta") or {}
                path = directory / "log" / "journal.jsonl"
                journal = _read(path, self._journals.get(path))
                if journal.revision:
                    active[path] = journal
                source = session.get("continued_from")
                history = journal.history(meta, continued=isinstance(source, str) and bool(source))
                rows[directory] = {"history": history, **journal.team_usage(path, meta)}
            self._journals = active
            return rows
