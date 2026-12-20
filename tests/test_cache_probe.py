"""Prompt-cache profile identity and worst-case pricing through the real service API."""
from __future__ import annotations

import copy
import io
import json
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from fake_providers import FakeChat
from freehand import cache_service, session
from freehand.runtime import cache_probe, keepalive, prompt_cache, providers
import test_workbench as wb
from repl_driver import wait_until
from test_connections import add

client = wb.client

OPENAI = "https://api.openai.com/v1"
KIMI = "https://api.moonshot.ai/v1"
OPENROUTER = "https://openrouter.ai/api/v1"


def connection(client, name, provider, base, model, *, default=False, **changes):
    config = {"provider": provider, "api_base": base, "model": model,
              "auth": "api_key" if provider == providers.RESPONSES else "none", **changes}
    cid = add(client, name, config, default=default)
    status, data = wb.post(client, "connection", id=cid, operation="models", models=[model])
    assert status == 200, data
    return cid


def routes(client, cid):
    status, data = client.request("/api/prompt-cache/routes")
    assert status == 200, data
    group = next(group for group in data["connections"] if group["id"] == cid)
    return group["models"]


def activate(client, cid):
    status, data = wb.post(client, "connection", id=cid, operation="activate")
    assert status == 200, data
    return session.new_config(client.hub.cwd, interactive=True)


def estimate(client, route_id, **options):
    settings = {"instances": 1, "max_attempts": 7, "prefix_tokens": 1024, **options}
    status, data = client.request("/api/prompt-cache/estimate",
                                  {"route_ids": [route_id], "options": settings})
    assert status == 200, data
    return data["models"][0]


@contextmanager
def catalog_http(payload):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append(self.path)
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}/api.json", requests
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def test_openrouter_tier_manual_profiles_resolve_on_the_actual_session_route(client):
    expected = {}
    selected = {}
    for name, tier, ttl in [("unspecified", None, 120), ("default", "default", 180),
                            ("flex", "flex", 300), ("priority", "priority", 420)]:
        extra = {} if tier is None else {"service_tier": tier}
        cid = connection(client, name, providers.CHAT, OPENROUTER, "openai/gpt-6.1-sol",
                         api_key_env="OPENROUTER_API_KEY", request_extra=extra)
        route = routes(client, cid)[0]
        status, data = client.request("/api/prompt-cache/manual",
                                      {"route_id": route["id"], "manual_ttl_s": ttl})
        assert status == 200, data
        expected[name], selected[name] = ttl, (cid, route["profile_key"])

    assert len({key for _, key in selected.values()}) == len(selected)
    actual = {}
    for name, (cid, _) in selected.items():
        config = activate(client, cid)
        stored = session.read_settings()["prompt_cache"]
        actual[name] = prompt_cache.resolve_profile(stored, config).get("manual_ttl_s")
    assert actual == expected


def test_responses_service_tiers_have_independent_persistent_profiles(client):
    selected = {}
    for tier, ttl in [("default", 240), ("priority", 360)]:
        cid = connection(client, tier, providers.RESPONSES, OPENAI, "gpt-6.1-sol",
                         api_key_env="OPENAI_API_KEY", service_tier=tier)
        route = routes(client, cid)[0]
        status, data = client.request("/api/prompt-cache/manual",
                                      {"route_id": route["id"], "manual_ttl_s": ttl})
        assert status == 200, data
        selected[tier] = (cid, ttl)

    actual = {}
    for tier, (cid, _) in selected.items():
        config = activate(client, cid)
        stored = session.read_settings()["prompt_cache"]
        actual[tier] = prompt_cache.resolve_profile(stored, config).get("manual_ttl_s")
    assert actual == {tier: ttl for tier, (_, ttl) in selected.items()}


@pytest.mark.parametrize("provider,base,model,input_usd,write_usd,output_usd", [
    (providers.RESPONSES, OPENAI, "gpt-6.1-sol", 2.00, 2.50, 10.00),
    (providers.CHAT, KIMI, "kimi-k3", 2.00, 3.00, 10.00),
])
def test_incomplete_catalog_rates_do_not_hide_a_higher_builtin_cache_write(
        client, provider, base, model, input_usd, write_usd, output_usd):
    cid = connection(client, "official", provider, base, model, default=True)
    catalog = {"official": {"api": base, "models": {model: {"cost": {
        "input": input_usd, "cache_read": input_usd / 20, "output": output_usd,
    }}}}}
    with catalog_http(catalog) as (url, requests):
        assert session.sync_catalog(url) == 1
    assert requests == ["/api.json"]

    row = estimate(client, routes(client, cid)[0]["id"])
    expected = (row["input_tokens_bound"] * write_usd + row["max_output_tokens"] * output_usd) / 1_000_000
    assert row["per_request_usd"] == pytest.approx(expected)
    assert row["worst_case_usd"] == pytest.approx(expected * row["max_requests"])


