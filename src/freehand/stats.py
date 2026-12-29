"""Token use over a period: Freehand sessions, and for comparison Codex and Claude Code from their local logs.

Codex: ~/.codex/sessions/**/rollout-*.jsonl, the last `token_count` event of each rollout (cumulative usage; input
includes cached). Claude Code: ~/.claude/projects/*/*.jsonl, assistant entries' `message.usage`, deduplicated by
message ID and request ID (input excludes cache reads and writes, which are added here). Freehand uses recorded
charges. Token-only estimates use API prices from the runtime; models without a price are counted but not priced.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

from freehand import session, textutil
from freehand.runtime import keepalive, providers, subagent_usage
from freehand.runtime.agent import PRICING, base_model, cached_pricing, cost_at_api_prices
from freehand.runtime.model_pricing import kimi_coding_pricing

KEEPALIVE = "Freehand keepalive"
TOKEN_FIELDS = ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens")


@dataclass
class Totals:
    sessions: set[str] = field(default_factory=set)
    calls: int = 0
    input: int = 0          # all input tokens, cached included
    cached: int = 0
    written: int = 0
    output: int = 0
    cost: float | None = None
    unpriced: int = 0       # input tokens of models without a price
    cost_known: bool = True
    at_api_prices: bool = False

    def add(self, sid: str, model: str | None, calls: int, inp: int, cached: int, written: int, out: int,
            cost: float | None = None, *, cost_known: bool | None = None, at_api_prices: bool = False) -> None:
        self.sessions.add(sid)
        self.calls += calls
        self.input += inp
        self.cached += cached
        self.written += written
        self.output += out
        # * Only token-only sources need a price lookup. An explicit unknown is not permission to reprice.
        if cost is None and cost_known is None:
            cost = estimate(model, inp, cached, written, out)
        if cost is None or cost_known is False:
            self.unpriced += inp
            self.cost_known = False
        if cost is not None:
            self.cost = (self.cost or 0) + cost
            self.at_api_prices |= at_api_prices


def estimate(model: str | None, inp: int, cached: int, written: int, out: int, *,
             api_base: str | None = None) -> float | None:
    name = str(model or "")
    pr = (kimi_coding_pricing(name) if providers.kimi_coding({"api_base": api_base})
          else PRICING.get(name) or PRICING.get(base_model(name)) or cached_pricing(name))
    if not pr:
        return None
    plain = max(inp - cached - written, 0)
    return (plain * pr["input"] + cached * pr["cached_input"] + written * pr.get("cache_write", pr["input"])
            + out * pr["output"])


def _lines(path: Path) -> Iterable[dict[str, Any]]:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except OSError:
        return


class _ReportLedger(keepalive.Ledger):
    """Identify shared charges in copied journals and inherited unjournaled rows alike."""

    def __init__(self, seen: set[tuple[str, int]]) -> None:
        super().__init__()
        self.seen = seen
        self.unique = keepalive.Ledger()

    def add(self, row: dict[str, Any]) -> bool:
        if not super().add(row):
            return False
        run, number = row.get("run_id"), row.get("ping")
        if isinstance(run, str) and type(number) is int:
            key = (run, number)
            if key in self.seen:
                return True
            self.seen.add(key)
        self.unique.add(row)
        return True

    def distinct(self, meta: dict[str, Any]) -> dict[str, Any]:
        """Discount only proven overlaps, even when the saved projection covers a journal gap."""
        if self.pings == self.unique.pings:
            return meta
        # * Only the gap between saved and replayed totals lacks identities. Keep it in the report once here.
        replay = self.metadata()

        def gap(key: str) -> int:
            field = f"keepalive_{key}"
            value = meta.get(field)
            return max(0, value - replay[field]) if type(value) is int else 0

        missing = gap("pings")
        if not missing:
            return self.unique.metadata()
        remaining = replace(self.unique, pings=self.unique.pings + missing,
                            counts={k: v + gap(k) for k, v in self.unique.counts.items()})
        amount = providers.usd_amount(meta.get("keepalive_cost_usd"))
        priced = meta.get("keepalive_cost_known") is True or meta.get("keepalive_cost_lower_bound") is True
        if amount is None or not priced:
            remaining.unknown_pings += missing
        else:
            remaining.unknown_pings += gap("unknown_pings")
            remaining.estimated_usd += max(0., amount - self.cost)
            remaining.cost_at_api_prices |= meta.get("keepalive_cost_at_api_prices") is True
        return remaining.metadata()


def keepalive_usage(directory: Path, meta: dict[str, Any], *,
                    seen: set[tuple[str, int]] | None = None) -> dict[str, Any]:
    """Read lifetime charges for export, or distinct charges across the sessions in a stats report."""
    ledger = keepalive.Ledger() if seen is None else _ReportLedger(seen)
    meta = keepalive.report_snapshot(directory / "log" / "journal.jsonl", meta, ledger)
    if isinstance(ledger, _ReportLedger):
        has_history = bool(meta.get("keepalive_pings"))
        meta = ledger.distinct(meta)
        meta["keepalive_has_history"] = has_history
    usage = {k.removeprefix("keepalive_"): v for k, v in meta.items() if k.startswith("keepalive_")}
    amount = providers.usd_amount(usage.get("cost_usd"))
    known = usage.get("cost_known") is True
    usage["cost_usd"] = amount if known or usage.get("cost_lower_bound") is True else None
    return usage


def freehand(since: float, by: dict[str, Totals]) -> None:
    seen: set[tuple[str, int]] = set()
    for s in session.all_sessions():
        if s["updated"] < since:
            continue
        m = s.get("meta") or {}
        if "cost_model" in m:
            model = m["cost_model"] or "mixed"
        else:
            # * A legacy session's current model is a display label only, never a historical pricing route.
            try:
                cfg = json.loads((s["path"] / "config.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cfg = {}
            model = m.get("model") or (cfg.get("model") if isinstance(cfg, dict) else None)
        root = subagent_usage.normalize(m, "freehand.meta")
        tokens = tuple(int(m.get(k) or 0) for k in TOKEN_FIELDS)
        cost, known = root["cost_usd"], root["cost_known"]
        if ("cost_usd" not in m and "cost_known" not in m and m.get("model_calls") == 1
                and root["usage_known"] and m.get("model") and providers.kimi_coding(m)):
            cost = estimate(m["model"], *tokens, api_base=m["api_base"])
            known = cost is not None
        by.setdefault(f"Freehand|{model}", Totals()).add(
            s["id"], model, int(m.get("model_calls") or 0), *tokens, cost, cost_known=known,
            at_api_prices=cost_at_api_prices(m))
        ping = keepalive_usage(s["path"], m, seen=seen)
        if ping.get("pings"):
            # * The session ledger can span several routes and does not belong to the last selected model.
            tokens = tuple(int(ping.get(k) or 0) for k in TOKEN_FIELDS)
            by.setdefault(f"{KEEPALIVE}|", Totals()).add(
                s["id"], None, ping["pings"], *tokens, ping["cost_usd"], cost_known=ping.get("cost_known") is True,
                at_api_prices=ping.get("cost_at_api_prices") is True)
        elif ping["has_history"]:
            # * A copied history counts as a session, not an unpriced call.
            by.setdefault(f"{KEEPALIVE}|", Totals()).sessions.add(s["id"])


def codex(since: float, by: dict[str, Totals], root: Path | None = None) -> None:
    root = root or Path.home() / ".codex" / "sessions"
    for path in root.glob("**/rollout-*.jsonl") if root.is_dir() else []:
        if path.stat().st_mtime < since:
            continue
        model, total, calls = None, None, 0
        for ev in _lines(path):
            payload = ev.get("payload") or {}
            if ev.get("type") == "turn_context" and payload.get("model"):
                model = payload["model"]
            elif ev.get("type") == "event_msg" and payload.get("type") == "token_count" and payload.get("info"):
                calls += 1
                total = payload["info"].get("total_token_usage") or total
        if total:
            by.setdefault(f"Codex|{model}", Totals()).add(
                path.stem, model, calls, int(total.get("input_tokens") or 0), int(total.get("cached_input_tokens") or 0),
                int(total.get("cache_write_input_tokens") or 0), int(total.get("output_tokens") or 0))


def claude_code(since: float, by: dict[str, Totals], root: Path | None = None) -> None:
    root = root or Path.home() / ".claude" / "projects"
    for path in root.glob("*/*.jsonl") if root.is_dir() else []:
        if path.stat().st_mtime < since:
            continue
        seen: set[tuple[Any, Any]] = set()
        for ev in _lines(path):
            msg = ev.get("message") or {}
            u = msg.get("usage")
            if ev.get("type") != "assistant" or not u:
                continue
            key = (msg.get("id"), ev.get("requestId"))
            if key in seen:
                continue
            seen.add(key)
            read, written = int(u.get("cache_read_input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0)
            model = msg.get("model")
            by.setdefault(f"Claude Code|{model}", Totals()).add(
                path.stem, model, 1, int(u.get("input_tokens") or 0) + read + written, read, written,
                int(u.get("output_tokens") or 0))


def collect(days: float) -> dict[str, Totals]:
    since = time.time() - days * 86400
    by: dict[str, Totals] = {}
    freehand(since, by)
    codex(since, by)
    claude_code(since, by)
    return by


def report(by: dict[str, Totals], by_model: bool) -> list[str]:
    groups: dict[str, Totals] = {}
    for key, t in by.items():
        tool, model = key.split("|", 1)
        name = f"{tool} · {model}" if by_model and model else tool
        g = groups.setdefault(name, Totals())
        g.sessions |= t.sessions
        for f in ("calls", "input", "cached", "written", "output", "unpriced"):
            setattr(g, f, getattr(g, f) + getattr(t, f))
        if t.cost is not None:
            g.cost = (g.cost or 0) + t.cost
        g.cost_known &= t.cost_known
        g.at_api_prices |= t.at_api_prices
    width = max([len(n) for n in groups] + [8])
    rows = [f"{'':{width}}  sessions   calls     input  cached    output  est. cost at API prices"]
    for name, g in sorted(groups.items(), key=lambda kv: -kv[1].input):
        cached = f"{100 * g.cached / g.input:.0f}%" if g.input else "-"
        cost = textutil.usd_text(g.cost, known=g.cost_known, at_api_prices=g.at_api_prices,
                                 precise=name == KEEPALIVE, lower_suffix=" + unpriced")
        rows.append(f"{name:{width}}  {len(g.sessions):>8}  {g.calls:>6}  {g.input / 1e6:>7.2f}M  {cached:>6}  "
                    f"{g.output / 1e6:>7.3f}M  {cost}")
    return rows
