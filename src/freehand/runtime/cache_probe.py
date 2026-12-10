"""Measure prompt-cache lifetimes with one queue of independently keyed prefixes."""
from __future__ import annotations

import itertools
import math
import statistics
import threading
import time
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Generator

try:
    from .prompt_cache import amount
except ImportError:
    from prompt_cache import amount

SANITY_DELAY_S = 12
START_SPACING_S = 2
REQUEST_SPACING_S = 1.5
MAX_START_S = 86400
MAX_TTL_S = 2**53 - 1
WARM_CAP = 16

# * Complete paragraphs keep the synthetic prefix readable. Chapter numbers vary the repeated sections.
PASSAGES = (
    "The harbor survey began at dawn, when the water was still enough to read the iron marks on the quay. "
    "Two crew members rowed along the stone wall while a third recorded the depth beside each painted rung. "
    "They stopped at the round bend to compare the new measurements with the chart left by the winter crew.",
    "At the old mill, the team found a second ledger wrapped in brown paper. Its margins described which gates "
    "had opened during heavy rain and which paths turned to mud. The crew copied those notes before climbing "
    "the hill, where a broad meadow gave them a view of both channels and the road to the station.",
    "By midday the wind had risen. The crew moved the instrument into the lee of the brick storehouse, tightened "
    "its loose bracket, and repeated the reading. The new marks matched the earlier survey closely enough that "
    "they could use the bank as a reference point for the next reach of the river.",
    "The evening report included a small map and a plain account of the day's work. It marked the places where "
    "the crew had measured twice, the parts hidden by reeds, and the stretches that would have to wait for low "
    "water. A clean copy stayed at the harbor office for the people taking the boat out the following morning.",
)


class Clock:
    monotonic = staticmethod(time.monotonic)

    def wait(self, stop: threading.Event, seconds: float) -> bool:
        return stop.wait(seconds)

    def timestamp(self) -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Options:
    instances: int = 3
    start_s: int = 600
    precision_s: int = 30
    prefix_tokens: int = 4800
    max_attempts: int = 24
    budget_usd: float | None = None

    @classmethod
    def parse(cls, data: Any) -> Options:
        limits = {"instances": (1, 12), "start_s": (1, MAX_START_S), "precision_s": (15, 60),
                  "prefix_tokens": (1024, 32000), "max_attempts": (1, 100)}
        if not isinstance(data, dict) or data.keys() - {*limits, "budget_usd"}:
            raise ValueError("Invalid probe parameters.")
        for name, (lo, hi) in limits.items():
            if name in data and (type(data[name]) is not int or not lo <= data[name] <= hi):
                raise ValueError(f"{name} must be an integer between {lo} and {hi}.")
        if data.get("precision_s", cls.precision_s) not in (15, 30, 60):
            raise ValueError("precision_s must be 15, 30 or 60.")
        budget = data.get("budget_usd")
        if budget is not None and (amount(budget) is None or not 0 < budget <= 100_000):
            raise ValueError("budget_usd must be a positive finite amount up to 100000.")
        return cls(**data)


def prefix_body(target: int) -> str:
    chapters: list[str] = []
    words = 0
    for number, passage in enumerate(itertools.cycle(PASSAGES), 1):
        chapter = f"Survey section {number:04d}\n{passage}"
        chapters.append(chapter)
        words += len(chapter.split())
        if words >= target / 1.27:
            break
    return "\n\n".join(chapters)


@dataclass(frozen=True)
class Rates:
    input: float
    cached_input: float
    cache_write: float
    output: float
    request: float = 0.

    @classmethod
    def parse(cls, raw: Any) -> Rates | None:
        if not isinstance(raw, dict):
            return None
        values = [amount(raw.get(key, raw.get("input"))) for key in ("input", "cached_input", "cache_write")]
        output = amount(raw.get("output"))
        if any(value is None or value > 2**53 - 1 for value in (*values, output)):
            return None
        return cls(*values, output)

    def bound(self, input_tokens: int, output_tokens: int) -> float:
        return (self.request + input_tokens * max(self.input, self.cached_input, self.cache_write)
                + output_tokens * self.output)

    def cost(self, inp: int, cached: int, written: int, out: int) -> float:
        return (self.request + (inp - cached - written) * self.input + cached * self.cached_input
                + written * self.cache_write + out * self.output)