def test_builtin_long_context_rates_apply_above_their_own_threshold(client, monkeypatch):
    # * The maximum probe prefix is below the default OpenAI threshold. Use a tariff with its own lower boundary.
    model = "gpt-test-long"
    monkeypatch.setitem(cache_service.PRICING, model, {
        "input": 0.10e-6, "cached_input": 0.01e-6, "cache_write": 0.125e-6, "output": 0.50e-6,
        "long": {"input": 0.50e-6, "cached_input": 0.05e-6, "cache_write": 0.625e-6, "output": 2.50e-6},
        "long_above": 100_000,
    })
    cid = connection(client, "openai", providers.RESPONSES, OPENAI, model, default=True)
    catalog = {"openai": {"api": OPENAI, "models": {model: {"cost": {
        "input": 0.10, "cache_read": 0.01, "output": 0.50,
    }}}}}
    with catalog_http(catalog) as (url, _):
        assert session.sync_catalog(url) == 1

    row = estimate(client, routes(client, cid)[0]["id"], prefix_tokens=32000)
    assert row["input_tokens_bound"] > 100_000
    expected = (row["input_tokens_bound"] * 0.625 + row["max_output_tokens"] * 2.50) / 1_000_000
    assert row["per_request_usd"] == pytest.approx(expected)
    assert row["worst_case_usd"] == pytest.approx(expected * row["max_requests"])


class VirtualClock:
    def __init__(self, paused=False):
        self.now = 0.0
        self.paused = paused
        self.condition = threading.Condition()
        self.waiting = threading.Event()

    def monotonic(self):
        with self.condition:
            return self.now

    def timestamp(self):
        return (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=self.monotonic())).isoformat()

    def advance(self, seconds):
        with self.condition:
            self.now += seconds
            self.condition.notify_all()

    def wait(self, stop, seconds):
        if not self.paused:
            self.advance(seconds)
            return stop.is_set()
        with self.condition:
            target = self.now + seconds
            self.waiting.set()
            self.condition.notify_all()
            while self.now < target and not stop.is_set():
                if not self.condition.wait(timeout=5):
                    raise AssertionError("virtual clock was not advanced or cancelled")
            return stop.is_set()


def probe_route(name, *, model=None, reduced_effort=None, config=None, rates=None):
    return cache_probe.Route(name, f"route:{name}", model or name, name,
                             config or {"provider": providers.CHAT, "api_base": "http://cache.test/v1",
                                        "model": model or name, "auth": "none"},
                             effort="high", reduced_effort=reduced_effort, rates=rates)


class CacheTransport:
    def __init__(self, clock, ttls, *, sliding=False, latency=7, no_cache=(), miss_once=(), fail_once=None,
                 delay_once=None):
        self.clock = clock
        self.ttls = ttls
        self.sliding = sliding
        self.latency = latency
        self.no_cache = set(no_cache)
        self.miss_once = set(miss_once)
        self.fail_once = fail_once
        self.delay_once = delay_once
        self.records = []
        self.numbers = {}
        self.expiry = {}
        self.missed = set()
        self.failed = False
        self.delayed = False

    def __call__(self, route, request, stop):
        pair = (route.id, request.instance_id)
        if pair not in self.numbers:
            self.numbers[pair] = sum(key[0] == route.id for key in self.numbers)
        number = self.numbers[pair]
        values = self.ttls[route.id]
        ttl = values[number] if isinstance(values, (list, tuple)) else values
        if self.delay_once and not self.delayed and (route.id, request.phase) == self.delay_once[:2]:
            self.clock.advance(self.delay_once[2])
            self.delayed = True
        sent = self.clock.monotonic()
        if self.fail_once == (route.id, request.phase) and not self.failed:
            self.failed = True
            self.clock.advance(self.latency)
            self.records.append({"route": route.id, "instance": request.instance_id, "phase": request.phase,
                                 "request": request, "sent": sent, "end": self.clock.monotonic(), "error": True})
            return cache_probe.Reply(sent, ttft_s=1, error="transport")

        epoch = int(request.prefix.split("Epoch: ", 1)[1].split("\n", 1)[0])
        key = (route.id, request.instance_id, epoch)
        expires = self.expiry.get(key)
        hit = expires is not None and sent < expires
        miss_key = (route.id, request.phase)
        if (route.id in self.no_cache and request.phase == "sanity") or (
                miss_key in self.miss_once and miss_key not in self.missed):
            hit = False
            self.missed.add(miss_key)
        cached, written = (1000, 0) if hit else (0, 1000)
        if hit and self.sliding:
            self.expiry[key] = sent + ttl
        self.clock.advance(self.latency)
        end = self.clock.monotonic()
        if not hit:
            self.expiry[key] = end + ttl
        usage = {"input_tokens": 1024, "input_tokens_details": {"cached_tokens": cached,
                                                                  "cache_write_tokens": written},
                 "output_tokens": 1}
        self.records.append({"route": route.id, "instance": request.instance_id, "phase": request.phase,
                             "request": request, "sent": sent, "end": end, "cached": cached, "error": False})
        return cache_probe.Reply(sent, usage, ttft_s=1)


def run_job(route, transport, clock, **changes):
    settings = {"instances": 1, "start_s": 60, "precision_s": 15, "prefix_tokens": 1024, "max_attempts": 40}
    settings.update(changes)
    job = cache_probe.Job([route], cache_probe.Options(**settings), clock, transport)
    job.run()
    return job


