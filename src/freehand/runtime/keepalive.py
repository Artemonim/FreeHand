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
    from . import keepalive_request, prompt_cache, providers, routes
except ImportError:
    import keepalive_request
    import prompt_cache
    import providers
    import routes

MIN_INTERVAL_S = 30
MISS_COOLDOWN_S = 300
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
    cost_at_api_prices: bool = False
    offset: int = field(default=0, repr=False)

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
        else:
            self.cost_at_api_prices |= row.get("cost_at_api_prices") is True
            if row.get("cost_source") == "reported":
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
                "unknown_pings": self.unknown_pings, "cost_known": self.unknown_pings == 0,
                "cost_lower_bound": 0 < self.unknown_pings < self.pings,
                "cache_discount_usd": round(self.cache_discount_usd, 9) if self.priced_hits else None, **self.counts}

    def metadata(self) -> dict[str, Any]:
        """Keep ping usage separate from model usage, including when no ping has a price."""
        totals = self.public()
        fields = ("pings", "unknown_pings", "cost_usd", "cost_known", "cost_lower_bound", *COUNTERS)
        return {"keepalive_cost_at_api_prices": self.cost_at_api_prices,
                **{f"keepalive_{key}": totals[key] for key in fields}}


def read_ledger(path: Path, ledger: Ledger | None = None) -> Ledger:
    """Catch up across lease handoffs without rescanning the whole conversation at each save."""
    if ledger is None:
        ledger = Ledger()
    try:
        with path.open("rb") as journal:
            journal.seek(ledger.offset)
            for line in journal:
                if b'"keepalive"' in line or not line.endswith(b"\n"):
                    try:
                        row = json.loads(line.decode("utf-8", errors="replace"))
                    except (ValueError, RecursionError):
                        if not line.endswith(b"\n"):
                            break
                    else:
                        if isinstance(row, dict) and row.get("kind") == "keepalive":
                            ledger.add(row)
                ledger.offset += len(line)
    except OSError:
        # * The journal may not exist yet or may be temporarily unreadable. Keep the last confirmed snapshot.
        pass
    return ledger


def _projection(ledger: Ledger, saved: Any, unjournaled: dict[str, dict[str, Any]]) -> dict[str, Any]:
    missing = saved.get("keepalive_unjournaled") if isinstance(saved, dict) else None
    if isinstance(missing, list):
        for row in missing:
            if (isinstance(row, dict) and isinstance(row.get("run_id"), str)
                    and type(row.get("ping")) is int and ledger.add(row)):
                unjournaled[row["run_id"]] = row
    totals = ledger.metadata()
    if unjournaled:
        totals["keepalive_unjournaled"] = list(unjournaled.values())
    # * A missing or partial journal is not evidence that a previously saved charge disappeared.
    if isinstance(saved, dict):
        prior = prompt_cache.amount(saved.get("keepalive_cost_usd"))
        cost = totals["keepalive_cost_usd"]
        if (_tokens(saved.get("keepalive_pings")) > totals["keepalive_pings"]
                or prior is not None and (cost is None or cost < prior)):
            return {key: saved[key] for key in totals if key in saved}
    return totals


def report_snapshot(path: Path, saved: dict[str, Any], ledger: Ledger) -> dict[str, Any]:
    """Reconcile a fresh report ledger without a live manager or a session write."""
    return _projection(read_ledger(path, ledger), saved, {})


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
    pricing_override: bool = False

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


def _route(request: keepalive_request.Request) -> tuple[str, str]:
    # * A wire override can change the model without changing the profile or configured alias.
    return routes.normalized_api_base(request.url), str(request.body.get("model"))


