"""Schedule and account for cache refreshes outside the main conversation loop."""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

try:
    from . import keepalive_request, prompt_cache, providers
except ImportError:
    import keepalive_request
    import prompt_cache
    import providers

MIN_INTERVAL_S = 30
COUNTERS = ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens")


class Clock:
    monotonic = staticmethod(time.monotonic)

    def wait(self, stop: threading.Event, seconds: float) -> bool:
        return stop.wait(seconds)


@dataclass(frozen=True)
class Policy:
    options: prompt_cache.KeepAliveOptions
    profile: dict[str, Any]
    ttl: int
    interval: float
    latency: float

    @classmethod
    def resolve(cls, block: dict[str, Any], config: dict[str, Any]) -> Policy | None:
        options = prompt_cache.KeepAliveOptions.parse(block.get("keepalive", {}))
        profile = prompt_cache.resolve_profile(block, config)
        ttl = prompt_cache.effective_ttl(profile)
        if ttl is None or profile.get("sliding") is False:
            return None
        latency = float(profile.get("avg_latency_s") or 0)
        interval = min(ttl * options.ping_interval_ratio, ttl - max(20, 2 * latency))
        return cls(options, profile, ttl, interval, latency) if interval >= MIN_INTERVAL_S else None


@dataclass(frozen=True)
class Rates:
    input: float
    cached_input: float
    cache_write: float
    output: float
    request: float

    @classmethod
    def parse(cls, raw: Any) -> Rates | None:
        if not isinstance(raw, dict):
            return None
        fields = dict(raw, cache_write=raw.get("cache_write", raw.get("input")), request=raw.get("request", 0))
        values = [prompt_cache.amount(fields.get(name)) for name in cls.__dataclass_fields__]
        if any(value is None or value > 2**53 - 1 for value in values):
            return None
        return cls(*values)

    def cost(self, inp: int, cached: int, written: int, out: int) -> float:
        return ((inp - cached - written) * self.input + cached * self.cached_input + written * self.cache_write
                + out * self.output + self.request)


@dataclass
class Ledger:
    pings: int = 0
    reported_usd: float = 0.
    estimated_usd: float = 0.
    unknown_pings: int = 0
    cache_discount_usd: float = 0.
    priced_hits: int = 0
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(COUNTERS, 0))
    sequences: dict[str, int] = field(default_factory=dict, repr=False)

    def add(self, row: dict[str, Any]) -> bool:
        if row.get("dispatched") is not True:
            return False
        run, number = row.get("run_id"), row.get("ping")
        if isinstance(run, str) and type(number) is int:
            if number <= self.sequences.get(run, 0):
                return False
            self.sequences[run] = number
        self.pings += 1
        cost = prompt_cache.amount(row.get("cost_usd"))
        if cost is None:
            self.unknown_pings += 1
        elif row.get("cost_source") == "reported":
            self.reported_usd += cost
        else:
            self.estimated_usd += cost
        discount = prompt_cache.amount(row.get("cache_discount_usd"))
        if discount is not None:
            self.cache_discount_usd += discount
            self.priced_hits += 1
        for key in COUNTERS:
            self.counts[key] += _tokens(row.get(key))
        return True

    @property
    def cost(self) -> float:
        return self.reported_usd + self.estimated_usd

    def public(self) -> dict[str, Any]:
        return {"pings": self.pings, "cost_usd": round(self.cost, 9) if self.pings > self.unknown_pings else None,
                "reported_usd": round(self.reported_usd, 9), "estimated_usd": round(self.estimated_usd, 9),
                "unknown_pings": self.unknown_pings,
                "cache_discount_usd": round(self.cache_discount_usd, 9) if self.priced_hits else None, **self.counts}


def read_ledger(path: Path) -> Ledger:
    ledger = Ledger()
    try:
        with path.open(encoding="utf-8", errors="replace") as journal:
            for line in journal:
                if '"keepalive"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("kind") == "keepalive":
                    ledger.add(row)
    except OSError:
        pass
    return ledger


def _tokens(value: Any) -> int:
    return value if type(value) is int and 0 <= value < 2**53 else 0


def context_tokens(response: dict[str, Any]) -> int:
    usage = response.get("usage")
    return _tokens(usage.get("input_tokens")) if isinstance(usage, dict) else 0