def test_independent_instances_share_pacing_but_keep_their_own_ttl_and_prefix():
    clock = VirtualClock()
    route = probe_route("independent")
    transport = CacheTransport(clock, {route.id: [180, 300, 420]}, sliding=True)
    job = run_job(route, transport, clock, instances=3)
    assert job.status == "complete"

    groups = {}
    for record in transport.records:
        groups.setdefault(record["instance"], []).append(record)
    assert len(groups) == 3
    bodies = []
    for instance, records in groups.items():
        assert records[0]["request"].prefix.splitlines()[0] == f"Probe-ID: {instance}"
        bodies.append(records[0]["request"].prefix.split("\n\n", 1)[1])
    assert bodies[0] == bodies[1] == bodies[2]
    assert len(bodies[0].split()) >= 800 and bodies[0].count("\n\n") > 10
    other = cache_probe.Job([route], job.options, clock, transport)
    assert other.body == job.body

    warm = [record for record in transport.records if record["phase"] == "warm"]
    assert [record["sent"] for record in warm] == sorted(record["sent"] for record in warm)
    assert all(b["sent"] - a["sent"] >= 2 for a, b in zip(warm, warm[1:]))
    assert all(b["sent"] - a["end"] >= 1.5 for a, b in zip(transport.records, transport.records[1:]))
    snapshot = job.snapshot()["models"][0]
    for records in groups.values():
        summary = next(row for row in snapshot["instances"] if row["id"] == records[0]["instance"])
        for previous, current, log in zip(records, records[1:], summary["logs"][1:]):
            assert log["phase"] == current["phase"]
            assert log["gap_s"] == current["sent"] - previous["end"]
        sanity = records[1]
        assert sanity["phase"] == "sanity"
        assert sanity["sent"] - records[0]["end"] >= 12

    summaries = {row["id"]: row for row in snapshot["instances"]}
    for (route_id, instance), number in transport.numbers.items():
        assert route_id == route.id
        ttl = [180, 300, 420][number]
        row = summaries[instance]
        assert row["status"] == "complete"
        assert row["min_ttl_s"] <= ttl <= row["max_ttl_s"]
        sanity = next(row for row in snapshot["instances"] if row["id"] == instance)
        log = next(row for row in sanity["logs"] if row["phase"] == "sanity")
        assert log["gap_s"] >= 12 and log["latency_s"] == 7 and log["ttft_s"] == 1
    assert job.profiles[route.profile_key]["sliding"] is True


@pytest.mark.parametrize("sliding", [False, True])
def test_fixed_and_sliding_ttl_are_distinguished_by_cumulative_age(sliding):
    clock = VirtualClock()
    route = probe_route("fixed" if not sliding else "sliding")
    transport = CacheTransport(clock, {route.id: 180}, sliding=sliding)
    job = run_job(route, transport, clock)
    instance = job.snapshot()["models"][0]["instances"][0]
    profile = job.profiles[route.profile_key]
    assert instance["status"] == "complete" and profile["sliding"] is sliding
    first = next(row for row in instance["logs"] if row["phase"] == "sliding_first")
    second = next(row for row in instance["logs"] if row["phase"] == "sliding_second")
    assert second["age_s"] > first["gap_s"] and second["age_s"] > instance["hi"]
    assert second["age_s"] == pytest.approx(first["gap_s"] + first["latency_s"] + second["gap_s"])
    assert bool(second["cached_tokens"]) is sliding


def test_a_delayed_first_sliding_miss_is_retried_before_classification():
    clock = VirtualClock()
    route = probe_route("retry-first")
    transport = CacheTransport(clock, {route.id: 180}, sliding=True, miss_once={(route.id, "sliding_first")})
    job = run_job(route, transport, clock)
    logs = job.snapshot()["models"][0]["instances"][0]["logs"]
    first = [row for row in logs if row["phase"] == "sliding_first"]
    assert len(first) == 2 and first[0]["cached_tokens"] == 0 and first[1]["cached_tokens"] > 0
    assert job.profiles[route.profile_key]["sliding"] is True


def test_an_invalid_sliding_pair_is_rebuilt_instead_of_setting_a_result():
    clock = VirtualClock()
    route = probe_route("retry-pair")
    transport = CacheTransport(clock, {route.id: 180}, sliding=True,
                               delay_once=(route.id, "sliding_second", 1000))
    job = run_job(route, transport, clock)
    instance = job.snapshot()["models"][0]["instances"][0]
    second = [row for row in instance["logs"] if row["phase"] == "sliding_second"]
    assert len(second) == 2 and second[0]["gap_s"] > instance["lo"]
    assert second[1]["gap_s"] <= instance["lo"]
    assert job.profiles[route.profile_key]["sliding"] is True


def test_early_miss_blocks_only_its_model_and_a_lower_bound_has_no_precise_ttl():
    clock = VirtualClock()
    bad, good = probe_route("bad"), probe_route("good")
    transport = CacheTransport(clock, {bad.id: 180, good.id: 180}, no_cache={bad.id})
    options = cache_probe.Options(instances=3, start_s=60, precision_s=15, prefix_tokens=1024, max_attempts=3)
    job = cache_probe.Job([bad, good], options, clock, transport)
    job.run()
    models = {row["id"]: row for row in job.snapshot()["models"]}
    assert all(item["status"] == "no_cache" for item in models[bad.id]["instances"])
    assert not any(row["phase"] not in ("warm", "sanity") for row in transport.records if row["route"] == bad.id)
    miss_end = next(row["end"] for row in transport.records if row["route"] == bad.id and row["phase"] == "sanity")
    assert not any(row["sent"] >= miss_end for row in transport.records if row["route"] == bad.id)
    assert len([row for row in transport.records if row["route"] == good.id]) == 9
    assert all(item["attempts"] == 3 for item in models[good.id]["instances"])
    profile = job.profiles[good.profile_key]
    assert profile["min_ttl_s"] == 12 and profile["max_ttl_s"] is None and profile["measured_ttl_s"] is None
    assert bad.profile_key not in job.profiles