class Manager:
    def __init__(self, journal: Path, record: Callable[..., None], publish: Callable[[], None], *,
                 clock: Any = None, transport: type[keepalive_request.Transport] = keepalive_request.Transport,
                 on_ledger: Callable[[], None] | None = None):
        self.clock = clock if clock is not None else Clock()
        self.transport = transport
        self.record, self.publish = record, publish
        self.journal, self.on_ledger = journal, on_ledger
        self.ledger = read_ledger(journal)
        self._unjournaled: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()
        self.generation = 0
        self.closed = False
        self.prefix: Prefix | None = None
        self.run: Run | None = None
        self.idle_current: Callable[[], bool] = lambda: True
        self._cooldowns: dict[tuple[str, str], float] = {}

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
                at = self.clock.monotonic()
                self._cooldowns = {key: end for key, end in self._cooldowns.items() if end > at}
                if prefix.request is not None and _route(prefix.request) in self._cooldowns:
                    prefix.reason = "cache_miss"
                    prefix.request = None
                self.prefix = prefix

    def snapshot(self, saved: Any) -> dict[str, Any]:
        with self.lock:
            read_ledger(self.journal, self.ledger)
            return _projection(self.ledger, saved, self._unjournaled)

    def sync_ledger(self, rows: list[dict[str, Any]], *, failed_run: Run | None = None) -> bool:
        pings = [row for row in rows if row.get("kind") == "keepalive" and row.get("dispatched") is True]
        if not pings:
            return False
        with self.lock:
            before = self.ledger.pings
            read_ledger(self.journal, self.ledger)
            for row in pings:
                # * Rows without a stable identity can only be consumed once by journal offset.
                if isinstance(row.get("run_id"), str) and type(row.get("ping")) is int:
                    if self.ledger.add(row) and failed_run is not None:
                        # * A later sequence in this run would mask the gap when replay reads the journal first.
                        if self._owns(failed_run):
                            self._stop()
                        keys = ("run_id", "ping", "dispatched", "cost_usd", "cost_source", "cost_at_api_prices",
                                "cache_discount_usd", *COUNTERS)
                        self._unjournaled[row["run_id"]] = {key: row[key] for key in keys}
            changed = self.ledger.pings != before
        if changed and self.on_ledger is not None:
            self.on_ledger()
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
            if self._cooldowns.get(_route(request), at) > at:
                raise providers.StreamInterrupted("keep-alive cache miss cooldown")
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
        miss = 4 * cached < inp
        written = min(inp - cached, _tokens(details.get("cache_write_tokens")))
        out = _tokens(usage.get("output_tokens"))
        output_details = usage.get("output_tokens_details")
        reasoning = _tokens(output_details.get("reasoning_tokens")) if isinstance(output_details, dict) else 0
        rates = prefix.rates(inp)
        cost = providers.reported_cost(usage)
        source = "reported" if cost is not None else "unknown"
        if rates is not None and inp and (cost is None or prefix.pricing_override):
            cost, source = rates.cost(inp, cached, written, out), "estimated"
        if error is None:
            incomplete = response.get("incomplete_details")
            end_reason = incomplete.get("reason") if isinstance(incomplete, dict) else None
            if not inp:
                error = "usage_unavailable"
            elif miss:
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
            if run.dispatched and miss and (error == "cache_miss" or "cached_tokens" in details):
                key = _route(request)
                self._cooldowns[key] = max(at + MISS_COOLDOWN_S, self._cooldowns.get(key, at))
                # * A late billed response can outlive invalidate() and find another prefix already armed.
                current = self.prefix
                if not ours and current and current.request is not None and _route(current.request) == key:
                    current.reason = "cache_miss"
                    current.request = None
                    self._stop()
            row = {"turn": prefix.turn, "completed_turn": prefix.completed_turn, "run_id": run.id,
                   "ping": run.ping, "mode": prefix.mode, "model": prefix.model,
                   "dispatched": run.dispatched, "reason": error,
                   "http_status": status, "input_tokens": inp, "cached_tokens": cached, "cache_write_tokens": written,
                   "output_tokens": out, "reasoning_tokens": reasoning, "cost_usd": cost, "cost_source": source,
                   "cost_at_api_prices": providers.kimi_coding({"api_base": keepalive_request.chat_base(request.url)}),
                   "cache_discount_usd": (cached * max(0., rates.input - rates.cached_input)
                                          if rates and cached else None),
                   "latency_s": round(at - started, 3)}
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
            failed_run = None
            try:
                self.record("keepalive", **row)
            except OSError:
                # * A failed close can leave a complete row. Check the journal before retaining a fallback.
                failed_run = run
            self.sync_ledger([{"kind": "keepalive", **row}], failed_run=failed_run)
        self.publish()