@dataclass
class Prefix:
    policy: Policy
    request: keepalive_request.Request | None
    mode: str
    renewed_at: float
    tokens: int
    model: str
    turn: int
    prices: dict[str, Any]
    reason: str | None = None
    completed_turn: str | None = None
    idle_until: float | None = None
    pending: bool = False
    forecast: float | None = None
    ledger: Ledger = field(default_factory=Ledger)

    def rates(self, tokens: int) -> Rates | None:
        above = self.prices.get("long_above", 272_000)
        if type(above) is not int or above < 0:
            above = 272_000
        return Rates.parse(self.prices["long"] if self.prices.get("long") and tokens > above else self.prices)

    def limit(self) -> float | None:
        rates = self.rates(self.tokens)
        if rates is None:
            return None
        return self.policy.options.idle_cost_ratio * self.tokens * max(0., rates.input - rates.cached_input)

    def expected_cost(self) -> float | None:
        if self.forecast is not None or self.request is None:
            return self.forecast
        tail = self.request.tail_tokens
        rates = self.rates(self.tokens + tail)
        if rates is None:
            return None
        return rates.cost(self.tokens + tail, self.tokens, 0, self.request.cap)


@dataclass
class Run:
    prefix: Prefix
    generation: int
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    stop: threading.Event = field(default_factory=threading.Event)
    transport: keepalive_request.Transport | None = None
    next_at: float | None = None
    dispatched: bool = False
    credential_changed: bool = False
    ping: int = 0