def test_a_transient_error_does_not_discard_a_viable_sibling():
    clock = VirtualClock()
    route = probe_route("siblings")
    transport = CacheTransport(clock, {route.id: [180, 180]}, fail_once=(route.id, "sanity"))
    job = run_job(route, transport, clock, instances=2)
    rows = job.snapshot()["models"][0]["instances"]
    assert {row["status"] for row in rows} == {"error", "complete"}
    profile = job.profiles[route.profile_key]
    viable = next(row for row in rows if row["status"] == "complete")
    assert profile["min_ttl_s"] == viable["min_ttl_s"] and profile["max_ttl_s"] == viable["max_ttl_s"]


@pytest.mark.parametrize("effort_breaks", [False, True])
def test_real_http_length_usage_output_fallback_and_effort_compatibility(tmp_path, effort_breaks):
    clock = VirtualClock()

    def respond(body):
        if body.get("max_completion_tokens") == 1:
            return "error", 400, {"error": {"message": "one token is unsupported", "type": "invalid_request_error"}}
        return {"content": "received", "finish_reason": "length"}

    def usage(body):
        cached = 0 if effort_breaks and body.get("reasoning_effort") == "low" else 800
        return {"prompt_tokens": 1000, "completion_tokens": 1,
                "prompt_tokens_details": {"cached_tokens": cached}}

    srv = FakeChat([respond] * 5, usage=usage)
    service = cache_service.CacheService(tmp_path, clock=clock)
    route = probe_route("http", model="gpt-6.1-sol", reduced_effort="low",
                        config={"provider": providers.CHAT, "api_base": srv.url, "model": "gpt-6.1-sol",
                                "auth": "none", "api_key_env": None})
    try:
        job = run_job(route, service.send, clock, max_attempts=5)
    finally:
        service.close()
        srv.close()
    assert len(srv.requests) == 5
    assert [body.get("max_completion_tokens") for body in srv.requests] == [16, 16, 1, 16, 16]
    assert [body.get("reasoning_effort") for body in srv.requests] == ["high", "high", "high", "high", "low"]
    instance = job.snapshot()["models"][0]["instances"][0]
    fallback = next(row for row in instance["logs"] if row["phase"] == "output_fallback")
    assert fallback["cached_tokens"] == 800 and fallback["error"] is None and fallback["http_status"] is None
    profile = job.profiles[route.profile_key]
    assert profile["keepalive_max_tokens"] == 16
    assert profile["keepalive_effort"] == ("same" if effort_breaks else "minimal")


def wait_for_job(client, status):
    wait_until(lambda: client.request("/api/prompt-cache/status")[1]["job"]["status"] == status,
               what=f"prompt cache job {status}")
    return client.request("/api/prompt-cache/status")[1]["job"]


def install_transport(client, clock, transport):
    client.hub.cache_probe.clock = clock
    client.hub.cache_probe.transport = transport


def test_invalid_connection_scheme_and_manual_values_preserve_the_previous_config(client):
    before = session.settings_path().read_bytes() if session.settings_path().exists() else None
    status, data = wb.post(client, "connection", name="bad", config={
        "provider": providers.CHAT, "api_base": "file:///tmp/not-http", "model": "cached", "auth": "none"})
    assert status == 400, data
    current = session.settings_path().read_bytes() if session.settings_path().exists() else None
    assert current == before

    cid = connection(client, "valid", providers.CHAT, "https://cache.example/v1", "cached")
    route = routes(client, cid)[0]
    assert client.request("/api/prompt-cache/manual", {"route_id": route["id"], "manual_ttl_s": 900})[0] == 200
    before = session.settings_path().read_bytes()
    for invalid in (0, -1, 1.5, True, "30"):
        status, data = client.request("/api/prompt-cache/manual",
                                      {"route_id": route["id"], "manual_ttl_s": invalid})
        assert status == 400 and data["code"] == "cache_input"
        assert session.settings_path().read_bytes() == before