@dataclass(frozen=True)
class Route:
    id: str
    profile_key: str
    model: str
    label: str
    config: dict[str, Any] = field(repr=False)
    effort: str | None = None
    reduced_effort: str | None = None
    rates: Rates | None = None
    long_rates: Rates | None = None
    long_above: int = 272000
    limitation: str | None = None
    rate_source: str = "list_rates"

    def bound(self, input_tokens: int, cap: int) -> float | None:
        if not self.rates or self.limitation:
            return None
        usual = self.rates.bound(input_tokens, cap)
        if self.long_rates and input_tokens > self.long_above:
            return max(usual, self.long_rates.bound(input_tokens, cap))
        return usual

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "profile_key": self.profile_key, "model": self.model, "label": self.label,
                "limitation": self.limitation}


@dataclass(frozen=True)
class Step:
    phase: str
    delay_s: float = 0
    cap: int = WARM_CAP
    effort: str | None = None
    epoch: int = 0


@dataclass(frozen=True)
class Request:
    instance_id: str
    prefix: str
    phase: str
    max_output_tokens: int
    effort: str | None


@dataclass(frozen=True)
class Reply:
    sent_at: float | None
    usage: dict[str, Any] | None = None
    ttft_s: float | None = None
    http_status: int | None = None
    error: str | None = None


def input_bound(body: str) -> int:
    # * ASCII bytes bound the text's byte-based tokenization. Reserve room for the UUID, instructions and framing.
    return len(body.encode("ascii")) + 256


def estimate(routes: list[Route], options: Options) -> list[dict[str, Any]]:
    tokens = input_bound(prefix_body(options.prefix_tokens))
    attempts = options.instances * options.max_attempts
    rows = []
    for route in routes:
        price = route.bound(tokens, WARM_CAP)
        rows.append({**route.public(), "input_tokens_bound": None if route.limitation else tokens,
                     "max_output_tokens": None if route.limitation else WARM_CAP,
                     "max_requests": 0 if route.limitation else attempts, "per_request_usd": price,
                     "worst_case_usd": None if price is None else price * attempts,
                     "source": "unknown" if price is None else route.rate_source})
    return rows


def _count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def usage_counts(usage: dict[str, Any]) -> tuple[int, int, int, int] | None:
    details = usage.get("input_tokens_details")
    details = details if isinstance(details, dict) else {}
    inp, out = _count(usage.get("input_tokens")), _count(usage.get("output_tokens"))
    cached, written = _count(details.get("cached_tokens", 0)), _count(details.get("cache_write_tokens", 0))
    if inp is None or inp == 0 or out is None or cached is None or written is None or cached + written > inp:
        return None
    return inp, cached, written, out


@dataclass(frozen=True)
class Observation:
    gap_s: float | None
    latency_s: float | None
    sent_at: float | None
    ended_at: float
    cached_tokens: int | None
    http_status: int | None
    error: str | None


@dataclass
class Instance:
    route: Route
    number: int
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    status: str = "queued"
    phase: str = "warm"
    attempts: int = 0
    lo: float | None = None
    hi: float | None = None
    sliding: bool | None = None
    cap: int | None = None
    effort: str | None = None
    ended_at: float | None = None
    due_at: float | None = None
    logs: list[dict[str, Any]] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        latency = [row["latency_s"] for row in self.logs if row["latency_s"] is not None
                   and row["cached_tokens"] is not None]
        ttft = [row["ttft_s"] for row in self.logs if row["ttft_s"] is not None]
        return {"id": self.id, "number": self.number, "status": self.status, "attempts": self.attempts,
                "min_ttl_s": math.floor(self.lo) if self.lo and self.lo >= 1 else None,
                "max_ttl_s": math.ceil(self.hi) if self.hi else None, "sliding": self.sliding,
                "keepalive_max_tokens": self.cap, "keepalive_effort": self.effort,
                "avg_latency_s": round(sum(latency) / len(latency), 3) if latency else None,
                "avg_ttft_s": round(sum(ttft) / len(ttft), 3) if ttft else None}