class Manager:
    def __init__(self, journal: Path, record: Callable[..., None], publish: Callable[[], None], *,
                 clock: Any = None, transport: type[keepalive_request.Transport] = keepalive_request.Transport):
        self.clock = clock if clock is not None else Clock()
        self.transport = transport
        self.record, self.publish = record, publish
        self.ledger = read_ledger(journal)
        self.lock = threading.Lock()
        self.generation = 0
        self.closed = False
        self.prefix: Prefix | None = None
        self.run: Run | None = None
        self.idle_current: Callable[[], bool] = lambda: True

    def _stop(self) -> None:
        run, self.run = self.run, None
        if run is not None:
            run.stop.set()
            if run.transport is not None:
                run.transport.abort()

    def invalidate(self) -> int:
        with self.lock:
            changed = self.prefix is not None
            self._stop()
            self.prefix = None
            self.generation += 1
            generation = self.generation
        if changed:
            self.publish()
        return generation

    def close(self) -> None:
        with self.lock:
            self.closed = True
        self.invalidate()

    def retain(self, generation: int, prefix: Prefix) -> None:
        with self.lock:
            if not self.closed and generation == self.generation:
                self.prefix = prefix

    def sync_ledger(self, rows: list[dict[str, Any]]) -> bool:
        changed = False
        with self.lock:
            for row in rows:
                if row.get("kind") == "keepalive":
                    changed = self.ledger.add(row) or changed
        return changed

    def complete(self, turn: str) -> None:
        with self.lock:
            if self.prefix is not None and self.prefix.mode == "idle":
                self.prefix.completed_turn = turn

    def _ineligible(self, prefix: Prefix, at: float) -> str | None:
        if prefix.reason:
            return prefix.reason
        expires = prefix.renewed_at + prefix.policy.ttl - prefix.policy.latency
        if prefix.idle_until is not None and prefix.idle_until <= min(at, expires):
            return "duration_limit"
        if at >= expires:
            return "expired"
        if prefix.mode == "tools":
            return None
        if prefix.ledger.pings >= prefix.policy.options.idle_max_pings:
            return "ping_limit"
        limit, forecast = prefix.limit(), prefix.expected_cost()
        if limit is not None and (prefix.ledger.cost >= limit
                                  or (forecast is not None and prefix.ledger.cost + forecast > limit)):
            return "cost_limit"
        return None

    @staticmethod
    def _due(prefix: Prefix) -> float:
        return prefix.renewed_at + prefix.policy.interval

    def _start(self, prefix: Prefix) -> Run | None:
        run = self.run = Run(prefix, self.generation, next_at=max(self.clock.monotonic(), self._due(prefix)))
        try:
            threading.Thread(target=self._work, args=(run,), name="freehand-keepalive", daemon=True).start()
        except RuntimeError:
            self._scheduler_failed(run)
            return None
        return run

    def _scheduler_failed(self, run: Run) -> None:
        run.prefix.reason = "scheduler_unavailable"
        run.prefix.request = None
        run.prefix.pending = False
        self._stop()

    def start_tools(self) -> Run | None:
        with self.lock:
            prefix = self.prefix
            if (prefix is None or prefix.mode != "tools" or prefix.pending or self.run is not None
                    or self._ineligible(prefix, self.clock.monotonic())):
                return None
            return self._start(prefix)

    def stop_tools(self, run: Run | None) -> None:
        if run is None:
            return
        with self.lock:
            if self.run is not run:
                return
            self._stop()
        self.publish()

    def idle(self, turn: str, *, stop: bool = False) -> None:
        with self.lock:
            prefix = self.prefix
            if prefix is None or not turn or turn != prefix.completed_turn:
                raise ValueError("stale_turn")
            if stop:
                self._stop()
            elif self.run is None:
                at = self.clock.monotonic()
                if prefix.pending:
                    raise ValueError("settling")
                reason = self._ineligible(prefix, at)
                if reason:
                    raise ValueError(reason)
                duration = prefix.policy.options.idle_max_duration_s
                if duration is not None and prefix.idle_until is None:
                    prefix.idle_until = at + duration
                if self._start(prefix) is None:
                    raise ValueError("scheduler_unavailable")
        self.publish()

    def expire(self) -> None:
        with self.lock:
            prefix = self.prefix
            if (prefix is not None and self.run is None and prefix.mode == "idle" and prefix.request is not None
                    and self.clock.monotonic() >= prefix.renewed_at + prefix.policy.ttl):
                prefix.request = None
                prefix.reason = prefix.reason or "expired"
            else:
                return
        self.publish()

    def state(self) -> dict[str, Any]:
        with self.lock:
            prefix, run, at = self.prefix, self.run, self.clock.monotonic()
            state: dict[str, Any] = {"active": False, "eligible": False, "totals": self.ledger.public()}
            if prefix is None or (prefix.mode == "idle" and prefix.completed_turn is None):
                return state
            reason = None if run else self._ineligible(prefix, at)
            expires = max(0., prefix.renewed_at + prefix.policy.ttl - at)
            next_at = run.next_at if run else None
            if next_at is not None and prefix.idle_until is not None and next_at >= prefix.idle_until:
                next_at = None
            return {**state, **prefix.ledger.public(), "mode": prefix.mode, "turn": prefix.completed_turn,
                    "active": run is not None, "eligible": not reason and not prefix.pending and prefix.mode == "idle",
                    "in_flight": run is not None and run.next_at is None,
                    "reason": reason, "expires_in_s": expires,
                    "start_window_s": max(0., expires - prefix.policy.latency),
                    "next_in_s": max(0., next_at - at) if next_at is not None else None,
                    "auto_stop_in_s": max(0., prefix.idle_until - at) if prefix.idle_until is not None else None,
                    "budget_usd": prefix.limit() if prefix.mode == "idle" else None}

    def _owns(self, run: Run) -> bool:
        return self.run is run and run.generation == self.generation and not run.stop.is_set()

    def _dispatch(self, run: Run, request: keepalive_request.Request, may_bill: bool) -> None:
        prefix = run.prefix
        if run.stop.is_set():
            raise providers.StreamInterrupted("keep-alive cancelled")
        if prefix.mode == "idle" and not self.idle_current():
            raise providers.StreamInterrupted("the session changed")
        # * The first billable write can follow a blocked connect. Resolve the exact binding before marking dispatch.
        key_changed = (may_bill and not run.dispatched and request.auth == "api_key"
                       and providers.api_key(request.api_key_env) != request.token)
        with self.lock:
            if not self._owns(run):
                raise providers.StreamInterrupted("keep-alive cancelled")
            at = self.clock.monotonic()
            if at >= prefix.renewed_at + prefix.policy.ttl - prefix.policy.latency:
                raise providers.StreamInterrupted("the cache expired")
            if prefix.idle_until is not None and at >= prefix.idle_until:
                raise providers.StreamInterrupted("the idle limit expired")
            if key_changed:
                run.credential_changed = True
                raise providers.StreamInterrupted("keep-alive API key changed")
            run.dispatched |= may_bill

    def _deadline(self, run: Run, deadline: float) -> None:
        while not run.stop.is_set():
            left = deadline - self.clock.monotonic()
            if left <= 0:
                with self.lock:
                    if not self._owns(run):
                        return
                    run.prefix.reason = "duration_limit"
                    run.prefix.request = None
                    self._stop()
                self.publish()
                return
            self.clock.wait(run.stop, min(left, 3600))

    def _work(self, run: Run) -> None:
        prefix = run.prefix
        request = prefix.request
        if request is None:
            return
        deadline_started = False
        while not run.stop.is_set():
            with self.lock:
                if not self._owns(run):
                    return
                at = self.clock.monotonic()
                reason = self._ineligible(prefix, at)
                delay = self._due(prefix) - at
                if prefix.idle_until is not None:
                    delay = min(delay, prefix.idle_until - at)
                if reason:
                    prefix.reason = reason
                    prefix.request = None
                    self._stop()
                elif delay <= 0:
                    prefix.pending = True
                    run.dispatched = False
                    run.ping += 1
                    run.next_at = None
                    timeout = min(300., prefix.renewed_at + prefix.policy.ttl - at)
                    if prefix.idle_until is not None:
                        timeout = min(timeout, prefix.idle_until - at)
                    run.transport = self.transport(request, run.stop,
                                                   lambda billed: self._dispatch(run, request, billed), timeout)
            if reason:
                self.publish()
                return
            if delay > 0:
                self.clock.wait(run.stop, min(delay, 3600))
                continue
            self.publish()
            if not deadline_started and prefix.idle_until is not None:
                try:
                    threading.Thread(target=self._deadline, args=(run, prefix.idle_until),
                                     name="freehand-keepalive-deadline", daemon=True).start()
                except RuntimeError:
                    with self.lock:
                        if self._owns(run):
                            self._scheduler_failed(run)
                        else:
                            prefix.pending = False
                    self.publish()
                    return
                deadline_started = True
            self._ping(run, request, at)

    def _ping(self, run: Run, request: keepalive_request.Request, started: float) -> None:
        response, error, status = {}, None, None
        transport = run.transport
        try:
            if transport is not None:
                response = transport.send(request)
        except Exception as exc:
            error = "credential_changed" if run.credential_changed else "transport_error"
            status = getattr(exc, "status", None)
        at = self.clock.monotonic()
        prefix = run.prefix
        reported = response.get("usage")
        usage = {**(transport.usage if transport is not None else {}),
                 **(reported if isinstance(reported, dict) else {})}
        details = usage.get("input_tokens_details")
        details = details if isinstance(details, dict) else {}
        inp = _tokens(usage.get("input_tokens"))
        cached = min(inp, _tokens(details.get("cached_tokens")))
        written = min(inp - cached, _tokens(details.get("cache_write_tokens")))
        out = _tokens(usage.get("output_tokens"))
        output_details = usage.get("output_tokens_details")
        reasoning = _tokens(output_details.get("reasoning_tokens")) if isinstance(output_details, dict) else 0
        rates = prefix.rates(inp)
        cost = prompt_cache.amount(usage.get("cost_usd"))
        if cost is None:
            cost = prompt_cache.amount(usage.get("cost"))
        source = "reported" if cost is not None else "unknown"
        if cost is None and rates is not None and inp:
            cost, source = rates.cost(inp, cached, written, out), "estimated"
        if error is None:
            incomplete = response.get("incomplete_details")
            end_reason = incomplete.get("reason") if isinstance(incomplete, dict) else None
            if not inp:
                error = "usage_unavailable"
            elif not cached:
                error = "cache_miss"
            elif out > request.cap:
                error = "output_cap_unsupported"
            elif response.get("refusal"):
                error = "refused"
            elif response.get("status") == "incomplete" and end_reason not in (
                    "length", "max_tokens", "max_output_tokens"):
                error = "incomplete"
        with self.lock:
            ours = self._owns(run)
            prefix.pending = False
            run.transport = None
            if not ours and error == "transport_error":
                error = "cancelled"
            row = {"turn": prefix.turn, "completed_turn": prefix.completed_turn, "run_id": run.id,
                   "ping": run.ping, "mode": prefix.mode, "model": prefix.model,
                   "dispatched": run.dispatched, "reason": error,
                   "http_status": status, "input_tokens": inp, "cached_tokens": cached, "cache_write_tokens": written,
                   "output_tokens": out, "reasoning_tokens": reasoning, "cost_usd": cost, "cost_source": source,
                   "cache_discount_usd": (cached * max(0., rates.input - rates.cached_input)
                                          if rates and cached else None),
                   "latency_s": round(at - started, 3)}
            self.ledger.add(row)
            prefix.ledger.add(row)
            if (not ours and self.prefix is prefix and prefix.mode == "idle" and prefix.reason is None
                    and run.dispatched and cost is None and prefix.limit() is not None):
                prefix.reason = "usage_unavailable"
                prefix.request = None
            if ours:
                if prefix.idle_until is not None and at >= prefix.idle_until:
                    prefix.reason = "duration_limit"
                elif error:
                    prefix.reason = error
                else:
                    prefix.renewed_at = at
                    run.next_at = self._due(prefix)
                    if rates is not None:
                        predicted = rates.cost(inp, cached, written, request.cap)
                        prefix.forecast = max(predicted, cost or 0.)
                    prefix.reason = self._ineligible(prefix, at)
                if prefix.reason:
                    prefix.request = None
                    self._stop()
        if run.dispatched or ours:
            try:
                self.record("keepalive", **row)
            except OSError:
                pass
        self.publish()