def test_apply_preserves_a_changed_or_cleared_manual_override(client):
    cid = connection(client, "work", providers.CHAT, "https://cache.example/v1", "cached", default=True)
    route = routes(client, cid)[0]
    assert client.request("/api/prompt-cache/manual", {"route_id": route["id"], "manual_ttl_s": 900})[0] == 200
    clock = VirtualClock()
    transport = CacheTransport(clock, {route["id"]: 180})
    install_transport(client, clock, transport)
    payload = {"route_ids": [route["id"]],
               "options": {"instances": 1, "start_s": 60, "precision_s": 15, "prefix_tokens": 1024,
                           "max_attempts": 40}}
    status, data = client.request("/api/prompt-cache/start", payload)
    assert status == 200, data
    job = wait_for_job(client, "complete")
    assert job["profiles"][route["profile_key"]]["measured_ttl_s"] is not None

    assert client.request("/api/prompt-cache/manual", {"route_id": route["id"], "manual_ttl_s": 1200})[0] == 200
    status, applied = client.request("/api/prompt-cache/apply", {"job_id": job["id"]})
    assert status == 200, applied
    stored = session.read_settings()["prompt_cache"]
    profile = stored["profiles"][route["profile_key"]]
    assert profile["manual_ttl_s"] == 1200 and profile["measured_ttl_s"] is not None
    config = session.new_config(client.hub.cwd, interactive=True)
    assert prompt_cache.effective_ttl(prompt_cache.resolve_profile(stored, config)) == 1200

    assert client.request("/api/prompt-cache/manual", {"route_id": route["id"], "manual_ttl_s": None})[0] == 200
    status, applied = client.request("/api/prompt-cache/apply", {"job_id": job["id"]})
    assert status == 200, applied
    stored = session.read_settings()["prompt_cache"]
    profile = stored["profiles"][route["profile_key"]]
    assert profile["manual_ttl_s"] is None
    assert prompt_cache.effective_ttl(prompt_cache.resolve_profile(stored, config)) == profile["min_ttl_s"]


def test_background_status_cancel_and_idle_guard_do_not_depend_on_settings(client):
    cid = connection(client, "work", providers.CHAT, "https://cache.example/v1", "cached")
    route = routes(client, cid)[0]
    clock = VirtualClock(paused=True)
    transport = CacheTransport(clock, {route["id"]: [180, 180]})
    install_transport(client, clock, transport)
    status, data = client.request("/api/prompt-cache/start", {
        "route_ids": [route["id"]],
        "options": {"instances": 2, "start_s": 60, "precision_s": 15, "prefix_tokens": 1024, "max_attempts": 40}})
    assert status == 200, data
    job_id = data["job"]["id"]
    assert clock.waiting.wait(5), "probe did not reach a virtual wait"
    assert client.hub.busy() and client.hub.cache_probe.busy()
    assert client.hub.idle_for() == 0
    ping_status, ping = client.request("/api/ping")
    assert ping_status == 200 and ping["busy"] is True
    current = client.request("/api/prompt-cache/status")[1]["job"]
    assert current["id"] == job_id and current["status"] == "running"
    assert any(item["attempts"] for item in current["models"][0]["instances"])

    status, data = client.request("/api/prompt-cache/cancel", {"job_id": job_id})
    assert status == 200, data
    cancelled = wait_for_job(client, "cancelled")
    assert cancelled["id"] == job_id
    count = len(transport.records)
    clock.advance(10000)
    assert client.request("/api/prompt-cache/status")[1]["job"]["status"] == "cancelled"
    assert len(transport.records) == count
    assert not client.hub.busy() and client.request("/api/ping")[1]["busy"] is False


def test_budget_guard_stops_before_an_unaffordable_request(client):
    cid = connection(client, "priced", providers.RESPONSES, OPENAI, "gpt-6.1-sol", default=True)
    route = routes(client, cid)[0]
    preview = estimate(client, route["id"], instances=1, max_attempts=10)
    clock = VirtualClock()
    transport = CacheTransport(clock, {route["id"]: 180})
    install_transport(client, clock, transport)
    status, data = client.request("/api/prompt-cache/start", {
        "route_ids": [route["id"]],
        "options": {"instances": 1, "start_s": 60, "precision_s": 15, "prefix_tokens": 1024,
                    "max_attempts": 10, "budget_usd": preview["per_request_usd"]}})
    assert status == 200, data
    job = wait_for_job(client, "budget_stop")
    assert len(transport.records) == 1
    assert job["models"][0]["instances"][0]["attempts"] == 1
    assert job["spend"]["budget_used_usd"] <= preview["per_request_usd"]
    assert job["spend"]["estimated_usd"] <= preview["per_request_usd"]


def metadata_opener(payload, calls):
    def open(request, timeout):
        calls.append((request, timeout))
        return io.BytesIO(json.dumps(payload).encode())
    return open


def openrouter_route(client, extra=None):
    cid = connection(client, "openrouter", providers.CHAT, OPENROUTER, "openai/gpt-6.1-sol",
                     api_key_env="OPENROUTER_API_KEY", request_extra=extra or {})
    return routes(client, cid)[0]


def openrouter_payload(second=None, overrides=None):
    pricing = {"prompt": "0.000002", "completion": "0.000010", "input_cache_read": "0.0000001",
               "input_cache_write": "0.0000025", "request": "0.0000002"}
    if overrides is not None:
        pricing["overrides"] = overrides
    endpoints = [{"tag": "openai", "supported_parameters": ["max_tokens"], "pricing": pricing}]
    if second is not None:
        endpoints.append(second)
    return {"data": {"endpoints": endpoints}}