class Job:
    def __init__(self, routes: list[Route], options: Options, clock: Clock,
                 send: Callable[[Route, Request, threading.Event], Reply]) -> None:
        self.id = str(uuid.uuid4())
        self.routes, self.options, self.clock, self.send = routes, options, clock, send
        self.start_at = clock.timestamp()
        self.ended_at: str | None = None
        self.body = prefix_body(options.prefix_tokens)
        self.input_tokens = input_bound(self.body)
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.status = "running"
        self.instances = {route.id: [Instance(route, n + 1) for n in range(options.instances)] for route in routes}
        self.costs = {route.id: {"reported_usd": 0., "estimated_usd": 0., "unknown_requests": 0,
                                "budget_used_usd": 0.} for route in routes}
        self.profiles: dict[str, dict[str, Any]] = {}

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            now = self.clock.monotonic()
            return {"id": self.id, "status": self.status, "options": vars(self.options).copy(),
                    "started_at": self.start_at, "ended_at": self.ended_at,
                    "spend": self._spend(),
                    "models": [{**route.public(), **self.costs[route.id], "status": self._model_status(route),
                                "instances": [{**item.summary(), "phase": item.phase, "lo": item.lo, "hi": item.hi,
                                               "wait_s": max(0, item.due_at - now) if item.due_at is not None else None,
                                               "logs": deepcopy(item.logs)} for item in self.instances[route.id]]}
                               for route in self.routes],
                    "profiles": deepcopy(self.profiles)}

    def _spend(self) -> dict[str, float]:
        keys = ("reported_usd", "estimated_usd", "unknown_requests", "budget_used_usd")
        return {key: sum(row[key] for row in self.costs.values()) for key in keys}

    def _model_status(self, route: Route) -> str:
        states = {item.status for item in self.instances[route.id]}
        if len(states) == 1:
            return next(iter(states))
        return next((status for status in ("running", "queued", "no_cache", "error", "budget_stop", "cancelled")
                     if status in states), "complete")

    def cancel(self) -> None:
        with self.lock:
            if self.status == "running":
                self.stop.set()
                self.status = "cancelling"

    def _trial(self, item: Instance) -> Generator[Step, Observation, str]:
        route = item.route
        effort, epoch = route.effort, 0
        first = yield Step("warm", effort=effort)
        if first.error:
            return "error"
        sanity = yield Step("sanity", SANITY_DELAY_S, effort=effort)
        if sanity.error:
            return "error"
        if sanity.cached_tokens == 0:
            return "no_cache"

        tiny = yield Step("output_cap", cap=1, effort=effort)
        cap = 1
        if tiny.http_status == 400 or (not tiny.error and tiny.cached_tokens == 0):
            tiny = yield Step("output_fallback", effort=effort)
            cap = WARM_CAP
        if tiny.error:
            return "error"
        if not tiny.cached_tokens:
            return "inconclusive"
        item.cap, item.effort = cap, "same"
        item.lo = sanity.gap_s

        if route.reduced_effort is not None:
            reduced = yield Step("effort", cap=cap, effort=route.reduced_effort)
            if reduced.error and reduced.http_status != 400:
                return "error"
            if not reduced.error and reduced.cached_tokens:
                item.effort = "none" if route.reduced_effort == "none" else "minimal"

        # * Preserve a hot prefix on a hit. A miss after earlier hits may reflect fixed age, so
        # * audit that point again from a known fresh write before treating the gap as an upper bound.
        point = self.options.start_s
        fresh = False
        while True:
            sample = yield Step("search", point, cap, effort, epoch)
            if sample.error or sample.gap_s is None or sample.sent_at is None:
                return "error"
            if sample.cached_tokens:
                item.lo = max(item.lo or 0., sample.gap_s)
                if item.hi is not None and item.lo >= item.hi:
                    item.hi = None
            elif fresh:
                item.hi = min(item.hi or math.inf, sample.gap_s) if sample.gap_s > (item.lo or 0.) else None
            else:
                epoch += 1
                warm = yield Step("rewarm", effort=effort, epoch=epoch)
                if warm.error:
                    return "error"
                fresh = True
                continue

            lo, hi = item.lo, item.hi
            if lo is not None and hi is not None and hi - lo <= min(2 * self.options.precision_s, .2 * lo):
                break
            if hi is not None:
                point = ((lo or 0.) + hi) / 2
                if point < REQUEST_SPACING_S or (lo is not None and hi - lo <= .01):
                    return "inconclusive"
            else:
                if point >= MAX_TTL_S:
                    return "lower_bound"
                point = min(MAX_TTL_S, 2 * max(point, lo or 0.))
            fresh = False
            if not sample.cached_tokens:
                epoch += 1
                warm = yield Step("rewarm", effort=effort, epoch=epoch)
                if warm.error:
                    return "error"
                fresh = True

        target = .6 * (lo + hi) / 2
        # * Each retry starts with a new write and yields counted requests to the same queue.
        while True:
            epoch += 1
            warm = yield Step("sliding_warm", effort=effort, epoch=epoch)
            if warm.error:
                return "error"
            if warm.cached_tokens:
                continue
            hit = yield Step("sliding_first", target, cap, effort, epoch)
            if hit.error:
                return "error"
            item.logs[-1]["age_s"] = hit.sent_at - warm.ended_at
            if not hit.cached_tokens or hit.gap_s > lo:
                continue
            again = yield Step("sliding_second", target, cap, effort, epoch)
            if again.error:
                return "error"
            age = again.sent_at - warm.ended_at
            item.logs[-1]["age_s"] = age
            if again.gap_s > lo or age <= hi:
                continue
            # * A long first reply can outlast a renewal that starts when that request is sent.
            if not again.cached_tokens and again.sent_at - hit.sent_at > lo:
                continue
            item.sliding = bool(again.cached_tokens)
            return "complete"

    def _account(self, route: Route, step: Step, reply: Reply, counts: tuple[int, int, int, int] | None) -> None:
        if reply.sent_at is None:
            return
        row = self.costs[route.id]
        usage = reply.usage or {}
        reported = amount(usage.get("cost_usd"))
        if reported is not None and reported > 2**53 - 1:
            reported = None
        rated = None
        if counts:
            rate = route.long_rates if route.long_rates and counts[0] > route.long_above else route.rates
            if rate:
                rated = rate.cost(*counts)
        if reported is not None:
            row["reported_usd"] += reported
        elif rated is not None:
            row["estimated_usd"] += rated
        else:
            row["unknown_requests"] += 1
        # * A response without spend or usage can still be billed. Reserve its whole request estimate.
        debit = max(reported or 0., rated or 0.)
        if rated is None:
            debit = max(debit, route.bound(self.input_tokens, step.cap) or 0.)
        row["budget_used_usd"] += debit

    def _request(self, item: Instance, step: Step) -> Observation:
        prefix = f"Probe-ID: {item.id}\nEpoch: {step.epoch:04d}\n\n{self.body}"
        request = Request(item.id, prefix, step.phase, step.cap, step.effort)
        sent = self.clock.monotonic()
        try:
            reply = self.send(item.route, request, self.stop)
        except Exception:
            # ! A transport exception may follow a billed request. Never expose provider payloads or credentials.
            reply = Reply(sent, error="transport")
        end = self.clock.monotonic()
        gap = None if item.ended_at is None or reply.sent_at is None else max(0., reply.sent_at - item.ended_at)
        latency = None if reply.sent_at is None else max(0., end - reply.sent_at)
        counts = usage_counts(reply.usage or {})
        error = reply.error or ("http" if reply.http_status else None)
        if error is None:
            if reply.sent_at is None:
                error = "transport"
            elif counts is None:
                error = "usage_unavailable"
            elif counts[0] > self.input_tokens or counts[3] > step.cap:
                error = "token_bound_exceeded"
        if self.options.budget_usd is not None:
            reported = amount((reply.usage or {}).get("cost_usd"))
            bound = item.route.bound(self.input_tokens, step.cap)
            if reported is not None and bound is not None and reported > bound:
                error = "cost_bound_exceeded"
        with self.lock:
            self._account(item.route, step, reply, counts)
            item.ended_at = end
            cached = counts[1] if counts else None
            item.logs.append({"phase": step.phase, "epoch": step.epoch, "output_cap": step.cap, "effort": step.effort,
                              "gap_s": gap, "latency_s": latency, "ttft_s": reply.ttft_s, "cached_tokens": cached,
                              "http_status": reply.http_status, "error": error})
        return Observation(gap, latency, reply.sent_at, end, cached, reply.http_status, error)

    def run(self) -> None:
        queue: list[tuple[float, int, Instance, Step, Generator]] = []
        order = itertools.count()
        last_end = -math.inf
        blocked: set[str] = set()

        def enqueue(item: Instance, plan: Generator, step: Step) -> None:
            due = (item.ended_at if item.ended_at is not None else self.clock.monotonic()) + step.delay_s
            item.phase, item.due_at = step.phase, due
            queue.append((due, next(order), item, step, plan))

        def start(item: Instance) -> None:
            plan = self._trial(item)
            enqueue(item, plan, next(plan))

        status = "complete"
        try:
            with self.lock:
                for number in range(self.options.instances):
                    for route in self.routes:
                        item = self.instances[route.id][number]
                        if route.limitation:
                            item.status = "unsupported"
                        else:
                            start(item)
            while queue and not self.stop.is_set():
                now = self.clock.monotonic()

                def ready(entry: tuple) -> tuple[float, int, float, int]:
                    due, order, _, step, _ = entry
                    spacing = START_SPACING_S if step.phase == "warm" else REQUEST_SPACING_S
                    priority = {"sanity": 0, "warm": 2}.get(step.phase, 1)
                    return max(now, due, last_end + spacing), priority, due, order

                selected = min(queue, key=ready)
                when = ready(selected)[0]
                queue.remove(selected)
                _, _, item, step, plan = selected
                if item.route.id in blocked:
                    continue
                with self.lock:
                    item.due_at = when
                    if item.attempts >= self.options.max_attempts:
                        item.status, item.due_at = "attempt_limit", None
                        continue
                while (remaining := when - self.clock.monotonic()) > 0:
                    if self.clock.wait(self.stop, min(remaining, threading.TIMEOUT_MAX)):
                        break
                with self.lock:
                    if self.stop.is_set():
                        break
                    budget = self.options.budget_usd
                    if budget is not None:
                        bound = item.route.bound(self.input_tokens, step.cap)
                        used = self._spend()["budget_used_usd"]
                        if bound is None or used + bound > budget:
                            status = "budget_stop"
                            break
                    item.status, item.due_at = "running", None
                    item.attempts += 1
                result = self._request(item, step)
                last_end = result.ended_at
                with self.lock:
                    if self.stop.is_set():
                        break
                    rid = item.route.id
                    if result.error == "cost_bound_exceeded":
                        status = "budget_stop"
                        break
                    if result.error == "token_bound_exceeded":
                        blocked.add(rid)
                        for sibling in self.instances[rid]:
                            if sibling.status in ("queued", "running"):
                                sibling.status, sibling.due_at = "error", None
                        continue
                    try:
                        enqueue(item, plan, plan.send(result))
                    except StopIteration as done:
                        item.status = done.value
                        if item.status == "no_cache":
                            blocked.add(rid)
                            for sibling in self.instances[rid]:
                                if sibling.status in ("queued", "running"):
                                    sibling.status, sibling.due_at = "no_cache", None
        except Exception:
            status = "error"
        finally:
            with self.lock:
                if self.stop.is_set():
                    status = "cancelled"
                self.status = status
                self.ended_at = self.clock.timestamp()
                for route in self.routes:
                    items = self.instances[route.id]
                    for item in items:
                        if item.status in ("queued", "running"):
                            item.status = "inconclusive" if status == "complete" else status
                            item.due_at = None
                    profile = self._profile(items)
                    if profile:
                        self.profiles[route.profile_key] = profile

    def _profile(self, items: list[Instance]) -> dict[str, Any] | None:
        summary = [item.summary() for item in items]
        valid = [row for row in summary if row["min_ttl_s"] is not None]
        if not valid or any(row["status"] == "no_cache" for row in summary):
            return None
        bracketed = [row for row in valid if row["max_ttl_s"] is not None]
        lo = min(row["min_ttl_s"] for row in bracketed or valid)
        hi = max((row["max_ttl_s"] for row in bracketed), default=None)
        sliding = False if any(row["sliding"] is False for row in valid) else (
            True if all(row["sliding"] is True for row in summary) else None)
        efforts = {row["keepalive_effort"] for row in valid}
        caps = [row["keepalive_max_tokens"] for row in valid]
        latencies = [row["latency_s"] for item in items for row in item.logs if row["latency_s"] is not None
                     and row["cached_tokens"] is not None]
        measured = int(statistics.median(
            (row["min_ttl_s"] + row["max_ttl_s"]) / 2 for row in bracketed)) if bracketed else None
        return {"min_ttl_s": lo, "max_ttl_s": hi, "measured_ttl_s": measured,
                "sliding": sliding,
                "keepalive_max_tokens": max(caps) if all(caps) else None,
                "keepalive_effort": next(iter(efforts)) if len(efforts) == 1 else "same",
                "avg_latency_s": round(sum(latencies) / len(latencies), 3) if latencies else None,
                "measured_at": self.ended_at, "instances_summary": summary}
