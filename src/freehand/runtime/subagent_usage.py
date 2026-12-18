"""Provider accounting and the journal-backed delegation ledger."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterator

TOKENS = ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens")
COUNTERS = (*TOKENS, "cost_usd")
_ACP_TOKENS = {
    "input_tokens": ("inputTokens", "input_tokens"),
    "cached_tokens": ("cachedReadTokens", "cached_tokens", "cache_read_input_tokens"),
    "cache_write_tokens": ("cachedWriteTokens", "cache_write_tokens", "cache_creation_input_tokens"),
    "output_tokens": ("outputTokens", "output_tokens"),
    "reasoning_tokens": ("thoughtTokens", "reasoning_tokens"),
}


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
    try:
        stream = path.open("rb")
    except OSError:
        # * A missing capture leaves the verified relay report and child metadata available.
        return
    with stream:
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


def _sum(rows: list[dict[str, Any]], *, optional: tuple[str, ...] = ()) -> dict[str, Any]:
    totals = {}
    for key in COUNTERS:
        values = [row[key] for row in rows if row.get(key) is not None]
        if values and (len(values) == len(rows) or key in optional):
            totals[key] = sum(values)
    return totals


def _acp_fields(payload: dict[str, Any]) -> dict[str, Any]:
    # * Only explicit usage counters measure billed tokens. The update's used/size describe context occupancy.
    raw = _object(payload.get("usage"))
    fields: dict[str, Any] = {}
    for key, names in _ACP_TOKENS.items():
        for name in names:
            value = _tokens(raw.get(name))
            if value is not None:
                fields[key] = value
                break
    if raw.get("cost_known") is False or payload.get("cost_known") is False:
        fields["cost_known"] = False
        return fields
    for item in (raw, payload):
        amount = _number(item.get("cost_usd"))
        cost = _object(item.get("cost"))
        if amount is None and cost.get("currency") == "USD":
            amount = _number(cost.get("amount"))
        if amount is not None:
            fields.update(cost_usd=amount, cost_known=True)
            break
    return fields


def _acp(records: Iterator[dict[str, Any]], session_id: str, prompt_id: int | str | None) -> dict[str, Any]:
    snapshot, terminal = {}, {}
    other_requests = set()
    for event in records:
        if event.get("jsonrpc") != "2.0" or "error" in event:
            continue
        method, key = event.get("method"), event.get("id")
        params, result = _object(event.get("params")), _object(event.get("result"))
        payload = _object(params.get("update")) if method == "session/update" else result
        foreign = any("sessionId" in obj and obj["sessionId"] != session_id
                      for obj in (event, params, payload, _object(payload.get("usage"))))
        if method == "session/update":
            if not session_id or params.get("sessionId") != session_id or foreign:
                continue
            if payload.get("sessionUpdate") == "usage_update":
                # * Partial snapshots replace only reported fields. Explicit unknown revokes a prior quote.
                fields = _acp_fields(payload)
                if fields.get("cost_known") is False:
                    snapshot.pop("cost_usd", None)
                snapshot.update(fields)
            continue
        if type(key) not in (int, str):
            continue
        if method is not None:
            if method != "session/prompt" or foreign:
                other_requests.add(key)
            elif prompt_id is None:
                prompt_id, terminal = key, {}
            continue
        # * Requests in the opposite direction can reuse IDs. A bound prompt ID takes precedence.
        matches = key == prompt_id if prompt_id is not None else key not in other_requests
        if foreign or not matches:
            continue
        if isinstance(result.get("usage"), dict) or "stopReason" in result:
            terminal = _acp_fields(result)
    # * A prompt response can supply final token counts while only the last update quotes a price.
    if any(key in terminal for key in TOKENS):
        snapshot = {key: value for key, value in snapshot.items() if key not in TOKENS}
    return {**snapshot, **terminal}


def _child_usage(path: Path) -> dict[str, Any]:
    try:
        meta = _object(json.loads(path.read_bytes()))
    except (OSError, ValueError, RecursionError):
        return {}
    # * Invalid or absent metadata fields leave the JSONL counters intact. An explicit unknown price is binding.
    usage = normalize(meta)
    fields = {key: usage[key] for key in COUNTERS if usage[key] is not None}
    if usage["cost_known"] or meta.get("cost_known") is False:
        fields["cost_known"] = usage["cost_known"]
    if meta.get("usage_known") is False:
        fields["usage_known"] = False
    return fields


def _with_report(provider: str, data: dict[str, Any], source: str | None,
                 report: dict[str, Any] | None) -> dict[str, Any]:
    usage = normalize(data, source)
    if not report:
        return usage
    # * The relay repeats the attempt totals. Only its exact top-level numeric fields can fill gaps.
    missing = {}
    for key in COUNTERS:
        if usage[key] is not None:
            continue
        validate = _number if key == "cost_usd" else _tokens
        lower = validate(report.get("usage_" + key))
        upper = validate(report.get("USAGE_" + key.upper()))
        if lower is not None and upper is not None and lower != upper:
            continue
        value = lower if lower is not None else upper
        if value is None:
            continue
        if key == "cost_usd":
            flags = (report.get("usage_cost_known"), report.get("USAGE_COST_KNOWN"))
            if data.get("cost_known", True) is not True or any(flag is False for flag in flags):
                continue
            # * Legacy Freehand reports also use zero for an unknown price.
            if provider == "Freehand" and value == 0 and not any(flag is True for flag in flags):
                continue
        missing[key] = value
    if not missing:
        return usage
    return normalize({**data, **missing}, source or "agentrelay.report")


def read(provider: str, path: Path | None, session_id: str, child: Path | None, *,
         report: dict[str, Any] | None = None, prompt_id: int | str | None = None) -> dict[str, Any]:
    """Read the final attempt only. The caller binds both paths to the relay report."""
    result = {}
    messages = []
    records = _records(path, allow_array=provider == "Claude") if path else iter(())
    if provider in ("Dsh", "Kimi"):
        result = _acp(records, session_id, prompt_id)
        return _with_report(provider, result, provider.lower() + ".acp" if result else None, report)
    for event in records:
        kind = event.get("type")
        if provider == "Freehand" and kind == "session":
            if event.get("id") != session_id:
                return normalize()
        if provider == "Codex" and kind == "turn.completed":
            raw = _object(event.get("usage"))
            messages.append(normalize(dict(input_tokens=raw.get("input_tokens"),
                                           cached_tokens=raw.get("cached_input_tokens"),
                                           cache_write_tokens=raw.get("cache_write_input_tokens"),
                                           output_tokens=raw.get("output_tokens"),
                                           reasoning_tokens=raw.get("reasoning_output_tokens"))))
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
    source = provider.lower() + ".result"
    if provider == "Codex":
        result = _sum(messages, optional=("cached_tokens", "cache_write_tokens", "reasoning_tokens"))
        source = "codex.turn.completed"
    elif provider == "Pi":
        return _with_report(provider, _sum(messages), "pi.message_end", report)
    elif provider == "Freehand":
        # * Older JSONL results omit cost_known and use zero even for an unpriced session.
        if "cost_known" not in result and result.get("cost_usd") == 0:
            result = dict(result, cost_usd=None)
        meta = _child_usage(child) if child is not None else {}
        if meta:
            result = {**result, **meta}
            source = "freehand.meta"
    return _with_report(provider, result, source if result else None, report)


def _price(cost: float | None, known: bool, tokens: int | None, tokens_known: bool, *,
           include_tokens: bool = False) -> str:
    token_text = f"{tokens:,}{'' if tokens_known else '+'} tok" if tokens is not None else "tokens unknown"
    if cost is None:
        return f"{token_text}, cost unknown" if tokens is not None else "cost unknown"
    amount = f"${cost:.6g}{'' if known else '+'}"
    return f"{token_text} · {amount}" if include_tokens else amount


def _delegated_price(meta: dict[str, Any]) -> tuple[float | None, bool]:
    # * Older snapshots already carry the sum of priced jobs, even when they lack the two counts.
    cost = _number(meta.get("subagents_cost_usd"))
    unpriced = meta.get("subagents_unpriced_count")
    if unpriced and meta.get("subagents_priced_count") == 0:
        cost = None
    complete = not unpriced and meta.get("subagents_cost_known", True) is True
    return cost, complete and (cost is not None or not meta.get("subagents_count"))


def delegation_cost(meta: dict[str, Any], *, include_tokens: bool = False) -> str:
    return _price(*_delegated_price(meta), _tokens(meta.get("subagents_tokens")),
                  meta.get("subagents_tokens_known") is True, include_tokens=include_tokens)


def breakdown(root: dict[str, Any], totals: dict[str, Any]) -> dict[str, Any]:
    """Use the same session totals for live usage, replay and the workbench's stored sessions."""
    cost = _number(root.get("cost_usd")) if root.get("cost_known", True) is True else None
    inputs, outputs = _tokens(root.get("input_tokens")), _tokens(root.get("output_tokens"))
    root_tokens = (inputs or 0) + (outputs or 0) if inputs is not None or outputs is not None else None
    root_complete = inputs is not None and outputs is not None
    if not root_tokens and root.get("model_calls") == 0:
        # * An empty root starts at zero before the provider has reported a price or any token counts.
        root_tokens = None
        if cost == 0:
            cost = None
    delegated, complete = _delegated_price(totals)
    tokens = _tokens(totals.get("subagents_tokens"))
    team_tokens = [n for n in (root_tokens, tokens) if n is not None]
    tokens_known = root_complete and (not totals.get("subagents_count") or totals.get("subagents_tokens_known") is True)
    prices = [amount for amount in (cost, delegated) if amount is not None]
    team = round(sum(prices), 9) if prices else None
    team_known = cost is not None and complete
    prefix = "≈" if cost is not None and root.get("auth") == "chatgpt" else ""
    return {
        "root_cost_usd": cost, "root_cost_known": cost is not None,
        "root_cost_text": prefix + _price(cost, True, root_tokens, root_complete),
        "subagents_cost_text": delegation_cost(totals),
        "team_cost_usd": team, "team_cost_known": team_known,
        "team_cost_text": prefix + _price(team, team_known, sum(team_tokens) if team_tokens else None, tokens_known),
    }


class Ledger:
    """Fold complete terminal rows once per job, independently of transcript edits and rewinds."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0
        self.seen: set[str] = set()
        self.totals: dict[str, Any] = dict.fromkeys((*COUNTERS, "tokens"))
        self.duration = 0.0
        self.tokens_known = True
        self.priced_count = self.unpriced_count = 0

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
        if usage["cost_known"]:
            self.priced_count += 1
        else:
            self.unpriced_count += 1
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
                      priced_count=self.priced_count, unpriced_count=self.unpriced_count,
                      tokens_known=self.tokens_known, cost_known=self.unpriced_count == 0)
        if values["cost_usd"] is not None:
            values["cost_usd"] = round(values["cost_usd"], 9)
        return {"subagents_" + key: value for key, value in values.items()}