def test_openrouter_estimate_includes_request_fees_and_a_pricier_alternate_endpoint(client):
    route = openrouter_route(client, {"provider": {"only": ["openai"]}})
    alternate = {"tag": "openai/eu", "supported_parameters": ["max_completion_tokens"], "pricing": {
        "prompt": "0.000003", "completion": "0.000012", "input_cache_read": "0.0000002",
        "input_cache_write": "0.000004", "request": "0.0000003"}}
    calls = []
    client.hub.cache_probe.metadata_opener = metadata_opener(openrouter_payload(alternate), calls)
    row = estimate(client, route["id"])
    expected = 0.0000003 + row["input_tokens_bound"] * 0.000004 + row["max_output_tokens"] * 0.000012
    assert row["per_request_usd"] == pytest.approx(expected)
    assert row["worst_case_usd"] == pytest.approx(expected * row["max_requests"])
    assert row["source"] == "openrouter_endpoint_rates"
    assert [(request.full_url, timeout) for request, timeout in calls] == [
        ("https://openrouter.ai/api/v1/models/openai/gpt-6.1-sol/endpoints", 3)]


@pytest.mark.parametrize("binding, authorization", [
    pytest.param({}, None, id="unnamed"),
    pytest.param({"api_key_env": "OPENROUTER_API_KEY"}, "Bearer fixture-router-key", id="named"),
])
def test_openrouter_estimate_only_sends_a_key_named_for_the_connection(client, monkeypatch, binding, authorization):
    """Metadata fetches must never substitute the OpenAI key for an unnamed OpenRouter credential."""
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-openai-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-router-key")
    session.write_settings({"provider": providers.CHAT, "api_base": OPENROUTER, "model": "openai/gpt-6.1-sol",
                            "auth": "api_key", **binding})
    route = routes(client, "current")[0]
    calls = []
    client.hub.cache_probe.metadata_opener = metadata_opener(openrouter_payload(), calls)

    assert estimate(client, route["id"])["per_request_usd"] > 0
    assert [request.get_header("Authorization") for request, _ in calls] == [authorization]


def test_openrouter_conditional_override_above_base_is_included_in_the_bound(client):
    route = openrouter_route(client)
    overrides = [{"min_prompt_tokens": 1024, "input_cache_write": "0.000005", "completion": "0.000020"}]
    calls = []
    client.hub.cache_probe.metadata_opener = metadata_opener(openrouter_payload(overrides=overrides), calls)
    row = estimate(client, route["id"])
    expected = 0.0000002 + row["input_tokens_bound"] * 0.000005 + row["max_output_tokens"] * 0.000020
    assert row["per_request_usd"] == pytest.approx(expected)
    assert row["source"] == "openrouter_endpoint_rates" and len(calls) == 1


@pytest.mark.parametrize("pricing", [
    {"prompt": "0.000002"},
    {"prompt": "dynamic", "completion": "0.000010"},
])
def test_incomplete_or_dynamic_openrouter_quotes_are_unknown_and_cannot_take_a_budget(client, pricing):
    route = openrouter_route(client)
    payload = {"data": {"endpoints": [{"tag": "openai", "supported_parameters": ["max_tokens"],
                                       "pricing": pricing}]}}
    calls = []
    client.hub.cache_probe.metadata_opener = metadata_opener(payload, calls)
    row = estimate(client, route["id"])
    assert row["source"] == "unknown" and row["per_request_usd"] is None and row["worst_case_usd"] is None
    status, data = client.request("/api/prompt-cache/start", {
        "route_ids": [route["id"]], "options": {"budget_usd": 1.0}})
    assert status == 400 and data["code"] == "cache_input"
    assert client.hub.cache_probe.job is None and calls


@pytest.mark.parametrize(
    ("name", "provider", "base", "extra", "api_key_env"),
    [
        pytest.param("flex", providers.CHAT, OPENROUTER, {"service_tier": "flex"},
                     "OPENROUTER_API_KEY", id="service-tier-flex"),
        pytest.param("provider-only", providers.CHAT, OPENROUTER,
                     {"provider": {"only": ["google-ai-studio"]}},
                     "OPENROUTER_API_KEY", id="provider-only"),
        pytest.param("both", providers.CHAT, OPENROUTER,
                     {"service_tier": "flex", "provider": {"only": ["google-ai-studio"]}},
                     "OPENROUTER_API_KEY", id="service-tier-and-provider"),
        pytest.param("responses", providers.RESPONSES, OPENAI, {},
                     "OPENAI_API_KEY", id="provider-switch"),
    ],
)
def test_route_change_inherits_manual_ttl_without_persisting_a_new_profile(
    client, name, provider, base, extra, api_key_env
):
    model = "openai/gpt-6.1-sol"
    base_cid = connection(client, "base", providers.CHAT, OPENROUTER, model,
                          api_key_env="OPENROUTER_API_KEY")
    base_route = routes(client, base_cid)[0]
    status, data = client.request("/api/prompt-cache/manual",
                                  {"route_id": base_route["id"], "manual_ttl_s": 900})
    assert status == 200, data
    base_cfg = activate(client, base_cid)
    base_key = prompt_cache.route_key(base_cfg)
    assert base_key == base_route["profile_key"]
    stored = session.read_settings()["prompt_cache"]
    assert prompt_cache.resolve_profile(stored, base_cfg)["manual_ttl_s"] == 900

    cid = connection(client, name, provider, base, model,
                     api_key_env=api_key_env, request_extra=extra)
    route = routes(client, cid)[0]
    new_cfg = activate(client, cid)
    new_key = prompt_cache.route_key(new_cfg)
    assert new_key != base_key
    assert new_key == route["profile_key"]
    stored = session.read_settings()["prompt_cache"]
    assert new_key not in stored["profiles"]
    resolution = prompt_cache.profile_resolution(stored, new_cfg)
    assert resolution["source"] == "route_fallback"
    assert resolution["warning"] == "inherited_route_ttl"
    assert resolution["ttl_s"] == 900
    assert prompt_cache.resolve_profile(stored, new_cfg)["manual_ttl_s"] == 900
    policy = keepalive.Policy.resolve(stored, new_cfg)
    assert policy is not None and policy.ttl == 900


PROFILE_MODEL = "openai/gpt-6.1-sol"
PROFILE_CONFIG = {
    "provider": providers.CHAT,
    "api_base": OPENROUTER,
    "model": PROFILE_MODEL,
    "auth": "api_key",
    "api_key_env": "OPENROUTER_API_KEY",
}
PROFILE_EXACT_KEY = prompt_cache.route_key(PROFILE_CONFIG)


def profile_sibling_key(tier):
    return prompt_cache.route_key({**PROFILE_CONFIG, "request_extra": {"service_tier": tier}})


def test_profile_resolution_exact_manual_ttl_beats_sibling():
    block = {"profiles": {
        PROFILE_EXACT_KEY: {"manual_ttl_s": 300},
        profile_sibling_key("flex"): {"manual_ttl_s": 900},
    }}
    result = prompt_cache.profile_resolution(block, PROFILE_CONFIG)
    assert result["source"] == "route"
    assert result["warning"] is None
    assert result["ttl_s"] == 300
    assert result["ttl_candidates"] == ()
    assert prompt_cache.resolve_profile(block, PROFILE_CONFIG) == {"manual_ttl_s": 300}


@pytest.mark.parametrize("exact", [{"manual_ttl_s": None}, {"sliding": False}])
def test_profile_resolution_exact_disable_suppresses_sibling_fallback(exact):
    block = {"profiles": {
        PROFILE_EXACT_KEY: exact,
        profile_sibling_key("flex"): {"manual_ttl_s": 900},
    }}
    result = prompt_cache.profile_resolution(block, PROFILE_CONFIG)
    assert result["source"] == "route"
    assert result["warning"] is None
    assert result["ttl_s"] is None
    profile = prompt_cache.resolve_profile(block, PROFILE_CONFIG)
    assert profile.get("sliding") == exact.get("sliding")
    assert profile.get("manual_ttl_s") is None
    assert keepalive.Policy.resolve(block, PROFILE_CONFIG) is None


def test_profile_resolution_sibling_with_sliding_false_is_excluded():
    block = {"profiles": {
        profile_sibling_key("flex"): {"manual_ttl_s": 900, "sliding": False},
    }}
    result = prompt_cache.profile_resolution(block, PROFILE_CONFIG)
    assert result["source"] == "none"
    assert result["warning"] == "other_route_profile"
    assert result["ttl_s"] is None
    assert result["ttl_candidates"] == ()
    assert prompt_cache.resolve_profile(block, PROFILE_CONFIG) == {}
    assert keepalive.Policy.resolve(block, PROFILE_CONFIG) is None


def test_profile_resolution_ambiguous_sibling_ttls():
    block = {"profiles": {
        profile_sibling_key("flex"): {"manual_ttl_s": 900},
        profile_sibling_key("priority"): {"manual_ttl_s": 500},
    }}
    result = prompt_cache.profile_resolution(block, PROFILE_CONFIG)
    assert result["source"] == "none"
    assert result["warning"] == "ambiguous_route_ttl"
    assert result["ttl_s"] is None
    assert result["ttl_candidates"] == (500, 900)
    assert prompt_cache.resolve_profile(block, PROFILE_CONFIG) == {}
    assert keepalive.Policy.resolve(block, PROFILE_CONFIG) is None


def test_profile_resolution_measured_only_sibling_is_other_route_profile():
    block = {"profiles": {
        profile_sibling_key("flex"): {"measured_ttl_s": 900},
    }}
    result = prompt_cache.profile_resolution(block, PROFILE_CONFIG)
    assert result["source"] == "none"
    assert result["warning"] == "other_route_profile"
    assert result["ttl_s"] is None
    assert result["ttl_candidates"] == ()
    assert keepalive.Policy.resolve(block, PROFILE_CONFIG) is None


@pytest.mark.parametrize("profiles", [
    {},
    {prompt_cache.route_key({**PROFILE_CONFIG, "model": "other/model"}): {"manual_ttl_s": 900}},
])
def test_profile_resolution_unconfigured_model_has_no_warning(profiles):
    result = prompt_cache.profile_resolution({"profiles": profiles}, PROFILE_CONFIG)
    assert result["source"] == "none"
    assert result["warning"] is None
    assert result["ttl_s"] is None
    assert result["ttl_candidates"] == ()
    assert prompt_cache.resolve_profile({"profiles": profiles}, PROFILE_CONFIG) == {}


@pytest.mark.parametrize("exact", [{}, {"avg_latency_s": 1.2}])
def test_profile_resolution_empty_or_metadata_exact_profile_inherits_sibling(exact):
    block = {"profiles": {
        PROFILE_EXACT_KEY: exact,
        profile_sibling_key("flex"): {"manual_ttl_s": 900},
    }}
    result = prompt_cache.profile_resolution(block, PROFILE_CONFIG)
    assert result["source"] == "route_fallback"
    assert result["warning"] == "inherited_route_ttl"
    assert result["ttl_s"] == 900
    assert result["ttl_candidates"] == (900,)
    profile = prompt_cache.resolve_profile(block, PROFILE_CONFIG)
    assert profile["manual_ttl_s"] == 900
    if exact:
        assert profile["avg_latency_s"] == 1.2
    policy = keepalive.Policy.resolve(block, PROFILE_CONFIG)
    assert policy is not None and policy.ttl == 900


def test_profile_resolution_exact_metadata_with_model_min_ttl_uses_model_source():
    block = {"profiles": {
        PROFILE_MODEL: {"min_ttl_s": 600},
        PROFILE_EXACT_KEY: {"avg_latency_s": 1.2},
        profile_sibling_key("flex"): {"manual_ttl_s": 120},
    }}
    result = prompt_cache.profile_resolution(block, PROFILE_CONFIG)
    assert result["source"] == "model"
    assert result["warning"] is None
    assert result["ttl_s"] == 600
    assert result["ttl_candidates"] == ()
    assert prompt_cache.resolve_profile(block, PROFILE_CONFIG) == {
        "min_ttl_s": 600, "avg_latency_s": 1.2,
    }


def test_profile_resolution_explicit_null_min_ttl_inherits_sibling_ttl():
    block = {"profiles": {
        PROFILE_MODEL: {"min_ttl_s": 600},
        PROFILE_EXACT_KEY: {"min_ttl_s": None},
        profile_sibling_key("flex"): {"manual_ttl_s": 120},
    }}
    result = prompt_cache.profile_resolution(block, PROFILE_CONFIG)
    assert result["source"] == "route_fallback"
    assert result["warning"] == "inherited_route_ttl"
    assert result["ttl_s"] == prompt_cache.effective_ttl(result["profile"])
    assert result["ttl_s"] == 120
    assert prompt_cache.resolve_profile(block, PROFILE_CONFIG) == {
        "min_ttl_s": None, "manual_ttl_s": 120,
    }


def test_profile_resolution_does_not_mutate_input_profiles():
    block = {"profiles": {
        PROFILE_MODEL: {"min_ttl_s": 600},
        PROFILE_EXACT_KEY: {"avg_latency_s": 1.2},
        profile_sibling_key("flex"): {"manual_ttl_s": 120},
    }}
    before = copy.deepcopy(block)
    prompt_cache.profile_resolution(block, PROFILE_CONFIG)
    prompt_cache.resolve_profile(block, PROFILE_CONFIG)
    assert block == before


def test_profile_changes_publish_keepalive_events_without_a_retained_prefix(client):
    model = "cached"
    cid_a = connection(client, "route-a", providers.CHAT, "https://cache-a.example/v1", model,
                       default=True)
    cid_b = connection(client, "route-b", providers.CHAT, "https://cache-b.example/v1", model)
    route_a = routes(client, cid_a)[0]
    route_b = routes(client, cid_b)[0]
    sid = wb.create(client)
    controller = client.hub.controller(sid)
    events = []
    controller.listeners.append(events.append)
    assert controller.agent.keepalive.prefix is None
    assert prompt_cache.route_key(controller.agent.cfg) == route_a["profile_key"]

    status, data = client.request("/api/prompt-cache/manual",
                                  {"route_id": route_b["id"], "manual_ttl_s": 900})
    assert status == 200, data
    assert events and events[-1]["type"] == "keepalive"
    state = events[-1]["keepalive"]
    assert state["profile_source"] == "route_fallback"
    assert state["profile_warning"] == "inherited_route_ttl"
    assert state["profile_ttl_s"] == 900
    assert controller.agent.keepalive.prefix is None

    events.clear()
    status, data = client.request("/api/prompt-cache/keepalive", {"min_context_tokens": 2000})
    assert status == 200, data
    assert session.read_settings()["prompt_cache"]["keepalive"]["min_context_tokens"] == 2000
    assert events and events[-1]["type"] == "keepalive"
    state = events[-1]["keepalive"]
    assert state["profile_warning"] == "inherited_route_ttl"
    assert state["profile_ttl_s"] == 900
    assert controller.agent.keepalive.prefix is None

    clock = VirtualClock()
    transport = CacheTransport(clock, {route_b["id"]: 180}, sliding=True)
    install_transport(client, clock, transport)
    payload = {"route_ids": [route_b["id"]],
               "options": {"instances": 1, "start_s": 60, "precision_s": 15,
                           "prefix_tokens": 1024, "max_attempts": 40}}
    status, data = client.request("/api/prompt-cache/start", payload)
    assert status == 200, data
    job = wait_for_job(client, "complete")
    events.clear()
    status, applied = client.request("/api/prompt-cache/apply", {"job_id": job["id"]})
    assert status == 200, applied
    assert events and events[-1]["type"] == "keepalive"
    state = events[-1]["keepalive"]
    assert state["profile_warning"] == "inherited_route_ttl"
    assert state["profile_ttl_s"] == 900
    assert controller.agent.keepalive.prefix is None
